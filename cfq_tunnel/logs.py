"""Logging for `cfq-tunnel up`: every line says which tunnel it is about, and each tunnel has its own file."""

import logging
import logging.handlers
import os
import threading
import time

THREAD_PREFIX = "tunnel:"
FORMAT = "%(asctime)s %(levelname)s %(message)s"


def thread_name(tunnel):
    return THREAD_PREFIX + tunnel


def current_tunnel():
    """The tunnel the running thread works for; "" for the manager itself."""
    name = threading.current_thread().name
    return name[len(THREAD_PREFIX):] if name.startswith(THREAD_PREFIX) else ""


class Label(logging.Filter):
    """Adds %(tunnel)s to every record. Logging runs in the thread that logs, so the thread tells."""

    def filter(self, record):
        record.tunnel = current_tunnel() or "up"
        return True


class Only(logging.Filter):
    def __init__(self, tunnel):
        super().__init__()
        self.tunnel = tunnel

    def filter(self, record):
        return current_tunnel() == self.tunnel


def console_handler(stream):
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(tunnel)s] %(message)s"))
    handler.addFilter(Label())
    return handler


def file_handler(path, tunnel):
    """That tunnel's lines only, in a file kept under about 4 MB across its rotations."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter(FORMAT))
    handler.addFilter(Only(tunnel))
    return handler


def tail(path, lines, follow, write, keep_going=lambda: True, poll=0.5):
    """Print the last `lines` lines of a log file and, with `follow`, what is added after (across rotations)."""
    handle = open(path, encoding="utf-8", errors="replace")
    try:
        for line in handle.readlines()[-lines:] if lines else ():
            write(line)
        if lines == 0:
            handle.seek(0, os.SEEK_END)
        while follow and keep_going():
            line = handle.readline()
            if line:
                write(line)
                continue
            try:
                rotated = os.stat(path).st_ino != os.fstat(handle.fileno()).st_ino
            except OSError:
                rotated = False  # between the rename and the new file
            if rotated:
                handle.close()
                handle = open(path, encoding="utf-8", errors="replace")
                continue
            time.sleep(poll)
    finally:
        handle.close()
