"""
Origin protection: a local gate between cloudflared and the service.

A quick tunnel's address is public, so anyone who learns it can call the service directly and skip whatever
stands in front of it (a Vercel proxy, its auth, its rate limits). With the gate, cloudflared forwards to
127.0.0.1:<gate port> instead, and the gate passes a request on only when it carries the shared secret in a
header, which the proxy adds and the browser never sees. Listed "open" paths skip the check, for clients that
can't send headers (a browser's WebSocket); those paths have to authenticate by themselves.

The gate reads only the request head. After the check, bytes are copied in both directions untouched, so
streaming responses, uploads and WebSockets behave as they do without it. Each connection carries one request,
on one thread.
"""

import hmac
import logging
import posixpath
import select
import socket
import socketserver
import ssl
import threading
import time
import urllib.parse

log = logging.getLogger("cfq-tunnel")

MAX_HEAD = 64 * 1024
HEAD_TIMEOUT = 30
MAX_CONNECTIONS = 512
BUFFER = 1024 * 1024  # most that is held for a slow reader, per direction
MIN_SECRET = 16
DESCRIPTORS = 16384  # open files to ask for: every connection takes two, and the usual limit is 1024


def _raise_descriptor_limit():
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        wanted = DESCRIPTORS if hard == resource.RLIM_INFINITY else min(DESCRIPTORS, hard)
        if soft != resource.RLIM_INFINITY and soft < wanted:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
            soft = wanted
        if soft != resource.RLIM_INFINITY and soft < 2 * MAX_CONNECTIONS + 64:
            log.warning("This system allows %d open files, fewer than %d connections at once need; raise it "
                        "with `ulimit -n` or LimitNOFILE= if the gate gets busy", soft, MAX_CONNECTIONS)
    except (ImportError, ValueError, OSError):  # no such limit here, or not ours to change
        pass


def _ready(readers, writers, timeout):
    """
    The sockets among `readers` that can be read and among `writers` that can be written, waiting up to
    `timeout` seconds for one. poll() where there is one: select() refuses descriptor numbers above 1023,
    which a few hundred open connections reach.
    """
    if not hasattr(select, "poll"):
        readable, writable, _ = select.select(readers, writers, [], timeout)
        return readable, writable
    poller = select.poll()
    for sock in {*readers, *writers}:
        poller.register(sock, (select.POLLIN if sock in readers else 0) | (select.POLLOUT if sock in writers else 0))
    fired = dict(poller.poll(timeout * 1000))
    # A connection that closed or broke counts as ready, as it does for select(): the read or write then says so.
    gone = select.POLLHUP | select.POLLERR | select.POLLNVAL
    return ([sock for sock in readers if fired.get(sock.fileno(), 0) & (select.POLLIN | gone)],
            [sock for sock in writers if fired.get(sock.fileno(), 0) & (select.POLLOUT | gone)])


def _reply(status, reason, text):
    body = (text + "\n").encode()
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body


def is_open(target, open_paths):
    """
    True when the request target is on one of the open paths. Anything that could be read differently by the
    service than by this check (dot segments, doubled or encoded slashes, double encoding) is not open.
    """
    if not open_paths:
        return False
    raw = target.split("?", 1)[0].split("#", 1)[0]
    if not raw.startswith("/"):
        return False  # absolute-form or authority-form targets get the full check
    path = urllib.parse.unquote(raw)
    if any(mark in path for mark in ("%", "\\", "//", "\x00", ";")):  # ";" too: some servers read "..;" as ".."
        return False
    if "%2f" in raw.lower() or "%5c" in raw.lower():
        return False
    if posixpath.normpath(path) != path.rstrip("/") and path != "/":
        return False
    path = path.rstrip("/") or "/"
    return any(path == prefix or path.startswith(prefix + "/") for prefix in open_paths)


