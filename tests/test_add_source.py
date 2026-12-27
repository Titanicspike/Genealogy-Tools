"""add_source: one book or a range of a FamilySearch film, and books saved while the web app is off."""
import asyncio
import json
import socket
import sqlite3
import threading
import time

import pytest
import requests
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from urllib3.exceptions import MaxRetryError, NewConnectionError

import database
import library
import main
import mcp_server as server
import tasks
from Scraping import FamilySearch

FILM = "https://www.familysearch.org/ark:/61903/3:1:IMG4?i=3"
BOOK = "https://www.familysearch.org/ark:/61903/3:1:IMG4?view=explore&groupId=G2"


# --- which images of a film are downloaded, and what they are called ---

def book(group_id="G2", item=2):
    """A groupId link's group as the viewer returns it: the book alone, and its film's books."""
    books = {"G1": ["a", "b", "c"], "G2": ["d", "e"], "G3": ["f"]}
    return {
        "id": group_id, "imageApids": books[group_id], "childGroups": [], "imageGroupNumber": "007920654",
        "naturalGroupId": f"007920654_{item:03d}_{group_id}", "parentGroupId": "P",
        "siblingIdsWithChildren": [{"parentId": k, "childIds": v} for k, v in books.items()],
    }


def whole_film():
    return {"imageApids": list("abcdef"), "imageGroupNumber": "007920654", "title": "賴氏族譜", "filmBooks": 3}


class FakePage:
    url = BOOK

    def locator(self, _):
        return self

    def inner_text(self):
        return "賴氏族譜"


@pytest.fixture
def download(tmp_path, monkeypatch):
    def run(group, **image_range):
        saved = []
        monkeypatch.setattr(FamilySearch, "open_image_group", lambda page, url: group)
        monkeypatch.setattr(FamilySearch, "download_image",
                            lambda page, apid, path: saved.append((apid, path.replace("\\", "/").split("/")[-1])))
        folder, total, _ = FamilySearch.download_book(FakePage(), BOOK, str(tmp_path), **image_range)
        assert total == len(saved)
        return folder.replace("\\", "/").split("/")[-1], saved
    return run


def test_book_keeps_its_film_numbers(download):
    folder, saved = download(book())
    assert saved == [("d", "007920654_00004.jpg"), ("e", "007920654_00005.jpg")]
    assert folder == "賴氏族譜 (film 007920654, group G2)"


def test_book_of_unknown_place_is_numbered_from_one_in_its_own_folder(download):
    # Item 3 on the film but second in the list, so a book before it is missing.
    folder, saved = download(book(item=3))
    assert [name for _, name in saved] == ["007920654_00001.jpg", "007920654_00002.jpg"]
    assert "group G2" in folder
    with pytest.raises(RuntimeError, match="Can't tell where"):
        download(book(item=3), first_image=1)


def test_book_filmed_alone_keeps_its_plain_folder_name(download):
    alone = {"id": "G2", "imageApids": ["d", "e"], "childGroups": [], "imageGroupNumber": "100931949"}
    folder, saved = download(alone)
    assert folder == "賴氏族譜"
    assert [name for _, name in saved] == ["100931949_00001.jpg", "100931949_00002.jpg"]


def test_book_picked_from_a_whole_film_group(download):
    children = [{"id": "G1", "imageApids": ["a", "b", "c"]}, {"id": "G2", "imageApids": ["d", "e"]}]
    folder, saved = download({"id": "P", "imageApids": list("abcde"), "childGroups": children, "imageGroupNumber": "1"})
    assert [name for _, name in saved] == ["1_00004.jpg", "1_00005.jpg"]
    assert folder.endswith("(film 1, group G2)")


@pytest.mark.parametrize("image_range, apids, tag", [
    (dict(), "abcdef", "(film 007920654)"),
    (dict(first_image=2, last_image=4), "bcd", "(film 007920654, images 2-4)"),
    (dict(first_image=5), "ef", "(film 007920654, images 5-6)"),
    (dict(last_image=1), "a", "(film 007920654, images 1-1)"),
])
def test_film_ranges(download, image_range, apids, tag):
    folder, saved = download(whole_film(), **image_range)
    assert "".join(apid for apid, _ in saved) == apids
    assert folder.endswith(tag)


def test_range_past_the_end_of_the_film(download):
    with pytest.raises(ValueError, match="which has 6 images"):
        download(whole_film(), first_image=5, last_image=7)


# --- the web app and the MCP tool ---

