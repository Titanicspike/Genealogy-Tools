"""Reach FamilySearch through a FamilySearch center's proxy, as the center's
browser extension does.

At a center, FamilySearch shows center-only images only to requests that come
through its center proxy (fhcproxy.fh006.familysearch.org), not to everything on
the center's network. The "FamilySearch Center Premium Content" extension gets
a token for the device from a token server that only answers on the center
network, then sends the center's licensed domains (*.familysearch.org among
them) through that proxy with the token as the proxy password.

Camoufox can't load that extension, and the proxy speaks TLS and wants Basic
auth, which Playwright can't hand it. So this runs a small proxy on
127.0.0.1: the browser uses it as a plain HTTP proxy, and it tunnels the
center's domains through the center proxy, adding the token, and connects
everything else directly. The center proxy refuses any domain not on the
center's list (even FamilySearch's CDN, edge.fscdn.org), which is why the rest
must go direct.

The token server is asked for a token for a device ID the extension already
registered: set FHC_MACHINE_ID in .env to the extension's machine-id.
"""

import asyncio
import base64
import json
import ssl
import threading
import time
import urllib.error
import urllib.request

TOKEN_URL = "http://fhcas.production-fh1.fslocal.org/token/{machine_id}"
IDENTITY_URL = "https://sg30p0.familysearch.org/service/fhcmgmt/scuttlefish/public/center-identity"
SCUTTLEFISH_TYPE = "application/vnd.familysearch.scuttlefish-v1+json"
PROXY_HOST, PROXY_PORT = "fhcproxy.fh006.familysearch.org", 443
# Tokens are short-lived; the extension refetches one about every request.
# Fetching one costs a fraction of a second on the center network.
TOKEN_MAX_AGE_S = 60


class CenterProxyError(RuntimeError):
    """The center's token server or proxy can't be used from here."""


def fetch_token(machine_id: str) -> str:
    """The center proxy's Basic auth credential for machine_id, base64-encoded."""
    try:
        with urllib.request.urlopen(TOKEN_URL.format(machine_id=machine_id), timeout=10) as r:
            token = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CenterProxyError(
            "Couldn't get a token from the FamilySearch center's token server "
            f"({e}). It only answers on a center's network.") from e
    return base64.b64encode(f"{token['userName']}:{token['password']}".encode()).decode()


