"""Download a day of 臺灣日日新報 from 漢珍知識網：報紙篇, a database read through a
library's proxy (國立公共資訊圖書館).

A link names a day, or a short run of days:

    https://ddnews-nlpi-edu-tw.ers.nlpi.edu.tw/1896-06-17
    https://ddnews-nlpi-edu-tw.ers.nlpi.edu.tw/1896-06-17..1896-06-23

The site's own addresses only last as long as the session, so these are ours.

The database needs a library sign-in, made at the library's portal
(ers.nlpi.edu.tw) in a browser window. With NLPI_USERNAME and NLPI_PASSWORD in
.env it signs in by itself; without them, or if the portal turns them down, you
sign in in that window and the download starts once the database is on screen.
Cookies are kept in .hanji_profile/ for next time.

Each day's folder gets one JPEG per newspaper page and catalog.json, the
database's own title, author and keywords for every article on each page.
That text is what makes these pages searchable: they are not OCR'd.
"""

import base64
import datetime
import html
import json
import os
import re
import threading
import time
from urllib.parse import quote, urlsplit

from Scraping.paths import HANJI_NEWS_DIR, PROJECT_ROOT, book_dir

HOST = "ddnews-nlpi-edu-tw.ers.nlpi.edu.tw"
SITE = f"https://{HOST}"
CGI = f"{SITE}/cgi-bin2/Libo.cgi?"
# The library's portal, and its link to this database. The database's own address
# gives an empty page to anyone who hasn't signed in at the portal.
PORTAL_URL = "https://ers.nlpi.edu.tw/"
ENTRY_URL = os.environ.get("HANJI_NEWS_ENTRY_URL") or f"{PORTAL_URL}sendURLApiV3?dbid=11W21EL7S"
PROFILE_DIR = os.path.join(PROJECT_ROOT, ".hanji_profile")
FIRST_DAY = datetime.date(1896, 6, 17)
LAST_DAY = datetime.date(1944, 3, 31)
# One link may name at most this many days.
MAX_DAYS = 31
SIGN_IN_TIMEOUT_S = 10 * 60
# How long the database may take to appear once signed in.
OPEN_TIMEOUT_S = 90
# The portal draws its page late, and later still on a busy computer.
PORTAL_TIMEOUT_MS = 90_000
REQUEST_TIMEOUT_MS = 180_000
# Scans asked for at the same time, and the pause between groups of them.
# More at once isn't faster: the library sends about 0.6 MB/s in all.
AT_ONCE = 1
PAUSE_S = 3
# Fetched by the signed-in page itself, which can wait for several answers at once.
FETCH_ALL_JS = """
async ([urls, timeout]) => Promise.all(urls.map(async url => {
    try {
        const response = await fetch(url, {credentials: "include", signal: AbortSignal.timeout(timeout)});
        if (!response.ok) return {error: "The database answered HTTP " + response.status};
        const blob = await response.blob();
        return await new Promise(done => {
            const reader = new FileReader();
            reader.onload = () => done({data: reader.result.split(",")[1] || ""});
            reader.onerror = () => done({error: "The answer couldn't be read"});
            reader.readAsDataURL(blob);
        });
    } catch (error) {
        return {error: String(error)};
    }
}))
"""
RESULTS_PER_PAGE = 100
CATALOG_FILE = "catalog.json"
# One browser at a time: a browser profile can't be opened twice.
_browser_lock = threading.Lock()


class HanjiNewsError(RuntimeError):
    """The database didn't answer as expected."""


class DownloadLimit(HanjiNewsError):
    """The library's proxy has stopped this account for using too much. Don't retry."""


