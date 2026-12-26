"""Pausing the re-index so the GPU can be used for something else.

Each person or chat that wants the GPU holds its own named pause, a file in
.ocr_activity/pauses that ends by itself after a few hours in case it is
forgotten. The re-index carries on once nobody holds one.
"""

import os
import re
import sys
import time
from contextlib import contextmanager

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ocr_activity")
PAUSE_DIR = os.path.join(LOG_DIR, "pauses")
LOCK_PATH = os.path.join(LOG_DIR, "reindex_gpu.lock")
EXIT_CODE = 75  # a re-index script that stopped because of a pause


class Paused(Exception):
    pass


def holders() -> dict[str, float]:
    """Who is pausing the re-index, and when each pause ends (Unix time)."""
    found = {}
    try:
        names = os.listdir(PAUSE_DIR)
    except FileNotFoundError:
        return found
    for name in names:
        path = os.path.join(PAUSE_DIR, name)
        try:
            with open(path) as f:
                ends = float(f.read())
        except FileNotFoundError:
            continue  # resumed just now
        except (ValueError, OSError):
            ends = time.time() + 60  # being written; look again shortly
        if ends > time.time():
            found[name] = ends
    return found


def check():
    if holders():
        raise Paused


def clean(name: str) -> str:
    return re.sub(r"[^\w-]+", "-", name).strip("-")[:60] or "me"


def hold(name: str, hours: float):
    os.makedirs(PAUSE_DIR, exist_ok=True)
    with open(os.path.join(PAUSE_DIR, clean(name)), "w") as f:
        f.write(str(time.time() + hours * 3600))


def release(name: str) -> bool:
    try:
        os.remove(os.path.join(PAUSE_DIR, clean(name)))
        return True
    except FileNotFoundError:
        return False


@contextmanager
def gpu_step(wait: float = 0):
    """Held while a re-index step has the GPU. Windows and Linux let go of it if the process dies.

    Raises BlockingIOError if another process still holds it after `wait` seconds.
    """
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(LOCK_PATH, "a+") as f:
        deadline = time.time() + wait
        while True:
            f.seek(0)
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.time() >= deadline:
                    raise BlockingIOError("a re-index step is using the GPU") from exc
                time.sleep(0.2)
        try:
            yield
        finally:
            f.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def gpu_step_running() -> bool:
    try:
        with gpu_step():
            return False
    except BlockingIOError:
        return True
