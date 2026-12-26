"""Scraping one book must not wait for the OCR of the book before it."""
import asyncio
import sqlite3

import pytest

import database
import tasks


@pytest.fixture
def library(tmp_path, monkeypatch):
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(tasks, "_site_slots", {})
    monkeypatch.setattr(tasks, "_ocr_slots", {})
    monkeypatch.setattr(tasks, "MAX_CONCURRENT_SOURCES_PER_SITE", 1)
    asyncio.run(database.init_db())
    with sqlite3.connect(path) as db:
        for n in (1, 2, 3):
            db.execute("INSERT INTO sources(url, category) VALUES (?, 'NLC')", (f"book{n}",))

    def status(source_id):
        with sqlite3.connect(path) as db:
            return db.execute("SELECT status FROM sources WHERE id = ?", (source_id,)).fetchone()[0]

    return status


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def fake_scraper(tmp_path, events, fail=()):
    def scrape(category, url, on_image, *callbacks):
        events.append(f"scrape {url}")
        directory = tmp_path / url
        directory.mkdir()
        image = directory / "1.jpg"
        image.write_bytes(b"")
        on_image(str(image))
        if url in fail:
            raise RuntimeError("site down")
        events.append(f"scraped {url}")
        return str(directory)

    return scrape


def fake_ocr(events, finish):
    async def ocr_pages(source_id, incoming):
        events.append(f"ocr {source_id}")
        while await incoming.get() is not None:
            pass
        await finish.wait()
        events.append(f"read {source_id}")

    return ocr_pages


def test_next_book_scrapes_while_the_last_is_read(library, tmp_path, monkeypatch):
    events = []

    async def run():
        finish = asyncio.Event()
        monkeypatch.setattr(tasks, "run_scraper_sync", fake_scraper(tmp_path, events))
        monkeypatch.setattr(tasks, "ocr_pages", fake_ocr(events, finish))
        jobs = [asyncio.create_task(tasks.process_jiapu_source(n, f"book{n}", "NLC")) for n in (1, 2, 3)]
        await until(lambda: library(3) == "Waiting for OCR")
        # Every book is downloaded, one after another, with only the first being read.
        assert [e for e in events if e.startswith("scrape")] == [
            "scrape book1", "scraped book1", "scrape book2", "scraped book2", "scrape book3", "scraped book3",
        ]
        assert [e for e in events if e.startswith("ocr")] == ["ocr 1"]
        assert [library(n) for n in (1, 2, 3)] == ["Running OCR", "Waiting for OCR", "Waiting for OCR"]
        finish.set()
        await asyncio.gather(*jobs)

    asyncio.run(run())
    assert [e for e in events if e.startswith(("ocr", "read"))] == [
        "ocr 1", "read 1", "ocr 2", "read 2", "ocr 3", "read 3",
    ]
    assert [library(n) for n in (1, 2, 3)] == ["Completed"] * 3
    assert not tasks.progress


def test_failed_scrape_gives_up_both_turns(library, tmp_path, monkeypatch):
    events = []

    async def run():
        finish = asyncio.Event()
        monkeypatch.setattr(tasks, "run_scraper_sync", fake_scraper(tmp_path, events, fail={"book2"}))
        monkeypatch.setattr(tasks, "ocr_pages", fake_ocr(events, finish))
        jobs = [asyncio.create_task(tasks.process_jiapu_source(n, f"book{n}", "NLC")) for n in (1, 2, 3)]
        await until(lambda: library(3) == "Waiting for OCR")
        assert library(2) == "Failed"
        finish.set()
        await asyncio.gather(*jobs)

    asyncio.run(run())
    assert "ocr 2" not in events
    assert [library(n) for n in (1, 2, 3)] == ["Completed", "Failed", "Completed"]
