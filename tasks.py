import asyncio
import functools
import os
import sys
import traceback
import requests
import base64
import re
import pymupdf
from PIL import Image
from HunyuanOCR.HunyuanOCR import extractText
from TongGuOCR import TongGuOCR
from PaddleOCRVL import PaddleOCRVL
from PPOCRv6 import PPOCRv6
import ocr_engines
print(os.path.join(os.path.dirname(__file__), 'CamoufoxScraping'))
# Add CamoufoxScraping to the path so we can import the scrapers
sys.path.append(os.path.join(os.path.dirname(__file__), 'CamoufoxScraping'))

from Scraping import FamilySearch, MCR, hanji_news, mofang, nlc, taiwan_historica, ztzupu
from database import claim_saved_requests, forget_saved_requests, get_db

# How many sources from one website may scrape at once, and separately how many
# may be OCR'd at once. A source gives up its scraping slot as soon as its images
# are downloaded, so the next one scrapes while it is still being read. Sources from
# different websites (FamilySearch, MyChinaRoots, ZtZupu, 23mofang, NLC, TaiwanHistorica, uploads) run side by
# side; more from the same site wait in submission order with status 'Pending'.
# One per site by default so each site sees a single browser or download burst.
MAX_CONCURRENT_SOURCES_PER_SITE = max(1, int(os.environ.get("MAX_CONCURRENT_SOURCES_PER_SITE", "1")))
_site_slots: dict[str, asyncio.Semaphore] = {}
_ocr_slots: dict[str, asyncio.Semaphore] = {}
# How many pages of one source are read at once. All three engines share one
# GPU, so this only helps until the GPU is saturated: on an RTX 5060 Ti, 4 pages
# in flight read ~25% faster than 1 (26 vs 35 s/page), while 2 was no faster.
# TongGuOCR reads one page at a time and queues the rest.
PAGE_OCR_CONCURRENCY = max(1, int(os.environ.get("PAGE_OCR_CONCURRENCY", "4")))
# Leave TongGuOCR out while adding books. The three engines don't fit on a 16 GB
# card together when all are busy, and it is the slowest; run reindex_tongguocr.py
# afterwards to fill in its text.
SKIP_TONGGUOCR = os.environ.get("SKIP_TONGGUOCR", "").strip().lower() in {"1", "true", "yes", "on"}
# Sources searched by the website's own catalog text; adding one starts no OCR.
CATALOG_ONLY_CATEGORIES = {"HanjiNews"}


# Live progress of sources being worked on, by source id. Jobs only live in
# this process, so this is kept in memory rather than in the database:
#   downloaded / download_total  page images saved by the scraper, and how many
#                                the book has (None when the site doesn't say)
#   ocr_done / ocr_total         pages OCR'd and saved, and pages queued for OCR
# Entries are dropped when a source finishes or fails.
progress: dict[int, dict] = {}


def start_progress(source_id: int, download_total: int | None = None, ocr_total: int = 0):
    progress[source_id] = {
        "downloaded": 0,
        "download_total": download_total,
        "ocr_done": 0,
        "ocr_total": ocr_total,
    }


def update_progress(source_id: int, **changes):
    if source_id in progress:
        progress[source_id].update(changes)


def bump_progress(source_id: int, key: str, by: int = 1):
    if source_id in progress:
        progress[source_id][key] += by


def site_slots(category: str) -> asyncio.Semaphore:
    """The semaphore limiting concurrent scrapes (or upload/import jobs) for one website (category)."""
    if category not in _site_slots:
        _site_slots[category] = asyncio.Semaphore(MAX_CONCURRENT_SOURCES_PER_SITE)
    return _site_slots[category]


def ocr_slots(category: str) -> asyncio.Semaphore:
    """The semaphore limiting how many of one website's scraped sources are OCR'd at once.

    Without it, every book scraped while an earlier one is still being read
    would add another PAGE_OCR_CONCURRENCY pages to the GPU's load.
    """
    if category not in _ocr_slots:
        _ocr_slots[category] = asyncio.Semaphore(MAX_CONCURRENT_SOURCES_PER_SITE)
    return _ocr_slots[category]


def format_error(exc: Exception) -> str:
    """Build a short, human-readable reason for a failed source.

    Kept concise since it surfaces in a hover tooltip on the source list. The
    exception type is included because some errors (e.g. TimeoutError) carry an
    empty message that would otherwise be useless on its own.
    """
    message = str(exc).strip()
    reason = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return reason[:500]