class Gate:
    def __init__(self, origin, secret, header="X-Tunnel-Secret", open_paths=()):
        if len(secret) < MIN_SECRET:
            raise ValueError(f"the origin protection secret must be at least {MIN_SECRET} characters")
        if not header or any(c in header for c in " :\r\n\t"):
            raise ValueError(f"{header!r} is not a usable header name")
        parts = urllib.parse.urlsplit(origin)
        self.origin = origin
        self.tls = parts.scheme == "https"
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or (443 if self.tls else 80)
        self.secret, self.header = secret.encode(), header
        self.open_paths = []
        for path in open_paths:
            cleaned = path.rstrip("/")
            if not path.startswith("/") or not cleaned:
                raise ValueError(f"open path {path!r}: give a path below the root, such as /ws")
            self.open_paths.append(cleaned)
        self._server = None
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._lock = threading.Lock()
        self._refused, self._reported = 0, -60.0

    @property
    def headers(self):
        """What a request has to carry to get through: used for cfq-tunnel's own health checks."""
        return {self.header: self.secret.decode()}

    @property
    def url(self):
        """Where cloudflared should send requests."""
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self):
        if self._server:
            return
        gate = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                gate._handle(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True
            request_queue_size = 128

        _raise_descriptor_limit()
        self._server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        log.info("Origin protection on: requests need the %s header%s", self.header,
                 f", except under {', '.join(self.open_paths)}" if self.open_paths else "")

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def _count_refusal(self):
        """Say that requests are being turned away, at most once a minute."""
        with self._lock:
            self._refused += 1
            now = time.monotonic()
            if now - self._reported < 60:
                return
            count, self._refused, self._reported = self._refused, 0, now
        log.warning("Refused %d request%s that came without the %s header", count, "" if count == 1 else "s",
                    self.header)

    # -- one connection -------------------------------------------------------------------
    def _handle(self, client):
        if not self._slots.acquire(blocking=False):
            self._refuse(client, _reply(503, "Service Unavailable", "Too many connections"))
            return
        try:
            self._serve(client)
        except OSError:
            pass
        finally:
            self._slots.release()

    def _refuse(self, client, reply):
        """Answer, then let the sender finish what it was saying so it reads the answer rather than a reset."""
        try:
            client.sendall(reply)
            client.shutdown(socket.SHUT_WR)
            client.settimeout(1)
            for _ in range(64):
                if not client.recv(65536):
                    break
        except OSError:
            pass

    def _read_head(self, client):
        """(head, bytes read past it), or (None, None) when no complete head arrived."""
        client.settimeout(HEAD_TIMEOUT)
        data = b""
        while b"\r\n\r\n" not in data:
            if len(data) > MAX_HEAD:
                self._refuse(client, _reply(431, "Request Header Fields Too Large", "Request head too large"))
                return None, None
            chunk = client.recv(65536)
            if not chunk:
                return None, None
            data += chunk
        client.settimeout(None)
        head, _, rest = data.partition(b"\r\n\r\n")
        if len(head) > MAX_HEAD:
            self._refuse(client, _reply(431, "Request Header Fields Too Large", "Request head too large"))
            return None, None
        return head, rest

    def _serve(self, client):
        head, rest = self._read_head(client)
        if head is None:
            return
        lines = head.split(b"\r\n")
        try:
            method, target, version = lines[0].decode("latin-1").split(" ")
        except ValueError:
            self._refuse(client, _reply(400, "Bad Request", "Bad request"))
            return
        if not version.startswith("HTTP/1."):
            self._refuse(client, _reply(400, "Bad Request", "Bad request"))
            return

        name = self.header.lower().encode()
        kept, allowed, upgrade, connection, length, chunked = [], False, False, b"", None, False
        for line in lines[1:]:
            if line[:1] in (b" ", b"\t"):  # folded headers are long obsolete and a classic way to hide one
                self._refuse(client, _reply(400, "Bad Request", "Bad request"))
                return
            key, _, value = line.partition(b":")
            key, value = key.strip().lower(), value.strip()
            if key == name:
                allowed = allowed or hmac.compare_digest(value, self.secret)
                continue  # the service never sees the secret
            if key == b"connection":
                connection = value.lower()
                continue
            if key == b"upgrade":
                upgrade = True
            elif key == b"content-length":
                if length is not None or not value.isdigit():
                    self._refuse(client, _reply(400, "Bad Request", "Bad request"))
                    return
                length = int(value)
            elif key == b"transfer-encoding":
                chunked = True
            kept.append(line)

        if not allowed and not is_open(target, self.open_paths):
            self._count_refusal()
            self._refuse(client, _reply(403, "Forbidden", "Forbidden"))
            return

        upgrade = upgrade and b"upgrade" in connection
        kept.append(b"Connection: Upgrade" if upgrade else b"Connection: close")
        # How much of what follows the head belongs to this request. Without an upgrade or a body, nothing does:
        # a second request sent behind the first would otherwise ride along unchecked.
        limit = None if (upgrade or chunked) else (length or 0)

        try:
            upstream = socket.create_connection((self.host, self.port), timeout=10)
            if self.tls:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE  # a local service's certificate, as in the health check
                upstream = context.wrap_socket(upstream, server_hostname=self.host)
            upstream.settimeout(None)
        except OSError:
            self._refuse(client, _reply(502, "Bad Gateway", "The service is not answering"))
            return

        try:
            if limit is None:
                first, limit = rest, None
            else:
                first, limit = rest[:limit], limit - min(limit, len(rest))
            self._relay(client, upstream, lines[0] + b"\r\n" + b"\r\n".join(kept) + b"\r\n\r\n" + first, limit)
        finally:
            upstream.close()

    def _relay(self, client, upstream, to_upstream, limit):
        """
        Copy bytes both ways until the service has said everything. `limit` is how many more bytes from the
        sender belong to its request (None: no limit); what comes after them is read and dropped.

        One loop, not a thread per direction: a TLS connection can't be read and written by two threads at once.
        """
        client.setblocking(False)
        upstream.setblocking(False)
        to_upstream, to_client = bytearray(to_upstream), bytearray()
        client_done = upstream_done = told_upstream = False
        retry = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)
        while not (upstream_done and not to_client):
            if client_done and not to_upstream and not told_upstream:
                told_upstream = True  # the sender has finished or hung up: let the service know
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            readers = [sock for sock, done, queued in ((client, client_done, to_upstream),
                                                       (upstream, upstream_done, to_client))
                       if not done and len(queued) < BUFFER]
            writers = [sock for sock, queued in ((upstream, to_upstream), (client, to_client)) if queued]
            # Decrypted bytes waiting inside the TLS layer don't show up in select().
            waiting = self.tls and upstream in readers and upstream.pending() > 0
            readable, writable = _ready(readers, writers, 0 if waiting else 5)
            if waiting and upstream not in readable:
                readable.append(upstream)
            for sock in writable:
                queued = to_upstream if sock is upstream else to_client
                try:
                    sent = sock.send(bytes(queued[:262144]))
                except retry:
                    continue
                del queued[:sent]
            for sock in readable:
                try:
                    data = sock.recv(65536)
                except retry:
                    continue
                if sock is upstream:
                    upstream_done = not data
                    to_client += data
                elif not data:
                    client_done = True
                elif limit is None:
                    to_upstream += data
                else:
                    to_upstream += data[:limit]
                    limit -= min(limit, len(data))
