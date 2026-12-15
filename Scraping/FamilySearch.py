"""Download a FamilySearch book's page images.

The image viewer gets the whole image group's list of image IDs ("apids") in
one request as it loads, and its Download button just fetches
.../apid:<id>/$dist (the full-size JPEG) using the signed-in session. So
instead of clicking through the viewer, this signs in, opens the book's link
once to capture that list, and requests each image directly through the same
browser session.

Links come in two kinds, each with its own list request. Image-group links
(?groupId=...) load /records/images/orchestration. Film links (a film image's
ark, often ?i=<index>) load /search/filmdatainfo/film-data, which lists every
image of the microfilm; a film can hold several catalogued books, but
FamilySearch doesn't say which images belong to which, so the whole film is
downloaded.
"""

from camoufox.sync_api import Camoufox
import re
import time
import os
from urllib.parse import urlparse, parse_qs
from Scraping.FolderNameSerializer import SerializeFolderName
from Scraping.credentials import require
from Scraping.paths import FAMILYSEARCH_DIR, book_dir


# The viewer requests the image group's details (image IDs, items, titles) here.
ORCHESTRATION_PATH = "/records/images/orchestration"
# For a film link, the viewer requests the film's image list and catalog entries here.
FILM_DATA_PATH = "/search/filmdatainfo/film-data"
# Once a film's list arrives, how long to keep waiting in case an image
# group's list (which names the linked book's own images) follows.
FILM_DATA_GRACE_S = 3
# A film's image, as film-data lists it: .../ark:/61903/<apid>/image.xml
FILM_IMAGE_ARK = re.compile(r"/ark:/61903/([^/?#]+)")
# The full-size image, as the viewer's Download button fetches it.
IMAGE_URL = "https://sg30p0.familysearch.org/service/records/storage/deepzoomcloud/dz/v1/apid:{apid}/$dist"
# How long to wait for the viewer to fetch the image list after opening a link.
IMAGE_LIST_TIMEOUT_S = 30
# After a burst of downloads FamilySearch slows them down, sometimes to many
# seconds each, so allow each image plenty of time.
IMAGE_TIMEOUT_MS = 120000
# Waits before retrying an image that failed with a server error or timeout.
RETRY_WAITS_S = (5, 15, 30, 60)


class Restricted(Exception):
    """FamilySearch refused the image: it can't be viewed online (HTTP 403)."""


class SignedOut(RuntimeError):
    """FamilySearch says the session isn't signed in (HTTP 401)."""


def film_group(film):
    """A film-data response as an image group: every image of the film, its
    film number, and the title of the catalogued book the link was for."""
    apids = []
    for image in film.get("images") or []:
        match = FILM_IMAGE_ARK.search(image)
        if match:
            apids.append(match.group(1))
    if not apids or not film.get("dgsNum"):
        return None
    titles = [(c.get("data") or {}).get("title") for c in film.get("catalogs") or []]
    titles = [t.strip().rstrip(":;/ ").strip() for t in titles if isinstance(t, str) and t.strip()]
    return {
        "imageApids": apids,
        "imageGroupNumber": film["dgsNum"],
        "title": titles[0] if titles else None,
        "filmBooks": len(titles),
    }


def open_image_group(page, url):
    """Open a book's link and return the image group the viewer loads for it.

    An image group's own list wins over a film's, as it can name the linked
    book's images within the film.
    """
    responses = []
    def collect(response):
        if ORCHESTRATION_PATH in response.url or FILM_DATA_PATH in response.url:
            responses.append(response)
    page.on("response", collect)
    try:
        page.goto(url)
        deadline = time.monotonic() + IMAGE_LIST_TIMEOUT_S
        seen = 0
        film = None
        while time.monotonic() < deadline:
            # wait_for_timeout, not time.sleep, so the response events are delivered.
            page.wait_for_timeout(500)
            for response in responses[seen:]:
                seen += 1
                try:
                    body = response.json()
                except Exception:
                    continue
                if FILM_DATA_PATH in response.url:
                    if film is None and (film := film_group(body)):
                        deadline = min(deadline, time.monotonic() + FILM_DATA_GRACE_S)
                    continue
                group = (body.get("data") or {}).get("group")
                if group and group.get("imageApids"):
                    return group
        if film:
            return film
    finally:
        page.remove_listener("response", collect)
    raise RuntimeError(f"FamilySearch's viewer didn't load the image list within {IMAGE_LIST_TIMEOUT_S}s"
                       " (if the viewer says the images are restricted, see download_only.py --center)")