async def run_tongguocr(image_path: str) -> tuple[str | None, str | None]:
    """TongGuOCR (text, layout JSON) for a page, or (None, None) on failure.

    TongGuOCR is a second index alongside HunyuanOCR, so a failure here must not
    fail the whole source; reindex_tongguocr.py picks up any NULL pages later.
    """
    try:
        return await asyncio.to_thread(TongGuOCR.recognize, image_path)
    except Exception as exc:
        print(f"TongGuOCR failed for {image_path}: {format_error(exc)}")
        return None, None


async def run_paddleocr(image_path: str) -> str | None:
    """PaddleOCR-VL text for a page, or None on failure.

    Like TongGuOCR, a failure leaves the column NULL for reindex_paddleocr.py
    to fill in later rather than failing the source.
    """
    try:
        return await asyncio.to_thread(PaddleOCRVL.recognize, image_path)
    except Exception as exc:
        print(f"PaddleOCR-VL failed for {image_path}: {format_error(exc)}")
        return None


async def run_ppocr(image_path: str) -> tuple[str | None, str | None]:
    """PP-OCRv6 (text, layout JSON) for a page, or (None, None) on failure, for reindex_engine.py to fill in."""
    try:
        return await asyncio.to_thread(PPOCRv6.recognize, image_path)
    except Exception as exc:
        print(f"PP-OCRv6 failed for {image_path}: {format_error(exc)}")
        return None, None


async def skip_engine() -> tuple[None, None]:
    return None, None


async def ocr_page(image_path: str, use_tongguocr: bool = True) -> tuple:
    """Read one page with the engines: (Hunyuan, TongGuOCR text, TongGuOCR layout, PaddleOCR-VL,
    PP-OCRv6 text, PP-OCRv6 layout).

    Without TongGuOCR its two values are None, which reindex_tongguocr.py fills in later.
    GlossTrace never runs here: it doesn't fit on the GPU beside the others, so reindex_engine.py adds its text.
    """
    # Engines stopped for being idle are started one at a time first; starting
    # them all at once from the parallel calls below can starve one of memory.
    engines = ("hunyuan", "paddleocr") + (("tongguocr",) if use_tongguocr else ()) + ("ppocr",)
    await asyncio.to_thread(ocr_engines.ensure_all, engines)
    # The engines are separate servers, so run them side by side.
    ocr_text, (tongguocr_text, tongguocr_layout), paddleocr_text, (ppocr_text, ppocr_layout) = await asyncio.gather(
        asyncio.to_thread(extractText, image_path),
        run_tongguocr(image_path) if use_tongguocr else skip_engine(),
        run_paddleocr(image_path),
        run_ppocr(image_path),
    )
    return ocr_text, tongguocr_text, tongguocr_layout, paddleocr_text, ppocr_text, ppocr_layout


def is_image_file(path: str) -> bool:
    """Whether path holds a real image; Pillow only reads its header.

    Blocked ZtZupu pages are HTML error pages under a .jpg name (scrapes from
    before the scraper skipped them left these on disk), and the OCR engines
    fail the whole source on them.
    """
    try:
        with Image.open(path):
            return True
    except Exception:
        return False


async def save_page(source_id: int, image_path: str, ocr_results: tuple):
    # Open a fresh connection for each image to avoid long locks
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO pages (source_id, image_path, ocr_text, tongguocr_text, tongguocr_layout, paddleocr_text,"
            " ppocr_text, ppocr_layout) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (source_id, image_path, *ocr_results),
        )
        await db.commit()
    finally:
        await db.close()


