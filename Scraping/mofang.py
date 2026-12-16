"""Download a 23魔方 (23mofang.com) genealogy's page images.

The site's 家谱库 has a page per family (/ancestry/family/<family id>), listing
one or more scanned books, and an image viewer per book
(/ancestry/genealogy-images?relateId=<book id>). No account is needed.

The site's requests are signed by its own code, so instead of imitating that,
this opens the link once in a browser and asks the API client the page itself
uses ($nuxt.$api.ancestry) for the family's details and for each batch of page
images. The image links it returns expire after about an hour, so each batch is
downloaded before the next is requested.
"""

import json
import os
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse

from camoufox.sync_api import Camoufox

from Scraping.FolderNameSerializer import SerializeFolderName
from Scraping.paths import MOFANG_DIR, book_dir

SITE = "https://www.23mofang.com"
# The API refuses to list more than this many pages at once.
BATCH_SIZE = 10
# The site is slow to reach from outside China.
PAGE_TIMEOUT_MS = 120000
IMAGE_TIMEOUT_MS = 120000
# How long to wait for the site's code to be ready after a page opens.
READY_TIMEOUT_S = 30
# Waits before retrying a request that failed.
RETRY_WAITS_S = (5, 15, 30, 60)

FAMILY_ID = re.compile(r"[0-9a-f]{24}", re.IGNORECASE)
BOOK_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


class MofangError(RuntimeError):
    """23魔方 answered, but refused the request or doesn't have the record."""


def parse_link(url: str) -> tuple[str | None, str | None]:
    """The (family id, book id) a link names; either may be None, but not both."""
    parts = urlparse(url)
    query = parse_qs(parts.query)
    family_id = query.get("familyId", [""])[0]
    if match := re.search(r"/ancestry/family/([^/]+)", parts.path):
        family_id = match.group(1)
    book_id = query.get("relateId", [""])[0]
    family_id = family_id if FAMILY_ID.fullmatch(family_id) else None
    book_id = book_id if BOOK_ID.fullmatch(book_id) else None
    if not family_id and not book_id:
        raise ValueError(
            "Not a 23mofang family or book link. Use a family's page"
            " (23mofang.com/ancestry/family/...) or a book's image viewer"
            " (23mofang.com/ancestry/genealogy-images?relateId=...)"
        )
    return family_id, book_id


def book_url(book_id: str, family_id: str | None = None) -> str:
    """The image viewer's link for one book. The site ignores familyId; it lets
    parse_link find the family's details again."""
    query = {"initialSlide": 1, "relateId": book_id}
    if family_id:
        query["familyId"] = family_id
    return f"{SITE}/ancestry/genealogy-images?{urlencode(query)}"


def open_site(page, url: str):
    """Open a page of the site and wait until its API client can be used."""
    page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    deadline = time.monotonic() + READY_TIMEOUT_S
    while not page.evaluate("mw:!!(window.$nuxt && window.$nuxt.$api && window.$nuxt.$api.ancestry)"):
        if time.monotonic() > deadline:
            raise RuntimeError(f"23mofang's page didn't finish loading within {READY_TIMEOUT_S}s")
        page.wait_for_timeout(500)


