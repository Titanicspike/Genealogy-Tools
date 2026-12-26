"""Bring the whole library up to date with all five OCR engines.

    python reindex_all.py            # do it
    python reindex_all.py status     # what is left, and whether it is paused
    python reindex_all.py pause      # finish the current pages and free the GPU
    python reindex_all.py resume     # carry on

pause returns once the GPU is free. PP-OCRv6 keeps going, as it isn't on the GPU.
Several people or chats can each hold a pause (--name); work resumes when the
last one is released, or runs out after --hours, and the card is empty.

PP-OCRv6 runs on the CPU while these take turns on the GPU:
    1. HunyuanOCR reads every page again with its current settings
    2. GlossTrace reads every page
    3. TongGuOCR reads the pages it hasn't read yet

Safe to stop (Ctrl+C) and run again: it carries on from there. The app can stay
open and search keeps working, but don't add books meanwhile, since those need
the GPU too. Before each GPU step it waits until the card is free, and it never
stops another program. The database is copied to .ocr_activity first, and each
step writes its progress to .ocr_activity/reindex_<step>.log.
"""

import argparse
import ctypes
import os
import sqlite3
import subprocess
import sys
import time

import ocr_engines
import reindex_hunyuan
import reindex_pause

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "jiapu.db")
LOG_DIR = os.path.join(ROOT, ".ocr_activity")
BACKUP = os.path.join(LOG_DIR, "jiapu.before-reindex.db")
MAX_USED_MB = 2000
CHECK_GAP, RETRY_GAP = 60, 300
PAUSE_GAP = 10

CPU_STEP = ("ppocr", ["reindex_engine.py", "ppocr", "--stop-when-done"])
GPU_STEPS = [
    ("hunyuan", ["reindex_hunyuan.py", "--all", "--stop-when-done"]),
    ("glosstrace", ["reindex_engine.py", "glosstrace", "--stop-when-done"]),
    ("tongguocr", ["reindex_tongguocr.py"]),
]


def remaining() -> dict:
    """Pages each step still has to read."""
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30.0)
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(pages)")}

        def missing(*names):
            empty = " OR ".join(f"{name} IS NULL" if name in columns else "1" for name in names)
            return db.execute(f"SELECT COUNT(*) FROM pages WHERE ({empty}) AND source_id NOT IN"
                              " (SELECT id FROM sources WHERE category = 'HanjiNews')").fetchone()[0]

        return {"ppocr": missing("ppocr_text"), "hunyuan": len(reindex_hunyuan.find_pages(db, every=True)),
                "glosstrace": missing("glosstrace_text"), "tongguocr": missing("tongguocr_text", "tongguocr_layout")}
    finally:
        db.close()


def gpu_used_mb() -> int:
    return int(subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                              capture_output=True, text=True, check=True).stdout)


def describe(holders: dict) -> str:
    return ", ".join(f"{name} (until {time.strftime('%a %H:%M', time.localtime(ends))})" for name, ends in holders.items())


def wait_for_gpu():
    """Return once nobody is pausing and GPU 0 is nearly empty on two checks a minute apart."""
    while True:
        if holders := reindex_pause.holders():
            print(f"{time.strftime('%H:%M')} paused by {describe(holders)}", flush=True)
            while reindex_pause.holders():
                time.sleep(PAUSE_GAP)
            print(f"{time.strftime('%H:%M')} resuming", flush=True)
        used = gpu_used_mb()
        if used < MAX_USED_MB:
            time.sleep(CHECK_GAP)
            used = gpu_used_mb()
            if used < MAX_USED_MB and not reindex_pause.holders():
                return
            if used < MAX_USED_MB:
                continue
        print(f"{time.strftime('%H:%M')} GPU 0 is in use ({used} MiB); checking again in {RETRY_GAP // 60} minutes", flush=True)
        time.sleep(RETRY_GAP)


def start(name: str, command: list) -> subprocess.Popen:
    print(f"{time.strftime('%H:%M')} starting {name}; progress is in .ocr_activity/reindex_{name}.log", flush=True)
    with open(os.path.join(LOG_DIR, f"reindex_{name}.log"), "ab") as log:
        return subprocess.Popen([sys.executable, "-u", *command], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)


