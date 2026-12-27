import sys

# The OCR clients print page text (Chinese) as they go. When the server's
# console isn't UTF-8 (e.g. output redirected on Windows, which falls back to
# cp1252), those prints raise UnicodeEncodeError and fail the whole upload.
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from starlette.background import BackgroundTask
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import library
from library import SEARCH_TEXTS, chunked, highlight_segments, list_topics as fetch_topics, search_variants
from pydantic import BaseModel
import io
import os
import json
import shutil
import uuid
import tempfile
import zipfile
import asyncio
from pathlib import Path
from typing import Literal
from PIL import Image, ImageOps
from database import init_db, get_db, clear_db, fail_interrupted_sources
import ocr_engines
import downloads
from Scraping.paths import HANJI_NEWS_DIR
from Scraping.sites import categorize_url, check_source, normalize_source_url
from tasks import PAGE_OCR_CONCURRENCY, image_files, ocr_page, process_downloaded_source, process_jiapu_source, process_uploaded_files, progress, start_saved_requests
import re
from contextlib import asynccontextmanager

UPLOAD_DIR = "uploads"
MAX_UPLOAD_SIZE = 50 * 1024 * 1024
ALLOWED_UPLOAD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".pdf"}

# How long the app runs before starting saved requests. If its port is taken, uvicorn
# stops the app right after startup, and the requests are left for the next start.
SAVED_REQUESTS_DELAY_S = 3


