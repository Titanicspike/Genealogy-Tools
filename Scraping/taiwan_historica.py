"""Download an item's scans from Taiwan Historica (國史館臺灣文獻館), onlinearchives.th.gov.tw.

Records there are named by their 典藏號 (e.g. 0040737007010003). Nothing on the
site links to a record for long: a viewer link only works in the session that
opened it, and the key that opens the viewer only in the session that searched.
So each download runs the site's own steps in one session:

  1. GET  ?act=Archive                               starts a session
  2. GET  ?act=Archive/search/1-100/<query>          finds the record and its acckey
  3. POST act=Display/initial/<acckey>               gives the viewer's resource code
  4. GET  ?act=Display/image/<resource>              the viewer, with the record's details
  5. POST act=Display/built/<resource>/              lists the pages
  6. POST act=Display/package/<resource>             packs the pages, gives a download code
  7. GET  ?act=Display/download/<code>               the ZIP of page JPEGs (下載本件)

Large records (about 100 pages or more) are refused at step 6 with 暫不提供全卷下載
("whole-record downloads aren't offered for now"). Those, and any other record
the archive won't pack, are saved one page at a time as the viewer's 下載本頁 does:

  8. POST act=Display/built/<resource>/<page code>   turns the viewer to a page
  9. GET  ?act=Display/loadimg/<page code>           that page's JPEG

The ZIP has better-quality JPEGs than the viewer shows one at a time. It also
holds the 卷's table of contents (目錄) pages, which the viewer shows first, and
those are kept too, in the viewer's order.
"""

import base64
import html
import json
import os
import re
import time
import zipfile
from urllib.parse import parse_qs, quote, unquote, urlsplit

import requests

from Scraping.FolderNameSerializer import SerializeFolderName
from Scraping.paths import TAIWAN_HISTORICA_DIR, book_dir

HOST = "onlinearchives.th.gov.tw"
SITE = f"https://{HOST}/index.php"
# (connect, read) timeouts for ordinary requests.
TIMEOUT_S = (30, 120)
# The site warns that packing an item of over 200 pages takes 5-10 minutes.
PACKAGE_TIMEOUT_S = (30, 30 * 60)
# Waits before retrying a request that failed.
RETRY_WAITS_S = (15, 60)
# Which pages of the item are completely saved, by number.
DONE_FILE = "pages.json"
# 0040737007010003, 00501010001, 004-07010..., 006-090027-007 (item 007 of volume 006-090027),
# 00001528005X002, 00005866012x0001, 00002556b01 (a lettered item within a file; the letter's case matters)
ID_PATTERN = re.compile(r"\d{3}-?\d{5,}(?:-\d+)*(?:[A-Za-z]\d+)?")


class TaiwanHistoricaError(RuntimeError):
    """The archive refused the request or doesn't have the record."""


def encode_query(query: dict) -> str:
    """The site's Base64M: base64 with * for /, of the JSON."""
    return base64.b64encode(json.dumps(query).encode()).decode().replace("/", "*")


def decode_query(text: str) -> dict:
    text = unquote(text).replace("*", "/")
    return json.loads(base64.b64decode(text + "=" * (-len(text) % 4)))


def parse_link(url: str) -> str:
    """The 典藏號 a link names.

    Takes the site's search link for a 典藏號, or any link to the site with the
    典藏號 in it (onlinearchives.th.gov.tw/0040737007010003).
    """
    parts = urlsplit(url if "://" in url else "https://" + url)
    if (parts.hostname or "").lower() != HOST:
        raise ValueError(f"Not an {HOST} link")
    act = parse_qs(parts.query).get("act", [""])[0]
    if act.startswith("Display/"):
        raise ValueError(
            "Viewer links only work in the browser that opened them. Search the site for the"
            " record's 典藏號 and submit that search page's link, or the 典藏號 itself as"
            f" {HOST}/<典藏號>")
    search = re.fullmatch(r"Archive/search/[^/]*/(.+)", act)
    if search:
        try:
            terms = decode_query(search.group(1)).get("search", [])
        except ValueError:
            terms = []
        ids = [str(t.get("value", "")).strip() for t in terms if isinstance(t, dict)]
        ids = [id for id in ids if ID_PATTERN.fullmatch(id)]
        if len(ids) == 1:
            return ids[0]
        raise ValueError("This search isn't for one 典藏號. Search the site for the record's 典藏號 and submit that link")
    ids = ID_PATTERN.findall(f"{parts.path} {parts.query} {parts.fragment}")
    if len(ids) == 1:
        return ids[0]
    raise ValueError(f"Put the record's 典藏號 in the link, as {HOST}/0040737007010003")