async def ocr_pages(source_id: int, image_paths: "list[str] | asyncio.Queue"):
    """OCR a source's pages PAGE_OCR_CONCURRENCY at a time, saving them in page order.

    image_paths is either a list, or a queue that a scraper feeds as each image
    is downloaded and ends with None, so OCR can start on the first page while
    the rest of the book is still downloading. A path seen twice is read once.

    The viewer and text export order pages by row id, so a page that finishes
    early waits for the pages before it to be saved first. If a page fails, the
    pages still being read are abandoned and the error fails the source. A file
    that isn't a readable image (such as a blocked ZtZupu page) is skipped.
    """
    if isinstance(image_paths, asyncio.Queue):
        incoming = image_paths
    else:
        incoming = asyncio.Queue()
        for path in image_paths:
            incoming.put_nowait(path)
        incoming.put_nowait(None)

    slots = asyncio.Semaphore(PAGE_OCR_CONCURRENCY)
    in_order: asyncio.Queue = asyncio.Queue()  # (path, read task) in arrival order, then None
    reads: list[asyncio.Task] = []
    seen: set[str] = set()

    async def read(image_path: str) -> tuple:
        async with slots:
            print(f"Processing {image_path}...")
            return await ocr_page(image_path, use_tongguocr=not SKIP_TONGGUOCR)

    async def save_in_order():
        while (item := await in_order.get()) is not None:
            image_path, page_read = item
            await save_page(source_id, image_path, await page_read)
            bump_progress(source_id, "ocr_done")

    saver = asyncio.create_task(save_in_order())
    try:
        while True:
            # Wait for the next image, but stop as soon as a page fails rather
            # than only noticing when the next image turns up.
            next_path = asyncio.create_task(incoming.get())
            await asyncio.wait({next_path, saver}, return_when=asyncio.FIRST_COMPLETED)
            if not next_path.done():
                next_path.cancel()
                saver.result()  # the saver only stops early by raising a page's error
            image_path = next_path.result()
            if image_path is None:
                break
            key = os.path.normcase(os.path.abspath(image_path))
            if key in seen:
                continue
            seen.add(key)
            if not is_image_file(image_path):
                print(f"Skipping {image_path}: not a readable image (blocked page?)")
                continue
            page_read = asyncio.create_task(read(image_path))
            reads.append(page_read)
            update_progress(source_id, ocr_total=len(reads))
            in_order.put_nowait((image_path, page_read))
        in_order.put_nowait(None)
        await saver
    finally:
        for task in (*reads, saver):
            task.cancel()
        # Collect the cancelled tasks so their errors aren't reported as unhandled.
        await asyncio.gather(*reads, saver, return_exceptions=True)


def page_sort_key(filename: str) -> list:
    """Sort 2.jpg before 10.jpg, so numbered pages keep the book's order."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", filename)]


def image_files(image_dir: str) -> list[str]:
    """The page images in a scraped book's directory, in page order."""
    return [
        os.path.join(image_dir, filename)
        for filename in sorted(os.listdir(image_dir), key=page_sort_key)
        if filename.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))
    ]


def render_pdf_pages(pdf_path: str, output_dir: str) -> list[str]:
    """Render each PDF page at a readable resolution for the vision OCR model."""
    os.makedirs(output_dir, exist_ok=True)
    rendered_pages = []
    with pymupdf.open(pdf_path) as document:
        for page_number, page in enumerate(document, start=1):
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
            output_path = os.path.join(output_dir, f"page_{page_number:04d}.png")
            pixmap.save(output_path)
            rendered_pages.append(output_path)
    return rendered_pages


async def process_uploaded_files(source_id: int, file_paths: list[str]):
    """OCR uploaded image files and rasterize PDFs into OCR-ready page images."""
    async with site_slots("Upload"):
        start_progress(source_id)
        try:
            await _process_uploaded_files(source_id, file_paths)
        finally:
            progress.pop(source_id, None)


async def _process_uploaded_files(source_id: int, file_paths: list[str]):
    try:
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sources SET status = 'Preparing files', error = NULL WHERE id = ?",
                (source_id,),
            )
            await db.commit()
        finally:
            await db.close()

        image_paths = []
        for file_path in file_paths:
            if file_path.lower().endswith(".pdf"):
                rendered_dir = os.path.join(os.path.dirname(file_path), "rendered")
                image_paths.extend(await asyncio.to_thread(render_pdf_pages, file_path, rendered_dir))
            else:
                image_paths.append(file_path)

        db = await get_db()
        try:
            await db.execute("UPDATE sources SET status = 'Running OCR' WHERE id = ?", (source_id,))
            await db.commit()
        finally:
            await db.close()

        await ocr_pages(source_id, image_paths)

        db = await get_db()
        try:
            await db.execute("UPDATE sources SET status = 'Completed' WHERE id = ?", (source_id,))
            await db.commit()
        finally:
            await db.close()
    except Exception as exc:
        print(f"Failed to OCR uploaded source {source_id}: {exc}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sources SET status = 'Failed', error = ? WHERE id = ?",
                (format_error(exc), source_id),
            )
            await db.commit()
        finally:
            await db.close()