async def add_saved_requests():
    await asyncio.sleep(SAVED_REQUESTS_DELAY_S)
    try:
        if count := await start_saved_requests():
            print(f"Queued {count} book(s) saved while the app was off.")
    except Exception as exc:
        print(f"Couldn't queue the saved books, so they stay saved for the next start: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize DB on startup
    await init_db()
    interrupted = await fail_interrupted_sources()
    if interrupted:
        print(f"Marked {interrupted} interrupted source(s) as Failed; retry them from the source list.")
    # Stop OCR engines that sit idle, so their GPU memory is free between jobs.
    idle_monitor = ocr_engines.start_idle_monitor()
    saved_requests = asyncio.create_task(add_saved_requests())
    yield
    saved_requests.cancel()
    if idle_monitor:
        idle_monitor.set()

app = FastAPI(lifespan=lifespan)
templates = Jinja2Templates(directory="templates")

# Mount static file directories for serving images
if os.path.exists("Scraping"):
    app.mount("/images", StaticFiles(directory="Scraping"), name="scraping_images")
if os.path.exists("CamoufoxScraping"):
    app.mount("/camoufox", StaticFiles(directory="CamoufoxScraping"), name="camoufox_images")
if os.path.exists("HunyuanOCR"):
    app.mount("/hocr", StaticFiles(directory="HunyuanOCR"), name="hocr_images")
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploaded_files")
# May be on another drive, and may not exist until the first download.
app.mount("/newspaper", StaticFiles(directory=HANJI_NEWS_DIR, check_dir=False), name="newspaper_images")

# The most results one search shows; a common word can match thousands of newspaper pages.
MAX_SEARCH_RESULTS = 300

def get_image_url(image_path: str) -> str:
    if not image_path:
        return ""

    normalized = image_path.replace('\\', '/')
    if normalized.startswith(("http://", "https://", "/")):
        return normalized

    abs_path = os.path.abspath(image_path).replace('\\', '/')
    roots = {
        os.path.abspath("Scraping").replace('\\', '/'): "/images",
        os.path.abspath("CamoufoxScraping").replace('\\', '/'): "/camoufox",
        os.path.abspath("HunyuanOCR").replace('\\', '/'): "/hocr",
        os.path.abspath(UPLOAD_DIR).replace('\\', '/'): "/uploads",
        HANJI_NEWS_DIR.replace('\\', '/'): "/newspaper",
    }

    for root, prefix in roots.items():
        if abs_path == root or abs_path.startswith(root + "/"):
            rel_path = os.path.relpath(abs_path, root).replace('\\', '/')
            return f"{prefix}/{rel_path}"

    return normalized

def get_thumbnail_url(page_id: int, image_path: str) -> str:
    """A small image for lists. Newspaper scans (5 MB, 76 megapixels) get a real
    thumbnail; other pages are shown from the scan itself."""
    folder = HANJI_NEWS_DIR.replace('\\', '/') + "/"
    if (image_path or "").replace('\\', '/').startswith(folder):
        return f"/api/pages/{page_id}/thumbnail"
    return get_image_url(image_path)


# Every OCR engine's page text, as (label shown in results, pages column).
# Search matches a page if a query appears in any of them.
def parse_topic_id(topic_id: str | None) -> int | None:
    """Form selects submit "" for the All Topics option; treat that as unassigned."""
    if topic_id is None or not str(topic_id).strip():
        return None
    try:
        return int(topic_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid topic.")


async def assert_topic_exists(db, topic_id: int | None):
    if topic_id is None:
        return
    cursor = await db.execute("SELECT id FROM topics WHERE id = ?", (topic_id,))
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Topic not found")


def progress_view(source: dict) -> dict | None:
    """Short progress figures for a source that is being worked on, or None.

    Returns the labels shown under the source ("34/120" downloaded, "12/120"
    OCR'd) and the bar widths as percentages. A scrape whose site doesn't say
    how many pages the book has shows a bare download count until it ends.
    """
    live = progress.get(source["id"])
    if not live:
        return None
    downloaded, download_total = live["downloaded"], live["download_total"]
    ocr_done, ocr_total = live["ocr_done"], live["ocr_total"]
    is_upload = source["category"] == "Upload"

    # The best guess at the book's page count, used as the bar's full width.
    total = ocr_total if is_upload else (download_total or max(ocr_total, downloaded))

    def pct(n):
        return min(100, round(100 * n / total)) if total else 0

    return {
        "download": None if is_upload else (
            f"{downloaded}/{download_total}" if download_total else f"{downloaded}"
        ),
        "ocr": f"{ocr_done}/{total}" if total else f"{ocr_done}",
        "download_pct": 0 if is_upload else pct(downloaded),
        "ocr_pct": pct(ocr_done),
    }


async def fetch_sources(db, topic_id=None, status="", category="", text="", sort="newest", hide_category=""):
    sources = await library.list_sources(db, topic_id, status, category, text, sort, hide_category=hide_category)

    # The first page's image, for a thumbnail on the sources page.
    first_ids = [source["first_page_id"] for source in sources if source["first_page_id"]]
    first_images = {}
    for batch in chunked(first_ids, 900):
        cursor = await db.execute(
            f"SELECT id, image_path FROM pages WHERE id IN ({','.join('?' * len(batch))})", batch
        )
        first_images.update({row["id"]: row["image_path"] for row in await cursor.fetchall()})

    for source in sources:
        source["progress"] = progress_view(source)
        source["thumbnail_url"] = get_thumbnail_url(
            source["first_page_id"], first_images.get(source["first_page_id"], ""))
    return sources


async def fetch_categories(db) -> list[str]:
    cursor = await db.execute("SELECT DISTINCT category FROM sources ORDER BY category")
    return [row["category"] for row in await cursor.fetchall()]


@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    db = await get_db()
    try:
        topics = await fetch_topics(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"request": request, "active_page": "home", "topics": topics, "selected_topic_id": None},
    )


class TopicInput(BaseModel):
    name: str


class TopicAssignment(BaseModel):
    topic_id: int | None


class SourceTitle(BaseModel):
    title: str


class SourceInput(BaseModel):
    url: str
    topic_id: int | None = None
    # Part of a FamilySearch film, for film links with no groupId.
    first_image: int | None = None
    last_image: int | None = None


class ImportInput(BaseModel):
    url: str
    folder: str
    topic_id: int | None = None


async def save_topic(db, name):
    name = name.strip()
    if not name:
        raise HTTPException(400, "Topic name cannot be empty.")
    await db.execute("INSERT INTO topics(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,))
    rows = await db.execute_fetchall("SELECT id, name FROM topics WHERE name=? COLLATE NOCASE", (name,))
    await db.commit()
    return dict(rows[0])


@app.post("/api/topics")
async def api_create_topic(body: TopicInput):
    db = await get_db()
    try:
        return await save_topic(db, body.name)
    finally:
        await db.close()


@app.post("/topics", response_class=HTMLResponse)
async def create_topic(request: Request, name: str = Form(...)):
    db = await get_db()
    try:
        topic = await save_topic(db, name)
        topic_id = topic["id"]
        topics = await fetch_topics(db)
    finally:
        await db.close()

    # Swap the picker back in with the new topic already selected, so the next
    # source the user adds lands in the topic they just created.
    return templates.TemplateResponse(
        request=request,
        name="partials/topic_picker.html",
        context={"request": request, "topics": topics, "selected_topic_id": topic_id},
    )


@app.get("/topics", response_class=HTMLResponse)
async def get_topics(request: Request, topic_id: str | None = None):
    selected_topic_id = parse_topic_id(topic_id)
    db = await get_db()
    try:
        topics = await fetch_topics(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="partials/topic_picker.html",
        context={"request": request, "topics": topics, "selected_topic_id": selected_topic_id},
    )


@app.post("/topics/{topic_id}/delete", response_class=HTMLResponse)
async def delete_topic(request: Request, topic_id: int):
    """Remove a topic but keep its sources — they simply become unassigned."""
    db = await get_db()
    try:
        await assert_topic_exists(db, topic_id)
        await db.execute("UPDATE sources SET topic_id = NULL WHERE topic_id = ?", (topic_id,))
        await db.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
        await db.commit()
        topics = await fetch_topics(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="partials/topic_picker.html",
        context={"request": request, "topics": topics, "selected_topic_id": None},
    )


@app.post("/sources/{source_id}/topic", response_class=HTMLResponse)
async def set_source_topic(
    request: Request,
    source_id: int,
    topic_id: str = Form(None),
    filter_topic_id: str | None = None,
):
    """Move an existing source into (or out of) a topic.

    filter_topic_id is the topic the list is currently filtered by, so the
    re-rendered list keeps that filter instead of falling back to all topics.
    """
    await assign_topic(source_id, parse_topic_id(topic_id))
    return await get_sources(request, topic_id=filter_topic_id)


@app.post("/api/sources/{source_id}/topic")
async def api_assign_topic(source_id: int, body: TopicAssignment):
    return await assign_topic(source_id, body.topic_id)


async def assign_topic(source_id, new_topic_id):
    db = await get_db()
    try:
        cursor = await db.execute("SELECT id FROM sources WHERE id = ?", (source_id,))
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Source not found")

        await assert_topic_exists(db, new_topic_id)
        await db.execute("UPDATE sources SET topic_id = ? WHERE id = ?", (new_topic_id, source_id))
        await db.commit()
    finally:
        await db.close()

    return {"id": source_id, "topic_id": new_topic_id}


@app.post("/api/sources/{source_id}/title")
async def api_rename_source(source_id: int, body: SourceTitle):
    """Change the title a source is shown under. Its link and files keep their names."""
    title = " ".join(body.title.split())
    if not title:
        raise HTTPException(400, "Title cannot be empty.")
    db = await get_db()
    try:
        cursor = await db.execute(
            "UPDATE sources SET title = ?, title_edited = 1 WHERE id = ?", (title, source_id)
        )
        if not cursor.rowcount:
            raise HTTPException(404, "Source not found")
        await db.commit()
    finally:
        await db.close()

    return {"id": source_id, "title": title}


@app.post("/sources/{source_id}/delete", response_class=HTMLResponse)
async def delete_source(
    request: Request,
    source_id: int,
    filter_topic_id: str | None = None,
):
    """Delete one source along with its OCR'd pages.

    Only upload files are removed from disk: they live in uploads/source_<id>/,
    which this app created and owns. Scraped images sit in directories named
    after the book, which a second source for the same book would share, so
    those are left alone rather than risking someone else's data.
    """
    db = await get_db()
    try:
        cursor = await db.execute("SELECT category FROM sources WHERE id = ?", (source_id,))
        source = await cursor.fetchone()
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")

        await db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
        await db.execute("DELETE FROM sources WHERE id = ?", (source_id,))
        await db.commit()
    finally:
        await db.close()

    if source["category"] == "Upload":
        shutil.rmtree(os.path.join(UPLOAD_DIR, f"source_{source_id}"), ignore_errors=True)
    shutil.rmtree(Path(UPLOAD_DIR, "rotations", str(source_id)), ignore_errors=True)

    return await get_sources(request, topic_id=filter_topic_id)


@app.post("/sources/{source_id}/retry", response_class=HTMLResponse)
async def retry_source(
    request: Request,
    background_tasks: BackgroundTasks,
    source_id: int,
    filter_topic_id: str | None = None,
):
    """Re-run a failed source from scratch.

    Any pages produced by the partial run are cleared first so a successful
    retry doesn't leave duplicate OCR text behind. Uploads are re-processed from
    the original files still sitting in uploads/source_<id>/; scrapes just re-run
    against the stored URL.
    """
    await queue_retry(source_id, background_tasks)
    return await get_sources(request, topic_id=filter_topic_id)


@app.post("/api/sources/{source_id}/retry")
async def queue_retry(source_id: int, background_tasks: BackgroundTasks):
    db = await get_db()
    try:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT url, category, status, image_dir FROM sources WHERE id = ?", (source_id,)
        )
        source = await cursor.fetchone()
        if not source:
            raise HTTPException(status_code=404, detail="Source not found")
        if source["status"] != "Failed":
            raise HTTPException(status_code=409, detail="Only failed sources can be retried.")

        if source["category"] == "Upload":
            source_dir = os.path.join(UPLOAD_DIR, f"source_{source_id}")
            saved_paths = [
                os.path.join(source_dir, name)
                for name in sorted(os.listdir(source_dir))
                if os.path.isfile(os.path.join(source_dir, name))
            ] if os.path.isdir(source_dir) else []
            if not saved_paths:
                raise HTTPException(
                    status_code=410,
                    detail="The uploaded files for this source are no longer available.",
                )

        await db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
        await db.execute(
            "UPDATE sources SET status = 'Pending', error = NULL WHERE id = ?", (source_id,)
        )
        await db.commit()
    finally:
        await db.close()

    if source["category"] == "Upload":
        background_tasks.add_task(process_uploaded_files, source_id, saved_paths)
    elif source["image_dir"]:
        background_tasks.add_task(process_downloaded_source, source_id, source["image_dir"])
    else:
        background_tasks.add_task(
            process_jiapu_source, source_id, source["url"], source["category"]
        )

    return {"id": source_id, "status": "Pending"}


SCRAPE_ROOT = os.path.abspath("Scraping")


@app.post("/api/sources/import")
async def api_import_source(body: ImportInput, background_tasks: BackgroundTasks):
    """Queue OCR for a book downloaded elsewhere (download_only.py), its images already on disk.

    folder must be inside Scraping/, where the viewer serves images from. The
    source keeps the book's original link and the folder's name as its title.
    A link already in the library is refused unless that source failed, in
    which case it is reused and re-run from the folder.
    """
    url = normalize_source_url(body.url)
    category = categorize_url(url)
    if category == "Unknown":
        raise HTTPException(400, "Unsupported source website.")
    folder = os.path.abspath(body.folder)
    if not folder.lower().startswith(SCRAPE_ROOT.lower() + os.sep):
        raise HTTPException(400, f"The folder must be inside {SCRAPE_ROOT}.")
    if not os.path.isdir(folder) or not image_files(folder):
        raise HTTPException(400, f"No page images in {folder}.")
    title = os.path.basename(folder)

    db = await get_db()
    try:
        await assert_topic_exists(db, body.topic_id)
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT id, status FROM sources WHERE url = ? ORDER BY id", (url,)
        )
        existing = await cursor.fetchall()
        active = [row for row in existing if row["status"] != "Failed"]
        if active:
            raise HTTPException(
                409, f"Already in the library as source {active[0]['id']} ({active[0]['status']})."
            )
        if existing:
            source_id = existing[-1]["id"]
            await db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
            cursor = await db.execute(
                "UPDATE sources SET status = 'Pending', error = NULL, image_dir = ?,"
                " title = CASE WHEN title_edited THEN title ELSE ? END,"
                " topic_id = COALESCE(?, topic_id) WHERE id = ? RETURNING title",
                (folder, title, body.topic_id, source_id),
            )
            title = (await cursor.fetchone())["title"]
        else:
            cursor = await db.execute(
                "INSERT INTO sources (url, category, status, title, topic_id, image_dir)"
                " VALUES (?, ?, 'Pending', ?, ?, ?)",
                (url, category, title, body.topic_id, folder),
            )
            source_id = cursor.lastrowid
        await db.commit()
    finally:
        await db.close()

    background_tasks.add_task(process_downloaded_source, source_id, folder)
    return {"id": source_id, "title": title, "status": "Pending"}


@app.get("/api/sources/{source_id}")
async def api_source_status(source_id: int):
    db = await get_db()
    try:
        source = await library.get_source(db, source_id)
        if source is None:
            raise HTTPException(404, "Source not found")
        return dict(source, progress=progress.get(source_id))
    finally:
        await db.close()


@app.post("/api/sources")
async def api_add_source(body: SourceInput, background_tasks: BackgroundTasks):
    try:
        url, category = check_source(body.url, body.first_image, body.last_image)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return await queue_source(url, category, body.topic_id, background_tasks, body.first_image, body.last_image)


@app.post("/add-source", response_class=HTMLResponse)
async def add_source(
    request: Request,
    background_tasks: BackgroundTasks,
    url: str = Form(...),
    topic_id: str = Form(None),
):
    url = normalize_source_url(url)
    await queue_source(url, categorize_url(url), parse_topic_id(topic_id), background_tasks)
    return await get_sources(request, topic_id=topic_id)


async def queue_source(url, category, selected_topic_id, background_tasks, first_image=None, last_image=None):
    db = await get_db()
    try:
        await assert_topic_exists(db, selected_topic_id)
        cursor = await db.execute(
            "INSERT INTO sources (url, category, status, topic_id, first_image, last_image) VALUES (?, ?, ?, ?, ?, ?)",
            (url, category, "Pending", selected_topic_id, first_image, last_image)
        )
        await db.commit()
        source_id = cursor.lastrowid

        # Dispatch background task
        background_tasks.add_task(process_jiapu_source, source_id, url, category)

    finally:
        await db.close()

    return {"id": source_id, "category": category, "status": "Pending"}


@app.post("/upload-ocr", response_class=HTMLResponse)
async def upload_for_ocr(
    request: Request,
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    topic_id: str = Form(None),
):
    """Store uploaded photos/PDFs and queue them for the existing OCR worker."""
    selected_topic_id = parse_topic_id(topic_id)
    valid_files = [upload for upload in files if upload.filename]
    if not valid_files:
        raise HTTPException(status_code=400, detail="Choose at least one photo or PDF.")

    invalid_files = [
        upload.filename for upload in valid_files
        if os.path.splitext(upload.filename)[1].lower() not in ALLOWED_UPLOAD_EXTENSIONS
    ]
    if invalid_files:
        raise HTTPException(
            status_code=400,
            detail="Only JPG, PNG, WebP, TIFF, and PDF files are supported.",
        )

    db = await get_db()
    try:
        await assert_topic_exists(db, selected_topic_id)
        cursor = await db.execute(
            "INSERT INTO sources (url, category, status, topic_id) VALUES (?, ?, ?, ?)",
            (f"upload://{valid_files[0].filename}", "Upload", "Saving upload", selected_topic_id),
        )
        await db.commit()
        source_id = cursor.lastrowid
    finally:
        await db.close()

    source_dir = os.path.join(UPLOAD_DIR, f"source_{source_id}")
    os.makedirs(source_dir, exist_ok=True)
    saved_paths = []
    try:
        for upload in valid_files:
            suffix = os.path.splitext(upload.filename)[1].lower()
            stored_name = f"{uuid.uuid4().hex}{suffix}"
            destination = os.path.join(source_dir, stored_name)
            total_size = 0
            with open(destination, "wb") as output:
                while chunk := await upload.read(1024 * 1024):
                    total_size += len(chunk)
                    if total_size > MAX_UPLOAD_SIZE:
                        raise HTTPException(
                            status_code=413,
                            detail=f"{upload.filename} exceeds the 50 MB per-file limit.",
                        )
                    output.write(chunk)
            saved_paths.append(destination)
    except Exception:
        shutil.rmtree(source_dir, ignore_errors=True)
        db = await get_db()
        try:
            await db.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            await db.commit()
        finally:
            await db.close()
        raise
    finally:
        for upload in valid_files:
            await upload.close()

    background_tasks.add_task(process_uploaded_files, source_id, saved_paths)
    return await get_sources(request, topic_id=topic_id)

@app.get("/sources", response_class=HTMLResponse)
async def get_sources(request: Request, topic_id: str | None = None):
    selected_topic_id = parse_topic_id(topic_id)
    # An explicit topic_id of "" means "All topics"; a real id narrows the list.
    filter_by_topic = selected_topic_id is not None

    db = await get_db()
    try:
        # Hundreds of newspaper months would bury the books here (and this list is
        # polled), so they're listed only when their topic is picked.
        hidden = 0
        if not filter_by_topic:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM sources WHERE category = 'HanjiNews' AND status = 'Completed'")
            hidden = (await cursor.fetchone())[0]
        sources = await fetch_sources(
            db, selected_topic_id if filter_by_topic else None,
            hide_category="" if filter_by_topic else "HanjiNews")
        topics = await fetch_topics(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="partials/source_list.html",
        context={
            "request": request,
            "sources": sources,
            "hidden_newspapers": hidden,
            "topics": topics,
            "selected_topic_id": selected_topic_id,
        },
    )


@app.get("/browse", response_class=HTMLResponse)
async def browse_page(request: Request, topic_id: str | None = None):
    """Full-page sources table with filters, page counts and per-engine coverage."""
    db = await get_db()
    try:
        topics = await fetch_topics(db)
        categories = await fetch_categories(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="browse.html",
        context={
            "request": request,
            "active_page": "browse",
            "topics": topics,
            "categories": categories,
            "selected_topic_id": parse_topic_id(topic_id),
        },
    )


class DownloadInput(BaseModel):
    links: str
    folder: str = ""
    retry_failed: bool = False
    center: bool = False
    proxies_only: bool | None = None  # None: DOWNLOAD_PROXIES_ONLY in .env


@app.get("/downloads", response_class=HTMLResponse)
async def downloads_page(request: Request):
    """Download lists of books into a folder, with no OCR."""
    return templates.TemplateResponse(
        request=request,
        name="downloads.html",
        context={"request": request, "active_page": "downloads", "default_folder": downloads.DOWNLOADS_DIR,
                 "proxies": downloads.proxies.configured(), "proxies_only": downloads.proxies.only_by_default()},
    )


def download_folder(folder: str) -> str:
    """The folder to download into, made absolute; raises if it can't be used."""
    folder = os.path.expandvars(os.path.expanduser(folder.strip().strip('"'))) or downloads.DOWNLOADS_DIR
    if not os.path.isabs(folder):
        raise HTTPException(400, "Give the folder's full path, like D:\\Jiapu or E:\\.")
    drive = os.path.splitdrive(folder)[0]
    if drive and not os.path.exists(drive + os.sep):
        raise HTTPException(400, f"There's no {drive} drive. Plug in the drive, or check its letter.")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise HTTPException(400, f"Can't use {folder}: {exc.strerror or exc}")
    return os.path.abspath(folder)


@app.post("/api/downloads")
async def api_start_download(body: DownloadInput):
    links = downloads.parse_links(body.links)
    if not links:
        raise HTTPException(400, "Paste at least one link.")
    job = downloads.start_job(links, download_folder(body.folder), body.retry_failed, body.center,
                                body.proxies_only)
    return job.view()


@app.get("/api/downloads")
async def api_list_downloads():
    return [job.view() for job in reversed(list(downloads.jobs.values()))]


@app.post("/api/downloads/{job_id}/stop")
async def api_stop_download(job_id: str):
    job = downloads.jobs.get(job_id)
    if not job:
        raise HTTPException(404, "No such download.")
    job.stop.set()
    return job.view()


@app.post("/api/downloads/pick-folder")
async def api_pick_folder(initial: str = Form("")):
    """Open a folder picker on this computer (the one running the app)."""
    def pick():
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            return filedialog.askdirectory(
                parent=root, title="Download books into", mustexist=False,
                initialdir=initial if os.path.isdir(initial) else downloads.DOWNLOADS_DIR)
        finally:
            root.destroy()
    try:
        folder = await asyncio.to_thread(pick)
    except Exception as exc:  # no display, or tkinter isn't installed
        raise HTTPException(501, f"Can't open a folder picker here ({exc}); type the folder's path instead.")
    return {"folder": os.path.normpath(folder) if folder else ""}


