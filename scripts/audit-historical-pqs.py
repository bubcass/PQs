"""Reconcile canonical dates outside the nightly 30-day refresh window."""

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen


FIRST_DATE = date(2025, 1, 1)
DAY = timedelta(days=1)
NIGHTLY_DAYS = 30
PAGE_SIZE = 1000
RESULT_CAP = 10_000
GITHUB_FILE_LIMIT = 100 * 1024 * 1024
QUESTIONS_URL = 'https://api.oireachtas.ie/v1/questions'
DAILY_ROOT = Path('data/PQs_paginated')


def month_windows(start, end):
    while start <= end:
        next_month = (start.replace(day=28) + 4 * DAY).replace(day=1)
        yield start, min(next_month - DAY, end)
        start = next_month


def request_page(start, end, skip):
    query = urlencode({
        'date_start': start.isoformat(),
        'date_end': end.isoformat(),
        'limit': PAGE_SIZE,
        'skip': skip,
        'qtype': 'oral,written',
        'show_answers': 'false',
    }, safe=',')
    for attempt in range(4):
        pause = 2 ** attempt
        time.sleep(1)
        try:
            with urlopen(f'{QUESTIONS_URL}?{query}', timeout=40) as response:
                return json.load(response)
        except HTTPError as error:
            if (error.code != 429 and not 500 <= error.code < 600) or attempt == 3:
                raise
            retry_after = error.headers.get('Retry-After', '')
            if retry_after.isdecimal():
                pause = max(pause, int(retry_after))
            if pause > 60:
                raise
        except (URLError, TimeoutError):
            if attempt == 3:
                raise
        time.sleep(pause)


def question_uri(row, day):
    question = row['question']
    uri = question['uri']
    if (row['contextDate'] != day or question['date'] != day or
            question['house']['houseCode'] != 'dail' or
            question['questionType'] not in {'oral', 'written'} or
            not isinstance(uri, str) or not uri):
        raise ValueError(f'Invalid question in {day}: {uri}')
    return uri


def index_records(rows, day):
    indexed = {}
    for row in rows:
        uri = question_uri(row, day)
        if uri in indexed:
            raise ValueError(f'Duplicate question in {day}: {uri}')
        indexed[uri] = row
    return indexed


def fetch_window(start, end):
    response = request_page(start, end, 0)
    total = response['head']['counts']['questionCount']
    if type(total) is not int or total < 0:
        raise ValueError(f'Invalid API count for {start} through {end}: {total}')
    if total >= RESULT_CAP:
        if start == end:
            raise ValueError(f'API result cap reached on {start}')
        middle = start + (end - start) // 2
        return fetch_window(start, middle) + fetch_window(middle + DAY, end)

    rows = []
    identifiers = set()
    for skip in range(0, max(total, 1), PAGE_SIZE):
        if skip:
            response = request_page(start, end, skip)
        counts = response['head']['counts']
        page = response['results']
        if (counts['questionCount'] != total or counts['resultCount'] != total or
                len(page) != min(PAGE_SIZE, total - skip)):
            raise ValueError(f'Inconsistent API page for {start} through {end}, offset {skip}')
        for row in page:
            day = date.fromisoformat(row['contextDate'])
            if not start <= day <= end:
                raise ValueError(f'API returned {day} outside {start} through {end}')
            uri = question_uri(row, day.isoformat())
            if uri in identifiers:
                raise ValueError(f'API repeated {uri} for {start} through {end}')
            identifiers.add(uri)
        rows.extend(page)
    return rows


def read_day(path):
    if not path.exists():
        return []
    rows = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(rows, list):
        raise ValueError(f'Expected an array in {path}')
    return rows


def collect_changes(start, end):
    changes = {}
    for first, last in month_windows(start, end):
        official = defaultdict(list)
        for row in fetch_window(first, last):
            official[row['contextDate']].append(row)

        month_changes = 0
        for offset in range((last - first).days + 1):
            day = first + offset * DAY
            date_key = day.isoformat()
            path = DAILY_ROOT / str(day.year) / f'day_{date_key}.json'
            current = index_records(read_day(path), date_key)
            upstream = index_records(official[date_key], date_key)
            if current == upstream:
                continue
            if current.keys() - upstream.keys():
                # Confirm upstream removals separately before rewriting a stored day.
                confirmed = index_records(fetch_window(day, day), date_key)
                if confirmed != upstream:
                    raise ValueError(f'API gave conflicting results for {day}')
            changes[path] = sorted(upstream.values(), key=lambda row: row['question']['questionNumber'])
            month_changes += 1
            print(f'{day}: {len(current)} → {len(upstream)} '
                  f'(+{len(upstream.keys() - current.keys())}, -{len(current.keys() - upstream.keys())})',
                  flush=True)
        print(f'{first} through {last}: {sum(map(len, official.values()))} questions, '
              f'{month_changes} changed daily files', flush=True)
    return changes


def write_changes(changes):
    years = sorted({path.parent.name for path in changes})
    expected_counts = {}
    for year in years:
        directory = DAILY_ROOT / year
        paths = set(directory.glob(f'day_{year}-??-??.json'))
        paths.update(path for path in changes if path.parent == directory)
        # The merge script skips unreadable files, so validate the complete input first.
        expected_counts[year] = sum(len(changes[path] if path in changes else read_day(path))
                                    for path in paths)

    for path, rows in changes.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    for year in years:
        subprocess.run(['node', 'scripts/merge-days-paginated.js', year], check=True)
        output = Path(f'PQs_{year}_paginated.json')
        if output.stat().st_size >= GITHUB_FILE_LIMIT:
            raise ValueError(f'{output} has reached GitHub’s 100 MiB file limit')
        rows = json.loads(output.read_text(encoding='utf-8'))
        ids = {row['question']['uri'] for row in rows}
        if len(rows) != len(ids) or len(rows) != expected_counts[year]:
            raise ValueError(f'Unexpected record count or duplicate question IDs in {output}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Report differences without writing files')
    args = parser.parse_args()
    today = datetime.now(timezone.utc).date()
    cutoff = today - (NIGHTLY_DAYS + 1) * DAY
    if cutoff < FIRST_DATE:
        print('No dates have aged out of the nightly refresh window.')
        return
    print(f'Auditing {FIRST_DATE} through {cutoff}', flush=True)
    changes = collect_changes(FIRST_DATE, cutoff)
    print(f'{len(changes)} daily files to update', flush=True)
    if changes and not args.dry_run:
        write_changes(changes)


if __name__ == '__main__':
    main()