def parse_link(url: str) -> list[datetime.date]:
    """The days a link names."""
    parts = urlsplit(url if "://" in url else "https://" + url)
    if (parts.hostname or "").lower() != HOST:
        raise ValueError(f"Not a {HOST} link")
    match = re.fullmatch(r"/(\d{4}-\d\d-\d\d)(?:\.\.(\d{4}-\d\d-\d\d))?/?", parts.path)
    if not match or parts.query:
        raise ValueError(f"Link a day, as {SITE}/1896-06-17, or days, as {SITE}/1896-06-17..1896-06-23")
    first = datetime.date.fromisoformat(match.group(1))
    last = datetime.date.fromisoformat(match.group(2) or match.group(1))
    if not FIRST_DAY <= first <= last <= LAST_DAY:
        raise ValueError(f"Days must run from {FIRST_DAY} to {LAST_DAY}, earliest first")
    days = [first + datetime.timedelta(n) for n in range((last - first).days + 1)]
    if len(days) > MAX_DAYS:
        raise ValueError(f"One link can cover at most {MAX_DAYS} days")
    return days


def day_url(day: datetime.date) -> str:
    return f"{SITE}/{day.isoformat()}"


def encode(value: str) -> str:
    """The site's letter coding of search expressions and options."""
    out = []
    for char in value:
        code = ord(char)
        if code < 256:
            out.append(chr((code >> 4) + 65) + chr((code & 0xF) + 65))
        else:
            out.append("".join(chr(((code >> shift) & 0xF) + 97) for shift in (12, 8, 4, 0)))
    return "".join(out)


def request_url(token: str, request: str, template: str, params: list[tuple]) -> str:
    """A URL as the site's own scripts build it."""
    fields = [("request", request), ("template", template), ("user", token), ("client_type", "search"),
              ("lang", "test"), ("urlID", int(time.time() * 1000)), *params]
    return CGI + "".join(f"{name}={value}&" for name, value in fields)


def search_params(day: datetime.date, start: int = 0) -> list[tuple]:
    date = day.strftime("%Y/%m/%d")
    return [("app", 21), ("db", ""), ("expr", encode(f"date='{date}~{date}'")),
            ("option", encode("[sort=date.I]")), ("start", start), ("number", RESULTS_PER_PAGE),
            ("result_type", "complex")]


