import http.client
import shutil
import socket
import socketserver
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cfq_tunnel import cli, gate as gate_module
from cfq_tunnel.gate import Gate, is_open
from cfq_tunnel.watchdog import Settings, Watchdog

SECRET = "s3cret-s3cret-s3cret"
OK = {"X-Tunnel-Secret": SECRET}


class App(BaseHTTPRequestHandler):
    """The protected service: records what reaches it and echoes request bodies."""
    protocol_version = "HTTP/1.1"
    seen = []

    def _answer(self):
        if "chunked" in self.headers.get("Transfer-Encoding", ""):
            body = b""
            while True:
                size = int(self.rfile.readline().strip(), 16)
                body += self.rfile.read(size)
                self.rfile.readline()
                if size == 0:
                    break
        else:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        App.seen.append((self.command, self.path, dict(self.headers), len(body)))
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for part in (b"first\n", b"second\n"):
                self.wfile.write(part)
                self.wfile.flush()
                time.sleep(0.4)
            return
        payload = body or (b"x" * 3_000_000 if self.path == "/big" else b"hello from the app")
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def app():
    App.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), App)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def gated(app):
    gates = []

    def make(origin=app, **kwargs):
        made = Gate(origin, SECRET, **kwargs)
        made.start()
        gates.append(made)
        return made

    yield make
    for made in gates:
        made.stop()


def ask(gate, path="/", method="GET", headers=None, body=None):
    port = int(gate.url.rsplit(":", 1)[1])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, data