@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "books.db"
    monkeypatch.setattr(database, "DB_PATH", path)
    monkeypatch.setattr(library, "DB_PATH", path)
    monkeypatch.setattr(main, "SAVED_REQUESTS_DELAY_S", 0)
    monkeypatch.setattr(main.ocr_engines, "start_idle_monitor", lambda: None)
    asyncio.run(database.init_db())

    def query(sql, *args):
        with sqlite3.connect(path) as connection:
            rows = connection.execute(sql, args).fetchall()
        connection.close()
        return rows
    query("INSERT INTO topics(name) VALUES ('Lai')")
    return query


@pytest.fixture
def jobs(monkeypatch):
    started = []

    async def job(*args):
        started.append(args)
    monkeypatch.setattr(main, "process_jiapu_source", job)
    monkeypatch.setattr(tasks, "process_jiapu_source", job)
    return started


@pytest.fixture
def app_off(monkeypatch):
    """No web app. Raises what requests does for a refused connection, which on Windows takes 2 s."""
    def refuse(*args, **kwargs):
        raise requests.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused")))
    monkeypatch.setattr(server.requests, "request", refuse)


def test_saves_when_nothing_listens_on_the_port(db, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(server, "APP_URL", f"http://127.0.0.1:{port}")
    assert add(FILM)["status"] == "Saved"
    assert len(db("SELECT * FROM saved_requests")) == 1


def add(*args, **kwargs):
    return asyncio.run(server.add_source(*args, **kwargs))


def run_app(jobs, count):
    """Start the web app, wait for its saved books to be queued, and stop it."""
    with TestClient(main.app):
        deadline = time.monotonic() + 10
        while len(jobs) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.3)  # let the requests be deleted, and any wrong extra job show up


BAD = [
    (dict(url="https://example.com/x"), "Unsupported"),
    (dict(url=FILM, first_image=0), "first_image must be 1 or more"),
    (dict(url=FILM, last_image=-1), "last_image must be 1 or more"),
    (dict(url=FILM, first_image=9, last_image=3), "comes before"),
    (dict(url=BOOK, first_image=1, last_image=3), "groupId"),
    (dict(url="https://www.ztzupu.com/book/1", first_image=1), "only work with FamilySearch"),
]


@pytest.mark.parametrize("request_, message", BAD)
def test_bad_requests_are_refused_by_the_app_and_when_saving(db, jobs, app_off, request_, message):
    response = TestClient(main.app).post("/api/sources", json=request_)
    assert response.status_code == 400 and message in response.json()["detail"]
    with pytest.raises(ToolError, match=message):
        add(**request_)
    assert db("SELECT * FROM sources") == db("SELECT * FROM saved_requests") == []


def test_range_reaches_the_scraper_again_on_retry(db, monkeypatch):
    ranges = []

    def scrape(category, url, *callbacks_and_range):
        ranges.append(callbacks_and_range[-2:])
        raise RuntimeError("site down")
    monkeypatch.setattr(tasks, "run_scraper_sync", scrape)
    monkeypatch.setattr(tasks, "_site_slots", {})
    monkeypatch.setattr(tasks, "_ocr_slots", {})
    client = TestClient(main.app)
    source = client.post("/api/sources", json=dict(url=FILM, first_image=829, last_image=1006)).json()
    status = client.get(f"/api/sources/{source['id']}").json()
    assert (status["status"], status["first_image"], status["last_image"]) == ("Failed", 829, 1006)
    client.post(f"/api/sources/{source['id']}/retry")
    client.post("/api/sources", json=dict(url=FILM))
    assert ranges == [(829, 1006), (829, 1006), (None, None)]


def test_scraper_gets_the_range(monkeypatch):
    calls = []
    monkeypatch.setattr(FamilySearch, "main", lambda urls, **kwargs: calls.append(kwargs) or ["folder"])
    tasks.run_scraper_sync("FamilySearch", FILM, first_image=2, last_image=5)
    assert (calls[0]["first_image"], calls[0]["last_image"]) == (2, 5)