def clean(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def parse_results(page: str) -> list[dict]:
    """The articles listed in a results fragment."""
    records = []
    for block in re.split(r'<table[^>]*class="rs_item', page)[1:]:
        link = re.search(r'<a [^>]*metadata_id="(\d+)" baokan="([^"]*)" class="news_item">(.*?)</a>',
                         block, re.DOTALL)
        if not link:
            continue

        def find(pattern):
            found = re.search(pattern, block, re.DOTALL)
            return clean(found.group(1)) if found else ""

        def labelled(label):
            return find(rf'<span class="tit"[^>]*>{label}：</span>([^<]*)')

        records.append({
            "metadata_id": link.group(1), "edition": clean(link.group(2)), "title": clean(link.group(3)),
            "page": labelled("版次"), "author": find(r'class="author">(.*?)</span>'),
            "keywords": find(r'class="keyword">(.*?)</span>'), "category": labelled("分類"),
            "language": labelled("語文"),
        })
    return records


def page_key(record: dict) -> tuple:
    """Articles with the same key are on the same scanned page.

    The high bits of metadata_id number the database (明治, 大正, 昭和, 漢文),
    and each has its own page 1. A blank edition is the ordinary daily (日刊);
    others (such as extras) are numbered separately.
    """
    if not record["page"]:
        return ("unnumbered", record["metadata_id"])
    edition = "" if record["edition"] == "日刊" else record["edition"]
    return (int(record["metadata_id"]) >> 22, edition, record["page"])


def parse_viewer(page: str) -> dict:
    """Where an article's viewer page gets its scan from."""
    values = {}
    for name in ("title", "da", "image_fn"):
        found = re.search(rf"var {name} = '(.*?)';", page)
        values[name] = found.group(1) if found else ""
    database = re.search(r"""make_param\( "app" , '(\d+)' \) \+ make_param\( "db" , '(\d+)' \)""", page)
    if not database or not re.fullmatch(r"[\w-]+\.(pdf|jpg)", values["image_fn"]):
        raise HanjiNewsError("The article's viewer names no scan (has the sign-in expired?)")
    values["app"], values["db"] = database.groups()
    return values


def image_name(viewer: dict) -> str:
    """The file a page is saved as; the database number keeps names apart."""
    return f"{os.path.splitext(viewer['image_fn'])[0]}_{viewer['db']}.jpg"


def scan_url(token: str, metadata_id: str, viewer: dict) -> str:
    # The log entry is the one the site's viewer sends, so downloads are counted.
    title = quote(viewer["title"].replace(",", "，"), safe="")
    return request_url(token, "LA_RESOURCE.GET", "", [
        ("app", viewer["app"]), ("db", viewer["db"]), ("type", "path"), ("field", "image"),
        ("doi", metadata_id), ("result_type", "pdf"), ("converter_type", "empty"),
        ("log", f"IMAGE.Download,2,,{title},{viewer['da']},,NORMAL"),
        ("file", os.path.splitext(viewer["image_fn"])[0] + ".jpg"),
    ])


def save_scan(pdf: bytes, path: str):
    """Save the one image in a page's PDF, unchanged when it is a JPEG."""
    import pymupdf

    if not pdf.startswith(b"%PDF"):
        raise HanjiNewsError("The database didn't send a PDF (has the sign-in expired?)")
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        if len(document) != 1:
            raise HanjiNewsError(f"Expected a one-page PDF, got {len(document)} pages")
        images = document[0].get_images(full=True)
        image = document.extract_image(images[0][0]) if len(images) == 1 else None
        if image and image["ext"] == "jpeg":
            data = image["image"]
        else:
            data = document[0].get_pixmap(dpi=72).tobytes("jpeg")
    with open(path + ".part", "wb") as f:
        f.write(data)
    os.replace(path + ".part", path)


class Session:
    """A browser signed in to the database."""

    def __init__(self, context):
        self.context = context
        self.token = None
        self.frame = None  # where the token was found
        self.password_refused = False

    def find_token(self) -> str | None:
        """The session token from any database page open in the browser."""
        for page in list(self.context.pages):
            for frame in page.frames:
                if (urlsplit(frame.url).hostname or "") != HOST:
                    continue
                try:
                    source = frame.content()
                except Exception:  # the frame is loading or has gone
                    continue
                token = re.search(r'var varUser\s*=\s*"([a-z]+)"', source)
                if token and re.search(r'var varApp\s*=\s*"21"', source):
                    self.frame = frame
                    return token.group(1)
        return None

    def wait_for_database(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while True:
            self.token = self.find_token()
            if self.token or time.monotonic() >= deadline:
                return bool(self.token)
            if not self.context.pages:
                raise HanjiNewsError("The browser window was closed before the database opened")
            self.context.pages[0].wait_for_timeout(1000)
            self.check_limit()

    def open_page(self, page, url: str):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=PORTAL_TIMEOUT_MS)
        except Exception as error:  # redirects can interrupt the navigation; waiting shows if it worked
            print(f"Opening {url}: {str(error).splitlines()[0]}")
        self.check_limit()

    def check_limit(self):
        for page in self.context.pages:
            parts = urlsplit(page.url)
            if (parts.hostname or "").endswith(".ers.nlpi.edu.tw") and parts.path.rstrip("/") == "/limit":
                raise DownloadLimit("The library has limited this account's downloads. Wait, or ask the library"
                                    " (04-2262-5100 ext. 123) what the limit is, before trying again.")

    def open_login_form(self, page):
        """Open the portal's sign-in box; returns its card number field."""
        self.open_page(page, PORTAL_URL)
        button = page.locator("button.btn_login:visible, button.btn:visible").filter(has_text="登入").first
        button.click(timeout=PORTAL_TIMEOUT_MS)
        username = page.locator("#username:visible")
        username.wait_for(timeout=PORTAL_TIMEOUT_MS)
        return username

    def enter_password(self, page) -> bool:
        """Sign in at the portal with the card number and password from .env."""
        username, password = os.environ.get("NLPI_USERNAME"), os.environ.get("NLPI_PASSWORD")
        if not username or not password or self.password_refused:
            return False
        try:
            field = self.open_login_form(page)
        except DownloadLimit:
            raise
        except Exception as error:  # nothing was sent, so it can be tried again later
            print(f"The portal's sign-in box didn't open ({type(error).__name__}).")
            return False
        try:
            field.fill(username)
            box = page.locator("#password:visible")
            box.fill(password)
            box.press("Enter")
            field.wait_for(state="hidden", timeout=PORTAL_TIMEOUT_MS)  # the box closes once signed in
            return True
        except Exception as error:
            # Tried once only: repeating a wrong password could lock the account.
            self.password_refused = True
            print(f"Automatic sign-in didn't work ({type(error).__name__}).")
            return False

    def sign_in(self):
        """Reach the database: with the last sign-in, then .env's password, then you."""
        for extra in self.context.pages[1:]:  # they may still show an expired session
            extra.close()
        page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.open_page(page, ENTRY_URL)
        if self.wait_for_database(15):
            return
        if self.enter_password(page):
            print("Signed in at the library's portal.")
            self.open_page(page, ENTRY_URL)
            if self.wait_for_database(OPEN_TIMEOUT_S):
                return
        else:
            self.open_page(page, PORTAL_URL)
        print("In the browser window, sign in (登入) and open 臺灣日日新報暨漢文日日新報整合平台;"
              " the download starts by itself.")
        if not self.wait_for_database(SIGN_IN_TIMEOUT_S):
            raise HanjiNewsError(f"Not signed in to the database after {SIGN_IN_TIMEOUT_S // 60} minutes")

    def get(self, url: str) -> bytes:
        response = self.context.request.get(url, timeout=REQUEST_TIMEOUT_MS)
        if not response.ok:
            raise HanjiNewsError(f"The database answered HTTP {response.status}")
        return response.body()

    def get_all(self, urls: list[str]) -> list[bytes]:
        """Several addresses at the same time, in the order given."""
        if self.frame is None or len(urls) < 2:
            return [self.get(url) for url in urls]
        answers = self.frame.evaluate(FETCH_ALL_JS, [urls, REQUEST_TIMEOUT_MS])
        for answer in answers:
            if "error" in answer:
                raise HanjiNewsError(answer["error"])
        return [base64.b64decode(answer["data"]) for answer in answers]

    def text(self, request: str, template: str, params: list[tuple]) -> str:
        return self.get(request_url(self.token, request, template, params)).decode("utf-8", errors="replace")

    def articles(self, day: datetime.date) -> list[dict]:
        # Run the search as the site does before reading its result list.
        self.text("LA_APP.GET_EX", "frame_metadata_right", [*search_params(day), ("history", "")])
        records, seen = [], set()
        while True:
            listed = parse_results(self.text(
                "LA_METADATA.SEARCH", "pane_metadata_data",
                [*search_params(day, len(records)), ("level", 1), ("group_value", "__all")]))
            new = [r for r in listed if r["metadata_id"] not in seen]
            records += new
            seen.update(r["metadata_id"] for r in new)
            if not new or len(listed) < RESULTS_PER_PAGE:
                break
        if not records:
            raise HanjiNewsError(f"No articles listed for {day}: no issue that day, or the sign-in expired")
        return records

    def viewer(self, metadata_id: str) -> dict:
        return parse_viewer(self.text("LA_METADATA.GET", "results_single", [
            ("app", 21), ("db", ""), ("source", "search_result"), ("metadata_id", metadata_id)]))


def day_folder(day: datetime.date, save_path: str) -> str:
    """1896/1896-06/1896-06-17, so no folder holds more than a month of issues."""
    return os.path.join(save_path, f"{day:%Y}", f"{day:%Y-%m}", day.isoformat())


def load_catalog(directory: str) -> dict:
    """{image file name: [article records]} for a day's folder, or {}."""
    try:
        with open(os.path.join(directory, CATALOG_FILE), encoding="utf-8") as f:
            return json.load(f)["pages"]
    except FileNotFoundError:
        return {}


def catalog_text(records: list[dict], date: str) -> str:
    """The searchable text of a page: its date and number, then one article per line."""
    first = records[0]
    heading = f"{date} 第{first['page'].lstrip('0') or '?'}版"
    if int(first["metadata_id"]) >> 22 == 4:  # the separate Chinese-language paper
        heading += "（漢文）"
    if first["edition"] not in ("", "日刊"):
        heading += f"（{first['edition']}）"
    return "\n".join([heading, *(
        "　".join(filter(None, (r["title"], r["author"], r["keywords"]))) for r in records)])


def day_pages(directory: str) -> list[tuple[str, str]]:
    """(image path, searchable text) of each page in a day's folder, in order."""
    date = os.path.basename(os.path.normpath(directory))
    return [(os.path.join(directory, name), catalog_text(records, date))
            for name, records in sorted(load_catalog(directory).items())]


def saved_day(directory: str) -> list[str] | None:
    """The page images of a day already downloaded completely, or None."""
    pages = load_catalog(directory)
    paths = [os.path.join(directory, name) for name in sorted(pages)]
    return paths if paths and all(os.path.isfile(p) for p in paths) else None


def download_day(session: Session, day: datetime.date, save_path: str, on_image=None, on_total=None,
                 on_details=None) -> str:
    records = session.articles(day)
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        groups.setdefault(page_key(record), []).append(record)

    directory = book_dir(save_path, os.path.relpath(day_folder(day, save_path), save_path))
    print(f"Scraping {os.path.basename(directory)}: {len(records)} articles, {len(groups)} pages")
    pages: dict[str, list[dict]] = {}
    lookups = []
    for group in groups.values():
        viewer = session.viewer(group[0]["metadata_id"])
        name = image_name(viewer)
        if name not in pages:
            lookups.append((name, group[0]["metadata_id"], viewer))
        pages.setdefault(name, []).extend(group)
    if on_total:
        on_total(len(pages))

    lookups.sort(key=lambda lookup: lookup[0])
    for start in range(0, len(lookups), AT_ONCE):
        group = [(os.path.join(directory, name), metadata_id, viewer)
                 for name, metadata_id, viewer in lookups[start:start + AT_ONCE]]
        wanted = [page for page in group if not os.path.isfile(page[0])]
        if wanted:
            time.sleep(PAUSE_S)
            scans = session.get_all([scan_url(session.token, metadata_id, viewer)
                                     for _, metadata_id, viewer in wanted])
            for (path, _, _), scan in zip(wanted, scans):
                save_scan(scan, path)
        if on_image:
            for path, _, _ in group:
                on_image(path)

    # Written last: its presence marks the day as complete.
    catalog_path = os.path.join(directory, CATALOG_FILE)
    with open(catalog_path + ".part", "w", encoding="utf-8") as f:
        json.dump({"date": day.isoformat(), "pages": pages}, f, ensure_ascii=False, indent=1)
    os.replace(catalog_path + ".part", catalog_path)
    if on_details:
        on_details(f"日期：{day.isoformat()}\n篇數：{len(records)}\n出處：漢珍知識網：報紙篇（臺灣日日新報）")
    return directory


def main(urls, savePath=HANJI_NEWS_DIR, on_image=None, on_total=None, on_details=None, on_books=None):
    """Download each link's day; returns the directory saved for each.

    A link covering several days is handed to on_books(day_links), and only the
    first of them is downloaded, so each day can be its own source.
    """
    days = []
    for url in urls:
        named = parse_link(url)
        if on_books and len(named) > 1:
            on_books([day_url(day) for day in named])
            named = named[:1]
        days += named

    saved = {}
    for day in days:
        paths = saved_day(day_folder(day, savePath))
        if paths:  # no need to open the database again
            if on_total:
                on_total(len(paths))
            for path in paths:
                if on_image:
                    on_image(path)
            saved[day] = day_folder(day, savePath)

    missing = [day for day in days if day not in saved]
    if missing:
        from camoufox.sync_api import Camoufox

        with _browser_lock, Camoufox(headless=False, persistent_context=True,
                                     user_data_dir=PROFILE_DIR) as context:
            session = Session(context)
            session.sign_in()
            for day in missing:
                saved[day] = download_day(session, day, savePath, on_image, on_total, on_details)
    return [saved[day] for day in days]
