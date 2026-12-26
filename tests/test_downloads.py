"""The download-only runner behind the Downloads tab and download_only.py."""

import json
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

import downloads
import import_downloads
import main
from Scraping import batch

TH = "https://onlinearchives.th.gov.tw"
NLC = "http://read.nlc.cn/OutOpenBook/OpenObjectBook?aid=512&bid="


def test_parse_links():
    text = f"\ufeff# list\n{TH}/0040737007010003\n0040737007010004  # a bare 典藏號\n\nread.nlc.cn/x\n{TH}/0040737007010003\n"
    assert downloads.parse_links(text) == [
        f"{TH}/0040737007010003", f"{TH}/0040737007010004", "https://read.nlc.cn/x"]


class FakeSession(batch.SiteSession):
    """Records how often each site's session opens, and what it downloads."""
    opened = []
    fail_open = set()
    block = None  # an Event a download waits on

    def open(self):
        category = self.category
        if category in self.fail_open:
            raise RuntimeError("no browser")
        self.opened.append(category)

    def download(self, url, on_image=None, on_total=None, on_details=None):
        if url.endswith("bad"):
            raise RuntimeError("no such book")
        on_total(2)
        for n in range(2):
            if self.block:
                self.block.wait(5)
            on_image(f"{n}.jpg")
        name = url.rsplit("/", 1)[-1].rsplit("=", 1)[-1]
        directory = os.path.join(self.out_dir, name)
        os.makedirs(directory, exist_ok=True)
        if url.endswith("family"):
            other = directory + "-2"
            os.makedirs(other, exist_ok=True)
            return [dict(url=url + "/1", directory=directory, images=2, restricted=0),
                    dict(url=url + "/2", directory=other, images=3, restricted=0)]
        return [dict(url=url, directory=directory, images=2, restricted=0)]


@pytest.fixture(autouse=True)
def no_proxies(monkeypatch):
    monkeypatch.delenv("DOWNLOAD_PROXIES", raising=False)
    monkeypatch.delenv("DOWNLOAD_PROXIES_ONLY", raising=False)


@pytest.fixture
def sites(monkeypatch):
    FakeSession.opened = []
    FakeSession.fail_open = set()
    FakeSession.block = None

    def fake_open(category, out_dir, center=False, proxy=None):
        session = FakeSession(out_dir, center, proxy)
        session.category = category
        return session

    monkeypatch.setattr(downloads, "open_session", fake_open)
    return FakeSession


def test_one_session_per_site_and_a_manifest(tmp_path, sites):
    links = [f"{TH}/0040737007010003", f"{NLC}1", f"{TH}/0040737007010004", f"{NLC}bad",
             "https://example.com/book", "https://www.23mofang.com/ancestry/family"]
    updates = []
    books = downloads.download_all(links, str(tmp_path), on_update=lambda url, entry: updates.append(entry["status"]))

    assert sorted(sites.opened) == ["23mofang", "NLC", "TaiwanHistorica"]
    assert books[f"{TH}/0040737007010003"] | {} == {
        **books[f"{TH}/0040737007010003"], "status": "done", "category": "TaiwanHistorica",
        "folder": "0040737007010003", "images": 2, "downloaded": 2, "total": 2}
    assert books[f"{NLC}bad"]["status"] == "failed" and "no such book" in books[f"{NLC}bad"]["error"]
    assert books["https://example.com/book"]["status"] == "failed"
    family = books["https://www.23mofang.com/ancestry/family"]
    assert family["images"] == 5
    assert [part["url"] for part in family["parts"]] == [
        "https://www.23mofang.com/ancestry/family/1", "https://www.23mofang.com/ancestry/family/2"]
    assert "downloading" in updates

    saved = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["books"]
    assert saved.keys() == set(links)

    sites.opened.clear()
    downloads.download_all(links, str(tmp_path))
    assert sites.opened == []  # every link is done or failed, so no site opens


def test_a_site_that_wont_open_fails_only_its_links(tmp_path, sites):
    sites.fail_open = {"NLC"}
    books = downloads.download_all([f"{NLC}1", f"{TH}/0040737007010003"], str(tmp_path))
    assert books[f"{NLC}1"]["status"] == "failed"
    assert "NLC: RuntimeError: no browser" in books[f"{NLC}1"]["error"]
    assert books[f"{TH}/0040737007010003"]["status"] == "done"


def test_stopping_marks_the_rest_stopped(tmp_path, sites):
    sites.block = threading.Event()
    stop = threading.Event()
    links = [f"{TH}/0040737007010003", f"{TH}/0040737007010004"]
    run = threading.Thread(target=downloads.download_all, args=(links, str(tmp_path)), kwargs=dict(stop=stop))
    run.start()
    time.sleep(0.2)
    stop.set()
    sites.block.set()
    run.join(5)
    books = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["books"]
    assert [books[url]["status"] for url in links] == ["stopped", "stopped"]
    # Stopped links aren't failures: running the list again picks them up.
    sites.block = None
    assert downloads.download_all(links, str(tmp_path))[links[1]]["status"] == "done"


def test_import_takes_each_part_and_each_sites_folder(tmp_path):
    books = {
        f"{TH}/1": {"status": "done", "category": "TaiwanHistorica", "folder": "a"},
        "https://www.23mofang.com/ancestry/family": {
            "status": "done", "category": "23mofang", "folder": "b",
            "parts": [{"url": "https://m/1", "folder": "b"}, {"url": "https://m/2", "folder": "c"}]},
        f"{TH}/2": {"status": "failed"},
    }
    parts = [(url, book.get("folder"), book.get("category"))
             for url, book in import_downloads.books_to_import(books)]
    assert parts == [(f"{TH}/1", "a", "TaiwanHistorica"), ("https://m/1", "b", "23mofang"),
                     ("https://m/2", "c", "23mofang"), (f"{TH}/2", None, None)]
    assert import_downloads.is_inside(str(tmp_path / "x" / "y"), str(tmp_path / "x"))
    assert not import_downloads.is_inside(str(tmp_path / "xy"), str(tmp_path / "x"))


