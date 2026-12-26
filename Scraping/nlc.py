"""Download a book's scans from the National Library of China (read.nlc.cn).

The site's databases include 上海图书馆家谱, 徽州善本家谱, 数字方志 and 数字古籍.
A book's detail page (/allSearch/searchDetail?...) lists its volumes, each of
which opens in the site's reader. No account is needed for most of them; the
reader itself checks, and what it refuses isn't downloaded.

Most volumes are one PDF. The server only hands it to the reader, once per
opened page, so this opens the reader in a browser and keeps the file as it
arrives, through a small proxy on 127.0.0.1 (the request is made by a web
worker, which Playwright doesn't report). 徽州善本家谱 books are plain JPEGs
listed by a picture viewer instead.

The library's terms allow downloads for non-commercial use that credit it, but
not crawling that harms its interests, so this fetches only the book it is
given, one volume at a time with a pause in between.
"""

import html
import http.client
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlsplit

import pymupdf
from camoufox.sync_api import Camoufox

from Scraping.FolderNameSerializer import SerializeFolderName
from Scraping.paths import NLC_DIR, book_dir

HOST = "read.nlc.cn"
# The site has no HTTPS.
SITE = f"http://{HOST}"
PAGE_TIMEOUT_S = 120
# How long the reader may take to ask for a volume after its page opens.
READER_TIMEOUT_S = 120
# Give up on a volume when no data arrives for this long.
STALL_TIMEOUT_S = 120
VOLUME_PAUSE_S = 3
IMAGE_PAUSE_S = 0.5
# Waits before retrying a request that failed.
RETRY_WAITS_S = (15, 60)
# Longest side of a page image, in case a PDF's sizes are nonsense.
MAX_PAGE_PIXELS = 8000
# Which volumes of a book are completely saved, as {volume id: page count}.
DONE_FILE = "volumes.json"


class NLCError(RuntimeError):
    """The library refused the request or doesn't have the record."""


def parse_link(url: str) -> dict:
    """What a link names: {"index", "fid"} for a book, or {"aid", "bid"} for a volume."""
    query = {key: values[0].strip() for key, values in parse_qs(urlparse(url).query).items()}
    if re.fullmatch(r"data_\w+", query.get("indexName", "")) and query.get("fid"):
        return {"index": query["indexName"], "fid": query["fid"]}
    if re.fullmatch(r"\w+", query.get("aid", "")) and re.fullmatch(r"\d+(\.0)?", query.get("bid", "")):
        return {"aid": query["aid"], "bid": query["bid"]}
    raise ValueError(
        "Not a read.nlc.cn book link. Use a book's detail page"
        " (read.nlc.cn/allSearch/searchDetail?...) or one volume's 在线阅读 page"
        " (read.nlc.cn/OutOpenBook/OpenObjectBook?...)"
    )


def book_url(index: str, fid: str) -> str:
    # The site needs a searchType, but 1002 (all old books) finds any of them.
    return f"{SITE}/allSearch/searchDetail?{urlencode(dict(searchType=1002, showType=1, indexName=index, fid=fid))}"


