"""
A small JSON file recording which tunnel is the active one.

With a standby, the active tunnel may be on either metrics address, so cloudflared's metrics endpoint alone
can no longer say what the public address is. `cfq-tunnel status` reads this file instead.
"""

import json
import os
import re
import tempfile


def default_path(metrics):
    """Per user and per --metrics address, e.g. ~/.local/state/cfq-tunnel/127.0.0.1_20242.json"""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "cfq-tunnel", re.sub(r"[^A-Za-z0-9.-]", "_", metrics) + ".json")


def write(path, record):
    """Atomically; raises OSError when the file can't be written."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as handle:
        json.dump(record, handle)
        handle.write("\n")
    os.chmod(handle.name, 0o644)
    os.replace(handle.name, path)


def read(path):
    """The record, or None when there is no usable one."""
    try:
        with open(path) as handle:
            record = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not all(isinstance(record.get(k), str) for k in ("url", "hostname", "metrics")):
        return None
    return record


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass
