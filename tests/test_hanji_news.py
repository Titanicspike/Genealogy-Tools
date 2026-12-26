import base64
import asyncio
import datetime
import io
import json
import sqlite3

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import database
import library
import main
import tasks
from Scraping import hanji_news
from Scraping.sites import categorize_url

DAY = datetime.date(1896, 6, 17)
LINK = "https://ddnews-nlpi-edu-tw.ers.nlpi.edu.tw/1896-06-17"


def row(metadata_id, title, page, edition="&#26085;&#21002;", keywords=""):
    """One article as the server lists it (cut down from a real response)."""
    keyword = f'<span class="tit">關鍵詞：</span><span class="keyword">{keywords}</span>' if keywords else ""
    return f"""<table width="100%" class="rs_item rs_item_complex">
<tr><td><input type="checkbox" metadata_id="{metadata_id}" class="mark_item">1.</td><td><span class="tit">題名：</span><a href="javascript:;" metadata_id="{metadata_id}" baokan="{edition}" class="news_item">{title}</a></td></tr>
<tr><td>{keyword}<span class="tit" style="float: left;">作者：</span><span class="author">不老書生</span></td></tr>
<tr><td><span class="tit">分類：</span></td><td><span><span class="tit">刊別：</span>日刊</span><span class="tit">版次：</span>{page}</td><td><span class="tit">語文：</span>漢文</td></tr>
</table>"""


def scan_pdf() -> bytes:
    jpeg = io.BytesIO()
    Image.new("RGB", (40, 60), "white").save(jpeg, "JPEG")
    with pymupdf.open() as document:
        document.new_page(width=40, height=60).insert_image(pymupdf.Rect(0, 0, 40, 60), stream=jpeg.getvalue())
        return document.tobytes()


class FakeSession(hanji_news.Session):
    """Answers like the database: three articles on two pages."""

    def __init__(self):
        super().__init__(context=None)
        self.token = "token"
        self.downloads = []

    def text(self, request, template, params):
        if template == "frame_metadata_right":
            return ""
        if template == "pane_metadata_data":
            return (row(4194304, "祝詞", "01", keywords="臺北") + row(4194305, "開廳式", "01", edition="")
                    + row(4194320, "雜報", "02"))
        page = "02" if dict(params)["metadata_id"] == "4194320" else "01"
        return f"""var title = '祝詞'; var da = '1896-06-17'; var image_fn = '18960617{page}.pdf';
            //+ make_param( "app" , '99' )
            + make_param( "app" , '21' ) + make_param( "db" , '1' )"""

    def get(self, url):
        self.downloads.append(url)
        return scan_pdf()


def test_links():
    assert categorize_url(LINK) == "HanjiNews"
    assert hanji_news.parse_link(LINK) == [DAY]
    assert len(hanji_news.parse_link(LINK + "..1896-06-19")) == 3
    for bad in ["/", "/1896-06-16", "/1896-06-19..1896-06-17", "/1896-06-17..1896-09-17", "/cgi-bin2/Libo.cgi?"]:
        with pytest.raises(ValueError):
            hanji_news.parse_link(f"https://{hanji_news.HOST}{bad}")


def test_encoding_matches_the_site():
    # Both copied from the site's own pages.
    assert hanji_news.encode("date='1896/06/17~1896/06/17'") == (
        "GEGBHEGFDNCHDBDIDJDGCPDADGCPDBDHHODBDIDJDGCPDADGCPDBDHCH")
    assert hanji_news.encode("[sort=date.I]") == "FLHDGPHCHEDNGEGBHEGFCOEJFN"


def test_download_day(tmp_path, monkeypatch):
    monkeypatch.setattr(hanji_news, "PAUSE_S", 0)
    session, seen = FakeSession(), []
    directory = hanji_news.download_day(session, DAY, str(tmp_path), on_image=seen.append)
    catalog = hanji_news.load_catalog(directory)
    assert sorted(catalog) == ["1896061701_1.jpg", "1896061702_1.jpg"]
    assert [r["title"] for r in catalog["1896061701_1.jpg"]] == ["祝詞", "開廳式"]
    assert catalog["1896061701_1.jpg"][0]["edition"] == "日刊"
    assert hanji_news.day_pages(directory)[0][1].splitlines()[:2] == ["1896-06-17 第1版", "祝詞　不老書生　臺北"]
    assert len(seen) == len(session.downloads) == 2
    with Image.open(seen[0]) as image:
        assert image.size == (40, 60)
    # A finished day is reused without opening a browser.
    assert hanji_news.main([LINK], savePath=str(tmp_path)) == [directory]