def with_retries(what: str, action):
    """Run action, retrying failures other than a refusal by the site."""
    last_error = None
    for wait in (*RETRY_WAITS_S, None):
        try:
            return action()
        except MofangError:
            raise
        except Exception as e:  # a timeout, dropped connection or server error
            last_error = e
        if wait is not None:
            print(f"{what} failed ({last_error}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"{what} failed: {last_error}")


def call_api(page, method: str, argument):
    """Call one of the site's own API functions and return its data."""
    # "mw:" runs this in the page's own context, where $nuxt is visible.
    answer = page.evaluate(f"mw:window.$nuxt.$api.ancestry.{method}({json.dumps(argument)})")
    if answer.get("code") != 0:
        raise MofangError(f"23mofang: {answer.get('message') or answer.get('error') or answer}")
    return answer.get("data") or {}


def get_family(page, family_id: str) -> dict:
    return with_retries("Family details", lambda: call_api(page, "getFamilyDetailPublicSign", family_id))


def get_batch(page, book_id: str, batch: int) -> dict:
    """{"count": pages in the book, "list": the batch's pages, in order}"""
    return call_api(page, "getGenealogyResources", {"page": batch, "size": BATCH_SIZE, "relateId": book_id})


def describe(family: dict | None, book_name: str) -> str:
    """What the site records about the book and its family, one fact per line."""
    facts = [("書名", book_name)]
    if family:
        info = family.get("familyInformation") or {}

        def ancestor(key):
            person = info.get(key) or {}
            return person.get("ancestorDescription") or person.get("name")

        facts += [
            ("家族", family.get("title")),
            ("堂號", family.get("clanName")),
            ("派系", family.get("faction")),
            ("字輩", family.get("generationName")),
            ("始祖", ancestor("firstAncestor")),
            ("始遷祖", ancestor("firstMigrantAncestor")),
            ("祖籍", (family.get("migrant") or {}).get("ancestralHome")),
            ("家族頁", f"{SITE}/ancestry/family/{family['id']}"),
        ]
    return "\n".join(f"{label}：{' '.join(str(value).split())}" for label, value in facts if value)


def folder_name(book_id: str, book_name: str, family: dict | None) -> str:
    """Many books are just called 劉氏族譜, so add the family, and part of the
    book's ID so that two books never share a folder."""
    parts = [book_name]
    if family and family.get("title"):
        parts.append(family["title"])
    return SerializeFolderName(f"{' - '.join(parts)} [{book_id[:8]}]")


def download_image(page, book_id: str, number: int, url: str, path: str):
    """Save page `number` (from 1) to path, unless an earlier run already did.

    Written to path + ".part" and renamed once complete, so a file at path is
    always a whole image.
    """
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return

    def fetch():
        nonlocal url
        link, url = url, None
        if link is None:  # a retry: the link may have expired, so get a new one
            batch, position = divmod(number - 1, BATCH_SIZE)
            link = get_batch(page, book_id, batch)["list"][position]["fileUrl"]
        response = page.request.get(link, timeout=IMAGE_TIMEOUT_MS)
        if not response.ok:
            raise RuntimeError(f"HTTP {response.status}")
        with open(path + ".part", "wb") as f:
            f.write(response.body())
        os.replace(path + ".part", path)

    with_retries(f"Page {number}", fetch)


def download_book(page, book_id, family=None, savePath=MOFANG_DIR, on_image=None, on_total=None, on_details=None):
    """Download one book with the site open in page; returns its directory."""
    listing = with_retries("Page list", lambda: get_batch(page, book_id, 0))
    total = listing.get("count") or 0
    if not total or not listing.get("list"):
        raise MofangError(f"23mofang has no page images for book {book_id}")
    first = listing["list"][0]
    if first.get("type") != "image":
        raise MofangError(f"This book is a {first.get('type')} file, not page images, so it can't be downloaded")

    name = first.get("name") or book_id
    directory = book_dir(savePath, folder_name(book_id, name, family))
    print(f"Scraping {os.path.basename(directory)}: {total} images")
    if on_details:
        on_details(describe(family, name))
    if on_total:
        on_total(total)

    number = 0
    while number < total:
        if number:
            batch = number // BATCH_SIZE
            listing = with_retries("Page list", lambda: get_batch(page, book_id, batch))
        expected = min(BATCH_SIZE, total - number)
        if len(listing["list"]) != expected:
            raise MofangError(f"23mofang listed {len(listing['list'])} pages after page {number}, not {expected}")
        for image in listing["list"]:
            number += 1
            path = os.path.join(directory, f"{number:05d}.jpg")
            download_image(page, book_id, number, image["fileUrl"], path)
            if on_image:
                on_image(path)
    print(f"Finished scraping {os.path.basename(directory)}")
    return directory


def main(urls, savePath=MOFANG_DIR, on_image=None, on_total=None, on_details=None, on_books=None):
    """Scrape each link in urls; returns the directory saved for each book.

    on_image(path) is called as each page image is saved, in page order,
    on_total(n) with a book's image count before its download starts, and
    on_details(text) with what the site says about the book.

    A family's link covers every book on its page. If on_books is given and
    there are several, it is called with a link for each one and only the first
    is downloaded here, leaving the caller to scrape the others by their links.
    """
    links = [parse_link(url) for url in urls]
    saved_dirs = []
    with Camoufox(headless=True, main_world_eval=True) as browser:
        page = browser.new_page()
        for url, (family_id, book_id) in zip(urls, links):
            open_site(page, url)
            family = get_family(page, family_id) if family_id else None
            if book_id:
                book_ids = [book_id]
            else:
                book_ids = [book["relateId"] for book in family.get("fileResources") or []]
                if not book_ids:
                    raise MofangError(f"{family.get('title') or 'This family'} has no scanned books on 23mofang")
                if on_books and len(book_ids) > 1:
                    on_books([book_url(id, family_id) for id in book_ids])
                    book_ids = book_ids[:1]
            for id in book_ids:
                saved_dirs.append(download_book(page, id, family, savePath, on_image, on_total, on_details))
    return saved_dirs


if __name__ == "__main__":
    main(["https://www.23mofang.com/ancestry/family/5ddb7fb75da740157e20c420"])