def test_downloads_api(tmp_path, sites):
    client = TestClient(main.app)
    assert client.get("/downloads").status_code == 200
    assert client.post("/api/downloads", json={"links": "  \n# none\n"}).status_code == 400
    assert client.post("/api/downloads", json={"links": "0040737007010003", "folder": "relative"}).status_code == 400

    folder = str(tmp_path / "new folder")
    response = client.post("/api/downloads", json={"links": "0040737007010003\n", "folder": folder})
    assert response.status_code == 200, response.text
    job = downloads.jobs[response.json()["id"]]
    job.thread.join(5)
    listed = next(j for j in client.get("/api/downloads").json() if j["id"] == job.id)
    assert listed["running"] is False and listed["counts"] == {"done": 1}
    assert listed["entries"][0]["folder"] == "0040737007010003"
    assert os.path.isfile(os.path.join(folder, "manifest.json"))
    assert client.post("/api/downloads/nope/stop").status_code == 404


def test_taiwan_historica_shares_one_visit(tmp_path, monkeypatch):
    from Scraping import taiwan_historica as th
    from tests.test_taiwan_historica import FakeSession as FakeArchive

    class Archive(FakeArchive):
        pass

    Archive.opened = Archive.downloads = 0
    monkeypatch.setattr(th, "Session", Archive)
    with batch.open_session("TaiwanHistorica", str(tmp_path)) as session:
        for n in range(3):
            # The fake archive has one record, so download it into three folders.
            session.out_dir = str(tmp_path / str(n))
            session.download(f"{TH}/0040737007010003")
    assert (Archive.opened, Archive.downloads) == (1, 3)


def test_proxies_download_in_parallel(sites, monkeypatch, tmp_path):
    """Per-IP-limited sites open one session per proxy; others stay on one session."""
    monkeypatch.setenv("DOWNLOAD_PROXIES", "http://p1:1, http://p2:2")
    routes = []
    real_open = downloads.open_session

    def tracking(category, out_dir, center=False, proxy=None):
        routes.append((category, proxy))
        return real_open(category, out_dir, center, proxy)

    monkeypatch.setattr(downloads, "open_session", tracking)
    links = [f"{TH}/00407370070100{n:02d}" for n in range(6)]
    books = downloads.download_all(links, str(tmp_path / "a"), proxies_only=True)
    assert sorted(routes) == [("TaiwanHistorica", "http://p1:1"), ("TaiwanHistorica", "http://p2:2")]
    assert all(books[url]["status"] == "done" for url in links)
    assert {books[url]["via"] for url in links} <= {"via http://p1:1", "via http://p2:2"}

    routes.clear()
    downloads.download_all(links[:1] + ["https://www.familysearch.org/ark:/61903/3:1:x"],
                           str(tmp_path / "b"))
    assert sorted(routes, key=str) == [("FamilySearch", None), ("TaiwanHistorica", "http://p1:1"),
                              ("TaiwanHistorica", "http://p2:2"), ("TaiwanHistorica", None)]


def test_proxies_only_without_proxies_fails(sites, tmp_path):
    books = downloads.download_all([f"{TH}/0040737007010003"], str(tmp_path), proxies_only=True)
    assert "DOWNLOAD_PROXIES" in books[f"{TH}/0040737007010003"]["error"]


def test_bare_item_numbers_are_archive_links():
    assert downloads.parse_links("006-090027-007\n001-03181") == [f"{TH}/006-090027-007", f"{TH}/001-03181"]
    assert downloads.parse_links("00001528005X002\n00005866012x0001\n00002556b01") == [
        f"{TH}/00001528005X002", f"{TH}/00005866012x0001", f"{TH}/00002556b01"]


def test_a_busy_manifest_is_saved_once_free(tmp_path, monkeypatch):
    """An editor reading the manifest makes os.replace fail for a moment."""
    monkeypatch.setattr(downloads, "SAVE_RETRY_WAITS_S", (0, 0, 0))
    real_replace, busy = os.replace, [2]

    def replace(src, dst):
        if busy[0]:
            busy[0] -= 1
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(downloads.os, "replace", replace)
    downloads.save_manifest(str(tmp_path / "manifest.json"), {"books": {"a": {}}})
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == {"books": {"a": {}}}


def test_a_manifest_that_cant_be_saved_doesnt_stop_downloads(tmp_path, sites, monkeypatch):
    monkeypatch.setattr(downloads, "SAVE_RETRY_WAITS_S", ())
    real_replace, blocked = os.replace, [True]

    def replace(src, dst):
        if blocked[0] and dst.endswith("manifest.json"):
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(downloads.os, "replace", replace)
    run = downloads.Run(str(tmp_path))
    real_update = run.update

    def update(url, save=True, **changes):
        real_update(url, save, **changes)
        if changes.get("status") == "done":
            blocked[0] = False  # the editor lets go after the first book

    run.update = update
    links = [f"{TH}/0040737007010003", f"{TH}/0040737007010004"]
    books = run.download(links)
    assert [books[url]["status"] for url in links] == ["done", "done"]
    saved = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["books"]
    assert [saved[url]["status"] for url in links] == ["done", "done"]
