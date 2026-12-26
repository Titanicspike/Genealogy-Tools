"""Run PP-OCRv6 or GlossTrace over every page that has no text from it yet.

Fills pages.ppocr_text and ppocr_layout, or pages.glosstrace_text. Safe to stop
(Ctrl+C) and re-run: each page is saved as it finishes, and only pages that are
still empty are read, including any that failed last time.

PP-OCRv6 runs on the CPU, so it can go at the same time as a GPU engine.
GlossTrace wants the GPU to itself: stop the other engines first.

    python reindex_engine.py ppocr
    python reindex_engine.py glosstrace --stop-when-done
    python reindex_engine.py ppocr --limit 20    # just the next 20
"""

import argparse
import os
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

import ocr_engines
import reindex_pause
from GlossTrace import GlossTrace
from PPOCRv6 import PPOCRv6

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "jiapu.db")

# engine: folder, setting for pages read at once, its default here, reader, columns it fills (text first)
ENGINES = {
    "ppocr": ("PPOCRv6", "PPOCR_WORKERS", 4, PPOCRv6.recognize, ("ppocr_text", "ppocr_layout")),
    "glosstrace": ("GlossTrace", "GLOSSTRACE_WORKERS", 4, lambda path: (GlossTrace.recognize(path),), ("glosstrace_text",)),
}


class ServerDown(Exception):
    pass


def find_pages(db, column: str) -> list:
    return db.execute(
        f"SELECT id, image_path FROM pages WHERE {column} IS NULL"
        " AND source_id NOT IN (SELECT id FROM sources WHERE category = 'HanjiNews') ORDER BY id").fetchall()


def read_page(engine: str, image_path: str) -> tuple:
    path = os.path.join(ROOT, image_path)  # uploads can be relative to the project folder
    if not os.path.isfile(path):
        raise FileNotFoundError(f"image missing: {path}")
    for attempt in range(3):
        if engine != "ppocr":  # that one doesn't use the GPU
            reindex_pause.check()
        # Start the container again if it stopped. If it can't start, end the
        # run rather than fail every remaining page.
        try:
            ocr_engines.ensure_running(engine)
        except Exception as exc:
            raise ServerDown(str(exc)) from exc
        try:
            return ENGINES[engine][3](path)
        except requests.ReadTimeout:
            raise  # this page is too slow; the server is still there
        except requests.ConnectionError as exc:
            error = exc
            time.sleep(5)
    raise ServerDown(str(error))


def run(db, engine: str, pending: list, workers: int) -> dict:
    columns = ENGINES[engine][4]
    update = f"UPDATE pages SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ? AND image_path = ?"
    counts, total, started = {"read": 0, "failed": 0}, len(pending), time.time()
    pool = ThreadPoolExecutor(max_workers=workers)
    jobs = {pool.submit(read_page, engine, row[1]): row for row in pending}
    try:
        for index, job in enumerate(as_completed(jobs), start=1):
            page_id, image_path = jobs[job]
            try:
                values = job.result()
            except (ServerDown, reindex_pause.Paused):
                raise
            except Exception as exc:
                counts["failed"] += 1
                status = f"failed: {type(exc).__name__}: {exc}"
            else:
                # Matches nothing if the page was rotated meanwhile; the next run reads it.
                db.execute(update, (*values, page_id, image_path))
                db.commit()
                counts["read"] += 1
                status = f"{len(values[0])} chars"
            rate = (time.time() - started) / index
            print(f"[{index}/{total}] page {page_id}: {status} | ETA {(total - index) * rate / 3600:.1f} h", flush=True)
    except ServerDown as exc:
        print(f"{engine} is down; stopping. Re-run once it can start to resume. ({exc})")
    except KeyboardInterrupt:
        print("Stopping once the pages being read now are finished (they are read again next time)...")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("engine", choices=ENGINES)
    parser.add_argument("--limit", type=int, help="Process at most this many pages.")
    parser.add_argument("--workers", type=int, help="Pages read at once (default 4). Each needs about 2 GB of memory.")
    parser.add_argument("--stop-when-done", action="store_true", help="Stop the engine's container at the end.")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    folder, setting, default, _, columns = ENGINES[args.engine]
    workers = args.workers or default

    db = sqlite3.connect(DB_PATH, timeout=30.0)
    # The app may not have been opened since the columns were added.
    existing = {row[1] for row in db.execute("PRAGMA table_info(pages)")}
    for column in columns:
        if column not in existing:
            db.execute(f"ALTER TABLE pages ADD COLUMN {column} TEXT")
    db.commit()
    pending = find_pages(db, columns[0])[: args.limit]
    print(f"{len(pending)} pages to read with {args.engine}", flush=True)
    if not pending:
        return

    if args.engine != "ppocr" and reindex_pause.holders():
        print("The re-index is paused; see reindex_all.py status.")
        sys.exit(reindex_pause.EXIT_CODE)
    # Docker Compose reads this; it recreates a container running with a different number.
    os.environ[setting] = str(workers)
    ocr_engines._compose(folder, "up", "-d")
    try:
        counts = run(db, args.engine, pending, workers)
    except reindex_pause.Paused:
        print("Paused.")
        sys.exit(reindex_pause.EXIT_CODE)
    finally:
        db.close()
        if args.stop_when_done:
            ocr_engines._compose(folder, "stop")
    print(f"Finished: {counts['read']} read, {counts['failed']} failed (re-run to retry those).")


if __name__ == "__main__":
    main()
