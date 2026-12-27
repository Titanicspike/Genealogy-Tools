"""Genealogy library tools for stdio MCP clients."""
import asyncio
import io
import json
import logging
import os
import re
from urllib.parse import urlencode

import requests
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver import Image, MCPServer
from PIL import Image as PillowImage

from contextlib import asynccontextmanager
from urllib3.exceptions import NewConnectionError
import database
import library
from Scraping.sites import check_source

APP_URL = os.getenv("GENEALOGY_APP_URL", "http://127.0.0.1:8000").rstrip("/")
mcp = MCPServer("genealogy-tools", instructions=(
    "Search Chinese genealogy books (族譜) transcribed into Traditional Chinese. "
    "Search matches Simplified and Traditional forms. fuzzy=true includes OCR confusions. "
    "Try names recorded as 名/字/號/諱 and generation characters (字輩) shared by relatives. "
    "Compare the OCR readings and consult the scan when it matters. "
    "Always cite page_id and give the viewer_url for findings."
))


@asynccontextmanager
async def reader():
    try:
        async with library.reader() as db:
            yield db
    except FileNotFoundError as exc:
        raise ToolError(str(exc)) from exc


def viewer(source_id, page_id=None, query=None):
    params = {}
    if page_id is not None:
        params["focus_image_id"] = page_id
    if query:
        params["q"] = query
    return f"{APP_URL}/viewer/{source_id}" + ("?" + urlencode(params) if params else "")


@mcp.tool()
async def list_topics():
    """List topics with the number of sources filed under each."""
    async with reader() as db:
        return await library.list_topics(db)


@mcp.tool()
async def list_sources(topic_id: int | None = None, status: str = "", category: str = "",
                       text: str = "", limit: int = 50, offset: int = 0):
    """Browse books by topic, title/URL, category, or status (active, Completed, Failed, Saved).

    Books add_source saved while the web app was off come first, on top of limit, with status
    Saved, a saved_request_id and no source id; they start when the web app next runs."""
    async with reader() as db:
        rows = await library.list_sources(db, topic_id, status, category, text,
                                          limit=min(max(limit, 0), 100), offset=max(offset, 0))
        saved = []
        if status in ("", "active", "Saved") and offset <= 0:
            saved = await library.list_saved_requests(db, topic_id, category, text)
    return ([dict(row, id=None, status="Saved", note="Starts when the web app next runs.") for row in saved]
            + [dict(row, viewer_url=viewer(row["id"])) for row in rows])


@mcp.tool()
async def get_source(source_id: int):
    """Get one book's metadata, processing status, counts, and failure details."""
    async with reader() as db:
        row = await library.get_source(db, source_id)
    if row is None:
        raise ToolError(f"Unknown source_id {source_id}")
    return dict(row, viewer_url=viewer(source_id))


@mcp.tool()
def search_variants(query: str, fuzzy: bool = False):
    """Show all literal spellings searched, including optional OCR confusions."""
    if not query.strip():
        raise ToolError("Enter a nonempty search query.")
    return library.search_variants(query, fuzzy)


@mcp.tool()
async def search(query: str, fuzzy: bool = False, topic_id: int | None = None,
                 source_id: int | None = None, category: str = "", engine: str = "",
                 limit: int = 20, offset: int = 0):
    """Find ranked OCR hits with highlighted snippets and links to the original pages."""
    if not query.strip():
        raise ToolError("Enter a nonempty search query.")
    async with reader() as db:
        rows, variants = await library.search_pages(db, query, fuzzy, topic_id, category, engine, source_id)
        offset = max(0, offset)
        window = rows[offset:offset + min(100, max(0, limit))]
        positions = await library.page_positions(db, [row["source_id"] for row in window])
    pattern = re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True))))
    results = []
    for row in window:
        matches = row["matches"]
        best = next((m for m in matches if query in m["text"]), matches[0])
        parts = library.highlight_segments(best["text"], pattern, snippet=True)
        number, total = positions[row["id"]]
        results.append(dict(page_id=row["id"], source_id=row["source_id"], source_title=row["source_title"],
                            topic_name=row["topic_name"], page_number=number, page_total=total,
                            engines_matched=[m["engine"] for m in matches],
                            snippet="".join(f"【{s}】" if hit else s for s, hit in parts),
                            viewer_url=viewer(row["source_id"], row["id"], query) + ("&fuzzy=true" if fuzzy else "")))
    return dict(query=query, variant_count=len(variants), total_matches=len(rows),
                source_count=len({r["source_id"] for r in rows}), results=results)


