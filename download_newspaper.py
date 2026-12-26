"""Download every issue of 臺灣日日新報 in a range of dates, with no OCR.

    python download_newspaper.py
    python download_newspaper.py --from 1896-06-17 --to 1896-12-31

Issues go to HANJI_NEWS_DIR (set in .env) as 1896/1896-06/1896-06-17/. Run
import_newspaper.py to add what has arrived to the library.

A browser window opens for you to sign in (see Scraping/hanji_news.py). Stop it
with Ctrl+C whenever you like: run the same command again and it carries on,
skipping finished days and pages already saved. Days that fail are listed in
failed.txt in the folder and tried again on the next run.
"""

import argparse
import datetime
import os
import re
import shutil
import sys
import time

from Scraping import hanji_news

# Publication calendar the site's own date picker uses: days with no issue.
CALENDAR_URL = f"{hanji_news.SITE}/rrxin/noDays.js"
# Stop rather than keep asking a site that isn't answering.
MAX_FAILURES_IN_A_ROW = 5
MIN_FREE_BYTES = 10 * 1024 ** 3


def parse_no_issue_days(script: str) -> set[datetime.date]:
    days = set()
    for year, months in re.findall(r'"(\d{4})"\s*:\s*\{(.*?)\}', script, re.DOTALL):
        for month, listed in re.findall(r'"(\d{1,2})"\s*:\s*"([^"]*)"', months):
            for day in re.findall(r"\d+", listed):
                try:
                    days.add(datetime.date(int(year), int(month), int(day)))
                except ValueError:  # the calendar may list a 31st that doesn't exist
                    pass
    return days


def issue_days(first: datetime.date, last: datetime.date, no_issue: set) -> list[datetime.date]:
    every = (first + datetime.timedelta(n) for n in range((last - first).days + 1))
    return [day for day in every if day not in no_issue]


def download_days(session, days: list[datetime.date], out: str) -> list[datetime.date]:
    """Download each day not already saved; returns the days that failed."""
    failed, in_a_row = [], 0
    started, pages = time.monotonic(), 0
    for number, day in enumerate(days, 1):
        if hanji_news.saved_day(hanji_news.day_folder(day, out)):
            continue
        if shutil.disk_usage(out).free < MIN_FREE_BYTES:
            print(f"Stopping: less than {MIN_FREE_BYTES // 1024 ** 3} GB free in {out}")
            break
        print(f"[{number}/{len(days)}] {day}")
        try:
            try:
                hanji_news.download_day(session, day, out)
            except Exception as first_error:
                # Most often an expired sign-in: get a new one and try once more.
                print(f"{day}: {first_error}; signing in again")
                session.sign_in()
                hanji_news.download_day(session, day, out)
            in_a_row = 0
            pages += len(hanji_news.saved_day(hanji_news.day_folder(day, out)) or [])
            if pages:
                print(f"{pages} pages this run, {(time.monotonic() - started) / pages:.1f} s each", flush=True)
        except hanji_news.DownloadLimit:
            raise
        except Exception as error:
            print(f"{day} failed: {error}")
            failed.append(day)
            with open(os.path.join(out, "failed.txt"), "a", encoding="utf-8") as f:
                f.write(f"{day}\t{error}\n")
            in_a_row += 1
            if in_a_row >= MAX_FAILURES_IN_A_ROW:
                print(f"Stopping: {in_a_row} days failed in a row")
                break
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=hanji_news.HANJI_NEWS_DIR, help="folder to download into")
    parser.add_argument("--from", dest="first", type=datetime.date.fromisoformat, default=hanji_news.FIRST_DAY)
    parser.add_argument("--to", dest="last", type=datetime.date.fromisoformat, default=hanji_news.LAST_DAY)
    parser.add_argument("--pause", type=float, default=hanji_news.PAUSE_S, help="seconds between groups of pages")
    parser.add_argument("--at-once", type=int, choices=range(1, 7), default=hanji_news.AT_ONCE,
                        help="pages to download at the same time")
    args = parser.parse_args()
    if not hanji_news.FIRST_DAY <= args.first <= args.last <= hanji_news.LAST_DAY:
        parser.error(f"dates must run from {hanji_news.FIRST_DAY} to {hanji_news.LAST_DAY}")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    hanji_news.PAUSE_S = args.pause
    hanji_news.AT_ONCE = args.at_once
    os.makedirs(args.out, exist_ok=True)
    print(f"Saving to {args.out}")

    from camoufox.sync_api import Camoufox

    with Camoufox(headless=False, persistent_context=True, user_data_dir=hanji_news.PROFILE_DIR) as context:
        session = hanji_news.Session(context)
        session.sign_in()
        calendar = session.get(CALENDAR_URL).decode("utf-8", errors="replace")
        days = issue_days(args.first, args.last, parse_no_issue_days(calendar))
        print(f"{len(days)} issues from {args.first} to {args.last}")
        failed = download_days(session, days, args.out)
        # Said before the browser closes, which can take minutes.
        print(f"Finished this run; {len(failed)} days failed. Closing the browser.", flush=True)


if __name__ == "__main__":
    try:
        main()
    except hanji_news.DownloadLimit as error:
        sys.exit(f"Stopped: {error}")
    except KeyboardInterrupt:
        print("Stopped. Run the same command again to carry on.")
