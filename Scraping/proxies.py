"""Proxies for the download-only tools (downloads.py).

Sites that limit each IP address (ZtZupu, 23mofang, read.nlc.cn, Taiwan
Historica) get one session per proxy, all downloading at once, so each
address gets its own limit. Set in .env:

    DOWNLOAD_PROXIES=http://127.0.0.1:10801,http://127.0.0.1:10802
    DOWNLOAD_PROXIES_ONLY=1   # don't also download over this PC's own address

Proxies are http:// (or socks5:// for the browser-based sites only).
"""

import os

from Scraping import credentials  # noqa: F401  (loads .env)

# Sites that limit downloads per IP address, so proxies help.
PROXY_SITES = ("ZtZupu", "23mofang", "NLC", "TaiwanHistorica")


def configured() -> list[str]:
    raw = os.environ.get("DOWNLOAD_PROXIES", "")
    return [p.strip() for p in raw.replace(";", ",").replace("\n", ",").split(",") if p.strip()]


def only_by_default() -> bool:
    return os.environ.get("DOWNLOAD_PROXIES_ONLY", "").strip().lower() in ("1", "true", "yes")


def routes(category: str, proxies_only: bool | None = None) -> list[str | None]:
    """The connections to download a site's links over: a proxy URL each, None for direct."""
    if category not in PROXY_SITES:
        return [None]
    proxies = configured()
    if proxies_only is None:
        proxies_only = only_by_default()
    if proxies_only:
        if not proxies:
            raise RuntimeError("Proxies only was asked for, but DOWNLOAD_PROXIES in .env is empty")
        return proxies
    return [None, *proxies]
