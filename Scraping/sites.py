"""Which website a source link belongs to, and where its books are saved.

Kept apart from main.py so the download-only tools can use it on a laptop
that only has the scrapers' own requirements installed.
"""

import os
from urllib.parse import parse_qs, urlsplit

from Scraping.paths import (FAMILYSEARCH_DIR, HANJI_NEWS_DIR, MCR_DIR, MOFANG_DIR, NLC_DIR,
                            TAIWAN_HISTORICA_DIR, ZTZUPU_DIR)

DOMAINS = (
    ("familysearch.org", "FamilySearch"), ("mychinaroots.com", "MyChinaRoots"),
    ("mychinarootslibrary.com", "MyChinaRoots"),
    ("mychinarootslibrary-com.rpa.sccl.org", "MyChinaRoots"), ("ztzupu.com", "ZtZupu"),
    ("23mofang.com", "23mofang"), ("read.nlc.cn", "NLC"),
    ("onlinearchives.th.gov.tw", "TaiwanHistorica"),
    ("ddnews-nlpi-edu-tw.ers.nlpi.edu.tw", "HanjiNews"),
)

# Where the web app saves each site's books, under Scraping/.
SITE_DIRS = {
    "FamilySearch": FAMILYSEARCH_DIR, "MyChinaRoots": MCR_DIR, "ZtZupu": ZTZUPU_DIR,
    "23mofang": MOFANG_DIR, "NLC": NLC_DIR, "TaiwanHistorica": TAIWAN_HISTORICA_DIR,
    "HanjiNews": HANJI_NEWS_DIR,
}


def normalize_source_url(url: str) -> str:
    """Links copied from an address bar often lack the scheme
    ("www.familysearch.org/ark:/..."). Assume https so the link is still
    recognized and the scraper gets a URL it can open."""
    url = url.strip()
    if url and "://" not in url:
        url = "https://" + url
    return url


def categorize_url(url: str) -> str:
    url = normalize_source_url(url)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return "Unknown"
    if parts.scheme in ("http", "https"):
        for domain, category in DOMAINS:
            if host == domain or host.endswith("." + domain):
                return category
    return "Unknown"


def check_source(url: str, first_image: int | None = None, last_image: int | None = None) -> tuple[str, str]:
    """The link as it is stored and its website; raises ValueError if it can't be added.

    first_image and last_image pick part of a FamilySearch film. Either may be
    left out, to start at the film's first image or go on to its last.
    """
    url = normalize_source_url(url)
    category = categorize_url(url)
    if category == "Unknown":
        raise ValueError("Unsupported source website.")
    if first_image is None and last_image is None:
        return url, category
    if category != "FamilySearch":
        raise ValueError("first_image and last_image only work with FamilySearch film links.")
    if parse_qs(urlsplit(url).query).get("groupId"):
        raise ValueError("This link's groupId already picks one book; leave out first_image and last_image.")
    for name, value in (("first_image", first_image), ("last_image", last_image)):
        if value is not None and value < 1:
            raise ValueError(f"{name} must be 1 or more, not {value}.")
    if first_image is not None and last_image is not None and last_image < first_image:
        raise ValueError(f"last_image ({last_image}) comes before first_image ({first_image}).")
    return url, category
