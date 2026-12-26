"""Queue books downloaded with download_only.py or the Downloads tab for OCR in the running web app.

Reads the manifest.json left next to the book folders. If those folders aren't
already under Scraping/ (say they're on the USB drive you brought home), each
finished book is copied into its website's folder there (Scraping/FamilySearch,
Scraping/TaiwanHistorica...) first, since the viewer only serves images from
under Scraping/. Then each book is added to
the library with its original FamilySearch link and queued for OCR; the web
app's source list shows progress as usual.

Books already in the library are skipped, so re-running after adding more
downloads only queues the new ones. A book that failed OCR can be retried from
the source list, which re-reads its folder rather than going to FamilySearch.

Needs the web app running (python -m uvicorn main:app --port 8000).

    python import_downloads.py E:\\jiapu                    # folder with manifest.json
    python import_downloads.py E:\\jiapu --topic "Chen family"
    python import_downloads.py E:\\jiapu --dry-run          # just show what it would do
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys

import requests

from Scraping.paths import SCRAPE_ROOT
from Scraping.sites import SITE_DIRS, categorize_url

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(PROJECT_ROOT, "jiapu.db")


def find_manifest(path: str) -> str:
    if os.path.isdir(path):
        path = os.path.join(path, "manifest.json")
    if not os.path.isfile(path):
        sys.exit(f"No manifest.json at {path}")
    return path


def topic_id_for(name: str) -> int:
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as db:
        row = db.execute("SELECT id FROM topics WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
        if row:
            return row[0]
        names = [r[0] for r in db.execute("SELECT name FROM topics ORDER BY name")]
    sys.exit(f"No topic named {name!r}. Topics: {', '.join(names) or '(none)'}. "
             "Create it in the web app first.")


def copy_book(source: str, destination: str) -> int:
    """Copy a book's images into destination, skipping ones already there. Returns how many were copied."""
    os.makedirs(destination, exist_ok=True)
    copied = 0
    for name in sorted(os.listdir(source)):
        if name.endswith(".part"):
            continue  # an image whose download never finished
        src = os.path.join(source, name)
        dst = os.path.join(destination, name)
        if not os.path.isfile(src):
            continue
        if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
            continue
        shutil.copy2(src, dst)
        copied += 1
    return copied


def is_inside(path: str, root: str) -> bool:
    path, root = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(root))
    return path == root or path.startswith(root + os.sep)


def books_to_import(books: dict):
    """(link, book) for each book in the manifest. A link that held several
    books (a 23mofang family) gives each of them, under its own link."""
    for url, book in books.items():
        if book.get("status") == "done" and book.get("parts"):
            for part in book["parts"]:
                yield part["url"], {**book, **part}
        else:
            yield url, book


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("downloads", help="folder holding manifest.json (or the manifest itself)")
    parser.add_argument("--topic", help="put the books in this existing topic")
    parser.add_argument("--server", default="http://127.0.0.1:8000", help="web app address")
    parser.add_argument("--dry-run", action="store_true", help="show what would be copied and queued")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    manifest_path = find_manifest(args.downloads)
    downloads_dir = os.path.dirname(os.path.abspath(manifest_path))
    with open(manifest_path, encoding="utf-8") as f:
        books = json.load(f)["books"]
    topic_id = topic_id_for(args.topic) if args.topic else None
    in_place = is_inside(downloads_dir, SCRAPE_ROOT)

    if not args.dry_run:
        try:
            routes = requests.get(f"{args.server}/openapi.json", timeout=10).json()["paths"]
        except (requests.RequestException, ValueError, KeyError):
            sys.exit(f"The web app isn't answering at {args.server}. Start it first.")
        if "/api/sources/import" not in routes:
            sys.exit(f"The web app at {args.server} is running code from before importing was added. "
                     "Restart it, then run this again.")

    queued = skipped = failed = 0
    for url, book in books_to_import(books):
        if book.get("status") != "done":
            print(f"Not downloaded ({book.get('status')}), skipping: {url}")
            skipped += 1
            continue
        category = book.get("category") or categorize_url(url)
        if category not in SITE_DIRS:
            print(f"Not a supported website, skipping: {url}")
            skipped += 1
            continue
        if in_place:
            folder = os.path.join(downloads_dir, book["folder"])
        else:
            folder = os.path.join(SITE_DIRS[category], book["folder"])
            source = os.path.join(downloads_dir, book["folder"])
            if not os.path.isdir(source):
                print(f"Folder missing, skipping: {source}")
                failed += 1
                continue
            if args.dry_run:
                print(f"Would copy {source} -> {folder}")
            else:
                copied = copy_book(source, folder)
                print(f"Copied {copied} images to {folder}")
        if args.dry_run:
            print(f"Would queue {book['folder']} ({book.get('images')} images)")
            continue
        response = requests.post(
            f"{args.server}/api/sources/import",
            json={"url": url, "folder": folder, "topic_id": topic_id},
            timeout=60,
        )
        if response.status_code == 409:
            print(f"Already in the library, skipping: {book['folder']} ({response.json()['detail']})")
            skipped += 1
        elif response.ok:
            print(f"Queued {book['folder']} as source {response.json()['id']}")
            queued += 1
        else:
            print(f"Couldn't queue {book['folder']}: HTTP {response.status_code} {response.text[:300]}")
            failed += 1

    print(f"\nQueued {queued}, skipped {skipped}, failed {failed}.")
    if queued:
        print(f"Follow OCR progress at {args.server}")


if __name__ == "__main__":
    main()
