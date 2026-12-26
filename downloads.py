"""Download books without OCR: a list of links into a folder of your choosing.

Used by the web app's Downloads tab and by download_only.py. Links are grouped
by website, and each website's links go through one browser or session
(Scraping/batch.py), so a list of fifty Taiwan Historica records is one visit
to the archive and a list of FamilySearch books is one sign-in. Different
websites download at the same time; one website's links go one after another.

The folder gets a manifest.json recording which link went into which book
folder and how it went. Re-running a list skips finished links and resumes
half-finished ones, and import_downloads.py reads the manifest to queue the
books for OCR on the home PC.
"""

import json
import os
import queue
import re
import threading
import time
import traceback
import uuid
from datetime import datetime

from Scraping import proxies
from Scraping.batch import open_session
from Scraping.paths import SCRAPE_ROOT
from Scraping.sites import categorize_url, normalize_source_url

MANIFEST_NAME = "manifest.json"
DOWNLOADS_DIR = os.path.join(SCRAPE_ROOT, "Downloads")
# A Taiwan Historica 典藏號 on a line by itself.
ARCHIVE_ID = re.compile(r"\d{3}-?\d{5,}(?:-\d+)*(?:[A-Za-z]\d+)?")
ARCHIVE_HOST = "onlinearchives.th.gov.tw"
FINISHED = ("done", "failed", "stopped")
# Waits before retrying a manifest save another program has the file open for.
SAVE_RETRY_WAITS_S = (0.2, 0.5, 1, 2, 4)

# One download per website at a time, across all runs, so two lists don't
# open two browsers on the same site and sign in twice.
_site_locks: dict[str, threading.Lock] = {}
_site_locks_guard = threading.Lock()


class Stopped(Exception):
    """Raised inside a download to stop it at the next page."""


def site_lock(category: str) -> threading.Lock:
    with _site_locks_guard:
        return _site_locks.setdefault(category, threading.Lock())


def parse_links(text: str) -> list[str]:
    """The links in text: one per line, # starts a comment, duplicates dropped.

    A bare Taiwan Historica 典藏號 counts as that record's link.
    """
    links = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().lstrip("\ufeff")
        if not line:
            continue
        if ARCHIVE_ID.fullmatch(line):
            line = f"{ARCHIVE_HOST}/{line}"
        line = normalize_source_url(line)
        if line not in links:
            links.append(line)
    return links


def read_links(path: str) -> list[str]:
    with open(path, encoding="utf-8-sig") as f:
        return parse_links(f.read())


