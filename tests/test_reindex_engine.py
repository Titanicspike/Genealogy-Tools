import json
import sqlite3
import sys
import types

import pytest
import requests

import ocr_engines
import reindex_all
import reindex_engine as R
import reindex_hunyuan as H

LONG = "字" * 200


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(R.ocr_engines, "ensure_running", lambda name: None)
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    monkeypatch.setattr(H, "LOG_PATH", str(tmp_path / "log" / "redo.jsonl"))
    path = tmp_path / "test.db"
    monkeypatch.setattr(reindex_all, "DB_PATH", str(path))
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE sources (id INTEGER PRIMARY KEY, category TEXT);
        INSERT INTO sources VALUES (1, 'Upload'), (2, 'HanjiNews');
        CREATE TABLE pages (id INTEGER PRIMARY KEY, source_id INTEGER, image_path TEXT, ocr_text TEXT,
            tongguocr_text TEXT, tongguocr_layout TEXT, paddleocr_text TEXT,
            ppocr_text TEXT, ppocr_layout TEXT, glosstrace_text TEXT);
    """)
    for n in range(1, 6):
        image = tmp_path / f"{n}.jpg"
        image.write_bytes(b"x")
        db.execute("INSERT INTO pages (id, source_id, image_path, ocr_text) VALUES (?, ?, ?, ?)",
                   (n, 2 if n == 5 else 1, str(image), LONG))
    db.commit()
    yield db
    db.close()


def reader(monkeypatch, engine, read):
    monkeypatch.setitem(R.ENGINES, engine, (*R.ENGINES[engine][:3], read, R.ENGINES[engine][4]))


def test_fills_empty_pages_and_retries_failures(db, monkeypatch):
    def read(path):
        if path.endswith("2.jpg"):
            raise ValueError("bad page")
        return ("" if path.endswith("3.jpg") else "陳"), "{}"
    reader(monkeypatch, "ppocr", read)
    pending = R.find_pages(db, "ppocr_text")
    assert [row[0] for row in pending] == [1, 2, 3, 4]  # not the newspaper page
    assert R.run(db, "ppocr", pending, 2) == {"read": 3, "failed": 1}
    # A page with no text counts as read; the failed one is tried again.
    assert [row[0] for row in R.find_pages(db, "ppocr_text")] == [2]
    assert db.execute("SELECT ppocr_text, ppocr_layout, glosstrace_text FROM pages WHERE id = 1").fetchone() == ("陳", "{}", None)


def test_page_rotated_meanwhile_is_left_for_next_time(db, monkeypatch):
    reader(monkeypatch, "glosstrace", lambda path: ("陳",))
    pending = R.find_pages(db, "glosstrace_text")
    db.execute("UPDATE pages SET image_path = 'new.png' WHERE id = 1")
    R.run(db, "glosstrace", pending, 1)
    assert [row[0] for row in R.find_pages(db, "glosstrace_text")] == [1]


def test_stops_when_server_is_down(db, monkeypatch):
    def read(path):
        raise requests.ConnectionError("gone")
    reader(monkeypatch, "glosstrace", read)
    assert R.run(db, "glosstrace", R.find_pages(db, "glosstrace_text"), 1) == {"read": 0, "failed": 0}


@pytest.mark.parametrize("old, new, stuck, kept", [
    (LONG, "陳", False, False),  # shorter is fine: the old settings invented text
    (LONG, "陳" * 300, True, True),
    ("短", "陳" * 300, True, False),
    (LONG, " ", False, True),
    (None, "陳", False, False),
])
def test_hunyuan_all_keeps_old_text_only_when_new_is_unusable(db, old, new, stuck, kept):
    db.execute("UPDATE pages SET ocr_text = ? WHERE id = 1", (old,))
    page_id, path, before = H.find_pages(db, every=True)[0]
    result = H.save(db, page_id, path, before, new, stuck, every=True)
    assert result.startswith("kept old") == kept
    assert db.execute("SELECT ocr_text FROM pages WHERE id = 1").fetchone()[0] == (old if kept else new)
    assert [row[0] for row in H.find_pages(db, every=True)] == [2, 3, 4]


def test_remaining_counts(db):
    db.execute("UPDATE pages SET ppocr_text = '陳', tongguocr_text = '陳' WHERE id < 3")
    db.commit()
    assert reindex_all.remaining() == {"ppocr": 2, "hunyuan": 4, "glosstrace": 4, "tongguocr": 4}


def test_waits_until_gpu_is_free_twice(monkeypatch):
    used, waits = iter([9000, 100, 5000, 100, 100]), []
    monkeypatch.setattr(reindex_all, "gpu_used_mb", lambda: next(used))
    monkeypatch.setattr(reindex_all.time, "sleep", waits.append)
    reindex_all.wait_for_gpu()
    assert waits == [300, 60, 300, 60]


def test_client_collapses_loops_and_reports_errors(tmp_path, monkeypatch):
    image = tmp_path / "p.jpg"
    image.write_bytes(b"image")
    engine = types.SimpleNamespace(url="http://x")
    monkeypatch.setitem(ocr_engines.ENGINES, "ppocr", engine)
    monkeypatch.setattr(ocr_engines, "in_use", lambda name: __import__("contextlib").nullcontext())
    reply = types.SimpleNamespace(status_code=200, text="", json=lambda: {"text": "陳" + "一二" * 100, "lines": []})
    monkeypatch.setattr(ocr_engines.requests, "post", lambda url, data, timeout: reply)
    text, layout = R.PPOCRv6.recognize(str(image))
    assert text == "陳一二" and json.loads(layout) == {"lines": []}
    reply.status_code = 500
    with pytest.raises(RuntimeError, match="500"):
        R.PPOCRv6.recognize(str(image))


def test_columns_read_right_to_left(monkeypatch):
    monkeypatch.syspath_prepend(str(ocr_engines.ROOT / "PPOCRv6"))
    monkeypatch.delitem(sys.modules, "reader", raising=False)
    pytest.importorskip("numpy")
    import reader as ppocr_reader
    boxes = {"c": (10, 0, 30, 90), "b": (52, 50, 70, 90), "a": (50, 0, 72, 45)}
    lines = [{"bbox": box, "text": text} for text, box in boxes.items()]
    assert "".join(line["text"] for line in ppocr_reader.reading_order(lines)) == "abc"
