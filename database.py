import aiosqlite
import os

DB_PATH = "jiapu.db"

# Books that add_source was asked for while the web app was off. They stay out of
# sources until the app starts them, as fail_interrupted_sources() would fail them
# there. source_id is set once the app has made the request's source.
SAVED_REQUESTS_TABLE = """
    CREATE TABLE IF NOT EXISTS saved_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT NOT NULL,
        category TEXT NOT NULL,
        topic_id INTEGER,
        first_image INTEGER,
        last_image INTEGER,
        source_id INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        # Enable WAL mode for better concurrency
        await db.execute("PRAGMA journal_mode=WAL")
        # Set synchronous mode to NORMAL for faster writes
        await db.execute("PRAGMA synchronous=NORMAL")
        # Increase the cache size for better performance
        await db.execute("PRAGMA cache_size=10000")
        
        await db.execute("""
            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Pending',
                title TEXT,
                error TEXT,
                topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migrate pre-existing databases created before these columns existed
        cursor = await db.execute("PRAGMA table_info(sources)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "topic_id" not in columns:
            await db.execute(
                "ALTER TABLE sources ADD COLUMN topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL"
            )
        if "title" not in columns:
            await db.execute("ALTER TABLE sources ADD COLUMN title TEXT")
        if "error" not in columns:
            await db.execute("ALTER TABLE sources ADD COLUMN error TEXT")
        # Set for books downloaded elsewhere (download_only.py) and imported
        # with their images already on disk: OCR, and any retry, reads this
        # folder instead of downloading the book again.
        if "image_dir" not in columns:
            await db.execute("ALTER TABLE sources ADD COLUMN image_dir TEXT")
        # 1 once the user has renamed the source, so that scraping it again
        # doesn't put the book's folder name back.
        if "title_edited" not in columns:
            await db.execute("ALTER TABLE sources ADD COLUMN title_edited INTEGER NOT NULL DEFAULT 0")
        # What the website says about the book (hall name, ancestors, generation
        # poem...), one fact per line. Only the 23mofang, NLC and
        # Taiwan Historica scrapers fill it in.
        if "details" not in columns:
            await db.execute("ALTER TABLE sources ADD COLUMN details TEXT")
        # The part of a FamilySearch film to download; NULL means from its first
        # image, or to its last.
        for column in ("first_image", "last_image"):
            if column not in columns:
                await db.execute(f"ALTER TABLE sources ADD COLUMN {column} INTEGER")
        await db.execute(SAVED_REQUESTS_TABLE)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_sources_topic_id ON sources(topic_id)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER,
                image_path TEXT NOT NULL,
                ocr_text TEXT,
                FOREIGN KEY(source_id) REFERENCES sources(id)
            )
        """)
        # Second OCR engine. ocr_text holds HunyuanOCR's output; tongguocr_text
        # holds TongGuOCR's, and tongguocr_layout the JSON list of detected text
        # columns (box + per-column text) the viewer uses to locate words. Both
        # stay NULL until the page has been run through TongGuOCR
        # (reindex_tongguocr.py fills in any that are missing).
        cursor = await db.execute("PRAGMA table_info(pages)")
        page_columns = {row[1] for row in await cursor.fetchall()}
        if "tongguocr_text" not in page_columns:
            await db.execute("ALTER TABLE pages ADD COLUMN tongguocr_text TEXT")
        if "tongguocr_layout" not in page_columns:
            await db.execute("ALTER TABLE pages ADD COLUMN tongguocr_layout TEXT")
        # Third engine: PaddleOCR-VL-1.8's page text. NULL until the page has
        # been through it (reindex_paddleocr.py fills in any that are missing).
        if "paddleocr_text" not in page_columns:
            await db.execute("ALTER TABLE pages ADD COLUMN paddleocr_text TEXT")
        # PP-OCRv6's text and every line's box, and GlossTrace's text. NULL until read
        # (reindex_engine.py fills in any that are missing).
        for column in ("ppocr_text", "ppocr_layout", "glosstrace_text"):
            if column not in page_columns:
                await db.execute(f"ALTER TABLE pages ADD COLUMN {column} TEXT")
        # Text the website itself gives for a page (a newspaper database's article
        # titles, authors and keywords), searchable without OCR. NULL elsewhere.
        if "catalog_text" not in page_columns:
            await db.execute("ALTER TABLE pages ADD COLUMN catalog_text TEXT")
        # Source lists count each source's pages, and the viewer reads them by source.
        await db.execute("CREATE INDEX IF NOT EXISTS idx_pages_source_id ON pages(source_id)")
        await backfill_source_titles(db)
        await db.commit()


def title_from_image_path(image_path: str) -> str:
    """The scrapers save each book into a directory named after the book, so the
    parent directory of any page image is that book's title."""
    if not image_path:
        return ""

    # Normalize first: rows written on Windows hold backslashes, which
    # os.path.dirname would not treat as separators on Linux or macOS.
    normalized = image_path.replace("\\", "/")
    return os.path.basename(os.path.dirname(normalized))


