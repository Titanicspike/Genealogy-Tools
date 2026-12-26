"""Download many links from one website with a single browser or session.

Opening a browser and signing in takes longer than a small book's download,
so a SiteSession opens them once and downloads each link through them.
Sessions that expire partway through a long list are handled per site:
FamilySearch signs in again, and Taiwan Historica starts a new visit.

Each site's scraper is imported only when its session opens, so a laptop
with only some of the requirements can still download from the sites it has
them for.
"""

import asyncio
import contextlib
import re

from Scraping.sites import categorize_url


class SiteSession:
    """Opened once per website for a list of links; download() takes one link.

    download() returns a list of the books saved, as dicts with "url",
    "directory", "images" and "restricted" (pages the site wouldn't give).
    One link is usually one book; a 23mofang family link is all of its books.
    """

    def __init__(self, out_dir: str, center: bool = False, proxy: str | None = None):
        self.out_dir = out_dir
        self.center = center
        self.proxy = proxy  # e.g. http://127.0.0.1:10801, for sites in proxies.PROXY_SITES
        self.stack = contextlib.ExitStack()

    def __enter__(self):
        try:
            self.open()
        except BaseException:
            self.stack.close()
            raise
        return self

    def __exit__(self, *exc):
        self.stack.close()

    def open(self):
        pass

    def download(self, url: str, on_image=None, on_total=None, on_details=None) -> list[dict]:
        raise NotImplementedError


def counted(on_image, on_total):
    """Wrap on_image/on_total to also count the pages saved and the latest total."""
    count = {"images": 0, "total": None}

    def image(path):
        count["images"] += 1
        if on_image:
            on_image(path)

    def total(n):
        count["total"] = n
        if on_total:
            on_total(n)

    return count, image, total


class FamilySearchSession(SiteSession):
    def open(self):
        from Scraping import FamilySearch
        self.fs = FamilySearch
        self.page = open_familysearch_browser(self.stack, self.center).new_page()
        FamilySearch.sign_in(self.page)

    def download(self, url, on_image=None, on_total=None, on_details=None):
        for attempt in (1, 2):
            try:
                directory, total, restricted = self.fs.download_book(
                    self.page, url, self.out_dir, on_image=on_image, on_total=on_total)
                return [dict(url=url, directory=directory, images=total - restricted, restricted=restricted)]
            except self.fs.SignedOut:
                # A long list can outlast the session; sign in again once.
                if attempt == 2:
                    raise RuntimeError("Signed out, and signing in again didn't help")
                print("Signed out; signing in again")
                self.fs.sign_in(self.page)


def open_familysearch_browser(stack: contextlib.ExitStack, center: bool):
    """A Camoufox browser, sending the center's domains through its proxy if center."""
    from camoufox.sync_api import Camoufox

    if not center:
        return stack.enter_context(Camoufox())
    from Scraping.center_proxy import CenterProxy
    from Scraping.credentials import require

    proxy = stack.enter_context(CenterProxy(require("FHC_MACHINE_ID")))
    # Camoufox warns that a proxy's location may not match the browser's; the
    # proxy here only carries the center's sites, from the center's own area.
    return stack.enter_context(Camoufox(proxy={"server": proxy.server}, i_know_what_im_doing=True))


class MyChinaRootsSession(SiteSession):
    """MyChinaRoots' scraper is async, so this runs its own event loop."""

    def open(self):
        from camoufox.async_api import AsyncCamoufox
        from Scraping import MCR
        self.mcr = MCR
        self.loop = asyncio.new_event_loop()
        self.stack.callback(self.loop.close)
        browser_cm = AsyncCamoufox()
        browser = self.loop.run_until_complete(browser_cm.__aenter__())
        self.stack.callback(lambda: self.loop.run_until_complete(browser_cm.__aexit__(None, None, None)))
        self.page = self.loop.run_until_complete(browser.new_page())
        self.loop.run_until_complete(MCR.sign_in(self.page))

    def download(self, url, on_image=None, on_total=None, on_details=None):
        count, image, total = counted(on_image, on_total)
        id = url.rstrip("/").split("/")[-1]
        directory = self.loop.run_until_complete(
            self.mcr.download_one(self.page, id, self.out_dir, image, total))
        return [dict(url=url, directory=directory, images=count["images"], restricted=0)]