async def process_downloaded_source(source_id: int, image_dir: str):
    """OCR a book whose images were downloaded elsewhere and are already in image_dir."""
    async with site_slots("Import"):
        start_progress(source_id)
        try:
            image_paths = image_files(image_dir) if os.path.isdir(image_dir) else []
            update_progress(source_id, downloaded=len(image_paths), download_total=len(image_paths))
            if not image_paths:
                raise FileNotFoundError(f"No page images in {image_dir}")
            await set_source_status(source_id, "Running OCR")
            await ocr_pages(source_id, image_paths)
            await set_source_status(source_id, "Completed")
        except Exception as exc:
            print(f"Failed to OCR imported source {source_id}: {exc}")
            db = await get_db()
            try:
                await db.execute(
                    "UPDATE sources SET status = 'Failed', error = ? WHERE id = ?",
                    (format_error(exc), source_id),
                )
                await db.commit()
            finally:
                await db.close()
        finally:
            progress.pop(source_id, None)


def run_scraper_sync(category: str, url: str, on_image=None, on_total=None, on_saved=None,
                     on_details=None, on_books=None, first_image=None, last_image=None) -> str | None:
    """Scrape one book and return the directory its page images were saved in.

    FamilySearch, MyChinaRoots, 23mofang, NLC and TaiwanHistorica download pages one after another and call
    on_image(path) as each is saved, so OCR can start right away. ZtZupu
    downloads pages in parallel, out of order, so its pages are only picked up
    from the returned directory once the whole book is downloaded.

    on_total(n) is called once the scraper knows how many pages the book has,
    and on_saved() as ZtZupu saves each page. 23mofang, NLC and TaiwanHistorica also call on_details(text)
    with what the site says about the book, and 23mofang on_books(urls) when the link is a
    family with several books, of which it then downloads only the first.
    first_image and last_image limit a FamilySearch film link to those images.
    """
    print(f"Running scraper for {category} with URL: {url}")
    try:
        if category == "FamilySearch":
            saved_dirs = FamilySearch.main([url], on_image=on_image, on_total=on_total,
                                           first_image=first_image, last_image=last_image)
        elif category == "MyChinaRoots":
            saved_dirs = MCR.main([url.split("/")[-1]], on_image=on_image, on_total=on_total)
        elif category == "ZtZupu":
            saved_dirs = ztzupu.main([re.sub(r'[^\d]', '', url)], on_total=on_total, on_saved=on_saved)
        elif category == "23mofang":
            saved_dirs = mofang.main([url], on_image=on_image, on_total=on_total,
                                     on_details=on_details, on_books=on_books)
        elif category == "NLC":
            saved_dirs = nlc.main([url], on_image=on_image, on_total=on_total, on_details=on_details)
        elif category == "TaiwanHistorica":
            saved_dirs = taiwan_historica.main([url], on_image=on_image, on_total=on_total, on_details=on_details)
        elif category == "HanjiNews":
            saved_dirs = hanji_news.main([url], on_image=on_image, on_total=on_total,
                                         on_details=on_details, on_books=on_books)
        else:
            print(f"Unknown category {category}")
            return None
        return saved_dirs[0] if saved_dirs else None
    except Exception as e:
        print(f"Error during scraping: {e}")
        print(f"Error type: {type(e)}")
        print(f"Error: {e}")
        print(f"Traceback: {traceback.format_exc()}")  # full traceback
        raise e

async def process_jiapu_source(source_id: int, url: str, category: str):
    """Scrape a book once its website has a free slot, and OCR its pages.

    The website's slot is held only while scraping, so the next book from that
    site can start downloading while this one is still being OCR'd.
    """
    slot = site_slots(category)
    await slot.acquire()
    scraping = True

    def scrape_done():
        nonlocal scraping
        if scraping:
            scraping = False
            slot.release()

    try:
        start_progress(source_id)
        if category in CATALOG_ONLY_CATEGORIES:
            await _process_catalog_source(source_id, url, category)
        else:
            await _process_jiapu_source(source_id, url, category, scrape_done)
    finally:
        scrape_done()
        progress.pop(source_id, None)


class OCRStopped(Exception):
    """Raised in the scraper thread to abandon a scrape once its OCR has failed."""


async def set_source_status(source_id: int, status: str, title: str | None = None):
    db = await get_db()
    try:
        if title:
            await db.execute(
                # A title the user typed in wins over the scraped one.
                "UPDATE sources SET status = ?, title = CASE WHEN title_edited THEN title ELSE ? END"
                " WHERE id = ?",
                (status, title, source_id),
            )
        else:
            await db.execute("UPDATE sources SET status = ? WHERE id = ?", (status, source_id))
        await db.commit()
    finally:
        await db.close()