def back_up():
    """Copy the database once, before the first run changes anything."""
    if os.path.exists(BACKUP):
        return
    source, copy = sqlite3.connect(DB_PATH, timeout=30.0), sqlite3.connect(BACKUP + ".part")
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    os.replace(BACKUP + ".part", BACKUP)
    print("Database copied to .ocr_activity/jiapu.before-reindex.db")


def show(left: dict):
    for name, pages in left.items():
        print(f"  {name:11} {pages:6,} pages left")


def run_gpu_step(name: str, command: list, running: list):
    """Run one step to its end, starting it again after each pause."""
    while True:
        wait_for_gpu()
        # Waiting a little rides out a pause or status command checking the lock.
        with reindex_pause.gpu_step(wait=10):
            step = start(name, command)
            running.append(step)
            step.wait()
            if name == "tongguocr" and ocr_engines.ENGINES[name].is_up():
                ocr_engines._stop_tongguocr()
            # An engine can take a few seconds to hand its memory back.
            for _ in range(30):
                if gpu_used_mb() < MAX_USED_MB:
                    break
                time.sleep(2)
        running.remove(step)
        if step.returncode != reindex_pause.EXIT_CODE:
            return


def pause(name: str, hours: float, wait_minutes: float = 9) -> int:
    reindex_pause.hold(name, hours)
    print(f"Paused by {describe(reindex_pause.holders())}", flush=True)
    deadline = time.time() + wait_minutes * 60
    while reindex_pause.gpu_step_running():
        if time.time() > deadline:
            print("The re-index is still finishing its current pages. Run this again to keep waiting.")
            return 1
        time.sleep(2)
    used = gpu_used_mb()
    if used >= MAX_USED_MB:
        print(f"The re-index is off GPU 0, but something else is using {used} MiB of it.")
        return 1
    print(f"GPU 0 is free ({used} MiB used).")
    return 0


def resume(name: str, everyone: bool):
    for each in reindex_pause.holders() if everyone else [name]:
        reindex_pause.release(each)
    if left := reindex_pause.holders():
        print(f"Still paused by {describe(left)}. To resume anyway: resume --everyone")
    else:
        print("Resumed. If the re-index is running, it takes the GPU again once the card has been empty for a minute.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", choices=["run", "status", "pause", "resume"], default="run")
    parser.add_argument("--name", default="me", help="Who is pausing or resuming (default: me).")
    parser.add_argument("--hours", type=float, default=4, help="End the pause after this long if nobody resumes (default 4).")
    parser.add_argument("--everyone", action="store_true", help="With resume: end every pause, not just your own.")
    args = parser.parse_args()
    if args.action == "pause":
        sys.exit(pause(args.name, args.hours))
    if args.action == "resume":
        return resume(args.name, args.everyone)
    left = remaining()
    show(left)
    if args.action == "status":
        holders = reindex_pause.holders()
        print(f"Paused by {describe(holders)}" if holders else "Not paused")
        print("A step is using the GPU now" if reindex_pause.gpu_step_running() else "No step is using the GPU now")
        return
    if not any(left.values()):
        return

    os.makedirs(LOG_DIR, exist_ok=True)
    back_up()
    if sys.platform == "win32":  # don't let the PC go to sleep until this ends
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
    running = []
    try:
        if left[CPU_STEP[0]]:
            running.append(start(*CPU_STEP))
        for name, command in GPU_STEPS:
            if not left[name]:
                continue
            run_gpu_step(name, command, running)
        for step in running:
            step.wait()
    except BlockingIOError:
        print("Another re-index is already using the GPU; leaving that to it.")
        for step in running:
            step.wait()
    except KeyboardInterrupt:
        # Ctrl+C reaches the steps too; let them finish the pages they are on.
        print("Stopping...")
        for step in running:
            step.wait()
    print("Finished. Run this again if any pages are left:")
    show(remaining())


if __name__ == "__main__":
    main()
