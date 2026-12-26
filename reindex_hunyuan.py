"""Run HunyuanOCR again over the pages where it found almost nothing.

HunyuanOCR's old settings returned next to no text for about 2,000 pages. This
reads those again with the current settings and replaces pages.ocr_text. A page
qualifies if it has fewer than 30 characters of HunyuanOCR text but at least 100
from PaddleOCR-VL, so pages that really are blank are left alone.

The old text is kept if the model gets stuck repeating itself, or if the new
text is no longer than the old.

--all reads every page again, not just those. The new text then replaces the old
even if it is shorter, since the old settings also invented text. The old is kept
only if the new is empty, or if the model got stuck and there was old text.

Safe to stop (Ctrl+C) and re-run. Every page read is added to
.ocr_activity/hunyuan_redo.jsonl with its old and new text, and pages in that
file are skipped, so a re-run carries on from there. Pages that failed with an
error are not in it, so a re-run tries them again.

Starts the HunyuanOCR container if it is stopped; it needs most of the GPU.

    python reindex_hunyuan.py --dry-run         # only count the pages
    python reindex_hunyuan.py --limit 20        # just the next 20
    python reindex_hunyuan.py --stop-when-done  # all of them, then free the GPU
    python reindex_hunyuan.py --all             # every page in the library
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from openai import APIConnectionError, APITimeoutError

import ocr_engines
import reindex_pause
from HunyuanOCR import HunyuanOCR

ROOT = os.path.dirname(os.path.abspath(__file__))
# Same database the app uses (database.DB_PATH), resolved from this file so the
# script works from any directory without importing the app's async stack.
DB_PATH = os.path.join(ROOT, "jiapu.db")
LOG_PATH = os.path.join(ROOT, ".ocr_activity", "hunyuan_redo.jsonl")

MAX_OLD_CHARS = 30
MIN_PADDLE_CHARS = 100


class ServerDown(Exception):
    pass


def already_read() -> set:
    """(page id, image path) of every page in the log. A page whose scan was replaced counts as new."""
    seen = set()
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:  # a line cut short when the run was killed
                    continue
                seen.add((entry["page_id"], entry["image_path"]))
    except FileNotFoundError:
        pass
    return seen


def find_pages(db, every=False) -> list:
    rows = db.execute(
        "SELECT id, image_path, ocr_text FROM pages"
        " WHERE source_id NOT IN (SELECT id FROM sources WHERE category = 'HanjiNews') ORDER BY id"
    ).fetchall() if every else db.execute(
        "SELECT id, image_path, ocr_text FROM pages"
        " WHERE LENGTH(TRIM(COALESCE(ocr_text, ''))) < ? AND LENGTH(COALESCE(paddleocr_text, '')) >= ?"
        " ORDER BY id", (MAX_OLD_CHARS, MIN_PADDLE_CHARS)).fetchall()
    seen = already_read()
    return [row for row in rows if (row[0], row[1]) not in seen]


def read_page(image_path):
    # Paths of uploaded scans can be relative to the project folder.
    image_path = os.path.join(ROOT, image_path)
    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"image missing: {image_path}")
    for attempt in range(3):
        reindex_pause.check()
        # If the container has stopped, start it again before reading. If it
        # won't start, end the run rather than fail every remaining page.
        try:
            ocr_engines.ensure_running("hunyuan")
        except Exception as exc:
            raise ServerDown(str(exc)) from exc
        try:
            return HunyuanOCR.extract(image_path)
        except APITimeoutError:
            raise  # this page is too slow; the server is still there
        except APIConnectionError as exc:
            error = exc
            time.sleep(5)
    raise ServerDown(str(error))


def save(db, page_id, image_path, old, new, stuck, every=False) -> str:
    """Store the new text if it is an improvement. Returns what was done."""
    new = new or ""
    old_length, new_length = len((old or "").strip()), len(new.strip())
    if stuck and (not every or old_length >= MAX_OLD_CHARS):
        result = "kept old: got stuck"
    elif new_length == 0 or (not every and new_length <= old_length):
        result = "kept old: no more text"
    else:
        result = "replaced"

    # Log first, so the old text is on disk before it is overwritten.
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        # The leading newline keeps this entry whole if a killed run left half a line.
        f.write("\n" + json.dumps(dict(page_id=page_id, image_path=image_path, result=result, old=old, new=new),
                                  ensure_ascii=False))

    if result == "replaced":
        # Matches nothing if the app changed or replaced the page meanwhile.
        changed = db.execute("UPDATE pages SET ocr_text = ? WHERE id = ? AND image_path = ? AND ocr_text IS ?",
                             (new, page_id, image_path, old)).rowcount
        db.commit()
        if not changed:
            result = "skipped: page changed meanwhile"
    return result


def run(db, pending, workers, every=False) -> dict:
    counts = {"replaced": 0, "kept": 0, "failed": 0}
    total, started = len(pending), time.time()
    pool = ThreadPoolExecutor(max_workers=workers)
    jobs = {pool.submit(read_page, row[1]): row for row in pending}
    try:
        for index, job in enumerate(as_completed(jobs), start=1):
            page_id, image_path, old = jobs[job]
            try:
                text, stuck = job.result()
            except (ServerDown, reindex_pause.Paused):
                raise
            except Exception as exc:
                counts["failed"] += 1
                status = f"failed: {type(exc).__name__}: {exc}"
            else:
                status = save(db, page_id, image_path, old, text, stuck, every)
                counts["replaced" if status == "replaced" else "kept"] += 1
                status += f", {len((old or '').strip())} -> {len((text or '').strip())} chars"
            rate = (time.time() - started) / index
            print(f"[{index}/{total}] page {page_id}: {status} | ETA {(total - index) * rate / 3600:.1f} h", flush=True)
    except ServerDown as exc:
        print(f"HunyuanOCR is down; stopping. Re-run once it can start to resume. ({exc})")
    except KeyboardInterrupt:
        print("Stopping once the pages being read now are finished (they are read again next time)...")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, help="Process at most this many pages.")
    parser.add_argument("--workers", type=int, default=4, help="Pages in flight at once (default 4).")
    parser.add_argument("--all", action="store_true", help="Read every page again, not just the nearly empty ones.")
    parser.add_argument("--dry-run", action="store_true", help="Count the pages and exit without reading any.")
    parser.add_argument("--stop-when-done", action="store_true",
                        help="Stop the HunyuanOCR container at the end to free the GPU, even if the app is using it.")
    args = parser.parse_args()

    # Page text is Chinese; don't let a non-UTF-8 console crash the run.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # The client prints every page's full text; that's noise for a bulk run.
    HunyuanOCR.print = lambda *a, **k: None

    db = sqlite3.connect(DB_PATH, timeout=30.0)
    pending = find_pages(db, args.all)
    if args.limit is not None:
        pending = pending[: args.limit]
    print(f"{len(pending)} pages to read again")
    if args.dry_run or not pending:
        return

    try:
        counts = run(db, pending, args.workers, args.all)
    except reindex_pause.Paused:
        print("Paused.")
        sys.exit(reindex_pause.EXIT_CODE)
    finally:
        db.close()
        if args.stop_when_done:
            print("Stopping HunyuanOCR to free the GPU...")
            ocr_engines._compose("HunyuanOCR", "stop")
    print(f"Finished: {counts['replaced']} replaced, {counts['kept']} kept their old text, "
          f"{counts['failed']} failed (re-run to retry those).")


if __name__ == "__main__":
    main()