def test_added_without_ocr_and_searchable(tmp_path, monkeypatch):
    monkeypatch.setattr(hanji_news, "PAUSE_S", 0)
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(library, "DB_PATH", path)
    directory = hanji_news.download_day(FakeSession(), DAY, str(tmp_path))
    monkeypatch.setattr(tasks, "run_scraper_sync", lambda *args: directory)

    def no_ocr(*args, **kwargs):
        raise AssertionError("OCR was started")

    monkeypatch.setattr(tasks, "ocr_page", no_ocr)
    monkeypatch.setattr(tasks, "ocr_pages", no_ocr)
    monkeypatch.setattr(tasks.ocr_engines, "ensure_all", no_ocr)

    async def add():
        await database.init_db()
        db = await database.get_db()
        await db.execute("INSERT INTO sources(url, category) VALUES (?, 'HanjiNews')", (LINK,))
        await db.commit()
        await db.close()
        await tasks.process_jiapu_source(1, LINK, "HanjiNews")

    asyncio.run(add())
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status FROM sources").fetchone() == ("Completed",)
        assert db.execute("SELECT COUNT(*), COUNT(ocr_text), COUNT(catalog_text) FROM pages").fetchone() == (2, 0, 2)

    client = TestClient(main.app)
    # Simplified query, Traditional catalog.
    results = client.get("/search", params=dict(query="开厅", layout="full")).context["results"]
    assert [m["engine"] for m in results[0]["matches"]] == ["Catalog"]
    assert client.get("/api/pages/1").json()["catalog_text"].startswith("1896-06-17 第1版\n祝詞")
    assert "開廳式" in client.get("/sources/1/text").text
    assert 'data-tab="catalog"' in client.get("/viewer/1").text


def test_bulk_download_skips_days_and_survives_failures(tmp_path, monkeypatch):
    import download_newspaper as bulk

    calendar = 'var noDays_ALL = {\n"1896": { "6": "18,31", "7": "1" },\n}'
    days = bulk.issue_days(DAY, datetime.date(1896, 6, 20), bulk.parse_no_issue_days(calendar))
    assert [d.day for d in days] == [17, 19, 20]

    monkeypatch.setattr(hanji_news, "PAUSE_S", 0)
    monkeypatch.setattr(bulk, "MIN_FREE_BYTES", 0)
    asked, sign_ins = [], []

    def download_day(session, day, out):
        asked.append(day.day)
        if day.day == 19:
            raise hanji_news.HanjiNewsError("no scan")

    monkeypatch.setattr(hanji_news, "download_day", download_day)
    session = FakeSession()
    session.sign_in = lambda: sign_ins.append(True)
    assert bulk.download_days(session, days, str(tmp_path)) == [datetime.date(1896, 6, 19)]
    assert asked == [17, 19, 19, 20] and len(sign_ins) == 1
    assert "1896-06-19" in (tmp_path / "failed.txt").read_text(encoding="utf-8")


def save_day(root, day, titles):
    folder = root / f"{day:%Y}" / f"{day:%Y-%m}" / day.isoformat()
    folder.mkdir(parents=True)
    pages = {}
    for number, title in enumerate(titles, 1):
        name = f"{day:%Y%m%d}{number:02d}_1.jpg"
        Image.new("RGB", (730, 1040), "white").save(folder / name)
        pages[name] = [dict(metadata_id="4194304", edition="日刊", title=title, page=f"{number:02d}",
                            author="", keywords="")]
    (folder / "catalog.json").write_text(json.dumps({"pages": pages}), encoding="utf-8")


def test_monthly_import_from_another_folder(tmp_path, monkeypatch):
    import import_newspaper as importer

    path, root = tmp_path / "books.db", tmp_path / "news"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(library, "DB_PATH", path)
    monkeypatch.setattr(main, "HANJI_NEWS_DIR", str(root))
    monkeypatch.setattr(main, "MAX_SEARCH_RESULTS", 2)
    asyncio.run(database.init_db())

    save_day(root, datetime.date(1896, 6, 19), ["丙一", "丙二"])
    save_day(root, datetime.date(1896, 7, 1), ["七月"])
    assert importer.sync(str(root), path) == (2, 3)
    assert importer.sync(str(root), path) == (0, 0)

    def rows(sql):
        with sqlite3.connect(path) as db:
            return db.execute(sql).fetchall()

    first_id = rows("SELECT MIN(id) FROM pages WHERE source_id = 1")[0][0]
    with sqlite3.connect(path) as db:
        db.execute("UPDATE pages SET ocr_text = 'kept' WHERE id = ?", (first_id,))
    # A later day is appended; pages already there keep their ids.
    save_day(root, datetime.date(1896, 6, 20), ["丁一"])
    assert importer.sync(str(root), path) == (1, 1)
    assert rows(f"SELECT ocr_text FROM pages WHERE id = {first_id}") == [("kept",)]
    # An earlier day that arrives late goes first, without losing OCR.
    save_day(root, DAY, ["甲一"])
    assert importer.sync(str(root), path) == (1, 1)
    pages = rows("SELECT catalog_text, ocr_text FROM pages WHERE source_id = 1 ORDER BY id")
    assert [p[0][:10] for p in pages] == ["1896-06-17", "1896-06-19", "1896-06-19", "1896-06-20"]
    assert pages[1][1] == "kept"
    assert rows("SELECT title, status, topic_id FROM sources ORDER BY id") == [
        ("臺灣日日新報 1896-06", "Completed", 1), ("臺灣日日新報 1896-07", "Completed", 1)]

    client = TestClient(main.app)
    page_id = rows("SELECT MIN(id) FROM pages")[0][0]
    with Image.open(io.BytesIO(client.get(f"/api/pages/{page_id}/thumbnail").content)) as image:
        assert image.width <= 360
    viewer = client.get("/viewer/1").context["viewer_data"]["pages"][0]
    assert viewer["label"] == "1896-06-17 第1版"
    assert viewer["image_url"] == "/newspaper/1896/1896-06/1896-06-17/1896061701_1.jpg"
    home = client.get("/sources").context
    assert (home["sources"], home["hidden_newspapers"]) == ([], 2)
    assert len(client.get("/sources", params=dict(topic_id=1)).context["sources"]) == 2
    found = client.get("/search", params=dict(query="1896-06", layout="full")).context
    assert (len(found["results"]), found["total"]) == (2, 4)


