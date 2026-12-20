"""Starting cloudflared and asking it for the quick tunnel's address."""

import json
import re
import shutil
import socket
import subprocess
import threading
import urllib.request
from collections import deque

DOWNLOADS = "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"


class CannotRun(Exception):
    """The cloudflared binary is missing or not executable."""


class PortInUse(Exception):
    """Something else already answers on the metrics address."""


def port_in_use(metrics):
    host, _, port = metrics.rpartition(":")
    try:
        with socket.create_connection((host.strip("[]") or "127.0.0.1", int(port)), timeout=1):
            return True
    except (OSError, ValueError, OverflowError):
        return False


def find_binary(explicit=None):
    path = explicit or shutil.which("cloudflared") or "/usr/local/bin/cloudflared"
    return path


def start(binary, origin, metrics, extra_args=()):
    """Run `cloudflared tunnel --url <origin>` with its metrics server on `metrics` (host:port)."""
    if port_in_use(metrics):
        # It may be another tunnel's cloudflared, whose hostname would be taken for ours.
        raise PortInUse(f"Metrics address {metrics} is already in use; give this tunnel its own with --metrics")
    command = [binary, "tunnel", "--no-autoupdate", "--metrics", metrics, *extra_args, "--url", origin]
    try:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise CannotRun(f"can't run cloudflared ({binary}): {exc.strerror}. Install it from {DOWNLOADS} "
                        "or pass --cloudflared PATH") from exc
    # Read continuously: cloudflared would block on a full pipe.
    process.recent = deque(maxlen=5)
    process.reader = threading.Thread(target=_keep_recent, args=(process.stderr, process.recent), daemon=True)
    process.reader.start()
    return process


def _keep_recent(stream, recent):
    with stream:
        for line in stream:
            if line.strip():
                recent.append(line.strip())


def recent_output(process):
    """The last few lines cloudflared logged, oldest first."""
    reader = getattr(process, "reader", None)
    if reader is None:
        return []
    if process.poll() is not None:
        reader.join(1)  # let it read what was written just before the exit
    return list(process.recent)


_RATE_LIMITED = re.compile(r"\b429\b|too many requests", re.IGNORECASE)


def rate_limited(process):
    """True when cloudflared's last words say Cloudflare refused to create a quick tunnel (HTTP 429)."""
    return any(_RATE_LIMITED.search(line) for line in recent_output(process))


def hostname(metrics, timeout=3):
    """The *.trycloudflare.com host cloudflared was given, from its /quicktunnel endpoint; '' if not ready."""
    try:
        with urllib.request.urlopen(f"http://{metrics}/quicktunnel", timeout=timeout) as response:
            return (json.loads(response.read() or b"{}") or {}).get("hostname") or ""
    except (OSError, ValueError, AttributeError):
        return ""