@app.get("/sources/table", response_class=HTMLResponse)
async def get_sources_table(
    request: Request,
    topic_id: str | None = None,
    status: str = "",
    category: str = "",
    text: str = "",
    sort: str = "newest",
):
    selected_topic_id = parse_topic_id(topic_id)
    db = await get_db()
    try:
        sources = await fetch_sources(db, selected_topic_id, status, category, text, sort)
        topics = await fetch_topics(db)
        # Library-wide totals for the summary strip, ignoring the filters.
        cursor = await db.execute("""
            SELECT
                (SELECT COUNT(*) FROM sources) AS sources,
                (SELECT COUNT(*) FROM sources WHERE status NOT IN ('Completed', 'Failed')) AS active,
                (SELECT COUNT(*) FROM sources WHERE status = 'Failed') AS failed,
                (SELECT COUNT(*) FROM pages) AS pages
        """)
        totals = dict(await cursor.fetchone())
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="partials/source_table.html",
        context={
            "request": request,
            "sources": sources,
            "topics": topics,
            "totals": totals,
            "filtered": bool(selected_topic_id or status or category or text.strip()),
        },
    )


@app.get("/sources/{source_id}/text", response_class=PlainTextResponse)
async def get_source_text(source_id: int, download: bool = False):
    """Return all OCR text for a source, ordered by page."""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT id FROM sources WHERE id = ?", (source_id,))
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Source not found")

        cursor = await db.execute(
            "SELECT COALESCE(ocr_text, catalog_text) AS text FROM pages WHERE source_id = ? ORDER BY id ASC",
            (source_id,),
        )
        pages = await cursor.fetchall()
    finally:
        await db.close()

    text = "\n\n".join(page["text"] or "" for page in pages).strip()
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="source-{source_id}-ocr.txt"'

    return PlainTextResponse(text, headers=headers)

async def add_page_details(results: list[dict], variants: list[str]):
    """Add what the search page shows beyond the home page's results: each
    hit's page number within its source, the source's page count, an image
    URL, and highlighted snippet and full text for each matching engine."""
    pattern = None
    alternatives = sorted({v for v in variants if v}, key=len, reverse=True)
    if alternatives:
        # Longest first, so a longer variant wins over a shorter one it contains.
        pattern = re.compile("|".join(re.escape(v) for v in alternatives))

    db = await get_db()
    try:
        positions = await library.page_positions(db, (row["source_id"] for row in results))
    finally:
        await db.close()

    for result in results:
        result["page_number"], result["page_total"] = positions.get(result["id"], (None, None))
        result["image_url"] = get_thumbnail_url(result["id"], result["image_path"])
        for match in result["matches"]:
            match["snippet"] = highlight_segments(match["text"], pattern, snippet=True)
            match["full"] = highlight_segments(match["text"], pattern, snippet=False)


@app.get("/find", response_class=HTMLResponse)
async def search_page(request: Request, query: str = "", fuzzy: bool = False, topic_id: str | None = None):
    """Full-page search with filters and larger results."""
    db = await get_db()
    try:
        topics = await fetch_topics(db)
        categories = await fetch_categories(db)
    finally:
        await db.close()

    return templates.TemplateResponse(
        request=request,
        name="search.html",
        context={
            "request": request,
            "active_page": "search",
            "topics": topics,
            "categories": categories,
            "engines": [name for name, _ in SEARCH_TEXTS],
            "selected_topic_id": parse_topic_id(topic_id),
            "query": query,
            "fuzzy": fuzzy,
        },
    )


@app.get("/search", response_class=HTMLResponse)
async def search(
    request: Request,
    query: str = "",
    fuzzy: bool = False,
    topic_id: str | None = None,
    category: str = "",
    engine: str = "",
    layout: str = "",
):
    """Search page text. layout=full renders the larger results on the search
    page (page numbers, highlighted snippets, thumbnails); category and engine
    narrow results to one website or one OCR engine's text."""
    selected_topic_id = parse_topic_id(topic_id)
    full = layout == "full"
    results_template = "partials/search_results_full.html" if full else "partials/search_results.html"
    topic_name = None
    if selected_topic_id is not None:
        db = await get_db()
        try:
            cursor = await db.execute("SELECT name FROM topics WHERE id = ?", (selected_topic_id,))
            topic_row = await cursor.fetchone()
        finally:
            await db.close()
        if not topic_row:
            raise HTTPException(status_code=404, detail="Topic not found")
        topic_name = topic_row["name"]

    if not query.strip():
        return templates.TemplateResponse(
            request=request,
            name=results_template,
            context={"request": request, "results": [], "fuzzy": fuzzy, "topic_name": topic_name},
        )

    db = await get_db()
    try:
        results, search_queries = await library.search_pages(db, query, fuzzy, selected_topic_id, category, engine)
    finally:
        await db.close()

    total, source_count = len(results), len({r["source_id"] for r in results})
    results = results[:MAX_SEARCH_RESULTS]
    if full:
        await add_page_details(results, search_queries)

    return templates.TemplateResponse(
        request=request,
        name=results_template,
        context={
            "request": request,
            "results": results,
            "total": total,
            "source_count": source_count,
            "query": query,
            "fuzzy": fuzzy,
            "variant_count": len(search_queries),
            "topic_name": topic_name,
        },
    )