def format_page(page, engines):
    texts = page["texts"]
    labels = list(texts) if engines is None else engines
    for label in labels:
        if label not in texts:
            raise ToolError(f"Unknown OCR engine {label}")
    page["truncated"] = [label for label in labels if len(texts[label] or "") > 8000]
    page["texts"] = {label: texts[label][:8000] if texts[label] else texts[label] for label in labels}
    page["viewer_url"] = viewer(page["source_id"], page["id"])
    page["page_id"] = page.pop("id")
    return page


def scan(path):
    with PillowImage.open(path) as image:
        image.thumbnail((1568, 1568))
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=85)
    return Image(data=buf.getvalue(), format="jpeg").to_image_content()


@mcp.tool()
async def get_page(page_id: int, engines: list[str] | None = None, include_image: bool = False):
    """Read selected OCR readings and neighboring page IDs. Optionally include the scan."""
    async with reader() as db:
        page = await library.get_page(db, page_id)
    if page is None:
        raise ToolError(f"Unknown page_id {page_id}")
    path = page.pop("image_path")
    format_page(page, engines)
    if include_image:
        if os.getenv("GENEALOGY_MCP_ALLOW_IMAGES") != "1":
            page["note"] = "Images are disabled. Set GENEALOGY_MCP_ALLOW_IMAGES=1 to enable them."
        elif image_path := library.resolve_image_path(path):
            return [json.dumps(page, ensure_ascii=False), await asyncio.to_thread(scan, image_path)]
        else:
            page["note"] = "Scan file is missing."
    return page


@mcp.tool()
async def get_source_pages(source_id: int, start_page: int = 1, count: int = 10, engine: str = "HunyuanOCR"):
    """Read up to 25 consecutive pages from one OCR engine, starting at page 1 or later.

    Newspaper (HanjiNews) pages have no OCR; ask for engine "Catalog" to read their article list."""
    async with reader() as db:
        if not await library.get_source(db, source_id):
            raise ToolError(f"Unknown source_id {source_id}")
        pages = await library.get_source_pages(db, source_id, max(1, start_page), min(25, max(0, count)))
    for page in pages:
        page.pop("image_path")
        format_page(page, [engine])
    return pages


class AppUnreachable(ToolError):
    """The web app can't be reached, so it never got the request."""


def never_connected(exc: requests.ConnectionError) -> bool:
    """Whether the connection was never made, rather than dropped after the app may have acted on it."""
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(exc, requests.ConnectTimeout) or isinstance(reason, NewConnectionError)


async def api(method, path, body=None):
    try:
        response = await asyncio.to_thread(requests.request, method, APP_URL + path, json=body, timeout=30)
    except requests.ConnectionError as exc:
        if never_connected(exc):
            raise AppUnreachable(f"The Genealogy Tools web app isn't running at {APP_URL}") from exc
        raise ToolError(f"The web app at {APP_URL} dropped the connection before answering, so it may or may not"
                        " have done this. Check before trying again.") from exc
    if not response.ok:
        raise ToolError(f"Web app returned {response.status_code}: {response.text[:500]}")
    return response.json()


async def save_for_later(url, topic_id, first_image, last_image):
    """Keep an add_source request for the web app to start when it next runs."""
    try:
        url, category = check_source(url, first_image, last_image)
    except ValueError as exc:
        raise ToolError(f"{exc} Nothing was saved.") from exc
    # The app always uses the project's own database, whatever GENEALOGY_DB_PATH says.
    path = library.PROJECT_ROOT / database.DB_PATH
    if not path.is_file():
        raise ToolError(f"The web app isn't running at {APP_URL}, and {path.name} doesn't exist yet to save the"
                        " book in; start the web app once to create it.")
    try:
        request_id, new = await database.save_request(path, url, category, topic_id, first_image, last_image)
    except LookupError as exc:
        raise ToolError(f"Unknown topic_id {topic_id}. Nothing was saved.") from exc
    return dict(status="Saved", saved_request_id=request_id, url=url, category=category, topic_id=topic_id,
                first_image=first_image, last_image=last_image,
                message=(f"NOT started: the web app couldn't be reached at {APP_URL}. The book "
                         + ("is saved" if new else "was already saved")
                         + " and will start when the web app next runs. Until then list_sources shows it as Saved."))


