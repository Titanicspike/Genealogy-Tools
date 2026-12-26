import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError
from PIL import Image

import reindex_hunyuan as R
from HunyuanOCR import HunyuanOCR as H

LONG = "字" * 200


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "LOG_PATH", str(tmp_path / "log" / "redo.jsonl"))
    monkeypatch.setattr(R.ocr_engines, "ensure_running", lambda name: None)
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    db = sqlite3.connect(tmp_path / "test.db")
    db.execute("CREATE TABLE pages (id INTEGER PRIMARY KEY, image_path TEXT, ocr_text TEXT, paddleocr_text TEXT)")
    for n, (old, paddle) in enumerate([("短", LONG), (None, LONG), ("短", "空"), (LONG, LONG), ("短", LONG), ("短文", LONG)], 1):
        image = tmp_path / f"{n}.jpg"
        image.write_bytes(b"x")
        db.execute("INSERT INTO pages VALUES (?, ?, ?, ?)", (n, str(image), old, paddle))
    db.commit()
    yield db
    db.close()


def texts(db):
    return dict(db.execute("SELECT id, ocr_text FROM pages"))


def test_replaces_only_better_text_and_resumes(db, monkeypatch):
    results = {"1": ("新" * 50, False), "2": ("新" * 40, False), "5": ("新" * 90, True), "6": ("", False)}
    monkeypatch.setattr(R.HunyuanOCR, "extract", lambda path: results[R.os.path.basename(path)[0]])
    pending = R.find_pages(db)
    assert [row[0] for row in pending] == [1, 2, 5, 6]

    assert R.run(db, pending, 2) == {"replaced": 2, "kept": 2, "failed": 0}
    assert texts(db) == {1: "新" * 50, 2: "新" * 40, 3: "短", 4: LONG, 5: "短", 6: "短文"}
    assert R.find_pages(db) == []

    # A run killed halfway through a log line loses only that line.
    with open(R.LOG_PATH, "a", encoding="utf-8") as f:
        f.write('\n{"page_id": 9')
    assert R.find_pages(db) == []


def test_failed_page_is_retried_next_time(db, monkeypatch):
    def extract(path):
        raise ValueError("bad page")
    monkeypatch.setattr(R.HunyuanOCR, "extract", extract)
    assert R.run(db, R.find_pages(db), 2)["failed"] == 4
    assert len(R.find_pages(db)) == 4


def test_stops_when_server_is_down(db, monkeypatch):
    def extract(path):
        raise APIConnectionError(request=httpx.Request("POST", "http://x"))
    monkeypatch.setattr(R.HunyuanOCR, "extract", extract)
    assert R.run(db, R.find_pages(db), 1) == {"replaced": 0, "kept": 0, "failed": 0}
    assert len(R.find_pages(db)) == 4


def test_page_changed_meanwhile_is_left_alone(db):
    page_id, path, old = R.find_pages(db)[0]
    db.execute("UPDATE pages SET ocr_text = '別' WHERE id = ?", (page_id,))
    assert R.save(db, page_id, path, old, LONG, False).startswith("skipped")
    assert texts(db)[page_id] == "別"


@pytest.mark.parametrize("replies, expected, penalties", [
    ([("好", "stop")], ("好", False), [1.0]),
    ([("一", "length"), ("二", "stop")], ("二", False), [1.0, 1.05]),
    ([("一", "length"), ("二", "length")], ("一", True), [1.0, 1.05]),
])
def test_client_retries_at_output_limit(tmp_path, monkeypatch, replies, expected, penalties):
    sent, replies = [], iter(replies)

    def create(**kwargs):
        sent.append(kwargs["extra_body"]["repetition_penalty"])
        text, finish = next(replies)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)])

    monkeypatch.setattr(H, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    monkeypatch.setattr(H.ocr_engines, "in_use", lambda name: __import__("contextlib").nullcontext())
    monkeypatch.setattr(H, "print", lambda *a: None, raising=False)
    Image.new("RGB", (100, 50)).save(tmp_path / "p.jpg")
    assert H.extract(str(tmp_path / "p.jpg")) == expected
    assert sent == penalties
