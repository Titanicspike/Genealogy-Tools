"""download_only.py on the laptop, then import_downloads.py and the import endpoint at home."""

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import database
import download_only
import import_downloads
import main
from Scraping import FamilySearch

URL = "https://www.familysearch.org/ark:/61903/3:1:AAAA?view=explore&groupId=G1"


class FakeResponse:
    def __init__(self, status, body=b"jpeg"):
        self.status, self.ok, self._body = status, 200 <= status < 300, body

    def body(self):
        return self._body


class FakePage:
    def __init__(self, status=200):
        self.calls = 0
        self.status = status
        self.request = self

    def get(self, url, timeout):
        self.calls += 1
        return FakeResponse(self.status)


def test_download_image_keeps_existing_and_writes_whole_files(tmp_path):
    page = FakePage()
    path = str(tmp_path / "1.jpg")
    FamilySearch.download_image(page, "a", path)
    assert open(path, "rb").read() == b"jpeg"
    assert not (tmp_path / "1.jpg.part").exists()

    FamilySearch.download_image(page, "a", path)
    assert page.calls == 1  # already there, so not fetched again


def test_download_image_signed_out(tmp_path):
    with pytest.raises(FamilySearch.SignedOut):
        FamilySearch.download_image(FakePage(401), "a", str(tmp_path / "1.jpg"))


def test_read_links(tmp_path):
    links = tmp_path / "links.txt"
    links.write_text(f"# books\n{URL}\n\nwww.familysearch.org/ark:/x  # no scheme\n{URL}\n", encoding="utf-8")
    assert download_only.read_links(str(links)) == [URL, "https://www.familysearch.org/ark:/x"]


def test_download_all_skips_done_and_records_each_book(tmp_path, monkeypatch):
    class FakeBrowser:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def new_page(self): return None

    import camoufox.sync_api
    monkeypatch.setattr(camoufox.sync_api, "Camoufox", FakeBrowser)
    monkeypatch.setattr(FamilySearch, "sign_in", lambda page: None)
    signed_out_once = []

    def fake_download_book(page, url, out, **kwargs):
        if url.endswith("bad"):
            raise RuntimeError("no images")
        if url.endswith("expired") and not signed_out_once:
            signed_out_once.append(1)
            raise FamilySearch.SignedOut()
        folder = tmp_path / url.rsplit("/", 1)[1]
        folder.mkdir(exist_ok=True)
        return str(folder), 10, 2

    monkeypatch.setattr(FamilySearch, "download_book", fake_download_book)
    fs = "https://www.familysearch.org/ark:"
    links = [f"{fs}/ok", f"{fs}/bad", f"{fs}/expired"]
    books = download_only.download_all(links, str(tmp_path))

    assert books[f"{fs}/ok"] == {**books[f"{fs}/ok"], "status": "done", "folder": "ok",
                                 "images": 8, "restricted": 2, "category": "FamilySearch"}
    assert books[f"{fs}/bad"]["status"] == "failed"
    assert books[f"{fs}/expired"]["status"] == "done"
    saved = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert saved["books"].keys() == set(links)

    calls = []
    monkeypatch.setattr(FamilySearch, "download_book",
                        lambda *a, **k: calls.append(a[1]) or fake_download_book(*a, **k))
    download_only.download_all(links, str(tmp_path))
    assert calls == []  # done and failed books are left alone
    download_only.download_all(links, str(tmp_path), retry_failed=True)
    assert calls == [f"{fs}/bad"]


def test_copy_book_skips_existing_and_partial(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "1.jpg").write_bytes(b"one")
    (src / "2.jpg").write_bytes(b"two")
    (src / "3.jpg.part").write_bytes(b"half")
    assert import_downloads.copy_book(str(src), str(dst)) == 2
    assert sorted(p.name for p in dst.iterdir()) == ["1.jpg", "2.jpg"]
    assert import_downloads.copy_book(str(src), str(dst)) == 0


@pytest.fixture
def app(tmp_path, monkeypatch):
    db_path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    asyncio.run(database.init_db())
    scrape_root = tmp_path / "Scraping"
    book = scrape_root / "FamilySearch" / "Chen Book"
    book.mkdir(parents=True)
    Image.new("RGB", (4, 4)).save(book / "1_00001.jpg")
    monkeypatch.setattr(main, "SCRAPE_ROOT", str(scrape_root))
    queued = []
    monkeypatch.setattr(main, "process_downloaded_source", lambda *a: queued.append(a))
    monkeypatch.setattr(main, "process_jiapu_source", lambda *a: queued.append(("scrape",) + a))
    return TestClient(main.app), db_path, str(book), queued


def test_import_creates_source_and_refuses_duplicates(app):
    client, db_path, book, queued = app
    response = client.post("/api/sources/import", json={"url": URL, "folder": book})
    assert response.status_code == 200, response.text
    source_id = response.json()["id"]
    assert queued == [(source_id, book)]
    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT url, category, title, image_dir FROM sources WHERE id = ?", (source_id,)).fetchone()
    assert row == (URL, "FamilySearch", "Chen Book", book)

    assert client.post("/api/sources/import", json={"url": URL, "folder": book}).status_code == 409


def test_import_rejects_folders_outside_scraping(app, tmp_path):
    client, *_ = app
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert client.post("/api/sources/import", json={"url": URL, "folder": str(outside)}).status_code == 400


def test_failed_imports_retry_from_their_folder(app):
    client, db_path, book, queued = app
    source_id = client.post("/api/sources/import", json={"url": URL, "folder": book}).json()["id"]
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE sources SET status = 'Failed' WHERE id = ?", (source_id,))
    queued.clear()
    assert client.post(f"/api/sources/{source_id}/retry").status_code == 200
    assert queued == [(source_id, book)]  # not a fresh FamilySearch scrape


def test_import_reuses_a_failed_scrape_of_the_same_link(app):
    client, db_path, book, queued = app
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO sources (url, category, status) VALUES (?, 'FamilySearch', 'Failed')", (URL,))
    assert client.post("/api/sources/import", json={"url": URL, "folder": book}).json()["id"] == 1
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*), MAX(image_dir) FROM sources").fetchone() == (1, book)


def test_process_downloaded_source_ocrs_the_folder_in_order(tmp_path, monkeypatch):
    import tasks
    db_path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    asyncio.run(database.init_db())
    book = tmp_path / "book"
    book.mkdir()
    for n in (10, 2, 1):
        Image.new("RGB", (4, 4)).save(book / f"1_{n:05d}.jpg")
    (book / "1_00003.jpg.part").write_bytes(b"half")

    async def fake_ocr(path, use_tongguocr=True):
        return (path[-9:], None, None, None, None, None)

    monkeypatch.setattr(tasks, "ocr_page", fake_ocr)
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO sources (url, category, status) VALUES ('u', 'FamilySearch', 'Pending')")
    asyncio.run(tasks.process_downloaded_source(1, str(book)))
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT status FROM sources").fetchone() == ("Completed",)
        assert [r[0] for r in db.execute("SELECT ocr_text FROM pages ORDER BY id")] == \
            ["00001.jpg", "00002.jpg", "00010.jpg"]