async def backfill_source_titles(db):
    """Fill in titles for scraped sources that predate the title column.

    Uploads are skipped: their images live in uploads/source_<id>/, so the
    parent directory is an id rather than anything readable. The source list
    already shows the uploaded filename for those.
    """
    cursor = await db.execute("""
        SELECT s.id, MIN(p.image_path)
        FROM sources s
        JOIN pages p ON p.source_id = s.id
        WHERE s.title IS NULL AND s.category != 'Upload'
        GROUP BY s.id
    """)

    for source_id, sample_path in await cursor.fetchall():
        title = title_from_image_path(sample_path)
        if title:
            await db.execute(
                "UPDATE sources SET title = ? WHERE id = ?", (title, source_id)
            )

async def fail_interrupted_sources():
    """Mark sources left mid-pipeline by a previous server run as Failed.

    Source jobs only live in the server process, so after a restart nothing will
    ever pick up a 'Pending', 'Scraping' or 'Running OCR' row again. Failing them
    lets the user retry, which clears any partial pages first. Call this only at
    server startup, before any new job can start.
    """
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        cursor = await db.execute(
            "UPDATE sources SET status = 'Failed', error = ?"
            " WHERE status NOT IN ('Completed', 'Failed')",
            ("Interrupted: the server stopped before this source finished.",),
        )
        await db.commit()
        return cursor.rowcount


async def save_request(path, url, category, topic_id=None, first_image=None, last_image=None):
    """Keep a book for the web app to add when it next starts; returns (request id, whether it is new).

    The same request made twice is kept once. Raises LookupError for an unknown topic.
    path is the app's database: the caller isn't the app, so DB_PATH may not lead there.
    """
    async with aiosqlite.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=30.0) as db:
        await db.execute(SAVED_REQUESTS_TABLE)
        await db.execute("BEGIN IMMEDIATE")
        if topic_id is not None:
            cursor = await db.execute("SELECT 1 FROM topics WHERE id = ?", (topic_id,))
            if not await cursor.fetchone():
                raise LookupError("Topic not found")
        cursor = await db.execute(
            "SELECT id FROM saved_requests WHERE source_id IS NULL AND url = ? AND topic_id IS ?"
            " AND first_image IS ? AND last_image IS ?", (url, topic_id, first_image, last_image))
        if row := await cursor.fetchone():
            return row[0], False
        cursor = await db.execute(
            "INSERT INTO saved_requests (url, category, topic_id, first_image, last_image) VALUES (?, ?, ?, ?, ?)",
            (url, category, topic_id, first_image, last_image))
        await db.commit()
        return cursor.lastrowid, True


async def claim_saved_requests() -> list[tuple[int, str, str]]:
    """Give each saved request a Pending source; returns (source id, url, category), oldest first.

    A request that already has a source, from a start that was cut short, keeps it.
    A topic deleted since the request was saved leaves the source unassigned.
    """
    claimed = []
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.execute("BEGIN IMMEDIATE")
        requests = await db.execute_fetchall("SELECT id, url, category, source_id FROM saved_requests ORDER BY id")
        for request_id, url, category, source_id in requests:
            if source_id is not None:
                cursor = await db.execute(
                    "UPDATE sources SET status = 'Pending', error = NULL WHERE id = ? AND status != 'Completed'",
                    (source_id,))
                if not cursor.rowcount:  # already done, or deleted by the user
                    await db.execute("DELETE FROM saved_requests WHERE id = ?", (request_id,))
                    continue
                await db.execute("DELETE FROM pages WHERE source_id = ?", (source_id,))
            else:
                cursor = await db.execute(
                    "INSERT INTO sources (url, category, status, topic_id, first_image, last_image)"
                    " SELECT url, category, 'Pending', (SELECT id FROM topics WHERE id = topic_id),"
                    " first_image, last_image FROM saved_requests WHERE id = ?", (request_id,))
                source_id = cursor.lastrowid
                await db.execute("UPDATE saved_requests SET source_id = ? WHERE id = ?", (source_id, request_id))
            claimed.append((source_id, url, category))
        await db.commit()
    return claimed


async def forget_saved_requests(source_ids: list[int]):
    async with aiosqlite.connect(DB_PATH, timeout=30.0) as db:
        await db.executemany("DELETE FROM saved_requests WHERE source_id = ?", [(i,) for i in source_ids])
        await db.commit()


async def get_db():
    db = await aiosqlite.connect(DB_PATH, timeout=30.0)
    db.row_factory = aiosqlite.Row
    return db

async def clear_db():
    """Clear all data from the database tables"""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM pages")
        await db.execute("DELETE FROM sources")
        await db.execute("DELETE FROM topics")
        await db.execute("DELETE FROM saved_requests")
        await db.commit()