def fetch_center(auth: str) -> tuple[str, list[str]]:
    """The center's name and the domains it sends through its proxy."""
    request = urllib.request.Request(IDENTITY_URL, headers={
        "accept": SCUTTLEFISH_TYPE, "authorization": f"Basic {auth}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as r:
            identities = json.load(r)["centerIdentities"]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        raise CenterProxyError(f"FamilySearch didn't confirm the center ({e})") from e
    names = [c["name"] for c in identities]
    no_proxy = {s["domain"] for c in identities for s in c.get("noProxySites") or []}
    domains = sorted({s["domain"] for c in identities for s in c["sites"]} - no_proxy)
    return " or ".join(names), domains


def routed(host: str, domains: list[str]) -> bool:
    """Whether host goes through the center proxy: listed exactly, or under a
    listed "*.example.org" (which also covers example.org itself)."""
    host = host.lower().rstrip(".")
    for domain in domains:
        base = domain.lower().lstrip("*.")
        if host == base or (domain[0] in "*." and host.endswith("." + base)):
            return True
    return False


class CenterProxy:
    """A local proxy for the browser that routes the center's domains through
    the center proxy. Use as a context manager; .server is the address to
    give the browser, e.g. Camoufox(proxy={"server": cp.server})."""

    def __init__(self, machine_id: str, upstream=(PROXY_HOST, PROXY_PORT), upstream_tls=True):
        self.machine_id = machine_id
        self.upstream = upstream
        self.upstream_tls = upstream_tls  # off only in tests
        self.center = None
        self.domains: list[str] = []
        self.server = None
        self._auth = None
        self._auth_at = 0.0
        self._auth_lock = threading.Lock()
        self._loop = None
        self._thread = None

    def auth(self, refresh=False) -> str:
        with self._auth_lock:
            if refresh or not self._auth or time.monotonic() - self._auth_at > TOKEN_MAX_AGE_S:
                self._auth = fetch_token(self.machine_id)
                self._auth_at = time.monotonic()
            return self._auth

    def start(self):
        self.center, self.domains = fetch_center(self.auth())
        if not routed("www.familysearch.org", self.domains):
            raise CenterProxyError(f"{self.center} doesn't send FamilySearch through its proxy")
        self._loop = asyncio.new_event_loop()
        started = threading.Event()
        listener = {}

        def run():
            asyncio.set_event_loop(self._loop)
            listener["server"] = self._loop.run_until_complete(
                asyncio.start_server(self._handle, "127.0.0.1", 0))
            started.set()
            self._loop.run_forever()

        self._thread = threading.Thread(target=run, name="center-proxy", daemon=True)
        self._thread.start()
        started.wait()
        self._listener = listener["server"]
        port = self._listener.sockets[0].getsockname()[1]
        self.server = f"http://127.0.0.1:{port}"
        print(f"Using the {self.center} proxy for {len(self.domains)} sites")
        return self

    def stop(self):
        if not self._loop:
            return

        async def shutdown():
            self._listener.close()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(timeout=5)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)
            if not self._loop.is_running():
                self._loop.close()
            self._loop = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    async def _handle(self, client_r, client_w):
        try:
            head = await client_r.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
            else:  # absolute-form, e.g. GET http://host[:port]/path HTTP/1.1
                hostport = target.split("/", 3)[2]
                host, _, port = hostport.partition(":")
                port = port or "80"
            if routed(host, self.domains):
                upstream = await self._through_center(lines, client_w)
            else:
                upstream = await self._direct(method, target, version, lines, host, int(port), client_w)
            if upstream is None:
                return
            up_r, up_w = upstream
            await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))
        except Exception:
            client_w.close()

    async def _through_center(self, lines, client_w):
        host, port = self.upstream
        tls = {"ssl": ssl.create_default_context(), "server_hostname": host} if self.upstream_tls else {}
        for attempt in (1, 2):
            auth = await asyncio.to_thread(self.auth, attempt == 2)
            up_r, up_w = await asyncio.open_connection(host, port, **tls)
            kept = [l for l in lines[1:] if l and not l.lower().startswith("proxy-authorization:")]
            up_w.write("\r\n".join([lines[0], *kept, f"Proxy-Authorization: Basic {auth}", "", ""]).encode("latin-1"))
            await up_w.drain()
            if not lines[0].startswith("CONNECT "):
                return up_r, up_w  # the proxy's response streams straight back
            reply = await up_r.readuntil(b"\r\n\r\n")
            status = reply.split(b" ", 2)[1]
            if status == b"407" and attempt == 1:
                up_w.close()  # the token expired; get a new one and try again
                continue
            client_w.write(reply)
            await client_w.drain()
            if status != b"200":
                up_w.close()
                client_w.close()
                return None
            return up_r, up_w

    async def _direct(self, method, target, version, lines, host, port, client_w):
        try:
            up_r, up_w = await asyncio.open_connection(host, port)
        except OSError:
            client_w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await client_w.drain()
            client_w.close()
            return None
        if method == "CONNECT":
            client_w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await client_w.drain()
        else:
            path = "/" + target.split("/", 3)[3] if target.count("/") >= 3 else "/"
            kept = [l for l in lines[1:] if l and not l.lower().startswith("proxy-")]
            up_w.write("\r\n".join([f"{method} {path} {version}", *kept, "", ""]).encode("latin-1"))
            await up_w.drain()
        return up_r, up_w


async def _pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass
