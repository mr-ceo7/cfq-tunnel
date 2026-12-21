import socket
import time

import pytest

from cfq_tunnel import cli, cloudflared
from cfq_tunnel.watchdog import Settings, Watchdog


@pytest.fixture
def busy_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield f"127.0.0.1:{listener.getsockname()[1]}"


def test_start_refuses_a_metrics_port_in_use(busy_port):
    with pytest.raises(cloudflared.PortInUse, match="--metrics"):
        cloudflared.start("/nonexistent", "http://x", busy_port)


def test_another_tunnels_hostname_is_never_published(busy_port):
    urls = []

    class Publisher:
        name = "recorder"

        def publish(self, url, standby_url=None):
            urls.append(url)
            return True

    watchdog = Watchdog(Settings(origin="http://x", metrics=busy_port, binary="/nonexistent"), [Publisher()],
                        hostname=lambda metrics: "other.trycloudflare.com", healthy=lambda host: True,
                        sleep=lambda seconds: None)
    watchdog.step()
    assert urls == [] and watchdog.process is None


def script(tmp_path, body):
    path = tmp_path / "cloudflared"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def test_a_missing_binary_is_explained():
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "--url", "http://x", "--cloudflared", "/nonexistent", "--metrics", "127.0.0.1:9"])
    assert "can't run cloudflared (/nonexistent)" in str(exc.value) and "--cloudflared PATH" in str(exc.value)


def test_cloudflareds_last_words_are_logged(tmp_path, caplog):
    binary = script(tmp_path, "for i in 1 2 3 4 5 6; do echo line $i >&2; done; echo failed to dial the edge >&2; exit 1\n")
    watchdog = Watchdog(Settings(origin="http://x", metrics="127.0.0.1:9", binary=binary), [],
                        sleep=lambda seconds: time.sleep(0.01))
    watchdog.step()
    assert "cloudflared: failed to dial the edge" in caplog.text
    assert "line 6" in caplog.text and "line 1" not in caplog.text


def test_heavy_output_does_not_block_cloudflared(tmp_path):
    process = cloudflared.start(script(tmp_path, "yes 0123456789 | head -n 50000 >&2\n"), "http://x", "127.0.0.1:9")
    assert process.wait(20) == 0
    assert cloudflared.recent_output(process) == ["0123456789"] * 5


RATE_LIMIT_OUTPUT = ("echo 'INF Requesting new quick Tunnel on trycloudflare.com...' >&2; "
                     "echo 'quick tunnel provisioning failed with status 429' >&2; exit 1\n")


def test_a_rate_limit_is_named_and_waited_out(tmp_path, caplog):
    caplog.set_level("INFO")
    delays = []
    watchdog = Watchdog(Settings(origin="http://x", metrics="127.0.0.1:9", binary=script(tmp_path, RATE_LIMIT_OUTPUT)),
                        [], sleep=lambda seconds: delays.append(seconds) or time.sleep(0.01))
    watchdog.step()
    assert "refusing new quick tunnels" in caplog.text and "reported no address" not in caplog.text
    assert delays[-1] == 300  # straight to the longest wait, not 5 s
    assert "provisioning failed" not in caplog.text  # said once, plainly


def test_other_failures_are_not_taken_for_a_rate_limit(tmp_path):
    process = cloudflared.start(script(tmp_path, "echo 'ERR failed to dial edge: port 4290 timeout 1429ms' >&2; exit 1\n"),
                                "http://x", "127.0.0.1:9")
    process.wait(10)
    assert not cloudflared.rate_limited(process)
    process = cloudflared.start(script(tmp_path, "echo 'error: 429 Too Many Requests' >&2; exit 1\n"), "http://x", "127.0.0.1:9")
    process.wait(10)
    assert cloudflared.rate_limited(process)
