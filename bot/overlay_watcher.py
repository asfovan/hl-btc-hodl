"""Fast runner for the independent HL overlay leg."""

from __future__ import annotations

import argparse
import fcntl
import os
import time
from contextlib import contextmanager
from typing import Iterator

from bot.overlay_leg import run_once

DEFAULT_OVERLAY_LOCK = "/tmp/hl-btc-hodl_overlay.lock"


@contextmanager
def nonblocking_lock(path: str) -> Iterator[bool]:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl independent overlay watcher")
    ap.add_argument("--config", default="configs/config.yaml")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--once", action="store_true", help="只轮询一次(默认)")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--poll-seconds", type=float, default=5.0)
    ap.add_argument("--run-seconds", type=float, default=0.0)
    ap.add_argument("--quiet-idle", action="store_true")
    ap.add_argument(
        "--lock-file",
        default=os.environ.get("OVERLAY_WATCHER_LOCK", DEFAULT_OVERLAY_LOCK),
        help="overlay watcher 独立 flock 文件",
    )
    args = ap.parse_args()

    start = time.monotonic()
    had_error = False
    while True:
        with nonblocking_lock(args.lock_file) as locked:
            if locked:
                try:
                    out = run_once(args.config, execute=args.execute)
                except Exception as exc:  # noqa: BLE001
                    out = f"overlay error {type(exc).__name__}: {exc}"
            else:
                out = "overlay skipped state=locked warnings=overlay watcher locked"
        idle = "overlay ok" in out and "actions=" not in out and "warnings=" not in out
        if "overlay error" in out or "overlay error" in out.lower():
            had_error = True
        if not args.quiet_idle or not idle:
            print(out, flush=True)
        if args.once or not args.loop:
            break
        if args.run_seconds > 0 and time.monotonic() - start >= args.run_seconds:
            break
        time.sleep(max(0.2, args.poll_seconds))
    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
