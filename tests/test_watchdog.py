import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from cfq_tunnel.watchdog import Settings, Watchdog, check_origin


class FakeProcess:
    def __init__(self, host, metrics=""):
        self.host = host
        self.metrics = metrics
        self.code = None
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


class Recorder:
    name = "recorder"

    def __init__(self, ok=True):
        self.urls = []
        self.standbys = []
        self.ok = ok

    def publish(self, url, standby_url=None):
        self.urls.append(url)
        self.standbys.append(standby_url)
        return self.ok


class StandbyRecorder(Recorder):
    uses_standby = True


MAIN, SPARE = "127.0.0.1:20242", "127.0.0.1:20243"


class Harness:
    """Drives a Watchdog with fake cloudflared processes, health and time."""

    def __init__(self, hosts, publisher=None, failures=3, more_publishers=(), standby=False, checks=1):
        self.hosts = list(hosts)
        self.processes = []
        self.health = {}
        self.origin_up = True
        self.now = 0.0
        self.publisher = publisher or Recorder()
        publishers = [self.publisher, *more_publishers]
        settings = Settings(origin="http://127.0.0.1:8000", failures=failures, interval=15,
                            startup_timeout=10, settle_timeout=10, settle_checks=checks,
                            standby_metrics=SPARE if standby else "")
        self.watchdog = Watchdog(settings, publishers, start=self.start, hostname=self.hostname,
                                 healthy=lambda host: self.health.get(host, True),
                                 origin_up=lambda: self.origin_up, sleep=self.sleep, clock=lambda: self.now)

    def start(self, metrics):
        process = FakeProcess(self.hosts.pop(0) if self.hosts else "", metrics)
        self.processes.append(process)
        return process

    def hostname(self, metrics):
        for process in reversed(self.processes):
            if process.metrics == metrics and process.code is None:
                return process.host
        return ""

    def steps(self, count):
        for _ in range(count):
            self.watchdog.step()

    def sleep(self, seconds):
        self.now += seconds


def test_publishes_the_first_address_once():
    h = Harness(["one.trycloudflare.com"])
    for _ in range(4):
        h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"]
    assert len(h.processes) == 1


def test_restarts_after_repeated_failures_and_publishes_the_new_address():
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"])
    h.watchdog.step()
    h.health["one.trycloudflare.com"] = False
    for _ in range(3):
        h.watchdog.step()
    assert h.processes[0].terminated
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com", "https://two.trycloudflare.com"]
    assert h.watchdog.restarts == 1


def test_a_single_failure_does_not_restart():
    h = Harness(["one.trycloudflare.com"])
    h.watchdog.step()
    h.health["one.trycloudflare.com"] = False
    h.watchdog.step()
    h.health["one.trycloudflare.com"] = True
    for _ in range(5):
        h.watchdog.step()
    assert len(h.processes) == 1 and h.watchdog.failures == 0


def test_a_crashed_cloudflared_is_replaced():
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"])
    h.watchdog.step()
    h.processes[0].code = 1
    h.watchdog.step()
    assert len(h.processes) == 2
    assert h.publisher.urls[-1] == "https://two.trycloudflare.com"


def test_no_address_means_try_again():
    h = Harness(["", "one.trycloudflare.com"])
    h.watchdog.step()
    assert h.processes[0].terminated and h.publisher.urls == []
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"]


def test_failed_publish_is_retried_on_the_next_pass():
    publisher = Recorder(ok=False)
    h = Harness(["one.trycloudflare.com"], publisher=publisher)
    h.watchdog.step()
    publisher.ok = True
    h.watchdog.step()
    h.watchdog.step()
    assert publisher.urls == ["https://one.trycloudflare.com"] * 2


def test_a_host_that_never_answers_is_not_published():
    h = Harness(["one.trycloudflare.com", "dead.trycloudflare.com", "two.trycloudflare.com"])
    h.health["dead.trycloudflare.com"] = False
    h.watchdog.step()
    h.processes[0].code = 1
    h.watchdog.step()
    assert h.processes[1].terminated
    assert h.publisher.urls == ["https://one.trycloudflare.com"]
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com", "https://two.trycloudflare.com"]


def test_a_slow_host_is_published_once_it_answers():
    h = Harness(["slow.trycloudflare.com"])
    h.watchdog._healthy = lambda host: h.now >= 6
    h.watchdog.step()
    assert h.publisher.urls == ["https://slow.trycloudflare.com"] and len(h.processes) == 1


def test_a_new_tunnel_waits_for_an_app_that_is_down():
    h = Harness(["one.trycloudflare.com"])
    h.watchdog._healthy = h.watchdog._origin_up = lambda *args: h.now >= 1000  # far beyond settle_timeout
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"] and len(h.processes) == 1


def test_cloudflared_dying_while_the_app_is_down_is_noticed():
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"])

    def die(host):
        h.processes[0].code = 1
        return False

    h.watchdog._healthy, h.origin_up = die, False
    h.watchdog.step()
    assert h.publisher.urls == [] and h.watchdog.process is None


def test_failed_launches_back_off_and_reset_after_success():
    h = Harness([])
    delays = []
    h.watchdog._launch = lambda: ""
    h.watchdog._sleep = delays.append
    for _ in range(8):
        h.watchdog.step()
    assert delays == [5, 10, 20, 40, 80, 160, 300, 300]
    del h.watchdog._launch
    h.hosts = ["one.trycloudflare.com"]
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"] and h.watchdog.failed_launches == 0


def test_the_tunnel_is_kept_while_the_app_is_down():
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"])
    h.watchdog.step()
    h.health["one.trycloudflare.com"] = False
    h.origin_up = False
    for _ in range(10):
        h.watchdog.step()
    assert len(h.processes) == 1 and not h.processes[0].terminated
    h.health["one.trycloudflare.com"] = h.origin_up = True
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"]


def test_a_dead_tunnel_is_replaced_once_the_app_is_back():
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"])
    h.watchdog.step()
    h.health["one.trycloudflare.com"] = h.origin_up = False
    for _ in range(5):
        h.watchdog.step()
    h.origin_up = True
    for _ in range(4):
        h.watchdog.step()
    assert h.publisher.urls[-1] == "https://two.trycloudflare.com"


@pytest.mark.parametrize("code, up", [(200, True), (302, True), (404, True), (500, False), (502, False)])
def test_check_origin(code, up, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")  # must not be used
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(code)
            self.send_header("Location", "http://127.0.0.1:9/")  # must not be followed
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert check_origin(f"http://127.0.0.1:{httpd.server_port}/", "/health") is up
        assert paths == ["/health"]
    finally:
        httpd.shutdown()


def test_check_origin_when_nothing_listens():
    assert check_origin("http://127.0.0.1:9", "/") is False


def test_only_the_failed_publisher_is_retried_even_when_names_match():
    broken, working = Recorder(ok=False), Recorder()
    h = Harness(["one.trycloudflare.com", "two.trycloudflare.com"], publisher=broken, more_publishers=[working])
    for _ in range(3):
        h.watchdog.step()
    assert len(broken.urls) == 3 and len(working.urls) == 1
    broken.ok = True
    h.watchdog.step()
    h.watchdog.step()
    assert len(broken.urls) == 4 and len(working.urls) == 1
    h.processes[0].code = 1
    h.watchdog.step()
    assert broken.urls[-1] == working.urls[-1] == "https://two.trycloudflare.com"


def test_stop_interrupts_the_wait_between_checks():
    process = FakeProcess("one.trycloudflare.com")
    watchdog = Watchdog(Settings(origin="http://x", interval=30), [], start=lambda metrics: process,
                        hostname=lambda metrics: process.host, healthy=lambda host: True)
    threading.Timer(0.3, watchdog.stop).start()
    started = time.monotonic()
    watchdog.run()
    assert time.monotonic() - started < 3
    assert process.terminated


def test_stopping_while_a_tunnel_settles_publishes_nothing():
    h = Harness(["one.trycloudflare.com"])

    def stop_and_fail(host):
        h.watchdog.stop()
        return False

    h.watchdog._healthy = stop_and_fail
    h.watchdog.run()
    assert h.publisher.urls == [] and h.processes[0].terminated


def test_a_hostname_that_takes_many_minutes_is_not_thrown_away(caplog):
    caplog.set_level("INFO")
    h = Harness(["slow.trycloudflare.com", "other.trycloudflare.com"])
    h.watchdog.settings.settle_timeout = Settings(origin="http://x").settle_timeout
    h.watchdog._healthy = lambda host: h.now >= 17 * 60
    h.watchdog.step()
    assert h.publisher.urls == ["https://slow.trycloudflare.com"] and len(h.processes) == 1
    assert caplog.text.count("can take several minutes") == 1


def test_a_new_address_must_answer_three_times_in_a_row():
    assert Settings(origin="http://x").settle_checks == 3
    h = Harness(["one.trycloudflare.com"], checks=3)
    h.watchdog.settings.settle_timeout = 100
    answers = [True, True, False, True, True, True]
    asked = []
    h.watchdog._healthy = lambda host: asked.append(h.now) or (answers.pop(0) if answers else True)
    h.watchdog.step()
    assert h.publisher.urls == ["https://one.trycloudflare.com"]
    assert asked[:6] == [0, 3, 6, 9, 12, 15]  # the miss at 6 s starts the count again


def test_a_publisher_that_raises_is_a_failed_publish_not_a_crash(caplog):
    class Broken(Recorder):
        name = "broken"

        def publish(self, url, *more):
            super().publish(url)
            raise ValueError("unknown url type")

    broken, working = Broken(), Recorder()
    h = Harness(["one.trycloudflare.com"], publisher=broken, more_publishers=[working])
    for _ in range(3):
        h.watchdog.step()
    assert len(h.processes) == 1 and not h.processes[0].terminated  # the tunnel was not thrown away
    assert len(broken.urls) == 3 and len(working.urls) == 1          # retried, like any failed publish
    assert "Publishing to broken failed" in caplog.text and "unknown url type" in caplog.text