def item_images(group, page_url):
    """The image IDs of the book the link points to, with their image numbers in the group.

    An image group can hold several books filmed together (some of them
    restricted), each listed as a child group; the viewer's URL names the one
    being viewed as groupId. A group with no such books is one book.
    """
    all_apids = group["imageApids"]
    number = {apid: i for i, apid in enumerate(all_apids, 1)}
    group_id = parse_qs(urlparse(page_url).query).get("groupId", [None])[0]
    apids = all_apids
    for child in group.get("childGroups") or []:
        if child.get("id") == group_id and child.get("imageApids"):
            apids = child["imageApids"]
            break
    else:
        if group.get("childGroups"):
            print(f"Item {group_id} not found in the image group; downloading all {len(all_apids)} images")
    return [(number[apid], apid) for apid in apids]


def download_image(page, apid, path):
    """Save one full-size image to path; raise Restricted if FamilySearch refuses it.

    An image already at path is kept, so an interrupted book resumes where it
    stopped. The image is written to path + ".part" and renamed once complete,
    so a file at path is always a whole image.
    """
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        return
    last_error = None
    for wait in (*RETRY_WAITS_S, None):
        try:
            response = page.request.get(IMAGE_URL.format(apid=apid), timeout=IMAGE_TIMEOUT_MS)
        except Exception as e:  # a timeout or dropped connection
            last_error = e
        else:
            if response.ok:
                partial = path + ".part"
                with open(partial, "wb") as f:
                    f.write(response.body())
                os.replace(partial, path)
                return
            if response.status == 403:
                raise Restricted(apid)
            if response.status == 401:
                raise SignedOut("FamilySearch says the session isn't signed in (HTTP 401)")
            last_error = f"HTTP {response.status}"
        if wait is not None:
            print(f"Image {apid} failed ({last_error}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"Could not download image {apid}: {last_error}")


def sign_in(page):
    print("Signing in")
    page.goto("https://familysearch.org/")
    time.sleep(3)
    page.click("#signInLink")
    time.sleep(3)
    page.fill("#userName", require("FAMILYSEARCH_USERNAME"))
    page.fill("#password", require("FAMILYSEARCH_PASSWORD"))
    page.click("#login")
    # Wait to be sent back from the sign-in site, or the first book's page
    # load can be cut off by that redirect.
    page.wait_for_url(lambda url: "ident.familysearch.org" not in url, timeout=30000)
    page.wait_for_load_state()
    time.sleep(3)
    print("Signed in")


def download_book(page, url, savePath=FAMILYSEARCH_DIR, on_image=None, on_total=None):
    """Download one book's images with a signed-in page.

    Returns (directory, images in the book, images skipped as restricted).
    on_image and on_total are as for main().
    """
    group = open_image_group(page, url)
    if group.get("filmBooks") is not None:
        # A film link: name the folder after the linked book and its film,
        # as the film may hold other books too.
        folder_name = f"{group['title'] or 'Film'} (film {group['imageGroupNumber']})"
    else:
        folder_name = page.locator("h1.textBaseCss_tt5gnaq > span:nth-child(1)").inner_text()
    fullSavePath = book_dir(savePath, SerializeFolderName(folder_name))
    images = item_images(group, page.url)
    total = len(images)
    print(f"Scraping {folder_name}: {total} images "
          f"(images {images[0][0]}-{images[-1][0]} of {len(group['imageApids'])})")
    if (group.get("filmBooks") or 0) > 1:
        print(f"The film holds {group['filmBooks']} catalogued books; downloading the whole film")
    if on_total:
        on_total(total)
    restricted = 0
    for number, apid in images:
        # Named as the viewer's Download button names them: film number
        # and the image's number in the whole group.
        path = os.path.join(fullSavePath, f"{group['imageGroupNumber']}_{number:05d}.jpg")
        try:
            download_image(page, apid, path)
        except Restricted:
            restricted += 1
            print(f"Image {number} is restricted; skipping it")
            # Keep the page count to what can actually be downloaded.
            if on_total:
                on_total(total - restricted)
            continue
        if on_image:
            on_image(path)
    if restricted == total:
        raise RuntimeError(f"All {total} images of {folder_name} are restricted")
    skipped = f", skipped {restricted} restricted" if restricted else ""
    print(f"Finished scraping {folder_name}{skipped}")
    return fullSavePath, total, restricted


def main(ids, savePath = FAMILYSEARCH_DIR, on_image=None, on_total=None):
    """Scrape each book URL in ids; returns the directory saved for each.

    on_image(path), if given, is called as each page image is saved, and
    on_total(n) with a book's image count before its download starts (and
    again, lowered, as restricted images are skipped).
    """
    saved_dirs = []
    with Camoufox() as browser:
        page = browser.new_page()
        sign_in(page)
        for id in ids:
            directory, _, _ = download_book(page, id, savePath, on_image, on_total)
            saved_dirs.append(directory)
    return saved_dirs

if __name__ == '__main__':
    main(["https://www.familysearch.org/ark:/61903/3:1:3Q9M-CSVJ-SZKK?view=explore&groupId=M94N-2BY"])
