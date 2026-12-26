"""Add downloaded issues of 臺灣日日新報 to the library, one source per month. No OCR.

    python import_newspaper.py

Reads the folder download_newspaper.py saves into (HANJI_NEWS_DIR) and leaves
the scans where they are. Safe to run at any time, as often as you like, even
while the download or the web app is running: it adds only finished days that
aren't in the library yet.
"""

import argparse
import asyncio
import datetime
import os
import re
import sqlite3
import sys

import database
from Scraping import hanji_news

TOPIC = "臺灣日日新報"
PAGE_COLUMNS = "image_path, ocr_text, tongguocr_text, tongguocr_layout, paddleocr_text, ppocr_text, ppocr_layout, glosstrace_text, catalog_text"


def month_folders(root: str):
    """(month, [its days]) for each month folder, in order."""
    for year in sorted(os.listdir(root)):
        if not re.fullmatch(r"\d{4}", year):
            continue
        for month in sorted(os.listdir(os.path.join(root, year))):
            if re.fullmatch(r"\d{4}-\d\d", month):
                names = sorted(os.listdir(os.path.join(root, year, month)))
                yield month, [datetime.date.fromisoformat(n) for n in names
                              if re.fullmatch(r"\d{4}-\d\d-\d\d", n)]


def sync_month(db: sqlite3.Connection, month: str, pages: list[tuple[str, str]], topic_id: int) -> int:
    """Make the month's source hold pages [(image path, text)], in order; returns how many were added.

    Pages already there keep their ids and any OCR, unless a late day belongs
    before them: the viewer orders by id, so then the month is written again.
    """
    url = f"{hanji_news.SITE}/{month}"
    row = db.execute("SELECT id FROM sources WHERE url = ?", (url,)).fetchone()
    if row:
        source_id = row[0]
    else:
        source_id = db.execute(
            "INSERT INTO sources (url, category, status, title, topic_id) VALUES (?, 'HanjiNews', 'Completed', ?, ?)",
            (url, f"{TOPIC} {month}", topic_id)).lastrowid

    existing = db.execute(
        f"SELECT {PAGE_COLUMNS} FROM pages WHERE source_id = ? ORDER BY id", (source_id,)).fetchall()
    # A page rotated in the viewer has a new image path but the same text.
    by_path = {page[0]: page for page in existing}
    by_text = {page[-1]: page for page in existing}
    ordered, added = [], 0
    for path, text in pages:
        page = by_path.get(path) or by_text.get(text)
        if page is None:
            page = (path, *[None] * (PAGE_COLUMNS.count(",") - 1), text)
            added += 1
        ordered.append(page)
    if not added:
        return 0
    wanted = {page[0] for page in ordered}
    ordered = [page for page in existing if page[0] not in wanted] + ordered

    if ordered[:len(existing)] == existing:
        ordered = ordered[len(existing):]
    else:
        db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
    db.executemany(f"INSERT INTO pages (source_id, {PAGE_COLUMNS}) VALUES (?{', ?' * (PAGE_COLUMNS.count(',') + 1)})",
                   [(source_id, *page) for page in ordered])
    return added


def sync(root: str, db_path) -> tuple[int, int]:
    """Add every finished day under root; returns (months changed, pages added)."""
    db = sqlite3.connect(db_path, timeout=30)
    changed = total = 0
    try:
        with db:
            db.execute("INSERT INTO topics(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (TOPIC,))
        topic_id = db.execute("SELECT id FROM topics WHERE name = ?", (TOPIC,)).fetchone()[0]
        # Days added on their own through the web app are already searchable.
        alone = {url for (url,) in db.execute(
            "SELECT url FROM sources WHERE category = 'HanjiNews' AND status != 'Failed'")}
        for month, days in month_folders(root):
            pages = []
            for day in days:
                folder = hanji_news.day_folder(day, root)
                if hanji_news.day_url(day) not in alone and hanji_news.saved_day(folder):
                    pages += hanji_news.day_pages(folder)
            if not pages:
                continue
            with db:  # one transaction per month, so the app is never locked out for long
                added = sync_month(db, month, pages, topic_id)
            if added:
                print(f"{month}: {added} pages added")
                changed, total = changed + 1, total + added
    finally:
        db.close()
    return changed, total


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--folder", default=hanji_news.HANJI_NEWS_DIR, help="where the issues were downloaded")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    root = os.path.abspath(args.folder)
    if not os.path.isdir(root):
        parser.error(f"There's no folder {root}")
    asyncio.run(database.init_db())
    changed, total = sync(root, database.DB_PATH)
    print(f"Added {total} pages in {changed} months.")


if __name__ == "__main__":
    main()