class MofangSession(SiteSession):
    def open(self):
        from camoufox.sync_api import Camoufox
        from Scraping import mofang
        self.mofang = mofang
        options = dict(proxy={"server": self.proxy}, i_know_what_im_doing=True) if self.proxy else {}
        browser = self.stack.enter_context(Camoufox(headless=True, main_world_eval=True, **options))
        self.page = browser.new_page()

    def download(self, url, on_image=None, on_total=None, on_details=None):
        """A family link downloads every book on the family's page."""
        mofang = self.mofang
        family_id, book_id = mofang.parse_link(url)
        mofang.open_site(self.page, url)
        family = mofang.get_family(self.page, family_id) if family_id else None
        book_ids = [book_id] if book_id else [b["relateId"] for b in family.get("fileResources") or []]
        if not book_ids:
            raise mofang.MofangError(f"{family.get('title') or 'This family'} has no scanned books on 23mofang")
        books = []
        for id in book_ids:
            count, image, total = counted(on_image, on_total)
            directory = mofang.download_book(self.page, id, family, self.out_dir, image, total, on_details)
            book = url if book_id else mofang.book_url(id, family_id)
            books.append(dict(url=book, directory=directory, images=count["images"], restricted=0))
        return books


class NLCSession(SiteSession):
    def open(self):
        from camoufox.sync_api import Camoufox
        from Scraping import nlc
        self.nlc = nlc
        self.reader = self.stack.enter_context(nlc.ReaderProxy(self.proxy))
        # Firefox tries HTTPS first, which this site doesn't answer.
        prefs = {"dom.security.https_first": False}
        self.browser = self.stack.enter_context(Camoufox(headless=True, firefox_user_prefs=prefs))

    def download(self, url, on_image=None, on_total=None, on_details=None):
        nlc = self.nlc
        link = nlc.parse_link(url)
        book = nlc.with_retries(
            "Book details", lambda: nlc.find_book(link, lambda u: nlc.fetch(self.browser, self.reader, u)))
        count, image, total = counted(on_image, on_total)
        directory = nlc.download_book(self.browser, self.reader, book, self.out_dir, image, total, on_details)
        return [dict(url=url, directory=directory, images=count["images"], restricted=0)]


class ZtZupuSession(SiteSession):
    """Plain HTTP with no sign-in, so there is nothing to keep between links."""

    def open(self):
        from Scraping import ztzupu
        self.ztzupu = ztzupu

    def download(self, url, on_image=None, on_total=None, on_details=None):
        count = {"images": 0}

        def saved():
            count["images"] += 1
            if on_image:
                on_image(None)  # ZtZupu saves pages out of order, so there is no path to give

        directory = self.ztzupu.main([re.sub(r"[^\d]", "", url)], self.out_dir, on_total=on_total, on_saved=saved,
                                       proxy=self.proxy)[0]
        return [dict(url=url, directory=directory, images=count["images"], restricted=0)]


class TaiwanHistoricaSession(SiteSession):
    """One visit to the archive serves every record in the list."""

    def open(self):
        from Scraping import taiwan_historica
        self.th = taiwan_historica
        self.client = taiwan_historica.Client(self.proxy)

    def download(self, url, on_image=None, on_total=None, on_details=None):
        count, image, total = counted(on_image, on_total)
        directory = self.th.download_item(self.th.parse_link(url), self.out_dir, image, total, on_details,
                                          client=self.client)
        return [dict(url=url, directory=directory, images=count["images"], restricted=0)]


SESSIONS = {
    "FamilySearch": FamilySearchSession, "MyChinaRoots": MyChinaRootsSession, "23mofang": MofangSession,
    "NLC": NLCSession, "ZtZupu": ZtZupuSession, "TaiwanHistorica": TaiwanHistoricaSession,
}


def open_session(category: str, out_dir: str, center: bool = False, proxy: str | None = None) -> SiteSession:
    if category not in SESSIONS:
        raise ValueError(f"Unsupported website: {category}")
    return SESSIONS[category](out_dir, center, proxy)


__all__ = ["SiteSession", "SESSIONS", "open_session", "categorize_url"]