@app.get("/viewer/{source_id}", response_class=HTMLResponse)
async def image_viewer(
    request: Request,
    source_id: int,
    focus_image_id: int | None = None,
    q: str = "",
    fuzzy: bool = False,
):
    """Page-by-page reader for one source.

    The page list is embedded up front; each page's text and layout are fetched
    from /api/pages/{id} as the reader moves. `q` (and `fuzzy`) carry a search
    over from the results list so the reader opens on that hit, highlighted.
    """
    db = await get_db()
    try:
        cursor = await db.execute("SELECT * FROM sources WHERE id = ?", (source_id,))
        source = await cursor.fetchone()
        if not source:
            return templates.TemplateResponse(
                request=request,
                name="viewer.html",
                context={"request": request, "source": None, "error": "Source not found"},
                status_code=404,
            )
        cursor = await db.execute(
            "SELECT id, image_path, substr(catalog_text, 1, 60) AS heading FROM pages"
            " WHERE source_id = ? ORDER BY id ASC", (source_id,)
        )
        pages = [
            {"id": row["id"], "image_url": get_image_url(row["image_path"]),
             "thumbnail_url": get_thumbnail_url(row["id"], row["image_path"]),
             # Newspaper pages: "1896-06-17 第1版"
             "label": (row["heading"] or "").split("\n")[0]}
            for row in await cursor.fetchall()
        ]
    finally:
        await db.close()

    query = q.strip()
    return templates.TemplateResponse(
        request=request,
        name="viewer.html",
        context={
            "request": request,
            "source": dict(source),
            "viewer_data": {
                "sourceId": source_id,
                "pages": pages,
                "focusPageId": focus_image_id,
                "query": query,
                "fuzzy": fuzzy,
                "variants": search_variants(query, fuzzy) if query else [],
            },
        },
    )


@app.get("/api/variants")
async def get_variants(q: str = "", fuzzy: bool = False):
    """Search variants for a query typed into the viewer's find box."""
    query = q.strip()
    return {"variants": search_variants(query, fuzzy) if query else []}


@app.get("/api/pages/{page_id}")
async def get_page(page_id: int):
    """One page's image, every engine's OCR text, and TongGuOCR column layout."""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id, source_id, image_path, ocr_text, tongguocr_text, paddleocr_text, ppocr_text, glosstrace_text,"
            " catalog_text, tongguocr_layout"
            " FROM pages WHERE id = ?",
            (page_id,),
        )
        row = await cursor.fetchone()
    finally:
        await db.close()
    if not row:
        raise HTTPException(status_code=404, detail="Page not found")

    layout = None
    if row["tongguocr_layout"]:
        try:
            layout = json.loads(row["tongguocr_layout"])
        except ValueError:
            layout = None
    return {
        "id": row["id"],
        "source_id": row["source_id"],
        "image_url": get_image_url(row["image_path"]),
        "image_path": row["image_path"],
        "hunyuan_text": row["ocr_text"],
        "tongguocr_text": row["tongguocr_text"],
        "paddleocr_text": row["paddleocr_text"],
        "ppocr_text": row["ppocr_text"],
        "glosstrace_text": row["glosstrace_text"],
        "catalog_text": row["catalog_text"],
        "layout": layout,
    }

def make_thumbnail(path: str) -> bytes:
    with Image.open(path) as image:
        image.thumbnail((360, 520))  # reads a JPEG at reduced size, so this is quick
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=80)
    return output.getvalue()


@app.get("/api/pages/{page_id}/thumbnail")
async def page_thumbnail(page_id: int):
    db = await get_db()
    try:
        cursor = await db.execute("SELECT image_path FROM pages WHERE id = ?", (page_id,))
        row = await cursor.fetchone()
    finally:
        await db.close()
    if not row or not os.path.isfile(row["image_path"]):
        raise HTTPException(404, "Page image is unavailable.")
    data = await asyncio.to_thread(make_thumbnail, row["image_path"])
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


def save_rotated_image(original: Path, target: Path, direction: str):
    transpose = Image.Transpose.ROTATE_90 if direction == "left" else Image.Transpose.ROTATE_270
    with Image.open(original) as image:
        if getattr(image, "n_frames", 1) != 1:
            raise HTTPException(422, "Rotation is available for single-frame pages.")
        rotated = ImageOps.exif_transpose(image).transpose(transpose)
        if rotated.mode == "CMYK":
            rotated = rotated.convert("RGB")
        target.parent.mkdir(parents=True, exist_ok=True)
        rotated.save(target, format="PNG")


async def rotate_saved_page(db, page: dict, direction: str) -> Path:
    """Save the page's image turned 90° and point the page at it, clearing its OCR text.

    Raises 409 if the page's image changed since `page` was read. Returns the
    new image's path; the caller re-reads the page with ocr_page.
    """
    original = Path(page["image_path"])
    if not original.is_file():
        raise HTTPException(404, "Page image is unavailable.")
    directory = Path(UPLOAD_DIR, "rotations", str(page["source_id"]))
    target = directory / f"{page['id']}-{uuid.uuid4().hex}.png"
    try:
        await asyncio.to_thread(save_rotated_image, original, target, direction)
        cursor = await db.execute(
            "UPDATE pages SET image_path=?, ocr_text=NULL, tongguocr_text=NULL, "
            "tongguocr_layout=NULL, paddleocr_text=NULL, ppocr_text=NULL, ppocr_layout=NULL, glosstrace_text=NULL WHERE id=? AND image_path=?",
            (str(target), page["id"], page["image_path"]),
        )
        if not cursor.rowcount:
            raise HTTPException(409, "This page has changed. Reload it before rotating.")
        await db.commit()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if original.parent == directory:
        original.unlink(missing_ok=True)
    return target


