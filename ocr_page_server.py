"""Small HTTP server for the engines that have none of their own (PP-OCRv6 and GlossTrace).

Runs inside those containers, next to a reader.py with load() and read(PIL image) -> dict.
WORKERS processes each load the model and read one page at a time; other requests wait.

    GET  /health   200 once every worker has loaded its model
    POST /ocr      the image file as the body; answers with read()'s dict as JSON
"""

import io
import json
import multiprocessing
import os
import threading
import traceback
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
WORKERS = max(1, int(os.environ.get("WORKERS", "1")))


def start_worker(loaded):
    import reader

    reader.load()
    loaded.wait()  # hold every worker here until all have loaded, so each process gets one


def ping():
    return True


def read(data: bytes) -> dict:
    from PIL import Image, ImageOps

    import reader

    Image.MAX_IMAGE_PIXELS = None  # these are the user's own scans
    with Image.open(io.BytesIO(data)) as image:
        # Upright, as browsers and the other engines show it
        return reader.read(ImageOps.exif_transpose(image).convert("RGB"))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, status: int, body: dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {"workers": WORKERS})

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path != "/ocr":
            return self.reply(404, {"error": "not found"})
        try:
            result = self.server.pool.submit(read, data).result()
        except BrokenProcessPool:
            # A worker was killed (usually out of memory). Exit so Docker starts afresh.
            print("A worker died; restarting", flush=True)
            os._exit(1)
        except Exception as exc:
            traceback.print_exc()
            return self.reply(500, {"error": f"{type(exc).__name__}: {exc}"})
        self.reply(200, result)

    def log_message(self, *args):
        pass


def main():
    spawn = multiprocessing.get_context("spawn")  # CUDA can't be used after a fork
    pool = ProcessPoolExecutor(WORKERS, mp_context=spawn, initializer=start_worker, initargs=(spawn.Barrier(WORKERS),))
    for ready in [pool.submit(ping) for _ in range(WORKERS)]:
        ready.result()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.pool = pool
    print(f"Ready with {WORKERS} worker(s) on port {PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