def with_retries(what: str, action):
    """Run action, retrying failures other than a refusal by the site."""
    last_error = None
    for wait in (*RETRY_WAITS_S, None):
        try:
            return action()
        except NLCError:
            raise
        except Exception as e:  # a timeout, dropped connection or server error
            last_error = e
        if wait is not None:
            print(f"{what} failed ({last_error}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"{what} failed: {last_error}")


def fetch(browser, proxy, url: str) -> bytes:
    """Get a page or image with the browser; the site refuses Python's HTTP clients."""
    page = browser.new_page(proxy={"server": proxy.url})
    try:
        # Not page.request, which tunnels through the proxy instead of asking it.
        response = page.goto(url, wait_until="commit", timeout=PAGE_TIMEOUT_S * 1000)
        if not response.ok:
            raise RuntimeError(f"HTTP {response.status}")
        return response.body()
    finally:
        page.close()


def bid_number(bid: str) -> int:
    """Volume ids are written both as 413 and 413.0."""
    return int(float(bid))


def parse_book(page: str) -> dict:
    """{"title", "facts": {label: value}, "volumes": [{"bid", "label", "url"}]} from a detail page."""
    page = re.sub(r"<!--.*?-->", "", page, flags=re.DOTALL)

    def clean(text):
        return " ".join(html.unescape(text).split())

    title = re.search(r'<input[^>]*id="title"[^>]*value="([^"]*)"', page)
    facts = {}
    for label, value in re.findall(r'([^<>：]+)：\s*(?:</span>\s*)?<span class="t1">([^<]*)</span>', page):
        if clean(value):
            facts.setdefault(clean(label), clean(value))

    # The first volume also has a button above the list, without a label.
    volumes = {}
    links = re.compile(
        r'class="aa">([^<]*)</a>|href="(/OutOpenBook/(?:OpenObjectBook|OpenObjectPic)\?[^"]*?\bbid=([\d.]+)[^"]*)"')
    label = ""
    for new_label, link, bid in links.findall(page):
        if not link:
            label = clean(new_label)
            continue
        volume = volumes.setdefault(bid_number(bid), {"bid": bid, "label": "", "url": urljoin(SITE, html.unescape(link))})
        volume["label"] = volume["label"] or label
        label = ""
    return {"title": clean(title.group(1)) if title else "", "facts": facts, "volumes": list(volumes.values())}


def find_book(link: dict, get) -> dict:
    """Using get(url) to fetch pages, the book a link belongs to, with only the linked volume if it names one."""
    if "aid" in link:
        page = get(f"{SITE}/OutOpenBook/OpenObjectBook?aid={link['aid']}&bid={link['bid']}").decode("utf-8", "replace")
        fid = re.search(r"var identifier\s*=\s*'([^']+)'", page)
        if not fid:
            raise NLCError(f"read.nlc.cn has no volume {link['bid']} in database {link['aid']}")
        index, fid = f"data_{link['aid']}", fid.group(1)
    else:
        index, fid = link["index"], link["fid"]
    url = book_url(index, fid)
    book = parse_book(get(url).decode("utf-8", "replace"))
    book.update(index=index, fid=fid, url=url, only_volume=None)
    if "aid" in link:
        wanted = bid_number(link["bid"])
        book["volumes"] = [v for v in book["volumes"] if bid_number(v["bid"]) == wanted]
        book["only_volume"] = wanted
    if not book["volumes"]:
        raise NLCError("read.nlc.cn has no scans of this book that can be read online")
    return book


def describe(book: dict) -> str:
    """What the library records about the book, one fact per line."""
    facts = {"書名": book["title"], **book["facts"]}
    if book["only_volume"] is not None:
        facts["冊"] = book["volumes"][0]["label"]
    # The library's terms ask for this credit.
    facts["出處"] = f"中国国家图书馆·中国国家数字图书馆网站 {book['url']}"
    return "\n".join(f"{label}：{value}" for label, value in facts.items() if value)


def folder_name(book: dict) -> str:
    """The title, plus the book's ID since many share one. A single volume gets
    its own folder, so its pages never mix with the whole book's."""
    name, id = book["title"] or book["fid"], f"{book['index'].removeprefix('data_')}-{book['fid']}"
    if book["only_volume"] is not None:
        name = f"{name} {book['volumes'][0]['label']}".strip()
        id += f"-{book['only_volume']}"
    return SerializeFolderName(f"{name} [{id}]")


class ReaderProxy:
    """Passes the browser's requests on to read.nlc.cn (and nowhere else), and
    saves the PDF the reader asks for instead of passing it on."""

    def __init__(self, upstream: str | None = None):
        """upstream: an http:// proxy to reach the site through."""
        self.upstream = urlsplit(upstream) if upstream else None
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_CONNECT(self):  # the library's login server, which isn't needed
                self.send_error(502)

            def do_GET(self):
                proxy.handle(self)

            do_POST = do_GET

        self.expect(None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def expect(self, path: str | None):
        """Save the next volume the reader asks for to path."""
        self.capture = {"path": path, "started": False, "finished": threading.Event(), "error": None}

    def handle(self, request):
        target = urlsplit(request.path)
        if target.hostname != HOST or target.port not in (None, 80):
            return request.send_error(502)
        capture = None
        if "/getReader" in target.path:
            capture = self.capture
            if capture["started"] or not capture["path"]:
                return request.send_error(502)
            capture["started"] = True
        try:
            body = request.rfile.read(int(request.headers.get("Content-Length") or 0)) or None
            headers = {k: v for k, v in request.headers.items() if k.lower() not in ("proxy-connection", "connection")}
            if self.upstream:  # an HTTP proxy takes the whole URL
                upstream = http.client.HTTPConnection(self.upstream.hostname, self.upstream.port or 80,
                                                      timeout=STALL_TIMEOUT_S)
                path = target._replace(scheme="http").geturl()
            else:
                upstream = http.client.HTTPConnection(HOST, 80, timeout=STALL_TIMEOUT_S)
                path = target._replace(scheme="", netloc="").geturl() or "/"
            try:
                upstream.request(request.command, path, body, headers)
                response = upstream.getresponse()
                if capture:
                    self.save(response, capture["path"])
                    content = b""
                else:
                    content = response.read()
            finally:
                upstream.close()
        except Exception as e:
            if capture:
                capture["error"] = e
                capture["finished"].set()
            return request.send_error(502)
        if capture:
            capture["finished"].set()
        try:
            request.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ("transfer-encoding", "connection", "content-length"):
                    request.send_header(key, value)
            request.send_header("Content-Length", str(len(content)))
            request.end_headers()
            request.wfile.write(content)
        except OSError:
            pass  # the page was closed

    @staticmethod
    def save(response, path: str):
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        expected, size = response.getheader("Content-Length"), 0
        with open(path, "wb") as f:
            while chunk := response.read(1 << 16):
                f.write(chunk)
                size += len(chunk)
        if not size:
            raise RuntimeError("the library sent an empty file")
        if expected and size != int(expected):
            raise RuntimeError(f"the download stopped at {size} of {expected} bytes")


def open_reader(page, url: str, ready):
    """Open a volume's reader and wait until ready() returns something true.

    The reader asks the site whether the volume may be read, and shows a
    message box when it may not (or only in part, or only at the library).
    """
    messages = []

    def on_dialog(dialog):
        messages.append(" ".join(dialog.message.split()))
        dialog.dismiss()

    page.on("dialog", on_dialog)
    page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_S * 1000)
    deadline = time.monotonic() + READER_TIMEOUT_S
    while True:
        if messages:
            raise NLCError(f"The National Library of China's reader refused: {messages[0]}")
        if result := ready():
            return result
        if time.monotonic() > deadline:
            raise RuntimeError("the library's reader never loaded the volume (it may need a reader account)")
        page.wait_for_timeout(500)


def download_pdf(browser, proxy: ReaderProxy, url: str, path: str):
    """Save the PDF behind a volume's reader page to path."""
    proxy.expect(path)
    capture = proxy.capture
    page = browser.new_page(proxy={"server": proxy.url})
    try:
        open_reader(page, url, lambda: capture["started"])
        while not capture["finished"].is_set():  # ends by itself if the download stalls
            page.wait_for_timeout(500)
    finally:
        page.close()
    if capture["error"]:
        raise RuntimeError(str(capture["error"]))


def list_pictures(browser, proxy: ReaderProxy, url: str) -> list[str]:
    """The image links in a volume's picture viewer, in page order."""
    page = browser.new_page(proxy={"server": proxy.url})
    try:
        viewer = open_reader(page, url, lambda: next((f for f in page.frames if "/openBookPic?" in f.url), None))
        viewer.wait_for_load_state("domcontentloaded")
        return parse_pictures(viewer.content())
    finally:
        page.close()


def parse_pictures(page: str) -> list[str]:
    links = re.findall(r"openThis\(this\.id,\s*'([^']+)',\s*'([^']+)',\s*'([^']+)'\)", html.unescape(page))
    urls = list(dict.fromkeys("".join(parts) for parts in links))
    if any(urlsplit(url).hostname != HOST for url in urls):
        raise NLCError("The picture viewer lists images on another site")
    return urls


def render_page(page, path: str):
    """Save a PDF page as a JPEG at its scan's own resolution."""
    scale = 2.0
    for image in page.get_image_info():
        left, top, right, bottom = image["bbox"]
        area = (right - left) * (bottom - top)
        if area > 0:
            scale = max(scale, (image["width"] * image["height"] / area) ** 0.5)
    scale = min(scale, MAX_PAGE_PIXELS / max(page.rect.width, page.rect.height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    pixmap.save(path + ".part", output="jpeg", jpg_quality=90)
    os.replace(path + ".part", path)


def save_pdf_volume(browser, proxy, volume, page_path, on_count, on_page) -> int:
    pdf_path = page_path(0) + ".pdf.part"

    def get():
        download_pdf(browser, proxy, volume["url"], pdf_path)
        with pymupdf.open(pdf_path, filetype="pdf") as document:  # raises if it isn't one
            if document.needs_pass or not len(document):
                raise NLCError("The library's PDF of this volume can't be opened")

    try:
        with_retries(volume["label"] or "Volume", get)
        with pymupdf.open(pdf_path, filetype="pdf") as document:
            on_count(len(document))
            for number, page in enumerate(document, start=1):
                render_page(page, page_path(number))
                on_page(page_path(number))
            return len(document)
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)


def save_picture_volume(browser, proxy, volume, page_path, on_count, on_page) -> int:
    urls = with_retries("Picture list", lambda: list_pictures(browser, proxy, volume["url"]))
    if not urls:
        raise NLCError("The library's picture viewer lists no images")
    on_count(len(urls))
    for number, url in enumerate(urls, start=1):
        path = page_path(number)
        if not os.path.exists(path):
            content = with_retries(f"Page {number}", lambda: fetch(browser, proxy, url))
            with open(path + ".part", "wb") as f:
                f.write(content)
            os.replace(path + ".part", path)
            time.sleep(IMAGE_PAUSE_S)
        on_page(path)
    return len(urls)


def download_book(browser, proxy, book, savePath=NLC_DIR, on_image=None, on_total=None, on_details=None) -> str:
    """Download a book's volumes in order; returns its directory.

    Volumes a previous run finished are not downloaded again.
    """
    directory = book_dir(savePath, folder_name(book))
    volumes = book["volumes"]
    print(f"Scraping {os.path.basename(directory)}: {len(volumes)} volumes")
    if on_details:
        on_details(describe(book))

    done_path = os.path.join(directory, DONE_FILE)
    done = {}
    if os.path.isfile(done_path):
        with open(done_path, encoding="utf-8") as f:
            done = json.load(f)

    saved = 0
    fetched_any = False
    for position, volume in enumerate(volumes, start=1):
        def page_path(number):
            return os.path.join(directory, f"{position:03d}_{number:04d}.jpg")

        def on_count(count):
            # The page count is only known once the last volume has arrived.
            if on_total and position == len(volumes):
                on_total(saved + count)

        def on_page(path):
            if on_image:
                on_image(path)

        key = str(bid_number(volume["bid"]))
        paths = [page_path(number) for number in range(1, done.get(key, 0) + 1)]
        if paths and all(os.path.isfile(path) for path in paths):
            count = len(paths)
            on_count(count)
            for path in paths:
                on_page(path)
        else:
            if fetched_any:
                time.sleep(VOLUME_PAUSE_S)
            fetched_any = True
            print(f"Volume {position} of {len(volumes)} {volume['label']}")
            save = save_picture_volume if "/OpenObjectPic?" in volume["url"] else save_pdf_volume
            count = save(browser, proxy, volume, page_path, on_count, on_page)
            done[key] = count
            with open(done_path + ".part", "w", encoding="utf-8") as f:
                json.dump(done, f)
            os.replace(done_path + ".part", done_path)
        saved += count
    print(f"Finished scraping {os.path.basename(directory)}")
    return directory


def main(urls, savePath=NLC_DIR, on_image=None, on_total=None, on_details=None):
    """Scrape each link in urls; returns the directory saved for each book.

    on_image(path) is called as each page image is saved, in page order,
    on_total(n) with a book's page count once its last volume has arrived, and
    on_details(text) with what the library says about the book.
    """
    links = [parse_link(url) for url in urls]
    saved_dirs = []
    # Firefox tries HTTPS first, which this site doesn't answer.
    prefs = {"dom.security.https_first": False}
    with ReaderProxy() as proxy, Camoufox(headless=True, firefox_user_prefs=prefs) as browser:
        for link in links:
            book = with_retries("Book details", lambda: find_book(link, lambda url: fetch(browser, proxy, url)))
            saved_dirs.append(download_book(browser, proxy, book, savePath, on_image, on_total, on_details))
    return saved_dirs


if __name__ == "__main__":
    main(["http://read.nlc.cn/OutOpenBook/OpenObjectPic?aid=952&bid=81.0&lid=2108458&did=14391A"])
