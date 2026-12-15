"""download_only.py --center: the local proxy that sends FamilySearch through a center's proxy,
and the film links whose image list comes from film-data."""

import asyncio
import socket
import threading

import pytest

from Scraping import FamilySearch, center_proxy
from Scraping.center_proxy import CenterProxy, CenterProxyError, routed

DOMAINS = ["*.familysearch.org", "*.fold3.com", "api.ipstack.com"]


def test_routed_matches_the_centers_domains():
    assert routed("www.familysearch.org", DOMAINS)
    assert routed("sg30p0.familysearch.org", DOMAINS)
    assert routed("familysearch.org", DOMAINS)
    assert routed("WWW.Fold3.com.", DOMAINS)
    assert routed("api.ipstack.com", DOMAINS)
    assert not routed("x.api.ipstack.com", DOMAINS)
    assert not routed("edge.fscdn.org", DOMAINS)  # the center proxy refuses FamilySearch's CDN
    assert not routed("notfamilysearch.org", DOMAINS)


def test_film_group_lists_the_whole_film():
    film = {
        "dgsNum": "007910561",
        "images": [f"https://familysearch.org/ark:/61903/3:1:IMG{n}/image.xml" for n in range(1, 4)],
        "catalogs": [{"data": {"title": "六桂堂族志 : 續編:"}}, {"data": {"title": "李燾父子年譜:"}}],
    }
    assert FamilySearch.film_group(film) == {
        "imageApids": ["3:1:IMG1", "3:1:IMG2", "3:1:IMG3"],
        "imageGroupNumber": "007910561",
        "title": "六桂堂族志 : 續編",
        "filmBooks": 2,
    }
    images = FamilySearch.item_images(FamilySearch.film_group(film), "https://www.familysearch.org/ark:/61903/3:1:IMG2?i=1")
    assert images == [(1, "3:1:IMG1"), (2, "3:1:IMG2"), (3, "3:1:IMG3")]
    assert FamilySearch.film_group({"dgsNum": "1", "images": []}) is None


def test_start_refuses_a_center_without_familysearch(monkeypatch):
    monkeypatch.setattr(center_proxy, "fetch_token", lambda machine_id: "auth")
    monkeypatch.setattr(center_proxy, "fetch_center", lambda auth: ("Elsewhere", ["*.fold3.com"]))
    with pytest.raises(CenterProxyError):
        CenterProxy("m").start()


def test_fetch_token_off_site_explains(monkeypatch):
    def unreachable(*a, **k):
        raise OSError("no such host")
    monkeypatch.setattr(center_proxy.urllib.request, "urlopen", unreachable)
    with pytest.raises(CenterProxyError, match="center's network"):
        center_proxy.fetch_token("m")


class FakeCenter:
    """A stand-in for the center proxy: plain TCP instead of TLS, and it
    answers CONNECT with 407 unless the expected token is sent."""

    def __init__(self, token):
        self.token = token
        self.heads = []

    async def handle(self, r, w):
        head = (await r.readuntil(b"\r\n\r\n")).decode()
        self.heads.append(head)
        if f"Proxy-Authorization: Basic {self.token}" not in head:
            w.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        else:
            w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            w.write(b"through-center:" + await r.readexactly(4))
        await w.drain()
        w.close()


def serve(handler):
    """Run an asyncio server for handler on a thread; return its port."""
    loop = asyncio.new_event_loop()
    ready, port = threading.Event(), []

    def run():
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncio.start_server(handler, "127.0.0.1", 0))
        port.append(server.sockets[0].getsockname()[1])
        ready.set()
        loop.run_forever()

    threading.Thread(target=run, daemon=True).start()
    ready.wait()
    return port[0]


def tunnel(proxy_port, target, payload):
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as s:
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode() + payload)
        data = b""
        while chunk := s.recv(4096):
            data += chunk
        return data


def test_relay_tunnels_center_domains_with_a_fresh_token_and_others_direct(monkeypatch):
    center = FakeCenter("good")
    tokens = iter(["stale", "good"])  # the first token has expired: 407, then a new one
    monkeypatch.setattr(center_proxy, "fetch_token", lambda machine_id: next(tokens))
    monkeypatch.setattr(center_proxy, "fetch_center", lambda auth: ("Test Center", DOMAINS))

    async def direct_site(r, w):
        w.write(b"direct:" + await r.readexactly(4))
        await w.drain()
        w.close()
    direct_port = serve(direct_site)

    with CenterProxy("machine", upstream=("127.0.0.1", serve(center.handle)), upstream_tls=False) as proxy:
        port = int(proxy.server.rsplit(":", 1)[1])
        reply = tunnel(port, "www.familysearch.org:443", b"ping")
        assert reply.endswith(b"through-center:ping")
        assert [h.split("\r\n")[0] for h in center.heads] == ["CONNECT www.familysearch.org:443 HTTP/1.1"] * 2

        reply = tunnel(port, f"127.0.0.1:{direct_port}", b"pong")
        assert reply == b"HTTP/1.1 200 Connection established\r\n\r\ndirect:pong"
        assert len(center.heads) == 2  # not sent to the center proxy