def with_retries(what: str, action):
    """Run action, retrying failures other than a refusal by the site."""
    last_error = None
    for wait in (*RETRY_WAITS_S, None):
        try:
            return action()
        except TaiwanHistoricaError:
            raise
        except Exception as e:  # a timeout, dropped connection or server error
            last_error = e
        if wait is not None:
            print(f"{what} failed ({last_error}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"{what} failed: {last_error}")


def clean(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def parse_results(page: str) -> list[dict]:
    """[{"id", "title", "acckey"}] for each record on a search page; acckey is
    None when the record can't be read online."""
    records = []
    for block in re.split(r"<div class='data_record", page)[1:]:
        id = re.search(r"典藏號</span><span class='field_value'>([^<]*)<", block)
        if not id:
            continue
        title = re.search(r"<div class='result_link'>.*?<a[^>]*>(.*?)</a>", block, re.DOTALL)
        acckey = re.search(r"class='option\s+online'[^>]*acckey='(\w{32})'", block)
        records.append({"id": clean(id.group(1)), "title": clean(title.group(1)) if title else "",
                        "acckey": acckey.group(1) if acckey else None})
    return records


def parse_details(page: str) -> dict:
    """{"facts": {label: value}, "citation"} from the viewer page."""
    facts = {}
    for label, value in re.findall(
            r"<td class='meta_field'>\s*([^<]*?)</td>\s*<td class='meta_value'\s*>(.*?)</td>", page, re.DOTALL):
        label, value = clean(label).rstrip("：:"), clean(value)
        if label and value:
            facts.setdefault(label, value)
    citation = re.search(r"id='meta_reference'[^>]*>(.*?)</div>", page, re.DOTALL)
    return {"facts": facts, "citation": clean(citation.group(1)) if citation else ""}


def describe(item: dict) -> str:
    """What the archive records about the item, one fact per line."""
    skip = {"起始數位檔案碼", "結束數位檔案碼"}
    lines = [f"{label}：{value}" for label, value in item["facts"].items()
             if label not in skip and value != "0000-00-00"]
    if item["citation"]:
        lines.append(f"引用資訊：{item['citation']}")
    lines.append(f"出處：國史館臺灣文獻館 文獻檔案查詢系統 https://{HOST}/ 典藏號 {item['id']}")
    return "\n".join(lines)


def folder_name(item: dict) -> str:
    """The record's title and 典藏號; a long title is cut short, keeping the 典藏號."""
    return SerializeFolderName(f"{item['title'] or item['id']} [{item['id']}]")


def page_number(label) -> int | None:
    """The number of a 頁面 (page) entry in the viewer's list; None for others, such as 目錄."""
    m = re.fullmatch(r"頁面\D*(\d+)", str(label).strip())
    return int(m.group(1)) if m else None


def window_end(page_list: dict) -> str | None:
    """The code of the last page before the list skips ahead, or None if no page is missing."""
    numbered = sorted((n, code) for label, code in page_list.items() if (n := page_number(label)) is not None)
    for (n, code), (after, _) in zip(numbered, numbered[1:]):
        if after > n + 1:
            return str(code)
    return None


def page_files(built: dict) -> list[str]:
    """The image file of each page, in the viewer's order."""
    thumbs = built.get("page_thumb") or {}
    names = [os.path.basename(str(thumbs.get(label, ""))) for label in built.get("page_list") or {}]
    if not names or not all(names):
        raise TaiwanHistoricaError("The archive's viewer lists no pages for this record")
    return names


class Session:
    """One visit to the site; the codes it hands out only work within it."""

    def __init__(self, proxy: str | None = None):
        self.http = requests.Session()
        if proxy:
            self.http.proxies = {"http": proxy, "https": proxy}
        self.http.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0")
        self.get("Archive")

    def get(self, act: str, **kwargs) -> requests.Response:
        response = self.http.get(f"{SITE}?act={act}", timeout=kwargs.pop("timeout", TIMEOUT_S), **kwargs)
        response.raise_for_status()
        return response

    def post(self, act: str, timeout=TIMEOUT_S):
        """The site's JSON answer's data, or a refusal with its message."""
        response = self.http.post(SITE, data={"act": act}, timeout=timeout,
                                  headers={"X-Requested-With": "XMLHttpRequest"})
        response.raise_for_status()
        answer = json.loads(response.text.strip())
        if not answer.get("action"):
            raise TaiwanHistoricaError(f"The archive refused: {answer.get('info') or act}")
        return answer.get("data")

    def open_item(self, id: str) -> dict:
        """Find a record and open it in the viewer; returns its details and pages."""
        query = encode_query({"search": [{"field": "_all", "value": id}]})
        records = parse_results(self.get(f"Archive/search/1-100/{quote(query)}").text)
        record = next((r for r in records if r["id"].replace("-", "") == id.replace("-", "")), None)
        if not record:
            raise TaiwanHistoricaError(f"The archive has no record with 典藏號 {id}")
        if not record["acckey"]:
            raise TaiwanHistoricaError(f"Record {id} can't be read online, only at the archive")
        viewer = self.post(f"Display/initial/{record['acckey']}")
        if viewer.get("display") != "image":
            raise TaiwanHistoricaError(f"Record {id} is a {viewer.get('display')}, not scanned pages")
        resource = viewer["resouse"]
        details = parse_details(self.get(f"Display/image/{resource}").text)
        built = self.built_all_pages(resource)
        if int(built.get("page_access_lock") or 0):
            raise TaiwanHistoricaError(f"Record {id}'s viewer asks for a click check before showing pages")
        return {"id": record["id"], "title": record["title"] or details["facts"].get("件名", ""),
                "resource": resource, "pages": page_files(built),
                "codes": [str(code) for code in (built.get("page_list") or {}).values()], **details}

    def built_all_pages(self, resource: str) -> dict:
        """The viewer's page list, with every page.

        The viewer lists about 100 pages around the one shown, then jump
        entries to later pages (0200, 0400, the last). Opening the last page
        before a jump lists the next 100, as clicking it in the viewer does,
        so this opens each in turn and puts the lists together.
        """
        built = self.post(f"Display/built/{resource}/")
        pages, thumbs = dict(built.get("page_list") or {}), dict(built.get("page_thumb") or {})
        while (end := window_end(pages)) is not None:
            more = self.post(f"Display/built/{resource}/{end}")
            new = {k: v for k, v in (more.get("page_list") or {}).items() if k not in pages}
            if not new:
                raise TaiwanHistoricaError("The viewer wouldn't list the record's later pages")
            pages.update(new)
            thumbs.update(more.get("page_thumb") or {})
        # Contents (目錄) and other pages first, as the viewer shows them, then 頁面 by number.
        order = sorted(pages, key=lambda label: (1, page_number(label)) if page_number(label) is not None
                       else (0, 0))
        return {**built, "page_list": {label: pages[label] for label in order}, "page_thumb": thumbs}

    def download_page(self, resource: str, code: str, path: str):
        """Save one page's JPEG to path, as the viewer's 下載本頁 does."""
        built = self.post(f"Display/built/{resource}/{code}")
        if int(built.get("page_access_lock") or 0):
            raise TaiwanHistoricaError("The viewer asks for a click check before showing more pages")
        response = self.get(f"Display/loadimg/{built.get('page_code_now') or code}")
        if not response.content.startswith(b"\xff\xd8"):
            raise RuntimeError(f"the archive sent {response.headers.get('Content-Type')}, not a JPEG")
        with open(path + ".part", "wb") as f:
            f.write(response.content)
        os.replace(path + ".part", path)

    def download_package(self, resource: str, path: str):
        """Save the ZIP of an item's page images to path."""
        code = self.post(f"Display/package/{resource}", timeout=PACKAGE_TIMEOUT_S)
        if not re.fullmatch(r"\w+", str(code)):
            raise RuntimeError("the archive gave no download code")
        with self.get(f"Display/download/{code}", stream=True) as response:
            expected, size = response.headers.get("Content-Length"), 0
            with open(path, "wb") as f:
                for chunk in response.iter_content(1 << 16):
                    f.write(chunk)
                    size += len(chunk)
        if expected and size != int(expected):
            raise RuntimeError(f"the download stopped at {size} of {expected} bytes")
        if not zipfile.is_zipfile(path):
            raise RuntimeError("the archive didn't send a ZIP file")


def extract_pages(zip_path: str, files: list[str], page_path, on_page):
    """Save each of files from the ZIP to page_path(number), in order."""
    with zipfile.ZipFile(zip_path) as archive:
        members = {}
        for info in archive.infolist():
            if not info.is_dir():
                members.setdefault(os.path.basename(info.filename.replace("\\", "/")), info)
        missing = [name for name in files if name not in members]
        if missing:
            raise RuntimeError(f"the archive's ZIP is missing {len(missing)} pages, such as {missing[0]}")
        for number, name in enumerate(files, start=1):
            path = page_path(number)
            with archive.open(members[name]) as source, open(path + ".part", "wb") as target:
                while chunk := source.read(1 << 16):
                    target.write(chunk)
            os.replace(path + ".part", path)
            on_page(path)


class Client:
    """Keeps one session for many records, starting a new one only when it fails.

    Each record still needs its own search, but in the same session: the site
    then hands out the record's codes without a new visit per record.
    """

    def __init__(self, proxy: str | None = None):
        self.proxy = proxy
        self.session = None

    def use(self, action):
        """action(session), on the current session or a new one; a failure
        other than a refusal drops the session, whose codes may have expired."""
        if self.session is None:
            self.session = Session(self.proxy)
        try:
            return action(self.session)
        except TaiwanHistoricaError:
            raise
        except Exception:
            self.session = None
            raise


def download_item(id: str, savePath=TAIWAN_HISTORICA_DIR, on_image=None, on_total=None, on_details=None,
                  client: Client | None = None) -> str:
    """Download one record's pages; returns its directory.

    Pass the same client for each of several records to share one session.
    A record a previous run finished is not downloaded again.
    """
    client = client or Client()
    item = with_retries("Opening the record", lambda: client.use(lambda session: session.open_item(id)))
    directory = book_dir(savePath, folder_name(item))
    print(f"Scraping {os.path.basename(directory)}: {len(item['pages'])} pages")
    if on_details:
        on_details(describe(item))
    if on_total:
        on_total(len(item["pages"]))

    def page_path(number):
        return os.path.join(directory, f"{number:04d}.jpg")

    def on_page(path):
        if on_image:
            on_image(path)

    done_path = os.path.join(directory, DONE_FILE)
    paths = [page_path(number) for number in range(1, len(item["pages"]) + 1)]
    if os.path.isfile(done_path) and all(os.path.isfile(path) for path in paths):
        with open(done_path, encoding="utf-8") as f:
            if json.load(f) == item["pages"]:
                for path in paths:
                    on_page(path)
                print(f"Already saved {os.path.basename(directory)}")
                return directory

    zip_path = os.path.join(directory, "pages.zip.part")
    resource = {"session": client.session, "code": item["resource"]}

    def reopen(session):
        """The record's resource code in session, opening it again in a new session."""
        if session is not resource["session"]:  # a new session after a failure
            reopened = session.open_item(id)
            if reopened["pages"] != item["pages"]:
                raise TaiwanHistoricaError("The record's pages changed during the download")
            resource.update(session=session, code=reopened["resource"])
        return resource["code"]

    def get(session):
        session.download_package(reopen(session), zip_path)

    try:
        with_retries("Download", lambda: client.use(get))
        extract_pages(zip_path, item["pages"], page_path, on_page)
    except TaiwanHistoricaError as e:
        if "pages changed" in str(e):
            raise
        # Too large to pack (暫不提供全卷下載), or the packer broke: go page by page.
        print(f"{e}; downloading {len(item['pages'])} pages one at a time")
        for number, code in enumerate(item["codes"], start=1):
            path = page_path(number)
            if not os.path.isfile(path):  # kept from an earlier, unfinished run
                with_retries(f"Page {number}", lambda: client.use(
                    lambda session: session.download_page(reopen(session), code, path)))
            on_page(path)
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)
    with open(done_path + ".part", "w", encoding="utf-8") as f:
        json.dump(item["pages"], f)
    os.replace(done_path + ".part", done_path)
    print(f"Finished scraping {os.path.basename(directory)}")
    return directory


def main(urls, savePath=TAIWAN_HISTORICA_DIR, on_image=None, on_total=None, on_details=None):
    """Scrape each link in urls; returns the directory saved for each record.

    on_image(path) is called as each page image is saved, in page order,
    on_total(n) with the record's page count, and on_details(text) with what
    the archive says about it.
    """
    ids = [parse_link(url) for url in urls]
    client = Client()
    return [download_item(id, savePath, on_image, on_total, on_details, client) for id in ids]


if __name__ == "__main__":
    main([f"{HOST}/0040737007010003"])