@mcp.tool()
async def add_source(url: str, topic_id: int | None = None, first_image: int | None = None,
                     last_image: int | None = None):
    """Queue a book from a FamilySearch, MyChinaRoots, ZtZupu, 23mofang, National
    Library of China (read.nlc.cn) or Taiwan Historica (onlinearchives.th.gov.tw) link
    and return immediately. For Taiwan Historica, pass onlinearchives.th.gov.tw/<典藏號>. A 23mofang family link with
    several books adds a source for each. Scraping and OCR take minutes (about 4 extra
    minutes for cold OCR engines). Check back with source_status.

    A FamilySearch link with a groupId (...?view=explore&groupId=M9M5-BSJ) adds that one book.
    A plain film link, with no groupId, downloads the whole film, which may hold many books;
    first_image and last_image (counted from 1 along the film, both included) limit it to those
    images. Don't give them with a groupId link.

    If the web app isn't running, the book is saved instead (status Saved) and starts when the
    web app next runs; tell the user so. list_sources shows saved books."""
    body = dict(url=url, topic_id=topic_id, first_image=first_image, last_image=last_image)
    try:
        return await api("POST", "/api/sources", body)
    except AppUnreachable:
        return await save_for_later(url, topic_id, first_image, last_image)


@mcp.tool()
async def start_downloads(links: list[str], folder: str = "", retry_failed: bool = False,
                          proxies_only: bool | None = None):
    """Download books with no OCR into folder (a full path on the app's computer; empty means
    Scraping/Downloads). links may mix supported sites; a bare Taiwan Historica 典藏號 works.
    Each site opens one session for all its links. Finished links in that folder are skipped.
    ZtZupu/23mofang/NLC/Taiwan Historica links download in parallel, one session per proxy in
    DOWNLOAD_PROXIES; proxies_only skips this PC's own address (default: DOWNLOAD_PROXIES_ONLY).
    Returns the job; check it with download_status."""
    return await api("POST", "/api/downloads", dict(links="\n".join(links), folder=folder,
                                                    retry_failed=retry_failed, proxies_only=proxies_only))


@mcp.tool()
async def download_status(job_id: str = ""):
    """Progress of download jobs started since the app started (one job if job_id is given)."""
    jobs = await api("GET", "/api/downloads")
    if not job_id:
        return jobs
    job = next((j for j in jobs if j["id"] == job_id), None)
    if job is None:
        raise ToolError(f"No download job {job_id}")
    return job


@mcp.tool()
async def stop_download(job_id: str):
    """Stop a download job at its next page; stopped links resume when the list is run again."""
    return await api("POST", f"/api/downloads/{job_id}/stop")


@mcp.tool()
async def source_status(source_id: int):
    """Check download and OCR progress from the running web app."""
    return await api("GET", f"/api/sources/{source_id}")


@mcp.tool()
async def retry_source(source_id: int):
    """Queue a failed source for processing again, replacing its partial pages."""
    return await api("POST", f"/api/sources/{source_id}/retry")


@mcp.tool()
async def create_topic(name: str):
    """Create a topic or retrieve the existing case-insensitive name match."""
    return await api("POST", "/api/topics", dict(name=name))


@mcp.tool()
async def set_source_topic(source_id: int, topic_id: int | None = None):
    """File a source under a topic, or omit topic_id to unassign it."""
    return await api("POST", f"/api/sources/{source_id}/topic", dict(topic_id=topic_id))


@mcp.tool()
async def rename_source(source_id: int, title: str):
    """Change the title a source is shown under."""
    return await api("POST", f"/api/sources/{source_id}/title", dict(title=title))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    mcp.run()
