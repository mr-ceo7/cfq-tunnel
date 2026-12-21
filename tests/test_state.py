import json
import os

import pytest

from cfq_tunnel import cli, state
from cfq_tunnel.watchdog import Settings, Watchdog
from tests.test_standby import A, B, C, harness, url
from tests.test_watchdog import MAIN, SPARE, Harness


def with_state(h, tmp_path):
    h.watchdog.settings.state_file = str(tmp_path / "state" / "tunnel.json")
    return h.watchdog.settings.state_file


def test_default_path_is_per_user_and_per_metrics_address(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert state.default_path("127.0.0.1:20242") == str(tmp_path / "cfq-tunnel" / "127.0.0.1_20242.json")
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert state.default_path("[::1]:9") == str(tmp_path / ".local/state/cfq-tunnel/___1__9.json")


def test_the_active_tunnel_is_recorded_and_follows_a_switch(tmp_path):
    h = harness([A, B, C])
    path = with_state(h, tmp_path)
    h.watchdog.step()
    assert state.read(path) == {"url": url(A), "hostname": A, "metrics": MAIN, "standby_url": "",
                                "standby_metrics": SPARE, "pid": os.getpid()}
    assert os.stat(path).st_mode & 0o777 == 0o644
    h.watchdog.step()
    assert state.read(path)["standby_url"] == url(B)
    h.processes[0].code = 1
    h.watchdog.step()
    record = state.read(path)
    assert (record["url"], record["metrics"], record["standby_url"], record["standby_metrics"]) == (url(B), SPARE, "", MAIN)
    assert os.listdir(os.path.dirname(path)) == ["tunnel.json"]


def test_the_state_file_is_removed_on_exit(tmp_path):
    h = Harness([A])
    path = with_state(h, tmp_path)
    h.watchdog.step()
    assert os.path.exists(path)
    h.watchdog.stop()
    h.watchdog.run()
    assert not os.path.exists(path)


def test_a_run_that_never_published_leaves_another_runs_file_alone(tmp_path):
    path = tmp_path / "tunnel.json"
    path.write_text("{}")
    watchdog = Watchdog(Settings(origin="http://x", state_file=str(path)), [], start=lambda metrics: None)
    watchdog.stop()
    watchdog.run()
    assert path.exists()


def test_an_unwritable_state_file_does_not_stop_the_tunnel(tmp_path, caplog):
    h = Harness([A])
    blocker = tmp_path / "file"
    blocker.write_text("")
    h.watchdog.settings.state_file = str(blocker / "tunnel.json")
    h.steps(3)
    assert h.publisher.urls == [url(A)]
    assert caplog.text.count("Couldn't write the state file") == 1


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"url": 1}', '{"url": "u", "hostname": "h"}'])
def test_unusable_files_read_as_none(tmp_path, content):
    path = tmp_path / "s.json"
    path.write_text(content)
    assert state.read(str(path)) is None
    assert state.read(str(tmp_path / "missing.json")) is None


# -- status ---------------------------------------------------------------------------------

@pytest.fixture
def status(tmp_path, monkeypatch, capsys):
    hosts = {}
    monkeypatch.setattr(cli.cloudflared, "hostname", lambda metrics, timeout=3: hosts.get(metrics, ""))
    path = tmp_path / "tunnel.json"

    def run(*extra):
        with pytest.raises(SystemExit) as exc:
            cli.main(["status", "--metrics", MAIN, "--state-file", str(path), *extra])
        return exc.value.code, capsys.readouterr().out.strip()

    def record(**fields):
        path.write_text(json.dumps(fields))

    return run, record, hosts


def test_status_reports_the_active_tunnel_after_a_switch(status):
    run, record, hosts = status
    hosts.update({MAIN: C, SPARE: B})  # the original metrics address now belongs to the new standby
    record(url=url(B), hostname=B, metrics=SPARE, standby_url=url(C), standby_metrics=MAIN)
    assert run() == (0, url(B))
    assert run("--standby") == (0, url(C))


def test_status_ignores_a_stale_state_file(status):
    run, record, hosts = status
    record(url=url(A), hostname=A, metrics=MAIN, standby_url=url(B), standby_metrics=SPARE)
    assert run()[0] == 1  # nothing is running any more
    hosts[MAIN] = C       # a later run that recorded nothing
    assert run() == (0, url(C))
    assert run("--standby")[0] == 1


def test_status_without_a_state_file_asks_cloudflared(status):
    run, _, hosts = status
    hosts[MAIN] = A
    assert run() == (0, url(A))
    assert run("--standby")[0] == 1


def test_run_records_state_in_the_default_place(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    seen = []
    monkeypatch.setattr(cli.Watchdog, "run", lambda self: seen.append(self.settings.state_file))
    cli.main(["http", "3000", "--metrics", "127.0.0.1:9000"])
    cli.main(["http", "3000", "--state-file", "/x/y.json"])
    assert seen == [str(tmp_path / "cfq-tunnel" / "127.0.0.1_9000.json"), "/x/y.json"]
