"""
A Vercel proxy can't carry WebSockets, so browsers must open them on the tunnel's own address.
The backend can read that address from the file cfq-tunnel keeps up to date and hand it to the browser,
e.g. alongside a short-lived ticket, so the frontend never needs rebuilding when the tunnel moves.

    cfq-tunnel http 8000 --write-file /run/my-app/tunnel-url
    pip install fastapi

Read the file rather than cloudflared's metrics endpoint: with --standby there are two tunnels, and only
cfq-tunnel knows which one is the active one.
"""

import os

from fastapi import FastAPI

URL_FILE = os.environ.get("TUNNEL_URL_FILE", "/run/my-app/tunnel-url")  # the --write-file path
app = FastAPI()


def tunnel_url() -> str:
    try:
        with open(URL_FILE) as handle:
            return handle.read().strip()
    except OSError:
        return ""


@app.get("/api/ws-address")
async def ws_address():
    base = tunnel_url()
    return {"ws_url": base.replace("https://", "wss://", 1) if base else ""}
