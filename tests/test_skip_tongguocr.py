import asyncio

import pytest

import tasks


@pytest.fixture
def calls(monkeypatch):
    seen = {"started": None, "tongguocr": 0}

    def tongguocr(path):
        seen["tongguocr"] += 1
        return "tg", "{}"

    monkeypatch.setattr(tasks.ocr_engines, "ensure_all", lambda names: seen.update(started=set(names)))
    monkeypatch.setattr(tasks, "extractText", lambda path: "hy")
    monkeypatch.setattr(tasks.TongGuOCR, "recognize", tongguocr)
    monkeypatch.setattr(tasks.PaddleOCRVL, "recognize", lambda path: "pd")
    monkeypatch.setattr(tasks.PPOCRv6, "recognize", lambda path: ("v6", "{}"))
    return seen


def test_all_engines_by_default(calls):
    assert asyncio.run(tasks.ocr_page("1.jpg")) == ("hy", "tg", "{}", "pd", "v6", "{}")
    assert calls["started"] == {"hunyuan", "paddleocr", "tongguocr", "ppocr"}


def test_skipped_engine_is_neither_started_nor_called(calls):
    assert asyncio.run(tasks.ocr_page("1.jpg", use_tongguocr=False)) == ("hy", None, None, "pd", "v6", "{}")
    assert calls == {"started": {"hunyuan", "paddleocr", "ppocr"}, "tongguocr": 0}


@pytest.mark.parametrize("skip", [True, False])
def test_setting_applies_to_books(calls, monkeypatch, skip):
    saved = []

    async def save_page(source_id, path, results):
        saved.append(results)

    monkeypatch.setattr(tasks, "SKIP_TONGGUOCR", skip)
    monkeypatch.setattr(tasks, "is_image_file", lambda path: True)
    monkeypatch.setattr(tasks, "save_page", save_page)
    asyncio.run(tasks.ocr_pages(1, ["1.jpg", "2.jpg"]))
    assert len(saved) == 2
    assert calls["tongguocr"] == (0 if skip else 2)
