"""Kira's log: everything on the console when there is one, problems and milestones in a file."""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

log = logging.getLogger("kira")


def start(folder: Path) -> None:
    """Log to ``folder/kira.log`` (at most about 6 MB with its two older files) and to the console."""
    folder.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG)
    log.propagate = False
    file = RotatingFileHandler(folder / "kira.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    file.setLevel(logging.INFO)
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(file)
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%H:%M:%S"))
        log.addHandler(console)
    elif sys.stderr is not None:  # the desktop app starts Kira without a console and shows its errors
        sys.stderr.reconfigure(encoding="utf-8")
        errors = logging.StreamHandler(sys.stderr)
        errors.setLevel(logging.ERROR)
        log.addHandler(errors)
    threading.excepthook = _thread_failed


def _thread_failed(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is not SystemExit:
        name = args.thread.name if args.thread else "a thread"
        log.error("%s stopped unexpectedly", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