async def set_source_details(source_id: int, details: str):
    db = await get_db()
    try:
        await db.execute("UPDATE sources SET details = ? WHERE id = ?", (details, source_id))
        await db.commit()
    finally:
        await db.close()


# Jobs started outside a request (books found while scraping, saved requests); asyncio itself only keeps weak references.
_extra_jobs: set[asyncio.Task] = set()


async def split_into_books(source_id: int, category: str, urls: list[str]):
    """Give each book behind one link its own source, queued in order.

    The submitted source becomes the first book, taking that book's link so a
    retry fetches just that book. The others join its topic, except any whose
    link is already in the library.
    """
    db = await get_db()
    try:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("UPDATE sources SET url = ? WHERE id = ?", (urls[0], source_id))
        added = []
        for url in urls[1:]:
            cursor = await db.execute(
                "INSERT INTO sources (url, category, status, topic_id)"
                " SELECT ?, ?, 'Pending', topic_id FROM sources WHERE id = ?"
                " AND NOT EXISTS (SELECT 1 FROM sources WHERE url = ?)",
                (url, category, source_id, url),
            )
            if cursor.rowcount:
                added.append((cursor.lastrowid, url))
        await db.commit()
    finally:
        await db.close()
    for new_id, url in added:
        start_job(new_id, url, category)


def start_job(source_id: int, url: str, category: str):
    job = asyncio.create_task(process_jiapu_source(source_id, url, category))
    _extra_jobs.add(job)
    job.add_done_callback(_extra_jobs.discard)


async def start_saved_requests() -> int:
    """Queue the books that add_source saved while the app was off, oldest first.

    A request is only deleted once its job has started. If the app stops before
    that, the next start finds the request with the source it already made.
    """
    claimed = await claim_saved_requests()
    for source_id, url, category in claimed:
        start_job(source_id, url, category)
    await forget_saved_requests([source_id for source_id, _, _ in claimed])
    return len(claimed)


async def save_catalog_pages(source_id: int, image_dir: str):
    """Add a downloaded day's pages with their catalog text, replacing any saved before."""
    rows = [(source_id, path, text) for path, text in hanji_news.day_pages(image_dir)]
    if not rows:
        raise FileNotFoundError(f"No page catalog in {image_dir}")
    db = await get_db()
    try:
        await db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
        await db.executemany(
            "INSERT INTO pages (source_id, image_path, catalog_text) VALUES (?, ?, ?)", rows
        )
        await db.commit()
    finally:
        await db.close()


async def _process_catalog_source(source_id: int, url: str, category: str):
    """Scrape a source and save its pages with the site's text, without OCR."""
    loop = asyncio.get_running_loop()

    def on_total(total: int):
        loop.call_soon_threadsafe(functools.partial(update_progress, source_id, download_total=total))

    def on_image(image_path: str):
        loop.call_soon_threadsafe(bump_progress, source_id, "downloaded")

    def on_details(details: str):
        asyncio.run_coroutine_threadsafe(set_source_details(source_id, details), loop).result()

    def on_books(urls: list[str]):
        asyncio.run_coroutine_threadsafe(split_into_books(source_id, category, urls), loop).result()

    try:
        await set_source_status(source_id, "Scraping")
        image_dir = await asyncio.to_thread(
            run_scraper_sync, category, url, on_image, on_total, None, on_details, on_books
        )
        await save_catalog_pages(source_id, image_dir)
        await set_source_status(source_id, "Completed", f"臺灣日日新報 {os.path.basename(os.path.normpath(image_dir))}")
    except Exception as e:
        print(f"Failed to process source {source_id}: {e}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sources SET status = 'Failed', error = ? WHERE id = ?",
                (format_error(e), source_id),
            )
            await db.commit()
        finally:
            await db.close()