def test_fuzzy_variants_apply_to_ocr_text_only(tmp_path, monkeypatch):
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(library, "load_confusion_map", lambda: {"陳": {"東": {"count": 2}}})

    async def run():
        await database.init_db()
        db = await database.get_db()
        try:
            await db.execute("INSERT INTO sources(url, category) VALUES ('u', 'HanjiNews')")
            await db.executemany("INSERT INTO pages(source_id, image_path, ocr_text, catalog_text) VALUES (1, ?, ?, ?)",
                                 [("a", "東", None), ("b", None, "東"), ("c", None, "陳")])
            results, _ = await library.search_pages(db, "陈", True)
            return sorted(row["image_path"] for row in results)
        finally:
            await db.close()

    assert asyncio.run(run()) == ["a", "c"]


class FakePage:
    """The portal: signing in with the right password makes the database open."""

    url = "about:blank"

    def __init__(self):
        self.visited = []

    def goto(self, url, **kwargs):
        self.visited.append(url)


@pytest.mark.parametrize("password, tries", [("right", 1), ("wrong", 1), (None, 0)])
def test_sign_in_uses_env_password_once_then_asks(monkeypatch, password, tries):
    for name, value in [("NLPI_USERNAME", "card"), ("NLPI_PASSWORD", password)]:
        monkeypatch.setenv(name, value) if value else monkeypatch.delenv(name, raising=False)
    page, attempts, waits = FakePage(), [], []

    class Context:
        pages = [page]

    session = hanji_news.Session(Context())

    def open_login_form(page):
        attempts.append(True)

        class Field:
            def fill(self, value): self.value = value
            def press(self, key): session.typed = self.value
            def wait_for(self, **kwargs):
                if session.typed != "right":
                    raise TimeoutError
        page.locator = lambda selector: Field()
        return Field()

    def wait_for_database(seconds):
        waits.append(seconds)
        return seconds == hanji_news.SIGN_IN_TIMEOUT_S or seconds == hanji_news.OPEN_TIMEOUT_S

    session.open_login_form, session.wait_for_database = open_login_form, wait_for_database
    session.sign_in()
    session.sign_in()  # as after an expired session: a refused password isn't sent again
    assert len(attempts) == (2 if password == "right" else tries)
    assert (hanji_news.SIGN_IN_TIMEOUT_S in waits) == (password != "right")


def test_slow_portal_does_not_count_as_a_refused_password(monkeypatch):
    monkeypatch.setenv("NLPI_USERNAME", "card")
    monkeypatch.setenv("NLPI_PASSWORD", "right")
    session = hanji_news.Session(None)

    def open_login_form(page):
        raise TimeoutError

    session.open_login_form = open_login_form
    assert not session.enter_password(None)
    assert not session.password_refused


def test_get_all_keeps_order_and_reports_errors():
    session = hanji_news.Session(None)

    class Frame:
        def evaluate(self, script, args):
            return [{"error": "HTTP 500"} if url == "bad" else {"data": base64.b64encode(url.encode()).decode()}
                    for url in args[0]]

    session.frame = Frame()
    assert session.get_all(["a", "b", "c"]) == [b"a", b"b", b"c"]
    with pytest.raises(hanji_news.HanjiNewsError, match="HTTP 500"):
        session.get_all(["a", "bad"])


def test_library_limit_stops_the_run_without_retrying(tmp_path, monkeypatch):
    import download_newspaper as bulk

    class Page:
        url = "about:blank"

        def goto(self, url, **kwargs):
            self.url = "https://hyproxy.ers.nlpi.edu.tw/limit"

    class Context:
        pages = [Page()]

    asked = []

    def download_day(session, day, out):
        asked.append(day)
        raise hanji_news.HanjiNewsError("not a PDF")

    monkeypatch.setattr(hanji_news, "download_day", download_day)
    with pytest.raises(hanji_news.DownloadLimit):
        bulk.download_days(hanji_news.Session(Context()), [DAY, DAY], str(tmp_path))
    assert len(asked) == 1
