"""Starting cloudflared and asking it for the quick tunnel's address."""

import json
import shutil
import socket
import subprocess
import urllib.request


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
    return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def hostname(metrics, timeout=3):
    """The *.trycloudflare.com host cloudflared was given, from its /quicktunnel endpoint; '' if not ready."""
    try:
        with urllib.request.urlopen(f"http://{metrics}/quicktunnel", timeout=timeout) as response:
            return (json.loads(response.read() or b"{}") or {}).get("hostname") or ""
    except (OSError, ValueError, AttributeError):
        return ""
