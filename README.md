# Genealogy Tools

A local web app for collecting Chinese genealogy books (族譜 / *jiapu*), running OCR
over their pages, and searching the extracted text across every book you have gathered.

Sources come from two places: scraped from FamilySearch, MyChinaRoots, ZtZupu, 23mofang (23魔方), the
National Library of China (read.nlc.cn), Taiwan Historica (國史館臺灣文獻館) and 漢珍知識網 (臺灣日日新報) by submitting a link, or uploaded directly as photos and PDFs. Either way the pages land in
the same pipeline, get transcribed by a local vision OCR model, and become searchable.
Search understands that Simplified and Traditional forms of a character are the same
query, and can optionally widen further to cover characters the OCR model tends to
confuse.

The web app and OCR model run on your own machine. During ordinary web app use, no page images
leave the host.

---

## Architecture

**Stack:** FastAPI + Jinja2 templates, with [HTMX](https://htmx.org/) driving the
frontend. Most endpoints return HTML fragments rather than JSON, which the page swaps in
place — there is no separate frontend build. Tailwind and HTMX load from CDNs, so the UI
needs a network connection even though the data does not.

**Storage:** SQLite (`jiapu.db`) accessed asynchronously through `aiosqlite`, in WAL mode.
Connections are opened per operation and closed immediately, which keeps the long-running
OCR background tasks from holding write locks.

**Concurrency:** Scraping and OCR are slow and synchronous, so they run as FastAPI
background tasks and push their blocking work onto threads via `asyncio.to_thread`. The
web server stays responsive, and the UI polls `/sources` every 5 seconds to show progress.
Only one source per website scrapes at a time (`MAX_CONCURRENT_SOURCES_PER_SITE`, default 1),
so a FamilySearch book and a MyChinaRoots book run side by side, while a second FamilySearch
book waits as `Pending`. It starts scraping as soon as the first has finished downloading,
even if the first is still being OCR'd. OCR has its own queue with the same limit per website,
so books that download faster than they are read don't pile onto the GPU. Uploads count as their own site. These tasks live only in the
server process, so on startup any source left unfinished by a previous run is marked
`Failed` and can be retried.

### Data model (`database.py`)

| Table | Purpose |
|---|---|
| `topics` | Optional grouping. A name, unique case-insensitively. |
| `sources` | One book or upload batch: `url`, `category`, processing `status`, a nullable `topic_id`, and a `title`. |
| `pages` | One image per row: `source_id`, `image_path`, and the extracted `ocr_text`. |

`init_db()` runs on startup and is idempotent. It also carries small migrations that add
`sources.topic_id` and `sources.title` to databases created before those columns existed,
so an older `jiapu.db` keeps working without manual intervention.

**Titles.** The scrapers save each book into a directory named after the book, so
`process_jiapu_source` records that directory name as the source's `title` — which is what
the UI shows, with the URL demoted to secondary text. A one-time backfill in `init_db()`
derives titles for older scraped sources from the parent directory of their page images.
Sources with no pages (a failed scrape) have no title and fall back to displaying the URL.
Any source can be renamed from the source lists or the viewer; that sets `title_edited`, so a
retry keeps the new title. Folders and files on disk keep their names.
Uploads are excluded from the backfill, since their parent directory is just `source_<id>`;
they continue to show the uploaded filename.

A source's `status` walks through `Pending` → `Scraping` → `Scraping + OCR` → `Running OCR`
→ `Completed`, or lands on `Failed`. FamilySearch, MyChinaRoots, 23mofang, NLC and Taiwan Historica report each page as it
downloads, so OCR starts on the first page while the rest of the book is still downloading
(`Scraping + OCR`). ZtZupu downloads pages in parallel and out of order, so its pages are
OCR'd once the whole book is down. A book downloaded while an earlier one from its website is
still being read shows `Waiting for OCR` until its turn. Uploads use `Saving upload` → `Preparing files` → `Running OCR`.
The status column is how the UI reports progress, since the actual work happens out of band.

### Pipelines (`tasks.py`)

**Scraped sources.** `POST /add-source` categorizes the URL by domain, inserts a `Pending`
row, and returns immediately. In the background, `process_jiapu_source` dispatches to the
matching scraper in `Scraping/` — FamilySearch, MyChinaRoots, 23mofang and NLC drive a real browser via
[Camoufox](https://github.com/daijro/camoufox), ZtZupu and Taiwan Historica are plain HTTP — and each returns a
directory of downloaded page images. Those are then OCR'd up to `PAGE_OCR_CONCURRENCY`
pages at a time (default 4), with the three OCR engines reading each page in parallel.
Pages are saved in book order regardless of which finishes first, since the viewer orders
pages by row id.

**23mofang links.** Either kind works, with no account: a family's page
(`/ancestry/family/<id>`) or one book's image viewer (`/ancestry/genealogy-images?relateId=<id>`).
A family's page can list several books or volumes (some have more than 20). Each becomes its own
source in the same topic, so use the viewer link to get only one. The site's notes on the
family (堂號, 字輩, 始祖, 始遷祖...) are saved in `sources.details` and shown under
**Details** in the viewer. Search on the site in Simplified characters, by place and surname.

**National Library of China links** (`Scraping/nlc.py`). Search [read.nlc.cn](http://read.nlc.cn) and
submit a book's detail page (`/allSearch/searchDetail?...`) for every volume, or one volume's 在线阅读
page (`/OutOpenBook/OpenObjectBook?...`) for just that one. No account is needed. 上海图书馆家谱 (genealogies),
徽州善本家谱 and 数字方志 (gazetteers) are tested; other databases that use the same reader should work.
Volumes are one PDF each, often 50 MB and slow to arrive, so the page count stays unknown until the last one.
Retrying skips finished volumes. Anything the site's reader refuses to show fails with its message. The volume
labels on the site are only serial numbers and need not match the 卷 printed in the book. The library's terms
allow non-commercial downloads that credit it but not crawling that harms its interests, so add single books,
not whole databases.

**Taiwan Historica links** (`Scraping/taiwan_historica.py`). Search the 文獻檔案查詢系統 at
[onlinearchives.th.gov.tw](https://onlinearchives.th.gov.tw/index.php?act=Archive) and note a 件's 典藏號
(e.g. `0040737007010003`). Submit `onlinearchives.th.gov.tw/<典藏號>`, or the site's search link for that
典藏號. Viewer links can't be used: they only work in the browser session that opened them, so the scraper
searches for the 典藏號 itself, opens the viewer and downloads the whole item as the site's 下載本件 ZIP. No
account is needed. The 卷's table of contents (目錄) pages come first, as in the site's viewer. The record's
metadata and the site's citation (引用資訊) are saved as **Details**. Records marked 原件 (only readable at the
archive) and viewers that ask for a click check fail with that reason.

**臺灣日日新報 links** (`Scraping/hanji_news.py`), from 漢珍知識網：報紙篇 through the 國立公共資訊圖書館
proxy. The site's own addresses expire, so name a day, or up to 31 days, like this:

```
https://ddnews-nlpi-edu-tw.ers.nlpi.edu.tw/1896-06-17
https://ddnews-nlpi-edu-tw.ers.nlpi.edu.tw/1896-06-17..1896-06-23
```

A browser window opens and signs in at the library's portal with `NLPI_USERNAME` (library card
number) and `NLPI_PASSWORD` from `.env`. Without them, or if they're turned down, sign in in that
window and open 臺灣日日新報暨漢文日日新報整合平台; the download then starts by itself. Cookies are
kept in `.hanji_profile/`. Each day becomes
one source with one JPEG per newspaper page. **No OCR is run.** The pages are searchable by the
database's own article titles, authors and keywords (`pages.catalog_text`, shown as
**Catalog**), not by article body text. The `reindex_*.py` scripts skip these pages.

To collect a long run, set `HANJI_NEWS_DIR` in `.env` to a folder with room (about 5 MB a page,
0.5-1 TB for everything), then:

```bash
python download_newspaper.py      # resumable; --from / --to limit the dates
python import_newspaper.py        # add what has arrived; run again whenever you like
```

Scans stay in that folder as `1896/1896-06/1896-06-17/`, and the app shows them from there. The
library gets one source per month in the topic 臺灣日日新報. The home page's list leaves
finished newspaper sources out unless that topic is picked; Browse always has them.

**Uploads.** `POST /upload-ocr` accepts JPG, PNG, WebP, TIFF, and PDF, capped at 50 MB per
file, and streams them to `uploads/source_<id>/`. PDFs are rasterized page by page at 2×
scale with PyMuPDF; images are used as-is. The resulting pages go through the same OCR
call. If saving fails partway, the directory and the `sources` row are both rolled back.

### OCR (`HunyuanOCR/`)

`docker-compose.yml` runs [vLLM](https://github.com/vllm-project/vllm) serving
`tencent/HunyuanOCR`, exposing an OpenAI-compatible API on port **9000**.
`HunyuanOCR.py` is the client: it scales every page so its longest side is 2,000 px, sends it
with a one-line prompt (`提取图中的文字。`, "extract the text in the image"), and returns the text
in the characters the model read. If the model loops until the output limit, the page is read
once more with a slightly higher repetition penalty.

A page can still be too large for the model's encoder cache. Rather than failing, the client
parses the token-overflow error, computes the scale factor that would fit, shrinks the image,
and retries — up to 5 attempts.

### OCR (`PaddleOCRVL/`)

A third engine, stored in `pages.paddleocr_text`. `docker-compose.yml` runs the official
two-container PaddleOCR-VL-1.8 deployment, using the images built for Blackwell (sm120)
GPUs: a vLLM server for the 0.9B PaddleOCR-VL recognizer, and the document pipeline, which
finds each text block with PP-DocLayoutV4, reads it with the recognizer, and returns the
blocks in reading order. The pipeline serves `POST /layout-parsing` on port **9200**.
`PaddleOCRVL.py` is the client; it joins the text blocks into the page text.

Every new page is sent to these three and PP-OCRv6 at once. A failure in any but HunyuanOCR
leaves that engine's column NULL instead of failing the source; `reindex_tongguocr.py`,
`reindex_paddleocr.py` and `reindex_engine.py` fill in any NULL pages later and can be
stopped and re-run.
`reindex_hunyuan.py` reads again the pages where HunyuanOCR found almost nothing but
PaddleOCR-VL found plenty, and keeps the old text if the new reading is no better; `--all`
reads every page again.

All three GPU engines working at once need more than 16 GB, and TongGuOCR is the slowest. For
a long queue, set `SKIP_TONGGUOCR=1` in `.env` and restart the app: new books are read
without it (pages rotated in the viewer still get it). Once the queue is done and
those two have stopped for being idle, run `python reindex_tongguocr.py` to add the
TongGuOCR text and the word positions the viewer uses.

To re-read the whole library with PaddleOCR-VL (e.g. after a model upgrade), give it the
GPU to itself and use `docker-compose.reindex.yml`. One pipeline server handles one page
at a time and leaves the recognizer mostly idle, so this runs five of them (ports
9200–9204) sharing one vLLM server, about twice as fast (~1.5 s/page on the 5060 Ti):

```bash
cd PaddleOCRVL && docker compose -f docker-compose.yml -f docker-compose.reindex.yml up -d && cd ..
python reindex_paddleocr.py --redo --workers 10 --urls http://127.0.0.1:9200,http://127.0.0.1:9201,http://127.0.0.1:9202,http://127.0.0.1:9203,http://127.0.0.1:9204
cd PaddleOCRVL && docker compose -f docker-compose.yml -f docker-compose.reindex.yml down
```

`--redo` replaces each page's text as it goes (search keeps working) and resumes after
the last finished page if stopped; `--restart` starts over. Take the extra containers
down afterwards: the app's idle monitor only stops the two in `docker-compose.yml`.

### OCR (`PPOCRv6/` and `GlossTrace/`)

Two engines added after a test on 100 pages of this library (`ocr_eval/new_models/`). The
first three together found 91.9% of the text on those pages; with these two, 94.2%, and
82.9% instead of 76.8% on charts. Each is a container running `ocr_page_server.py` next to
its own `reader.py`.

- **PP-OCRv6** (`pages.ppocr_text`, port **9400**) runs on the CPU. It finds and reads single
  lines, and `reader.py` puts them in right-to-left column order. Every line's box is kept
  in `pages.ppocr_layout`. New pages are read by it along with the others.
- **GlossTrace** (`pages.glosstrace_text`, port **9500**), a PaddleOCR-VL fine-tune for old
  books, runs on the GPU. It doesn't fit beside the other engines, so new pages don't get
  it; run `python reindex_engine.py glosstrace --stop-when-done` once the queue is done. Its
  model goes in `GlossTrace/model/` (`snowfallingQWQ/GlossTrace-V4.1-Champion-0.9B` on
  ModelScope, 1.8 GB).

`python reindex_all.py` brings the whole library up to date: PP-OCRv6 on the CPU, and
HunyuanOCR (every page, current settings), GlossTrace and TongGuOCR (missing pages) taking
turns on the GPU. It can be stopped and re-run, and `python reindex_all.py status` shows what is left.

To use the GPU while it runs, `python reindex_all.py pause` (or `pause_reindex.bat`) lets it
finish the pages it is on, frees the card and says when that is done; `resume` (or
`resume_reindex.bat`) lets it carry on. A pause ends by itself after 4 hours (`--hours`).
Anyone else who needs the card can hold their own with `--name`: work resumes once every
pause has ended and the card is empty.

### Freeing the GPU when idle (`ocr_engines.py`)

Running, the three main GPU engines hold about 13 GB of GPU 0 whether or not they're reading
anything. So the app starts each engine only when a page needs it (`docker compose up -d`
for the two container sets, `TongGuOCR/start_server.sh` through WSL for TongGuOCR) and
stops it again after `OCR_IDLE_MINUTES` without use (default 10; `0` never stops them).
Stopped, they hold nothing.

The catch is the cold start: about 4 minutes before the first page after an idle period
(HunyuanOCR ~2.5 min, PaddleOCR-VL and TongGuOCR ~50 s each, started one after another
so each can size its memory). Pages after that run at full speed. The reindex scripts
start the engine they need too; while the app is running, its idle monitor sees their
use and stops the engine once they finish.

### Search (`main.py`)

Every query runs in at least three forms: as typed, Simplified (`t2s`), and Traditional
(`s2t`), courtesy of OpenCC. Matching is SQL `LIKE` against every engine's text (`OCR_ENGINES` in `main.py`), and
result cards say which engine(s) matched.

Ticking **fuzzy** expands much further. `similarCharacters.json` maps each character to
the characters OCR most often mistakes it for, ranked by observed frequency. Each character
in the query expands to up to 6 candidates, and the cartesian product becomes a variant
list capped at 500 queries. Because SQLite allows only 999 bound parameters per statement,
variants are executed in batches of 900 and the results merged.

Results are ranked by exact-match-first, then by how many variants hit the page. Selecting
a topic scopes the entire search to that topic's sources.

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Main page |
| `POST` | `/add-source` | Submit a URL to scrape (optional `topic_id`) |
| `POST` | `/upload-ocr` | Upload images/PDFs (optional `topic_id`) |
| `GET` | `/sources` | Source list fragment, filterable by `topic_id` |
| `GET` | `/sources/{id}/text` | All OCR text for a source; `?download=true` to save |
| `POST` | `/sources/{id}/topic` | Move a source into or out of a topic |
| `POST` | `/api/sources/{id}/title` | Rename a source (JSON `title`) |
| `GET`/`POST` | `/topics` | List or create topics |
| `POST` | `/topics/{id}/delete` | Delete a topic; its sources survive, unassigned |
| `GET` | `/search` | Search, with optional `fuzzy` and `topic_id` |
| `GET` | `/viewer/{id}` | Page reader; `?focus_image_id=` opens a page, `?q=` (and `fuzzy`) highlights a search on it |
| `GET` | `/api/pages/{id}` | One page as JSON: image URL, every engine's OCR text, TongGuOCR column layout |
| `GET` | `/api/variants` | The variant strings a search for `?q=` matches (used by the reader's find box) |
| `POST` | `/api/sources/import` | Queue OCR for a book already downloaded into `Scraping/` (used by `import_downloads.py`) |
| `POST` | `/clear-database` | Wipe all pages, sources, and topics |

Scraped and uploaded images are served through static mounts (`/images`, `/camoufox`,
`/hocr`, `/uploads`); `get_image_url()` maps an on-disk path back to whichever mount covers it.

**Finding a match on the page.** Neither engine's page text says where each character
sits. TongGuOCR's layout detector does find every text column, so for each page the
TongGuOCR server also reads each detected column on its own and stores the boxes with
their text in `pages.tongguocr_layout`. The reader looks for a search in those
per-column texts and places it within its column by where it falls in that column's
text. If no column has an exact match, it falls back to the closest one (drawn dashed).
Where one box spans several printed columns, the match can only be pinned to the whole
box. This per-column reading is just for locating text; search uses the
normal page text.

---

## Setup

### Prerequisites

- **Python 3.12 or newer** (developed on 3.12.10; the pinned packages all ship Python 3.15 wheels).
- **NVIDIA GPU + Docker** with the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html),
  for the OCR server. The compose file requests all GPUs and 85% of VRAM. You can run the
  web app, scrapers, and search without this, but OCR of new pages will fail.

**Platform support.** The app, scrapers, and search run on Windows, Linux, and macOS.
The OCR server is the one piece that does not travel: it needs an NVIDIA GPU, so it runs
on Windows and Linux but not on Apple Silicon. On a Mac you can still scrape, upload,
browse, and search — or point `base_url` in `HunyuanOCR/HunyuanOCR.py` at a machine that
does have a GPU.

Run commands from the project root. `main.py` mounts its static image directories by
relative path, so the working directory matters.

### 1. Install Python dependencies

```bash
python -m venv .venv
```

```bash
.venv\Scripts\activate            # Windows (PowerShell / cmd)
source .venv/bin/activate         # macOS / Linux
```

```bash
pip install -r requirements.txt
```

### 2. Set up credentials

The FamilySearch and MyChinaRoots scrapers sign in, so they need accounts. Copy the
template and fill in your own values:

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

| Key | Used by | Notes |
|---|---|---|
| `FAMILYSEARCH_USERNAME` / `FAMILYSEARCH_PASSWORD` | `Scraping/FamilySearch.py` | Your FamilySearch account |
| `MCR_USERNAME` / `MCR_PASSWORD` | `Scraping/MCR.py` | SCCL library card number and PIN |
| `NLPI_USERNAME` / `NLPI_PASSWORD` | `Scraping/hanji_news.py` | 國立公共資訊圖書館 card number and password (optional) |

`.env` is gitignored. A real environment variable takes precedence over the file, so you
can override a single value from the shell without editing it.

These are only read when a scraper actually runs. Uploading files, searching, and ZtZupu,
23mofang, NLC and Taiwan Historica scraping all work with no `.env` at all — a missing credential raises a clear error at
scrape time rather than blocking startup.

### 3. Download the Camoufox browser

The FamilySearch, MyChinaRoots, 23mofang and NLC scrapers drive a real browser, which is a separate
download from the pip package:

```bash
python -m camoufox fetch
```

Skip this if you only plan to upload files or scrape ZtZupu.

### 4. Start the OCR server

```bash
cd HunyuanOCR
docker compose up -d
```

The first run pulls the vLLM image and downloads model weights into
`~/.cache/huggingface`, which takes a while. Wait until it answers before submitting
anything for OCR:

```bash
curl http://127.0.0.1:9000/v1/models
```

The client in `HunyuanOCR.py` targets `http://127.0.0.1:9000/v1` — edit `base_url` there
if you serve the model elsewhere.

Start PaddleOCR-VL the same way. The images bundle their models, so there is nothing
else to download:

```bash
cd PaddleOCRVL
docker compose up -d
```

```bash
curl http://127.0.0.1:9200/health
```

The client targets `http://127.0.0.1:9200`; set `PADDLEOCR_URL` to point it elsewhere.

You only need to bring each engine up once by hand, to download and check it. After that
you can stop them (`docker compose stop`); the app starts and stops all three on its own
(see *Freeing the GPU when idle*). Docker Desktop must be running, and TongGuOCR must be
installed in the WSL distribution named by `TONGGUOCR_WSL_DISTRO` (default `Ubuntu`).

### 5. (Optional) Add the fuzzy-search confusion map

Fuzzy search reads `similarCharacters.json` from the project root, a ~13 MB map of
OCR character confusions. It is not in the repository. Without it the app runs fine and
the fuzzy checkbox simply falls back to Simplified/Traditional matching only —
`load_confusion_map()` returns empty rather than raising.

### 6. Run

```bash
python -m uvicorn main:app --port 8000
```

Then open <http://127.0.0.1:8000>. The database and `uploads/` directory are created
automatically on first start.

## Downloading at a FamilySearch center

Some FamilySearch books can only be opened from a FamilySearch center. To collect them
on a laptop and OCR them later at home:

**On the laptop.** Only the scraper is needed, not the web app, Docker, or a GPU. Use Python 3.12 or 3.13:
Camoufox fails on 3.15 with `Incomplete Base85 group`.

```bash
pip install camoufox==0.5.9 playwright==1.58.0 python-dotenv==1.2.4
python -m camoufox fetch          # do this at home; it downloads the browser
```

Copy your `.env` over, put the links in a text file (one per line, `#` for comments),
and run:

```bash
python download_only.py links.txt --out E:\jiapu
```

Each book goes into its own folder under `--out`, and `manifest.json` there records
which link went into which folder, how many images were saved, and how many were
skipped as restricted. Re-running skips finished books and resumes a half-downloaded
one at the first missing image, so a dropped connection or closed lid costs nothing.
`--retry-failed` tries failed books again. If the session expires during a long day,
it signs in again once. Try one book first, to check the center actually lets your
laptop download the books you came for.

**Center-only images need `--center`.** Being on the center's Wi-Fi isn't enough:
FamilySearch shows center-only images only to requests that come through the center's
proxy, which the center's "FamilySearch Center Premium Content" browser extension
normally sets up. The scraper's browser can't load that extension, so `--center` does
the same job: it gets a proxy token from the center's token server (which only answers
on the center's network) and sends FamilySearch traffic through the center proxy.

```bash
python download_only.py links.txt --out E:\jiapu --center
```

It needs `FHC_MACHINE_ID` in `.env`: the device ID the extension registered for this
laptop. To find it, install the extension in Chrome once at the center, then open
`chrome://extensions`, turn on Developer mode, click the extension's *service worker*
link, and run `chrome.storage.local.get("machine-id", console.log)` in its console.

Links to a single film image, like `.../ark:/61903/3:1:XXXX?i=200`, download the whole
microfilm. A film often holds several catalogued books, and FamilySearch doesn't say
which images belong to which, so the folder is named after the linked book plus its film
number, and the script says when the film holds more than one book. A link with a
`groupId` downloads only that book. Images are numbered by their place on the film, and
if the film holds other books, the folder's name ends with the film number and group.

**At home.** Start the web app, then point the importer at the folder with the manifest:

```bash
python import_downloads.py E:\jiapu --topic "Chen family"
```

It copies each finished book into `Scraping/FamilySearch/` (where the viewer serves
images from), adds it to the library under its original FamilySearch link, and queues
it for OCR, one book at a time. Progress shows in the source list as usual. Books
already in the library are skipped, so it is safe to re-run. A failed imported book's
**Retry** re-reads its folder (`sources.image_dir`) instead of going to FamilySearch.

## LLM integration (MCP)

An MCP client can search the same OCR index as the web app, compare transcriptions,
and cite a page with a clickable viewer link. Install the requirements in the project
virtual environment and start the web app once to create the database. In Claude Code,
open this project and enable the server registered in `.mcp.json`. For Claude Desktop,
add this entry to `claude_desktop_config.json`, adjusting both absolute paths if the
project moves, then restart the client.

```json
{
  "mcpServers": {
    "genealogy-tools": {
      "command": "C:/path/to/Genealogy Tools/.venv/Scripts/python.exe",
      "args": ["C:/path/to/Genealogy Tools/mcp_server.py"]
    }
  }
}
```

| Tools | Use |
|---|---|
| `list_topics`, `list_sources`, `get_source` | Browse the collection and check per-engine OCR coverage. |
| `search`, `search_variants` | Find ranked pages, inspect variant spellings, and follow links to scans. Use `offset` to continue a search. |
| `get_page`, `get_source_pages` | Compare a page across engines or read up to 25 consecutive pages. Each reading is limited to 8,000 characters. |
| `add_source`, `source_status`, `retry_source` | Queue a supported link, follow progress, or retry a failed job. |
| `create_topic`, `set_source_topic` | Create a topic or assign a book. Pass a null topic to remove the assignment. |
| `rename_source` | Change a source's title. |

For FamilySearch, `add_source` takes one book from a link with a `groupId`, and the whole
film from a plain film link. `first_image` and `last_image` limit a plain film link to those
images; they are stored with the source, so **Retry** uses the same range.

Library reads work while the app is offline. If `add_source` can't reach the app, it saves
the book in `jiapu.db` (`saved_requests`), and the app queues saved books in order a few
seconds after it next starts. `list_sources` shows them with status `Saved`. Other job and
topic management requires the running web app, which binds to `127.0.0.1` by default and has
no authentication. `GENEALOGY_APP_URL` must match the app's port, or a running app looks off.
When upgrading an existing instance, restart it after all jobs finish so it loads the
JSON endpoints.

**Privacy.** Your client sends returned OCR text to whichever model it uses. A cloud
model therefore receives those readings. Scans are opt-in and are returned only for
an explicit image request. Configure these variables in the MCP server environment.

| Variable | Default and purpose |
|---|---|
| `GENEALOGY_APP_URL` | `http://127.0.0.1:8000` for viewer links and app requests. |
| `GENEALOGY_DB_PATH` | `jiapu.db` in the project root. Overrides the MCP read database. Point it at the same library as the web app when using write tools. |
| `GENEALOGY_MCP_ALLOW_IMAGES` | Unset. Set to `1` to allow `get_page(include_image=true)` to send a resized JPEG to the client. |
