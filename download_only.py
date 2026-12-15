"""Download FamilySearch books without OCR, for carrying home to the OCR PC.

Meant for a laptop at a FamilySearch center, where some books can be opened
that can't be opened from home. It signs in once, downloads each book in a
list of links into its own folder, and keeps a manifest.json next to the
folders recording which link went into which folder and how it went. On the
OCR PC, import_downloads.py reads that manifest and queues the books for OCR.

Safe to stop and re-run: finished books are skipped, and a half-downloaded
book picks up at the first image it doesn't have yet.

Needs only camoufox and python-dotenv (plus `python -m camoufox fetch` once),
and a .env with FAMILYSEARCH_USERNAME and FAMILYSEARCH_PASSWORD.

Being on a center's network isn't enough for center-only images: FamilySearch
wants them requested through the center's proxy, which the center's browser
extension normally does. --center does that for the scraper's browser (see
Scraping/center_proxy.py); it needs FHC_MACHINE_ID in .env as well.

    python download_only.py links.txt                 # into Scraping/FamilySearch
    python download_only.py links.txt --out E:\\jiapu  # straight onto a USB drive
    python download_only.py links.txt --retry-failed  # also redo failed books
    python download_only.py links.txt --center        # center-only images, at a center
"""

import argparse
import contextlib
import json
import os
import sys
import time
import traceback
from datetime import datetime

from Scraping import FamilySearch
from Scraping.paths import FAMILYSEARCH_DIR

MANIFEST_NAME = "manifest.json"


def read_links(path: str) -> list[str]:
    """The FamilySearch links in a text file: one per line, # starts a comment."""
    links = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if "://" not in line:
                line = "https://" + line
            if line not in links:
                links.append(line)
    return links


def load_manifest(path: str) -> dict:
    if not os.path.isfile(path):
        return {"books": {}}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_manifest(path: str, manifest: dict):
    """Write the manifest whole, so a crash mid-write can't leave it half written."""
    partial = path + ".part"
    with open(partial, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    os.replace(partial, path)


def open_browser(stack: contextlib.ExitStack, center: bool):
    """A Camoufox browser, sending the center's domains through its proxy if center."""
    from camoufox.sync_api import Camoufox

    if not center:
        return stack.enter_context(Camoufox())
    from Scraping.center_proxy import CenterProxy
    from Scraping.credentials import require

    proxy = stack.enter_context(CenterProxy(require("FHC_MACHINE_ID")))
    # Camoufox warns that a proxy's location may not match the browser's; the
    # proxy here only carries the center's sites, from the center's own area.
    return stack.enter_context(Camoufox(proxy={"server": proxy.server}, i_know_what_im_doing=True))


def download_all(links: list[str], out_dir: str, retry_failed: bool = False, center: bool = False):

    os.makedirs(out_dir, exist_ok=True)
    manifest_path = os.path.join(out_dir, MANIFEST_NAME)
    manifest = load_manifest(manifest_path)
    books = manifest["books"]

    todo = [
        url for url in links
        if books.get(url, {}).get("status") not in ("done",)
        and (retry_failed or books.get(url, {}).get("status") != "failed")
    ]
    skipped = len(links) - len(todo)
    print(f"{len(links)} links: {len(todo)} to download"
          + (f", {skipped} already done or failed (see {manifest_path})" if skipped else ""))
    if not todo:
        return books

    with contextlib.ExitStack() as stack:
        browser = open_browser(stack, center)
        page = browser.new_page()
        FamilySearch.sign_in(page)
        for i, url in enumerate(todo, 1):
            print(f"\n[{i}/{len(todo)}] {url}")
            entry = books.setdefault(url, {})
            entry.update(status="downloading", error=None)
            save_manifest(manifest_path, manifest)
            started = time.monotonic()
            for attempt in (1, 2):
                try:
                    directory, total, restricted = FamilySearch.download_book(page, url, out_dir)
                except FamilySearch.SignedOut:
                    # A long day can outlast the session; sign in again once.
                    if attempt == 1:
                        print("Signed out; signing in again")
                        FamilySearch.sign_in(page)
                        continue
                    entry.update(status="failed", error="Signed out, and signing in again didn't help")
                except Exception as e:
                    traceback.print_exc()
                    entry.update(status="failed", error=f"{type(e).__name__}: {e}"[:500])
                else:
                    entry.update(
                        status="done",
                        folder=os.path.basename(directory),
                        images=total - restricted,
                        restricted=restricted,
                        finished=datetime.now().isoformat(timespec="seconds"),
                    )
                    minutes = (time.monotonic() - started) / 60
                    print(f"Saved {total - restricted} images to {directory} in {minutes:.1f} min")
                break
            save_manifest(manifest_path, manifest)
    return books


def print_summary(books: dict, links: list[str]):
    done = [u for u in links if books.get(u, {}).get("status") == "done"]
    failed = [u for u in links if books.get(u, {}).get("status") == "failed"]
    partial = [u for u in done if books[u].get("restricted")]
    print(f"\nDone: {len(done)}/{len(links)} books, "
          f"{sum(books[u]['images'] for u in done)} images")
    for url in partial:
        print(f"  {books[url]['folder']}: {books[url]['restricted']} restricted images skipped")
    if failed:
        print(f"Failed: {len(failed)} (re-run with --retry-failed to try them again)")
        for url in failed:
            print(f"  {url}\n    {books[url]['error']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("links", help="text file with one FamilySearch link per line")
    parser.add_argument("--out", default=FAMILYSEARCH_DIR,
                        help=f"folder to save books and manifest.json in (default {FAMILYSEARCH_DIR})")
    parser.add_argument("--retry-failed", action="store_true", help="also try books that failed before")
    parser.add_argument("--center", action="store_true",
                        help="at a FamilySearch center: go through the center's proxy for center-only images")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    # Camoufox's fingerprint generator (fpgen) decodes one-character Base85
    # strings, which Python 3.15's stricter base64.b85decode rejects with
    # "Incomplete Base85 group" before the browser even opens.
    if sys.version_info >= (3, 15):
        sys.exit("Camoufox doesn't work on Python 3.15 yet. Make the venv with Python 3.12 "
                 "or 3.13 (py install 3.12, then py -3.12 -m venv .venv).")
    out_dir = os.path.abspath(args.out)
    drive = os.path.splitdrive(out_dir)[0]
    if drive and not os.path.exists(drive + os.sep):
        sys.exit(f"There's no {drive} drive. Plug in the USB drive, or check its letter in File Explorer.")

    links = read_links(args.links)
    if not links:
        sys.exit(f"No links in {args.links}")
    from Scraping.center_proxy import CenterProxyError
    try:
        books = download_all(links, out_dir, args.retry_failed, args.center)
    except CenterProxyError as e:  # e.g. not on a center's network
        sys.exit(f"--center: {e}")
    print_summary(books, links)


if __name__ == "__main__":
    main()