def test_migrates_an_old_database(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE sources (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL,"
                    " category TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'Pending',"
                    " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        old.execute("INSERT INTO sources(url, category, status) VALUES ('u', 'FamilySearch', 'Completed')")
    old.close()
    monkeypatch.setattr(database, "DB_PATH", path)
    asyncio.run(database.init_db())
    asyncio.run(database.init_db())
    with sqlite3.connect(path) as new:
        assert new.execute("SELECT url, status, first_image, last_image FROM sources").fetchall() == [
            ("u", "Completed", None, None)]
        assert new.execute("SELECT COUNT(*) FROM saved_requests").fetchone() == (0,)
    new.close()


def test_saved_books_start_in_order_when_the_app_does(db, jobs, app_off):
    first = add(FILM, topic_id=1, first_image=2, last_image=5)
    assert first["status"] == "Saved" and "will start when the web app next runs" in first["message"]
    add("www.ztzupu.com/book/1")
    assert add(FILM, topic_id=1, first_image=2, last_image=5)["saved_request_id"] == first["saved_request_id"]
    listed = asyncio.run(server.list_sources())
    assert [(r["id"], r["status"], r["url"], r["topic_name"], r["first_image"], r["last_image"]) for r in listed] == [
        (None, "Saved", FILM, "Lai", 2, 5), (None, "Saved", "https://www.ztzupu.com/book/1", None, None, None)]
    assert len(asyncio.run(server.list_sources(topic_id=1))) == 1
    assert asyncio.run(server.list_sources(status="Completed")) == []

    run_app(jobs, 2)
    assert jobs == [(1, FILM, "FamilySearch"), (2, "https://www.ztzupu.com/book/1", "ZtZupu")]
    assert db("SELECT id, status, topic_id, first_image, last_image FROM sources") == [
        (1, "Pending", 1, 2, 5), (2, "Pending", None, None, None)]
    assert db("SELECT * FROM saved_requests") == []
    run_app(jobs, 0)
    assert len(jobs) == 2  # not added again


def test_saving_checks_the_topic(db, app_off):
    with pytest.raises(ToolError, match="Unknown topic_id 9"):
        add(FILM, topic_id=9)
    assert db("SELECT * FROM saved_requests") == []


def test_saves_into_a_database_from_before_this_feature(db, app_off):
    db("DROP TABLE saved_requests")
    assert asyncio.run(server.list_sources()) == []
    assert add(FILM)["status"] == "Saved"


def test_deleted_topic_does_not_lose_the_book(db, jobs, app_off):
    add(FILM, topic_id=1)
    db("DELETE FROM topics")
    run_app(jobs, 1)
    assert db("SELECT url, topic_id FROM sources") == [(FILM, None)]


def test_app_stopped_before_starting_saved_books(db, jobs, app_off, monkeypatch):
    """As when its port is taken: uvicorn stops the app right after startup."""
    add(FILM)
    monkeypatch.setattr(main, "SAVED_REQUESTS_DELAY_S", 60)
    with TestClient(main.app):
        pass
    assert db("SELECT * FROM sources") == [] and len(db("SELECT * FROM saved_requests")) == 1
    monkeypatch.setattr(main, "SAVED_REQUESTS_DELAY_S", 0)
    run_app(jobs, 1)
    assert jobs == [(1, FILM, "FamilySearch")]


def test_app_stopped_between_adding_and_starting(db, jobs, app_off):
    add(FILM)
    add(BOOK)
    asyncio.run(database.claim_saved_requests())  # and the app dies here
    assert len(db("SELECT * FROM sources")) == 2
    run_app(jobs, 2)
    assert [args[:2] for args in jobs] == [(1, FILM), (2, BOOK)]
    assert db("SELECT id, status, error FROM sources") == [(1, "Pending", None), (2, "Pending", None)]
    assert db("SELECT * FROM saved_requests") == []


def test_finished_source_is_not_redone(db, jobs, app_off):
    add(FILM)
    asyncio.run(database.claim_saved_requests())
    db("UPDATE sources SET status = 'Completed'")
    assert asyncio.run(database.claim_saved_requests()) == []
    assert db("SELECT status FROM sources") == [("Completed",)]
    assert db("SELECT * FROM saved_requests") == []


def serve_once(reply: bytes):
    """A web app stand-in that sends reply to one request, then hangs up. Returns its URL."""
    listener = socket.create_server(("127.0.0.1", 0))

    def answer():
        connection, _ = listener.accept()
        with listener, connection:
            connection.recv(65536)
            connection.sendall(reply)
    threading.Thread(target=answer, daemon=True).start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}"


@pytest.mark.parametrize("reply, message", [
    (b"HTTP/1.1 404 Not Found\r\nContent-Length: 15\r\n\r\nTopic not found", "404: Topic not found"),
    (b"HTTP/1.1 500 Error\r\nContent-Length: 4\r\n\r\noops", "500: oops"),
    (b"", "may or may not"),  # the app got the request, so saving it could add the book twice
])
def test_errors_from_a_running_app_are_reported_not_saved(db, monkeypatch, reply, message):
    monkeypatch.setattr(server, "APP_URL", serve_once(reply))
    with pytest.raises(ToolError, match=message):
        add(FILM)
    assert db("SELECT * FROM saved_requests") == []


def test_running_app_gets_the_range(db, monkeypatch):
    sent = []

    async def api(method, path, body=None):
        sent.append(body)
        return {"id": 1}
    monkeypatch.setattr(server, "api", api)
    result = asyncio.run(server.mcp.call_tool("add_source", dict(url=FILM, first_image=2, last_image=5)))
    assert json.loads(result.content[0].text) == {"id": 1}
    assert sent == [dict(url=FILM, topic_id=None, first_image=2, last_image=5)]
