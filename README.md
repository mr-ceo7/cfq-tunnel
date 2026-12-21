# cfq-tunnel

![cfq-tunnel banner](docs/banner.svg)

Keeps a Cloudflare quick tunnel (`*.trycloudflare.com`) in front of a self-hosted service and tells the rest of your stack where it went every time the address changes.

Quick tunnels need no Cloudflare account and no domain, and they are fast. Their weakness is the address: it is random and it changes whenever `cloudflared` restarts. cfq-tunnel runs `cloudflared`, checks your service through the tunnel, starts a fresh tunnel when the old one dies, and publishes each new address to Vercel Edge Config, a webhook, a file or a shell hook.

It came out of running a FastAPI backend on a home server behind a Vercel frontend, where ngrok's free tier took 3 to 6 seconds per request (and often failed) and a quick tunnel answered in under half a second.

---

## Contents

- [The Problem](#the-problem)
- [How It Works](#how-it-works)
- [Architecture](#architecture)
- [Install](#install)
- [Quick Start](#quick-start)
- [Commands](#commands)
- [Publishing the Address](#publishing-the-address)
- [Hot Standby](#hot-standby)
- [Several Tunnels](#several-tunnels)
- [Origin Protection](#origin-protection)
- [Running as a Service](#running-as-a-service)
- [Frontend on Vercel](#frontend-on-vercel)
- [Things That Bite](#things-that-bite)
- [Development & Testing](#development--testing)
- [License](#license)

---

## The Problem

`cloudflared tunnel --url http://localhost:8000` gives you a public HTTPS address in seconds. Then:

- the process restarts (a crash, a reboot, a network drop) and the address is gone; the new one is different;
- your frontend, your mobile app or your webhook provider still points at the old one;
- nothing tells you, and `cloudflared` keeps running even when the tunnel behind it has stopped answering.

A named tunnel fixes the address but needs a domain on Cloudflare's DNS. cfq-tunnel is for when you want quick tunnels anyway.

## How It Works

1. Starts `cloudflared tunnel --url <origin>` with its metrics server on a known port.
2. Reads the assigned hostname from `cloudflared`'s `/quicktunnel` metrics endpoint.
3. Waits until the new hostname actually answers, three checks in a row (usually seconds, sometimes many minutes). One that stays silent for 30 minutes (`--settle-timeout`) is never published: the previous address stays in place and a fresh tunnel is tried, after 5 seconds at first and up to 5 minutes when launches keep failing. If your service is down, it waits for the service instead.
4. Publishes `https://<host>.trycloudflare.com` to every configured target. A target that fails is retried on the next pass; the others aren't run again.
5. Every 15 seconds, requests your health path through the tunnel. Anything below 500 counts as up; Cloudflare answers 502/530 when the tunnel is gone.
6. When a check fails, requests the same path from your service directly. If the service itself is down, the tunnel and its address are kept until it is back.
7. After 3 failures in a row with the service up, or when `cloudflared` exits, stops it and goes back to step 1.

On SIGTERM or Ctrl-C it stops its `cloudflared` before exiting.

## Architecture

```text
 +----------------------+        +-------------------------------+
 |  Browser / client    |        |  Vercel (or any frontend)     |
 +----------+-----------+        |  middleware reads api_origin  |
            |                    |  from Edge Config, proxies    |
            | HTTPS              |  /api to the current tunnel   |
            v                    +---------------+---------------+
 +----------------------+                        ^
 |  <random>.trycloud-  |<-----------------------+   new address
 |  flare.com           |                        |
 +----------+-----------+        +---------------+---------------+
            |                    |  cfq-tunnel                    |
            |  quick tunnel      |  - runs cloudflared            |
            v                    |  - health-checks through it    |
 +----------------------+        |  - restarts after failures     |
 |  cloudflared         |<-------+  - publishes: Edge Config,     |
 +----------+-----------+        |    webhook, file, shell hook   |
            |                    +-------------------------------+
            v
 +----------------------+
 |  Your service        |
 |  http://127.0.0.1:N  |
 +----------------------+
```

## Install

Needs Python 3.8+ (3.11+ for [config files](#several-tunnels)) and [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/). No Python dependencies.

```bash
curl -fsSL https://raw.githubusercontent.com/mr-ceo7/cfq-tunnel/main/install.sh | bash
```

or from a clone:

```bash
git clone https://github.com/mr-ceo7/cfq-tunnel && cd cfq-tunnel && ./install.sh
# or: pip install .
```

`./uninstall.sh` removes it.

## Quick Start

```bash
# Fastest way: tunnel a local port in one command (just like ngrok)
cfq-tunnel http 3000

# Or simply:
cfq-tunnel 3000

# Tunnel with publishers (write to file & run a hook on address change)
cfq-tunnel http 8000 \
  --write-file ~/.cache/my-app-url \
  --on-change 'echo "now at $CFQ_URL"'
```

```text
2026-10-28 22:10:53 INFO Starting a quick tunnel to http://127.0.0.1:8000
2026-10-28 22:11:05 INFO Published https://url-structured-kind-fragrance.trycloudflare.com to file, command
```

Kill the `cloudflared` process and watch a new address get published about 15 seconds later.

## Commands

### `cfq-tunnel http <port-or-url>`
Runs a tunnel pointing to a local port or URL (e.g. `cfq-tunnel http 3000` or `cfq-tunnel 3000`). Accepts all the same options as `run`.

### `cfq-tunnel run`

| Option | Default | |
|---|---|---|
| `--url URL` | required | The origin the tunnel serves |
| `--health-path PATH` | `/` | Requested through the tunnel; use a cheap endpoint such as `/health` |
| `--interval SECONDS` | `15` | Time between health checks |
| `--failures N` | `3` | Failed checks in a row before a fresh tunnel |
| `--settle-timeout SECONDS` | `1800` | How long a new address may take to answer before another tunnel is tried |
| `--metrics HOST:PORT` | `127.0.0.1:20242` | `cloudflared` metrics address. **Use a different port per tunnel on one machine** |
| `--standby` | off | Keep a second tunnel running; see [Hot Standby](#hot-standby) |
| `--protect` | off | Only pass requests that carry a shared secret; see [Origin Protection](#origin-protection) |
| `--standby-metrics HOST:PORT` | `--metrics` port + 1 | The standby tunnel's metrics address |
| `--state-file PATH` | `~/.local/state/cfq-tunnel/<metrics>.json` | Where the active address is recorded for `status` |
| `--cloudflared PATH` | from `PATH` | |
| `--ipv4` | off | Resolve over IPv4 only for health checks (see [Things That Bite](#things-that-bite)) |

Publishing options are below.

### `cfq-tunnel status [--metrics HOST:PORT] [--standby]`

Prints the current tunnel URL, or exits 1 when there is none. `--standby` prints the standby tunnel's URL instead.

`status` reads the state file that `run` keeps (and removes on exit), so pass the same `--metrics` or `--state-file` as the run, as the same user. Run as another user, it falls back to asking `cloudflared` on the metrics port, which is right without a standby and can name the wrong tunnel with one; give `--state-file` a shared path in that case.

### `cfq-tunnel up`, `reload`, `list`, `logs`

Run and look after several tunnels from one config file. See [Several Tunnels](#several-tunnels).

### `cfq-tunnel systemd [--name N] [--user U] [--env-file F] -- <run options>`

Prints a systemd unit for the given run options, or with `--config FILE` for `cfq-tunnel up` on that file. See [Running as a Service](#running-as-a-service).

## Publishing the Address

Combine as many as you need; every one receives each new address.

### Vercel Edge Config

```bash
export VERCEL_TOKEN=...          # vercel.com/account/tokens, scoped to the team that owns the store
cfq-tunnel run --url http://127.0.0.1:8000 \
  --edge-config ecfg_xxxxxxxx --vercel-team team_xxxxxxxx --edge-config-key api_origin
```

Upserts the item `api_origin` (or your key) with the URL. Reading Edge Config from Vercel middleware takes milliseconds and needs no redeploy, which makes it a good fit for a proxy; see [Frontend on Vercel](#frontend-on-vercel). The token is read from the environment variable named by `--vercel-token-env` (default `VERCEL_TOKEN`), never from the command line.

### Webhook

```bash
CFQ_WEBHOOK_TOKEN=s3cret cfq-tunnel run --url http://127.0.0.1:8000 --webhook https://example.com/tunnel-address
```

POSTs `{"url": "https://<host>.trycloudflare.com", "hostname": "<host>.trycloudflare.com"}`, with `Authorization: Bearer $CFQ_WEBHOOK_TOKEN` when set. Any 2xx counts as delivered. With `--standby` the body also carries `standby_url` and `standby_hostname`. [`examples/webhook_receiver.py`](examples/webhook_receiver.py) is a FastAPI receiver.

### File

```bash
cfq-tunnel run --url http://127.0.0.1:8000 --write-file /run/my-app/url
```

Writes the URL and a newline, atomically (write to a temp file, then rename). Files are readable by every user (`0644`); pass `--file-mode 0600` to change that.

### Shell hook

```bash
cfq-tunnel run --url https://localhost:443 \
  --on-change 'sed -i "s#PUBLIC_URL=.*#PUBLIC_URL=$CFQ_URL#" /srv/app/.env && docker restart app'
```

Runs through the shell with `CFQ_URL` and `CFQ_HOSTNAME` set (plus `CFQ_STANDBY_URL` and `CFQ_STANDBY_HOSTNAME` with `--standby`), and `{url}` replaced in the command. A non-zero exit counts as a failed publish and is retried. Hooks time out after 60 seconds.

## Hot Standby

A fresh quick tunnel is not usable the moment it starts: its hostname has to appear in DNS first. That usually takes seconds, and has taken a quarter of an hour. With one tunnel, that wait is your downtime whenever the tunnel dies.

```bash
cfq-tunnel http 8000 --standby --edge-config ecfg_xxxxxxxx --vercel-team team_xxxxxxxx
```

`--standby` keeps a second quick tunnel to the same service running and checked. When the active tunnel dies, cfq-tunnel publishes the standby's address, which already answers, and starts a new standby behind it.

```text
22:10:53 INFO Starting a quick tunnel to http://127.0.0.1:8000
22:11:05 INFO Published https://first-one.trycloudflare.com to vercel-edge-config
22:11:05 INFO Starting a standby tunnel
22:11:20 INFO Standby tunnel ready at https://second-one.trycloudflare.com
22:11:20 INFO Published https://first-one.trycloudflare.com (standby https://second-one.trycloudflare.com) to vercel-edge-config
   ...
03:40:02 WARNING cloudflared exited with 1
03:40:02 INFO Switching to the standby tunnel at https://second-one.trycloudflare.com
03:40:02 INFO Published https://second-one.trycloudflare.com to vercel-edge-config
03:40:02 INFO Starting a standby tunnel
```

**Who gets the standby address.** Edge Config and webhooks receive both addresses, and again whenever the standby changes: Edge Config in the item `api_origin_standby` (`--edge-config-standby-key`), written in the same request as `api_origin`; webhooks as `standby_url`. The value is an empty string while no standby is ready. Files and shell hooks are about the active address only and are not rerun for a standby change, though a hook can read `$CFQ_STANDBY_URL` when it does run.

**Failing over without waiting for cfq-tunnel.** cfq-tunnel needs 3 failed checks, 45 seconds by default, to call a silent tunnel dead. A client that knows both addresses doesn't have to wait: [`examples/vercel-middleware.js`](examples/vercel-middleware.js) retries on the standby the moment the active address answers 530 or not at all. For GET, HEAD and OPTIONS it also retries on a 502, because that is what a tunnel answers in its first seconds after dying; other methods get the 502 back, since the request may already have reached your service.

**What it costs and what it can't do.**

- Two `cloudflared` processes and two metrics ports per service: `--metrics` and the port after it, unless you set `--standby-metrics`. Leave a gap when numbering ports for several services.
- After a switch, the tunnels have traded metrics ports. Ask `cfq-tunnel status` for the address, not `cloudflared`'s metrics endpoint.
- Both tunnels run on one machine over one connection. A power cut or a network drop takes both; the standby covers a tunnel dying, not the host.
- If the active tunnel dies before the standby has ever answered, the standby is promoted anyway and cfq-tunnel waits for it as it would for any new tunnel.

## Several Tunnels

One config file, one process, any number of services. [`examples/cfq-tunnel.toml`](examples/cfq-tunnel.toml) is a commented starting point.

```toml
[defaults]                 # for every tunnel, unless the tunnel sets its own
standby = true

[tunnels.api]
port = 8000
health_path = "/health"
edge_config = "ecfg_xxxxxxxx"
write_file = "/run/my-app/api-url"

[tunnels.admin]
url = "http://127.0.0.1:9000"
standby = false
```

Each tunnel takes the options of [`cfq-tunnel run`](#cfq-tunnel-run), written with underscores, plus `port` or `url`. Repeatable options (`webhook`, `write_file`, `on_change`) take one value or a list. Tokens stay in the environment, as with `run`. Metrics ports are picked for you, two in a row per tunnel, starting at `metrics_base` (20242) and skipping any in use.

```bash
cfq-tunnel up                 # runs ./cfq-tunnel.toml, or ~/.config/cfq-tunnel/config.toml, or -c FILE
cfq-tunnel list               # every tunnel, its address, its standby and its service
cfq-tunnel list api           # just that tunnel's URL, for scripts
cfq-tunnel logs api -f        # that tunnel's own log; -n 200 for more history
cfq-tunnel reload             # after editing the file
```

```text
NAME   ADDRESS                               STANDBY                               SERVICE
api    https://first-one.trycloudflare.com   https://second-one.trycloudflare.com  http://127.0.0.1:8000
admin  https://third-one.trycloudflare.com   -                                     http://127.0.0.1:9000
```

**Reload, don't restart.** Restarting `cfq-tunnel up` gives every tunnel a new address. `cfq-tunnel reload` (or `SIGHUP`, or `systemctl reload`) re-reads the file and restarts only the tunnels whose options changed, starts new ones and stops removed ones; the rest keep their addresses. A change under `[defaults]` restarts every tunnel it reaches. A file with a mistake in it is refused whole and nothing changes. `state_dir`, `log_dir`, `metrics_base` and `ipv4` are read once, at start.

**Logs.** `up` prints every line with the tunnel's name, and also writes each tunnel's lines to its own file, which is what `logs` reads. Files rotate at 1 MB and three old ones are kept.

**One tunnel's trouble stays its own.** Each tunnel has its own `cloudflared` and its own watchdog thread. If a watchdog fails, it is logged and started again without touching the others. What they do share is the `cfq-tunnel up` process: if that is killed, every tunnel gets a new address, so run it [as a service](#running-as-a-service) and leave it running.

**Where the files are.** State, logs and a pid file live in a directory per config file under `~/.local/state/cfq-tunnel/`, or in `state_dir` and `log_dir`; a relative path there is relative to the config file. `list`, `logs` and `reload` find it from the same config file, run as the same user. When the service runs as another user, set `state_dir` and `log_dir` in the file to paths both can reach.

## Origin Protection

A quick tunnel's address is public. Anyone who learns it can call your service directly and walk around whatever stands in front of it: the Vercel proxy, its auth, its rate limits.

```bash
export CFQ_ORIGIN_SECRET="$(openssl rand -hex 32)"     # and the same value as TUNNEL_SECRET in the Vercel project
cfq-tunnel http 8000 --protect --open-path /ws
```

With `--protect`, cfq-tunnel puts a small gate between `cloudflared` and your service. A request gets through only if it carries the secret in the `X-Tunnel-Secret` header; everything else is answered `403` and never reaches your service. [`examples/vercel-middleware.js`](examples/vercel-middleware.js) adds the header when `TUNNEL_SECRET` is set, so the secret travels from Vercel to your machine and is never sent to a browser. The gate removes the header before passing a request on.

| Option | Default | |
|---|---|---|
| `--protect` | off | Turn the gate on |
| `--secret-env NAME` | `CFQ_ORIGIN_SECRET` | Environment variable holding the secret (at least 16 characters) |
| `--secret-header NAME` | `X-Tunnel-Secret` | Header that has to carry it |
| `--open-path PATH` | none | A path that needs no secret, with everything under it. Repeatable |

In a [config file](#several-tunnels): `protect = true`, `open_path = ["/ws"]`.

**Open paths are for clients that can't send headers.** A browser can't add a header to a WebSocket, so a WebSocket opened on the tunnel itself needs its path listed. An open path is open to the whole internet: authenticate it yourself, as with the short-lived ticket described under [Frontend on Vercel](#frontend-on-vercel). A request counts as being on an open path only when its path is written plainly; anything with `..`, `//`, `;` or encoded slashes needs the secret.

**What the gate does and doesn't do.**

- It reads the request head and then copies bytes both ways untouched: streaming responses, uploads and WebSockets work as before.
- Each connection from `cloudflared` carries one request, on one thread, with at most 512 at a time. That is one more local hop per request; for a busy service, check the header in the service itself instead and skip `--protect`.
- cfq-tunnel's own health checks carry the secret, and its direct check of your service goes around the gate.
- Refused requests are counted in the log, at most one line a minute.
- The secret is a shared password, not per-user auth. Rotate it by changing both environment variables and restarting cfq-tunnel, which also changes the tunnel's address.

## Running as a Service

```bash
cfq-tunnel systemd --name my-api --env-file /etc/cfq-tunnel/my-api.env -- \
  --url http://127.0.0.1:8000 --health-path /health --metrics 127.0.0.1:20242 \
  --edge-config ecfg_xxxxxxxx --vercel-team team_xxxxxxxx \
  | sudo tee /etc/systemd/system/my-api-tunnel.service

sudo install -m 600 /dev/null /etc/cfq-tunnel/my-api.env   # then put VERCEL_TOKEN=... in it
sudo systemctl daemon-reload && sudo systemctl enable --now my-api-tunnel
journalctl -u my-api-tunnel -f
```

Restarting the service gives the tunnel a new address, so leave it alone during routine deploys of your app; cfq-tunnel only needs a restart when its own options change.

For a [config file](#several-tunnels), the unit runs `cfq-tunnel up` and `systemctl reload` applies edits without disturbing unchanged tunnels:

```bash
cfq-tunnel systemd --name tunnels --env-file /etc/cfq-tunnel/env --config /etc/cfq-tunnel/cfq-tunnel.toml \
  | sudo tee /etc/systemd/system/tunnels.service
sudo systemctl daemon-reload && sudo systemctl enable --now tunnels
sudo systemctl reload tunnels        # after editing the file
```

## Frontend on Vercel

[`examples/vercel-middleware.js`](examples/vercel-middleware.js) is a Routing Middleware for any framework on Vercel. It proxies `/api` and `/auth` to the address in Edge Config, so the browser only ever talks to your Vercel domain and cookies stay first-party. It caches the addresses for 30 seconds. When a request fails because the tunnel is gone, it retries on the standby address if cfq-tunnel runs with [`--standby`](#hot-standby), then reads Edge Config again (at most once every 5 seconds) and retries on whatever is new. Without a standby, visitors see a 503 during a tunnel change until the new address is live.

Set `EDGE_CONFIG` (the store's connection string, created from a read token) in the Vercel project, and `TUNNEL_SECRET` when you use [`--protect`](#origin-protection).

**WebSockets.** Vercel cannot proxy them, so browsers have to connect to the tunnel itself. Have your backend read the address from a file kept by `--write-file` and hand it to the client, as in [`examples/fastapi_ws_url.py`](examples/fastapi_ws_url.py). A WebSocket opened directly on the tunnel does not carry your frontend's cookies, so authenticate it with a short-lived ticket from an API call.

## Things That Bite

These all happened in production.

- **ERR_CONTENT_DECODING_FAILED behind a proxy.** Cloudflare gzips responses. `fetch` in an edge proxy decompresses the body but keeps `Content-Encoding: gzip` on the headers; pass those through and browsers try to decompress again. Drop `content-encoding` and `content-length` from the proxied response (the example does).
- **Your 502s become Cloudflare's 502 page.** When your service itself answers 502, Cloudflare replaces the body with its own HTML error page and your JSON error message is lost. Use 422 or 503 for upstream failures.
- **Fresh hostnames don't resolve straight away.** It usually takes a few seconds, but in December 2026 Cloudflare took [minutes to create the DNS records](https://github.com/cloudflare/cloudflared/issues/1835). Restarting only begins the wait again. cfq-tunnel waits up to 30 minutes for a new address to answer, publishes it only once it does, and then needs 3 failures in a row before giving up on a tunnel. The machine running cfq-tunnel therefore has to be able to reach its own tunnel address.
- **IPv6 on home networks.** Some networks resolve the tunnel over IPv6 but can't route it, which makes a healthy tunnel look dead. `--ipv4` keeps the health checks on IPv4.
- **A tunnel that just died says 502, not 530.** For the first seconds after `cloudflared` is killed, Cloudflare holds a request for about 5 seconds and answers 502, the same status as when your service is down. The 530 comes later. A proxy that only fails over on 530 lets those requests through as errors.
- **Cloudflare limits how fast you can create quick tunnels.** After about fifteen new tunnels in half an hour from one address, `cloudflared` failed with `quick tunnel provisioning failed with status 429` and kept failing for at least fifteen minutes. A running tunnel is not affected, but a dead one can't be replaced until the limit lifts. cfq-tunnel says so in its log and then asks only once every 5 minutes. Don't restart it in a loop.
- **Hot standby trades the metrics ports.** With `--standby`, the active tunnel can be on either port after a switch. Use `cfq-tunnel status` or `--write-file`, not the metrics endpoint.
- **Two tunnels, one metrics port.** `cfq-tunnel up` assigns ports itself. When you run tunnels separately, each `cloudflared` on a machine needs its own `--metrics` port, because that is where cfq-tunnel reads the hostname. If the port is taken, cfq-tunnel logs an error and keeps trying instead of publishing the other tunnel's address.
- **Quick tunnels are best-effort.** Cloudflare describes them as intended for testing and development, with no uptime guarantee and some [limitations](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/). When you have a domain on Cloudflare, a named tunnel gives you a fixed address and you won't need this.

## Development & Testing

```bash
git clone https://github.com/mr-ceo7/cfq-tunnel && cd cfq-tunnel
python3 -m pip install pytest
python3 -m pytest -q
```

The tests run the watchdog against a fake `cloudflared` and fake clock, and the publishers against a local HTTP server; they need no network and no Cloudflare account.

## License

MIT. See [LICENSE](LICENSE).