def raw(gate, payload, wait=1.0):
    port = int(gate.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        sock.settimeout(wait)
        data = b""
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
    return data


def test_requests_without_the_secret_never_reach_the_app(gated):
    gate = gated()
    assert ask(gate)[0] == 403
    assert ask(gate, headers={"X-Tunnel-Secret": "wrong-wrong-wrong-wrong"})[0] == 403
    assert ask(gate, headers={"X-Tunnel-Secret": SECRET[:-1]})[0] == 403
    assert ask(gate, "/api", "POST", body=b"x" * 200_000)[0] == 403  # answered even while a body is on its way
    assert App.seen == []


def test_requests_with_the_secret_pass_and_the_app_never_sees_it(gated):
    gate = gated()
    assert ask(gate, "/api/x?y=1", headers={**OK, "X-Other": "kept"}) == (200, b"hello from the app")
    method, path, headers, _ = App.seen[0]
    assert (method, path) == ("GET", "/api/x?y=1")
    assert headers.get("X-Other") == "kept" and "s3cret" not in str(headers)
    assert ask(gate, headers={"x-tunnel-secret": SECRET})[0] == 200  # header names are case-insensitive


def test_bodies_go_through_whole(gated):
    gate = gated()
    body = bytes(range(256)) * 20_000  # 5 MB
    status, data = ask(gate, "/upload", "POST", OK, body)
    assert status == 200 and data == body
    assert ask(gate, "/big", headers=OK)[1] == b"x" * 3_000_000

    def chunks():
        yield b"part one, "
        yield b"part two"

    assert ask(gate, "/upload", "POST", OK, chunks()) == (200, b"part one, part two")  # chunked request


def test_a_streamed_response_arrives_as_it_is_produced(gated):
    gate = gated()
    port = int(gate.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /stream HTTP/1.1\r\nHost: x\r\nX-Tunnel-Secret: " + SECRET.encode() + b"\r\n\r\n")
        started = time.monotonic()
        data = b""
        while b"first" not in data:
            data += sock.recv(65536)
        assert time.monotonic() - started < 0.35 and b"second" not in data  # not held back until the end


@pytest.mark.parametrize("target, expected", [
    ("/ws", True), ("/ws/", True), ("/ws/room/7?ticket=abc", True), ("/ws?x=/../admin", True),
    ("/public/a.css", True),
    ("/", False), ("/wsx", False), ("/admin", False), ("/api/ws", False), ("/WS", False),
    ("/ws/../admin", False), ("/ws/./x", False), ("/ws//x", False), ("/ws/%2e%2e/admin", False),
    ("/ws%2f..%2fadmin", False), ("/ws/%252e%252e/admin", False), ("/ws\\..\\admin", False),
    ("/ws/..;/admin", False), ("/ws;x=1", False), ("//ws", False), ("http://evil/ws", False), ("*", False), ("", False),
])
def test_what_counts_as_an_open_path(target, expected):
    assert is_open(target, ["/ws", "/public"]) is expected
    assert is_open(target, []) is False


def test_open_paths_need_no_secret_and_only_they_do(gated):
    gate = gated(open_paths=["/ws/", "/public"])
    assert ask(gate, "/ws/room?ticket=1")[0] == 200
    assert ask(gate, "/public/app.css")[0] == 200
    assert ask(gate, "/ws/../admin")[0] == 403
    assert ask(gate, "/ws/%2e%2e/admin")[0] == 403
    assert ask(gate, "/admin")[0] == 403
    assert [seen[1] for seen in App.seen] == ["/ws/room?ticket=1", "/public/app.css"]
    assert ask(gate, "/ws/room", headers={"X-Tunnel-Secret": "wrong-wrong-wrong-wrong"})[0] == 200
    assert "wrong" not in str(App.seen[-1][2])  # stripped there too


def test_a_second_request_hidden_behind_the_first_is_dropped(gated):
    gate = gated(open_paths=["/ws"])
    answer = raw(gate, b"GET /ws HTTP/1.1\r\nHost: x\r\n\r\nGET /admin HTTP/1.1\r\nHost: x\r\n\r\n")
    assert answer.count(b"HTTP/1.") == 1
    assert [seen[1] for seen in App.seen] == ["/ws"]
    # also when it hides behind a body
    answer = raw(gate, b"POST /ws HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\n\r\nabcGET /admin HTTP/1.1\r\nHost: x\r\n\r\n")
    assert [seen[1] for seen in App.seen] == ["/ws", "/ws"] and App.seen[-1][3] == 3


class Recorder(socketserver.BaseRequestHandler):
    """A service that keeps its connections open and ignores `Connection: close`: records every byte it gets."""
    received = []

    def handle(self):
        self.request.settimeout(0.6)
        data = b""
        try:
            while True:
                chunk = self.request.recv(65536)
                if not chunk:
                    break
                data += chunk
                if data.endswith(b"\r\n\r\n") or data.endswith(b"abc"):
                    self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        except socket.timeout:
            pass
        Recorder.received.append(data)


def test_nothing_past_the_request_reaches_even_a_service_that_would_read_it():
    Recorder.received = []
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Recorder)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gate = Gate(f"http://127.0.0.1:{server.server_address[1]}", SECRET, open_paths=["/ws"])
    gate.start()
    try:
        raw(gate, b"GET /ws HTTP/1.1\r\nHost: x\r\n\r\nGET /admin HTTP/1.1\r\nHost: x\r\n\r\n", wait=1.5)
        raw(gate, b"POST /ws HTTP/1.1\r\nHost: x\r\nContent-Length: 3\r\n\r\nabcGET /admin HTTP/1.1\r\n\r\n", wait=1.5)
        port = int(gate.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:  # sent later, in a second packet
            sock.sendall(b"GET /ws HTTP/1.1\r\nHost: x\r\n\r\n")
            assert sock.recv(65536).endswith(b"ok")
            sock.sendall(b"GET /admin HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(1.0)
        time.sleep(0.8)
    finally:
        gate.stop()
        server.shutdown()
        server.server_close()
    assert len(Recorder.received) == 3
    assert not any(b"/admin" in data for data in Recorder.received)
    assert Recorder.received[1].endswith(b"\r\n\r\nabc")


@pytest.mark.parametrize("payload", [
    b"GET / HTTP/1.1\r\nHost: x\r\nX-Tunnel-Secret:\r\n " + SECRET.encode() + b"\r\n\r\n",       # folded header
    b"GET /\r\n\r\n",                                                                              # no version
    b"PRI * HTTP/2.0\r\n\r\n",
    b"POST / HTTP/1.1\r\nX-Tunnel-Secret: " + SECRET.encode() + b"\r\nContent-Length: 1\r\nContent-Length: 9\r\n\r\nx",
    b"POST / HTTP/1.1\r\nX-Tunnel-Secret: " + SECRET.encode() + b"\r\nContent-Length: -1\r\n\r\n",
])
def test_malformed_requests_are_refused(gated, payload):
    assert raw(gated(), payload).startswith(b"HTTP/1.1 400 ")
    assert App.seen == []


def test_an_oversized_head_is_refused(gated):
    answer = raw(gated(), b"GET / HTTP/1.1\r\nX-Pad: " + b"a" * 100_000 + b"\r\n\r\n")
    assert answer.startswith(b"HTTP/1.1 431 ") and App.seen == []


class Echo(socketserver.BaseRequestHandler):
    """A WebSocket-like service: switches protocols, then echoes bytes back upper-cased."""
    heads = []

    def handle(self):
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.request.recv(65536)
        Echo.heads.append(data)
        self.request.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        while True:
            chunk = self.request.recv(65536)
            if not chunk:
                break
            self.request.sendall(chunk.upper())


def test_an_upgraded_connection_stays_open_in_both_directions():
    Echo.heads = []
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gate = Gate(f"http://127.0.0.1:{server.server_address[1]}", SECRET, open_paths=["/ws"])
    gate.start()
    try:
        port = int(gate.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: keep-alive, Upgrade\r\n\r\n")
            assert sock.recv(65536).startswith(b"HTTP/1.1 101 ")
            for word in (b"one", b"two", b"three"):
                sock.sendall(word)
                assert sock.recv(65536) == word.upper()
                time.sleep(0.05)
        assert b"Upgrade: websocket" in Echo.heads[0] and b"Connection: Upgrade" in Echo.heads[0]
    finally:
        gate.stop()
        server.shutdown()
        server.server_close()


def test_a_service_that_is_down_gives_502(gated):
    assert ask(gated(origin="http://127.0.0.1:9"), headers=OK)[0] == 502


def test_too_many_connections_are_turned_away(gated, monkeypatch):
    monkeypatch.setattr(gate_module, "MAX_CONNECTIONS", 1)
    gate = gated()
    port = int(gate.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as held:  # says nothing, holds the only slot
        time.sleep(0.2)
        assert ask(gate, headers=OK)[0] == 503
        held.close()
    time.sleep(0.2)
    assert ask(gate, headers=OK)[0] == 200


def test_stopping_closes_the_port(gated):
    gate = gated()
    port = int(gate.url.rsplit(":", 1)[1])
    gate.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl to make a certificate")
def test_an_https_service_with_a_local_certificate(tmp_path):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-keyout", str(tmp_path / "key.pem"), "-out", str(tmp_path / "cert.pem")],
                   check=True, capture_output=True)
    App.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), App)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gate = Gate(f"https://localhost:{server.server_port}", SECRET)
    gate.start()
    try:
        assert ask(gate, "/api", "POST", OK, b"over tls") == (200, b"over tls")
        assert ask(gate)[0] == 403
        body = bytes(range(256)) * 12_000  # 3 MB each way, through TLS
        for _ in range(3):
            assert ask(gate, "/upload", "POST", OK, body) == (200, body)
        assert ask(gate, "/big", headers=OK)[1] == b"x" * 3_000_000
    finally:
        gate.stop()
        server.shutdown()
        server.server_close()


def test_refusals_are_reported_but_not_one_line_each(gated, caplog):
    gate = gated()
    for _ in range(5):
        ask(gate)
    assert caplog.text.count("Refused") == 1 and "without the X-Tunnel-Secret header" in caplog.text


# -- wiring ---------------------------------------------------------------------------------

@pytest.mark.parametrize("secret, header, paths, message", [
    ("short", "X-Tunnel-Secret", [], "at least 16 characters"),
    (SECRET, "Bad Header", [], "not a usable header name"),
    (SECRET, "X-Tunnel-Secret", ["/"], "below the root"),
    (SECRET, "X-Tunnel-Secret", ["ws"], "below the root"),
])
def test_unusable_settings_are_refused(secret, header, paths, message):
    with pytest.raises(ValueError, match=message):
        Gate("http://127.0.0.1:1", secret, header, paths)


def settings_for(monkeypatch, *argv):
    seen = []
    monkeypatch.setattr(cli.Watchdog, "run", lambda self: seen.append(self.settings))
    cli.main(list(argv))
    return seen[0]


def test_protect_flags_build_a_gate(monkeypatch):
    assert settings_for(monkeypatch, "http", "3000").gate is None
    monkeypatch.setenv("CFQ_ORIGIN_SECRET", SECRET)
    monkeypatch.setenv("OTHER", "another-secret-value")
    gate = settings_for(monkeypatch, "http", "3000", "--protect", "--open-path", "/ws", "--open-path", "/hooks/").gate
    assert (gate.origin, gate.header, gate.open_paths, gate.headers) == \
        ("http://127.0.0.1:3000", "X-Tunnel-Secret", ["/ws", "/hooks"], {"X-Tunnel-Secret": SECRET})
    gate = settings_for(monkeypatch, "http", "3000", "--protect", "--secret-env", "OTHER", "--secret-header", "X-Key").gate
    assert gate.headers == {"X-Key": "another-secret-value"}


@pytest.mark.parametrize("argv, env, message", [
    (["--protect"], {}, "needs the secret in the environment variable CFQ_ORIGIN_SECRET"),
    (["--protect"], {"CFQ_ORIGIN_SECRET": "short"}, "at least 16 characters"),
    (["--open-path", "/ws"], {"CFQ_ORIGIN_SECRET": SECRET}, "only means something with --protect"),
])
def test_protect_mistakes_are_explained(monkeypatch, argv, env, message):
    monkeypatch.delenv("CFQ_ORIGIN_SECRET", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as exc:
        cli.main(["http", "3000", *argv])
    assert message in str(exc.value)


def test_protection_in_a_config_file(tmp_path, monkeypatch):
    from cfq_tunnel import config
    path = tmp_path / "c.toml"
    path.write_text('[tunnels.api]\nport = 8000\nprotect = true\nopen_path = ["/ws"]\n')
    monkeypatch.delenv("CFQ_ORIGIN_SECRET", raising=False)
    with pytest.raises(config.ConfigError, match=r"\[tunnels.api\] --protect needs the secret"):
        config.load(str(path), cli.config_check)
    monkeypatch.setenv("CFQ_ORIGIN_SECRET", SECRET)
    loaded = config.load(str(path), cli.config_check)
    settings, _ = cli.config_setup(loaded.tunnels["api"], "127.0.0.1:1", "/s")
    assert settings.gate.open_paths == ["/ws"] and settings.gate._server is None  # nothing listens until it runs


def test_the_watchdog_puts_the_gate_between_cloudflared_and_the_app(app, monkeypatch):
    started, checked = [], []
    monkeypatch.setattr("cfq_tunnel.cloudflared.start",
                        lambda binary, origin, metrics, extra: started.append(origin) or FakeProcess())
    monkeypatch.setattr("cfq_tunnel.watchdog.check",
                        lambda url, timeout=10, headers=None: checked.append(headers) or True)

    class FakeProcess:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            pass

    gate = Gate(app, SECRET)
    watchdog = Watchdog(Settings(origin=app, gate=gate, settle_checks=1), [],
                        hostname=lambda metrics: "a.trycloudflare.com", sleep=lambda seconds: watchdog.stop())
    watchdog.run()
    assert started and started[0].startswith("http://127.0.0.1:") and started[0] != app  # the gate, not the app
    assert checked[0] == {"X-Tunnel-Secret": SECRET}
    assert gate._server is None  # stopped with the watchdog


def test_hundreds_of_requests_in_flight_at_once(gated):
    """300 connections put descriptor numbers past 1023, where select() gives up, and past the usual limit of 1024."""
    count, release, in_flight = 300, threading.Event(), []

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self):
            in_flight.append(self.path)
            release.wait(30)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 512

    server = Server(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    gate = gated(f"http://127.0.0.1:{server.server_port}")
    port = int(gate.url.rsplit(":", 1)[1])
    socks = []
    try:
        for number in range(count):
            sock = socket.create_connection(("127.0.0.1", port), timeout=30)
            sock.sendall(f"GET /{number} HTTP/1.1\r\nHost: x\r\nX-Tunnel-Secret: {SECRET}\r\n\r\n".encode())
            socks.append(sock)
        deadline = time.monotonic() + 20
        while len(in_flight) < count and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(in_flight) == count  # every one of them reached the service, all at the same time
        release.set()
        answers = []
        for sock in socks:
            data = b""
            while b"ok" not in data:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
            answers.append(data.split(b"\r\n", 1)[0])
        assert [a for a in answers if b" 200 " not in a] == []
    finally:
        release.set()
        for sock in socks:
            sock.close()
        server.shutdown()
        server.server_close()
