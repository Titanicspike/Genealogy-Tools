import asyncio
import io
import sqlite3
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import database
import main


@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(main, "UPLOAD_DIR", str(tmp_path / "uploads"))
    asyncio.run(database.init_db())
    images = []
    for n in range(3):
        image = tmp_path / f"scan{n}.jpg"
        Image.new("RGB", (40, 20)).save(image)
        images.append(image)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO sources(url, title, category) VALUES ('u', '陳氏 族譜', 'Upload')")
        db.execute("INSERT INTO sources(url, category) VALUES ('u2', 'Upload')")
        db.executemany("INSERT INTO pages(source_id, image_path, ocr_text) VALUES (1, ?, 'old')",
                       [(str(i),) for i in images])
    return path, images


def test_download_selected_pages(book):
    client = TestClient(main.app)
    response = client.post("/api/sources/1/pages/download", data={"page_ids": [1, 3]})
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert names == ["page-001.jpg", "page-003.jpg"]
    assert client.post("/api/sources/2/pages/download", data={"page_ids": [1]}).status_code == 404


def test_rotate_selected_pages(book, monkeypatch):
    path, images = book
    async def fake_ocr(image_path):
        return ("new", "t", None, "p", "6", "{}")
    monkeypatch.setattr(main, "ocr_page", fake_ocr)
    client = TestClient(main.app)
    url = lambda n: main.get_image_url(str(images[n]))
    response = client.post("/api/sources/1/pages/rotate", json={
        "direction": "right",
        "pages": [{"id": 1, "image_url": url(0)}, {"id": 2, "image_url": "stale"}],
    })
    result = response.json()
    assert [r["id"] for r in result["rotated"]] == [1]
    assert [f["id"] for f in result["failed"]] == [2]
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT image_path, ocr_text FROM pages ORDER BY id").fetchall()
    with Image.open(rows[0][0]) as rotated:
        assert rotated.size == (20, 40)
    # OCR ran in the background after the response.
    assert [r[1] for r in rows] == ["new", "old", "old"]