async def _process_jiapu_source(source_id: int, url: str, category: str, scrape_done):
    """Scrape and OCR one book, calling scrape_done() once the website is no longer in use."""
    loop = asyncio.get_running_loop()
    incoming: asyncio.Queue = asyncio.Queue()
    ocr_task: asyncio.Task | None = None
    first_image = True
    scraped = False  # the scraper has finished
    reading = False  # this source has its turn at OCR
    status_lock = asyncio.Lock()

    async def show_status(title: str | None = None):
        # The scrape and the OCR turn advance independently, so work the status
        # out from both, under a lock so an older one is never written last.
        async with status_lock:
            if scraped:
                status = "Running OCR" if reading else "Waiting for OCR"
            else:
                status = "Scraping + OCR" if reading and not first_image else "Scraping"
            await set_source_status(source_id, status, title)

    async def read_pages():
        """OCR the pages once earlier books from this website have been read."""
        nonlocal reading
        async with ocr_slots(category):
            reading = True
            await show_status()
            await ocr_pages(source_id, incoming)

    async def accept_image(image_path: str):
        nonlocal first_image
        if ocr_task.done():
            raise OCRStopped("OCR stopped, so the scrape was abandoned.")
        if first_image:
            first_image = False
            # The scrapers save each book into a directory named after it.
            title = os.path.basename(os.path.dirname(image_path))
            await show_status(title)
        bump_progress(source_id, "downloaded")
        incoming.put_nowait(image_path)

    def on_total(total: int):
        """Called from the scraper's thread once it knows the book's page count."""
        # call_soon_threadsafe takes no keyword arguments, so bind them first.
        loop.call_soon_threadsafe(functools.partial(update_progress, source_id, download_total=total))

    def on_saved():
        """Called from ZtZupu's thread for each page saved (it has no on_image)."""
        loop.call_soon_threadsafe(bump_progress, source_id, "downloaded")

    def on_details(details: str):
        asyncio.run_coroutine_threadsafe(set_source_details(source_id, details), loop).result()

    def on_books(urls: list[str]):
        asyncio.run_coroutine_threadsafe(split_into_books(source_id, category, urls), loop).result()

    def on_image(image_path: str):
        """Called from the scraper's thread each time it saves a page image."""
        # Wait for accept_image so images are queued in the order they arrive,
        # and so an OCR failure stops the scraper at its next image.
        asyncio.run_coroutine_threadsafe(accept_image(image_path), loop).result()

    try:
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sources SET status = 'Scraping', error = NULL WHERE id = ?", (source_id,)
            )
            # Kept with the source, so a retry downloads the same images.
            cursor = await db.execute("SELECT first_image, last_image FROM sources WHERE id = ?", (source_id,))
            image_range = tuple(await cursor.fetchone() or (None, None))
            await db.commit()
        finally:
            await db.close()

        ocr_task = asyncio.create_task(read_pages())

        # Run the synchronous scraper in a separate thread so it doesn't block the event loop
        image_dir = await asyncio.to_thread(
            run_scraper_sync, category, url, on_image, on_total, on_saved, on_details, on_books, *image_range
        )
        scraped = True
        scrape_done()

        # Record the book's title from the directory the scraper returns.
        # normpath first so a trailing separator does not yield an empty name.
        title = os.path.basename(os.path.normpath(image_dir)) if image_dir else None
        await show_status(title)
        # The scrape is over, so whatever it saved is the book's full page count.
        if source_id in progress and progress[source_id]["download_total"] is None:
            update_progress(source_id, download_total=progress[source_id]["downloaded"])

        # Queue any page the scraper didn't report as it went (all of ZtZupu's);
        # pages OCR already has are skipped.
        if image_dir and os.path.isdir(image_dir):
            for image_path in image_files(image_dir):
                incoming.put_nowait(image_path)
        else:
            print(f"No image directory returned from scraper: {image_dir}")
        incoming.put_nowait(None)
        await ocr_task

        await set_source_status(source_id, "Completed")
    except Exception as e:
        # When OCR failed first, the scrape was abandoned because of it, so
        # OCR's error is the real reason.
        if ocr_task and ocr_task.done() and not ocr_task.cancelled() and ocr_task.exception():
            e = ocr_task.exception()
        elif ocr_task:
            # Give up its turn at OCR first, so that can't overwrite 'Failed'.
            ocr_task.cancel()
            await asyncio.gather(ocr_task, return_exceptions=True)
        print(f"Failed to process source {source_id}: {e}")
        db = await get_db()
        try:
            await db.execute(
                "UPDATE sources SET status = 'Failed', error = ? WHERE id = ?",
                (format_error(e), source_id),
            )
            await db.commit()
        finally:
            await db.close()
    finally:
        if ocr_task and not ocr_task.done():
            ocr_task.cancel()
            await asyncio.gather(ocr_task, return_exceptions=True)
