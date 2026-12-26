"""Download books without OCR, for carrying home to the OCR PC.

The command-line twin of the web app's Downloads tab (see downloads.py). Meant
for a laptop at a FamilySearch center, where some books can be opened that
can't be opened from home, but it takes links from every supported website.
Each website signs in or opens its browser once for all of its links, and the
books go into one folder with a manifest.json recording which link went into
which folder and how it went. On the OCR PC, import_downloads.py reads that
manifest and queues the books for OCR.

Safe to stop and re-run: finished books are skipped, and a half-downloaded
book picks up where it can (FamilySearch at the first image it doesn't have).

FamilySearch needs only camoufox and python-dotenv (plus `python -m camoufox
fetch` once), and a .env with FAMILYSEARCH_USERNAME and FAMILYSEARCH_PASSWORD.
Other websites need their scraper's requirements too.

Being on a center's network isn't enough for center-only images: FamilySearch
wants them requested through the center's proxy, which the center's browser
extension normally does. --center does that for the scraper's browser (see
Scraping/center_proxy.py); it needs FHC_MACHINE_ID in .env as well.

    python download_only.py links.txt                 # into Scraping/Downloads
    python download_only.py links.txt --out E:\\jiapu  # straight onto a USB drive
    python download_only.py links.txt --retry-failed  # also redo failed books
    python download_only.py links.txt --center        # center-only images, at a center
    python download_only.py links.txt --proxies-only  # only through DOWNLOAD_PROXIES

ZtZupu, 23mofang, read.nlc.cn and Taiwan Historica limit each IP address, so with
DOWNLOAD_PROXIES set in .env each of their links lists opens one session per proxy
(plus one direct, unless proxies-only) and they download in parallel.

links.txt has one link per line (# starts a comment). A Taiwan Historica
典藏號 on its own line is that record's link.
"""

import argparse
import os
import sys

from downloads import DOWNLOADS_DIR, MANIFEST_NAME, download_all, load_manifest, read_links, save_manifest

__all__ = ["download_all", "read_links", "load_manifest", "save_manifest", "MANIFEST_NAME"]


def print_summary(books: dict, links: list[str]):
    done = [u for u in links if books.get(u, {}).get("status") == "done"]
    failed = [u for u in links if books.get(u, {}).get("status") == "failed"]
    partial = [u for u in done if books[u].get("restricted")]
    print(f"\nDone: {len(done)}/{len(links)} books, "
          f"{sum(books[u].get('images') or 0 for u in done)} images")
    for url in partial:
        print(f"  {books[url]['folder']}: {books[url]['restricted']} restricted images skipped")
    if failed:
        print(f"Failed: {len(failed)} (re-run with --retry-failed to try them again)")
        for url in failed:
            print(f"  {url}\n    {books[url]['error']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("links", help="text file with one link per line")
    parser.add_argument("--out", default=DOWNLOADS_DIR,
                        help=f"folder to save books and manifest.json in (default {DOWNLOADS_DIR})")
    parser.add_argument("--retry-failed", action="store_true", help="also try books that failed before")
    parser.add_argument("--center", action="store_true",
                        help="at a FamilySearch center: go through the center's proxy for center-only images")
    proxy = parser.add_mutually_exclusive_group()
    proxy.add_argument("--proxies-only", action="store_true", default=None,
                       help="download per-IP-limited sites only through DOWNLOAD_PROXIES (.env)")
    proxy.add_argument("--no-proxies-only", dest="proxies_only", action="store_false",
                       help="also use this PC's own address, despite DOWNLOAD_PROXIES_ONLY")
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
    books = download_all(links, out_dir, args.retry_failed, args.center, proxies_only=args.proxies_only)
    print_summary(books, links)


if __name__ == "__main__":
    main()
