import asyncio
import os
import sqlite3

import pytest

import database
import tasks
from Scraping import mofang

FAMILY = "5d68c5b630b4687023eb5efe"
BOOKS = [f"{n}b3fd0b1-2507-45c5-afdc-7ba70f3f4431" for n in range(3)]


@pytest.mark.parametrize("url, expected", [
    (f"https://www.23mofang.com/ancestry/family/{FAMILY}", (FAMILY, None)),
    (f"https://www.23mofang.com/ancestry/family/{FAMILY}?from=search", (FAMILY, None)),
    (f"https://www.23mofang.com/ancestry/genealogy-images?initialSlide=1&relateId={BOOKS[0]}", (None, BOOKS[0])),
    (mofang.book_url(BOOKS[0], FAMILY), (FAMILY, BOOKS[0])),
])
def test_parse_link(url, expected):
    assert mofang.parse_link(url) == expected


def test_parse_link_rejects_other_pages():
    with pytest.raises(ValueError, match="family or book link"):
        mofang.parse_link("https://www.23mofang.com/ancestry/library-family/search?type=genealogy&keywords=x")


def test_same_named_books_get_their_own_folders():
    family = {"title": "台湾南投刘氏"}
    names = {mofang.folder_name(book, "劉氏族譜 : 1冊(95頁), 1982", family) for book in BOOKS}
    assert len(names) == 3
    assert "劉氏族譜 - 1冊(95頁), 1982 - 台湾南投刘氏 [0b3fd0b1]" in names


class FakePage:
    """A book of `count` pages whose image links stop working when `expired` holds them."""

    def __init__(self, count):
        self.count, self.batches, self.expired = count, [], set()
        self.request = self

    def batch(self, page, book_id, batch):
        self.batches.append(batch)
        start = batch * mofang.BATCH_SIZE
        return {"count": self.count, "list": [
            {"fileUrl": f"{n}#{len(self.batches)}", "name": "Book", "type": "image"}
            for n in range(start + 1, min(start + mofang.BATCH_SIZE, self.count) + 1)
        ]}

    def get(self, url, timeout):
        class Response:
            ok = url not in self.expired
            status = 200 if ok else 403
            def body(self):
                return url.split("#")[0].encode()
        return Response()


def test_download_book(tmp_path, monkeypatch):
    page = FakePage(23)
    page.expired = {"12#2"}
    monkeypatch.setattr(mofang, "get_batch", page.batch)
    monkeypatch.setattr(mofang.time, "sleep", lambda seconds: None)
    saved, totals = [], []
    directory = mofang.download_book(page, BOOKS[0], None, str(tmp_path), saved.append, totals.append)

    assert totals == [23]
    assert [os.path.basename(path) for path in saved] == [f"{n:05d}.jpg" for n in range(1, 24)]
    assert [open(path).read() for path in saved] == [str(n) for n in range(1, 24)]
    assert page.batches == [0, 1, 1, 2]  # batch 1 again, for a fresh link to page 12
    assert len(os.listdir(directory)) == 23


def test_family_becomes_one_source_per_book(tmp_path, monkeypatch):
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    asyncio.run(database.init_db())
    links = [mofang.book_url(book, FAMILY) for book in BOOKS]
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO topics(name) VALUES ('Liu')")
        db.execute("INSERT INTO sources(url, category, topic_id) VALUES ('family', '23mofang', 1)")
        db.execute("INSERT INTO sources(url, category, status) VALUES (?, '23mofang', 'Completed')", (links[1],))

    scraped = []

    def fake_main(urls, on_image, on_total, on_details, on_books):
        scraped.append(urls[0])
        if urls[0] == "family":
            on_books(links)
        on_details("堂號：彭城堂")
        directory = tmp_path / f"book{len(scraped)}"
        directory.mkdir()
        return [str(directory)]

    monkeypatch.setattr(mofang, "main", fake_main)
    monkeypatch.setattr(tasks, "_site_slots", {})

    async def run():
        await tasks.process_jiapu_source(1, "family", "23mofang")
        await asyncio.gather(*tasks._extra_jobs)

    asyncio.run(run())
    assert scraped == ["family", links[2]]  # links[1] is already in the library
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT url, status, topic_id, details FROM sources ORDER BY id").fetchall()
    assert rows == [
        (links[0], "Completed", 1, "堂號：彭城堂"),
        (links[1], "Completed", None, None),
        (links[2], "Completed", 1, "堂號：彭城堂"),
    ]
