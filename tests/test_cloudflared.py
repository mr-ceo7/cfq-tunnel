import socket

import pytest

from cfq_tunnel import cloudflared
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

        def publish(self, url):
            urls.append(url)
            return True

    watchdog = Watchdog(Settings(origin="http://x", metrics=busy_port, binary="/nonexistent"), [Publisher()],
                        hostname=lambda: "other.trycloudflare.com", healthy=lambda host: True,
                        sleep=lambda seconds: None)
    watchdog.step()
    assert urls == [] and watchdog.process is None