def load_manifest(path: str) -> dict:
    if not os.path.isfile(path):
        return {"books": {}}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_manifest(path: str, manifest: dict):
    """Write the manifest whole, so a crash mid-write can't leave it half written.

    Windows won't replace a file another program has open, and editors such as
    VS Code reopen the manifest each time it changes, so a busy file is retried
    for a few seconds before giving up with PermissionError.
    """
    partial = path + ".part"
    with open(partial, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    for wait in (*SAVE_RETRY_WAITS_S, None):
        try:
            os.replace(partial, path)
            return
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def needs_download(entry: dict, retry_failed: bool) -> bool:
    status = entry.get("status")
    return status != "done" and (retry_failed or status != "failed")


class Run:
    """One list of links being downloaded into one folder."""

    def __init__(self, out_dir: str, on_update=None, stop: threading.Event | None = None):
        os.makedirs(out_dir, exist_ok=True)
        self.out_dir = out_dir
        self.manifest_path = os.path.join(out_dir, MANIFEST_NAME)
        self.manifest = load_manifest(self.manifest_path)
        self.books = self.manifest["books"]
        self.lock = threading.Lock()
        self.on_update = on_update
        self.stop = stop or threading.Event()

    def update(self, url: str, save: bool = True, **changes):
        with self.lock:
            entry = self.books.setdefault(url, {})
            entry.update(changes)
            if save:
                self.save()
        if self.on_update:
            self.on_update(url, entry)

    def save(self):
        """Save the manifest; call with self.lock held. A manifest that can't be
        written doesn't stop the downloads: the next save writes every change."""
        try:
            save_manifest(self.manifest_path, self.manifest)
        except OSError as e:
            print(f"Couldn't save {self.manifest_path} ({e}); will save it with the next change")

    def status(self, url: str):
        with self.lock:
            return self.books.get(url, {}).get("status")

    def download(self, links: list[str], retry_failed: bool = False, center: bool = False,
                 proxies_only: bool | None = None) -> dict:
        by_site: dict[str, list[str]] = {}
        for url in links:
            category = categorize_url(url)
            if not needs_download(self.books.get(url, {}), retry_failed):
                self.update(url, save=False, category=category)
            elif category == "Unknown":
                self.update(url, save=False, category=category, status="failed",
                            error="Not a link to a supported website")
            else:
                self.update(url, save=False, category=category, status="queued", error=None,
                            downloaded=0, total=None)
                by_site.setdefault(category, []).append(url)
        with self.lock:
            self.save()

        todo = sum(len(urls) for urls in by_site.values())
        print(f"{len(links)} links: {todo} to download"
              + (f", {len(links) - todo} already done or failed (see {self.manifest_path})"
                 if len(links) > todo else ""))
        threads = [threading.Thread(target=self.download_site, args=(category, urls, center, proxies_only),
                                    name=f"download-{category}", daemon=True)
                   for category, urls in by_site.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with self.lock:
            self.save()  # in case the last change's save failed
        return self.books

    def download_site(self, category: str, urls: list[str], center: bool, proxies_only: bool | None = None):
        """Download one website's links: one session per route (proxy, or this PC's
        own address), each taking the next link from a shared queue."""
        lock = site_lock(category)
        if not lock.acquire(blocking=False):
            for url in urls:
                self.update(url, save=False, status="waiting")
            lock.acquire()
        errors = []
        try:
            routes = proxies.routes(category, proxies_only)
            todo = queue.Queue()
            for url in urls:
                todo.put(url)
            for url in urls:
                self.update(url, save=False, status="opening")
            workers = [threading.Thread(target=self.download_route, args=(category, route, todo, center, errors),
                                        name=f"download-{category}-{n}", daemon=True)
                       for n, route in enumerate(routes)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        except Exception as e:  # e.g. proxies only, but none set
            traceback.print_exc()
            errors.append(f"{category}: {type(e).__name__}: {e}"[:500])
        finally:
            lock.release()
            for url in urls:
                if self.status(url) not in FINISHED:
                    if errors and not self.stop.is_set():
                        self.update(url, status="failed", error=errors[0])
                    else:
                        self.update(url, status="stopped")

    def download_route(self, category: str, route: str | None, todo: queue.Queue, center: bool, errors: list):
        """Open a session over route and download links from todo until it is empty.
        If the session won't open, the other routes take its links."""
        via = f" via {route}" if route else ""
        try:
            if self.stop.is_set():
                return
            with open_session(category, self.out_dir, center, route) as session:
                print(f"{category}: session open{via}")
                while not self.stop.is_set():
                    try:
                        url = todo.get_nowait()
                    except queue.Empty:
                        return
                    self.download_link(session, url, via)
        except Stopped:
            pass
        except Exception as e:  # the browser wouldn't open, or signing in failed
            traceback.print_exc()
            errors.append(f"{category}{via}: {type(e).__name__}: {e}"[:500])

    def download_link(self, session, url: str, via: str = ""):
        print(f"\n{url}{via}")
        self.update(url, status="downloading", error=None, downloaded=0, total=None, via=via.strip() or None)
        started = time.monotonic()
        downloaded = 0

        def on_image(path):
            nonlocal downloaded
            if self.stop.is_set():
                raise Stopped()
            downloaded += 1
            self.update(url, save=False, downloaded=downloaded)

        def on_total(n):
            self.update(url, save=False, total=n)

        try:
            books = session.download(url, on_image=on_image, on_total=on_total)
        except Stopped:
            self.update(url, status="stopped")
            raise
        except Exception as e:
            traceback.print_exc()
            self.update(url, status="failed", error=f"{type(e).__name__}: {e}"[:500])
            return
        folders = [os.path.relpath(book["directory"], self.out_dir) for book in books]
        changes = dict(
            status="done", folder=folders[0],
            images=sum(book["images"] for book in books),
            restricted=sum(book["restricted"] for book in books),
            finished=datetime.now().isoformat(timespec="seconds"),
        )
        if len(books) > 1:  # a 23mofang family: each book keeps its own link for importing
            changes["parts"] = [dict(url=book["url"], folder=folder, images=book["images"])
                                for book, folder in zip(books, folders)]
        self.update(url, **changes)
        minutes = (time.monotonic() - started) / 60
        print(f"Saved {changes['images']} images to {', '.join(folders)} in {minutes:.1f} min")


def download_all(links: list[str], out_dir: str, retry_failed: bool = False, center: bool = False,
                 on_update=None, stop: threading.Event | None = None, proxies_only: bool | None = None) -> dict:
    """Download each link into out_dir; returns the manifest's books, by link.

    on_update(url, entry) is called whenever a link's entry changes, with the
    manifest's own dict for it, which also carries "downloaded" and "total"
    pages while it downloads. Setting stop ends the run at the next page.
    """
    return Run(out_dir, on_update, stop).download(links, retry_failed, center, proxies_only)


class Job:
    """A download list started from the web app, running in its own thread."""

    def __init__(self, links: list[str], out_dir: str, retry_failed: bool, center: bool,
                 proxies_only: bool | None = None):
        self.id = uuid.uuid4().hex[:8]
        self.links = links
        self.out_dir = out_dir
        self.started = datetime.now().isoformat(timespec="seconds")
        self.finished = None
        self.error = None
        self.stop = threading.Event()
        self.entries = {url: {"status": "queued"} for url in links}
        self.thread = threading.Thread(target=self.run, args=(retry_failed, center, proxies_only),
                                       name=f"download-job-{self.id}", daemon=True)

    def on_update(self, url, entry):
        self.entries[url] = dict(entry)

    def run(self, retry_failed, center, proxies_only):
        try:
            download_all(self.links, self.out_dir, retry_failed, center, self.on_update, self.stop, proxies_only)
        except Exception as e:  # e.g. the folder can't be written
            traceback.print_exc()
            self.error = f"{type(e).__name__}: {e}"[:500]
        finally:
            self.finished = datetime.now().isoformat(timespec="seconds")

    def view(self) -> dict:
        entries = [{"url": url, **self.entries[url]} for url in self.links]
        counts = {}
        for entry in entries:
            counts[entry.get("status")] = counts.get(entry.get("status"), 0) + 1
        return dict(id=self.id, out_dir=self.out_dir, started=self.started, finished=self.finished,
                    running=self.finished is None, stopping=self.stop.is_set() and self.finished is None,
                    error=self.error, counts=counts, entries=entries)


jobs: dict[str, Job] = {}


def start_job(links: list[str], out_dir: str, retry_failed: bool = False, center: bool = False,
              proxies_only: bool | None = None) -> Job:
    job = Job(links, out_dir, retry_failed, center, proxies_only)
    jobs[job.id] = job
    job.thread.start()
    return job