async def reindex_rotated_page(db, page_id: int, target: Path) -> bool:
    """OCR a rotated page and save the text, unless the page was rotated again meanwhile."""
    try:
        results = await ocr_page(str(target))
    except Exception as exc:
        print(f"OCR failed for rotated page {page_id}: {exc}")
        return False
    await db.execute(
        "UPDATE pages SET ocr_text=?, tongguocr_text=?, tongguocr_layout=?, paddleocr_text=?, "
        "ppocr_text=?, ppocr_layout=? WHERE id=? AND image_path=?", (*results, page_id, str(target)),
    )
    await db.commit()
    return all(value is not None for value in results)


@app.post("/api/pages/{page_id}/rotate")
async def rotate_page(page_id: int, direction: Literal["left", "right"], image_url: str = Form(...)):
    page = await get_page(page_id)
    if page["image_url"] != image_url:
        raise HTTPException(409, "This page has changed. Reload it before rotating.")
    db = await get_db()
    try:
        target = await rotate_saved_page(db, page, direction)
        return {"indexed": await reindex_rotated_page(db, page_id, target)}
    finally:
        await db.close()


class PageRef(BaseModel):
    id: int
    image_url: str


class BulkRotateInput(BaseModel):
    direction: Literal["left", "right"]
    pages: list[PageRef]


async def reindex_rotated_pages(rotated: list[tuple[int, Path]]):
    """Background re-read of pages rotated together, a few at a time."""
    slots = asyncio.Semaphore(PAGE_OCR_CONCURRENCY)

    async def one(page_id, target):
        async with slots:
            db = await get_db()
            try:
                await reindex_rotated_page(db, page_id, target)
            finally:
                await db.close()

    await asyncio.gather(*(one(page_id, target) for page_id, target in rotated))


@app.post("/api/sources/{source_id}/pages/rotate")
async def rotate_pages(source_id: int, body: BulkRotateInput, background_tasks: BackgroundTasks):
    """Rotate several pages of one source; their OCR is redone in the background.

    Each page is rotated on its own: one that fails (changed since the viewer
    loaded it, image missing) is reported in "failed" and the rest still turn.
    """
    if not body.pages:
        raise HTTPException(422, "No pages selected.")
    done, failed, rotated = [], [], []
    db = await get_db()
    try:
        for ref in body.pages:
            try:
                page = await get_page(ref.id)
                if page["source_id"] != source_id:
                    raise HTTPException(404, "Page not found")
                if page["image_url"] != ref.image_url:
                    raise HTTPException(409, "This page has changed. Reload it before rotating.")
                target = await rotate_saved_page(db, page, body.direction)
            except HTTPException as exc:
                failed.append({"id": ref.id, "error": exc.detail})
                continue
            except Exception as exc:
                failed.append({"id": ref.id, "error": str(exc) or type(exc).__name__})
                continue
            rotated.append((ref.id, target))
            done.append({"id": ref.id, "image_url": get_image_url(str(target))})
    finally:
        await db.close()
    if rotated:
        background_tasks.add_task(reindex_rotated_pages, rotated)
    return {"rotated": done, "failed": failed}


def write_pages_zip(zip_path: Path, entries: list[tuple[Path, str]]):
    # Scans are already compressed; storing them is as small and much faster.
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as archive:
        for path, name in entries:
            archive.write(path, name)


@app.post("/api/sources/{source_id}/pages/download")
async def download_pages(source_id: int, page_ids: list[int] = Form(...)):
    """A zip of the chosen pages' images, named by page number in the source."""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT title, url FROM sources WHERE id = ?", (source_id,))
        source = await cursor.fetchone()
        if not source:
            raise HTTPException(404, "Source not found")
        cursor = await db.execute(
            "SELECT id, image_path FROM pages WHERE source_id = ? ORDER BY id ASC", (source_id,)
        )
        rows = await cursor.fetchall()
    finally:
        await db.close()
    wanted = set(page_ids)
    width = max(3, len(str(len(rows))))
    entries = []
    for number, row in enumerate(rows, 1):
        path = Path(row["image_path"] or "")
        if row["id"] in wanted and path.is_file():
            entries.append((path, f"page-{number:0{width}d}{path.suffix.lower()}"))
    if not entries:
        raise HTTPException(404, "None of the selected page images are available.")

    # Untitled uploads are named after their file ("upload://家譜.pdf").
    label = source["title"] or Path((source["url"] or "").rstrip("/").rsplit("/", 1)[-1]).stem
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", label).strip("_.") or f"source-{source_id}"
    handle, zip_name = tempfile.mkstemp(suffix=".zip")
    os.close(handle)
    zip_path = Path(zip_name)
    try:
        await asyncio.to_thread(write_pages_zip, zip_path, entries)
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"{name}-pages.zip",
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )


@app.post("/clear-database")
async def clear_database(request: Request):
    await clear_db()
    # Return empty source list and refresh the page
    return templates.TemplateResponse(
        request=request,
        name="partials/source_list.html",
        context={"request": request, "sources": [], "topics": [], "selected_topic_id": None},
    )
