import logging
import os
import signal
import threading
import time

import pytest

from cfq_tunnel import cli, cloudflared, logs
from cfq_tunnel.manager import AlreadyRunning, Manager, signal_reload


class FakeWatchdog:
    """Runs until stopped, like the real one, and remembers what it was given."""

    made = []
    fail_next = []  # exceptions to raise from run(), one per new watchdog

    def __init__(self, settings, publishers):
        self.settings, self.publishers = settings, publishers
        self.stopped = threading.Event()
        self.ran = False
        self.failure = FakeWatchdog.fail_next.pop(0) if FakeWatchdog.fail_next else None
        FakeWatchdog.made.append(self)

    def run(self):
        self.ran = True
        logging.getLogger("cfq-tunnel").info("watching %s", self.settings.origin)
        if self.failure:
            raise self.failure
        self.stopped.wait()

    def stop(self, *_):
        self.stopped.set()


@pytest.fixture
def up(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    FakeWatchdog.made, FakeWatchdog.fail_next = [], []
    path = tmp_path / "cfq-tunnel.toml"
    managers = []

    def start(text, busy=(), settled=True, **kwargs):
        path.write_text(text)
        manager = Manager(str(path), cli.config_check, cli.config_setup, watchdog=FakeWatchdog,
                          port_in_use=lambda address: address in busy, **kwargs)
        thread = threading.Thread(target=manager.run, daemon=True)
        thread.start()
        managers.append((manager, thread))
        if settled:
            wait(lambda: len(manager.tunnels) == len(manager.config.tunnels) and all(running(manager).values()))
        return manager

    start.path = path
    yield start
    for manager, thread in managers:
        manager.stop()
        thread.join(5)
        assert not thread.is_alive()


def wait(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def running(manager):
    return {name: bool(t.watchdog and t.watchdog.ran) for name, t in manager.tunnels.items()}


def reload(manager, text):
    open(manager.path, "w").write(text)
    manager.request_reload()
    wait(lambda: not manager.reload_requested)
    time.sleep(0.3)  # reload() itself runs on the manager's loop
    wait(lambda: all(running(manager).values()))


TWO = "[tunnels.api]\nport = 8000\n\n[tunnels.web]\nport = 3000\nstandby = true\n"


def test_each_tunnel_gets_a_watchdog_its_own_ports_and_state_file(up):
    manager = up(TWO)
    by_origin = {w.settings.origin: w.settings for w in FakeWatchdog.made}
    api, web = by_origin["http://127.0.0.1:8000"], by_origin["http://127.0.0.1:3000"]
    assert (api.metrics, api.standby_metrics) == ("127.0.0.1:20242", "")
    assert (web.metrics, web.standby_metrics) == ("127.0.0.1:20244", "127.0.0.1:20245")  # a pair each, used or not
    assert api.state_file == manager.config.state_file("api") != web.state_file


def test_ports_already_in_use_are_skipped(up):
    up(TWO, busy={"127.0.0.1:20242", "127.0.0.1:20245"})
    assert sorted(w.settings.metrics for w in FakeWatchdog.made) == ["127.0.0.1:20246", "127.0.0.1:20248"]


def test_reload_restarts_only_what_changed(up):
    manager = up(TWO)
    api, web = (next(w for w in FakeWatchdog.made if w.settings.origin.endswith(port)) for port in ("8000", "3000"))
    reload(manager, TWO.replace("port = 3000", "port = 3001") + "\n[tunnels.docs]\nport = 4000\n")
    assert not api.stopped.is_set()                      # untouched: keeps its address
    assert manager.tunnels["api"].watchdog is api
    assert web.stopped.is_set()                          # changed: replaced
    assert manager.tunnels["web"].watchdog.settings.origin == "http://127.0.0.1:3001"
    assert manager.tunnels["docs"].watchdog.settings.metrics == "127.0.0.1:20246"
    reload(manager, "[tunnels.api]\nport = 8000\n")
    assert list(manager.tunnels) == ["api"] and manager.tunnels["api"].watchdog is api
    assert all(w.stopped.is_set() for w in FakeWatchdog.made if w is not api)


def test_adding_a_tunnel_above_the_others_moves_nothing(up):
    manager = up(TWO)
    before = {name: t.watchdog for name, t in manager.tunnels.items()}
    reload(manager, "[tunnels.first]\nport = 1\n\n" + TWO)
    assert all(manager.tunnels[name].watchdog is watchdog for name, watchdog in before.items())
    assert manager.tunnels["first"].watchdog.settings.metrics == "127.0.0.1:20246"


def test_a_default_change_restarts_the_tunnels_it_reaches(up):
    manager = up("[defaults]\ninterval = 15\n" + TWO.replace("port = 3000", "port = 3000\ninterval = 5"))
    before = {name: t.watchdog for name, t in manager.tunnels.items()}
    reload(manager, "[defaults]\ninterval = 30\n" + TWO.replace("port = 3000", "port = 3000\ninterval = 5"))
    assert manager.tunnels["web"].watchdog is before["web"]       # sets its own interval
    assert manager.tunnels["api"].watchdog.settings.interval == 30


def test_a_broken_file_changes_nothing_on_reload(up, caplog):
    manager = up(TWO)
    before = {name: t.watchdog for name, t in manager.tunnels.items()}
    reload(manager, "[tunnels.api]\nport = 8000\nnonsense = 1\n")
    assert "Reload failed, nothing was changed: [tunnels.api] unknown setting 'nonsense'" in caplog.text
    assert {name: t.watchdog for name, t in manager.tunnels.items()} == before
    assert not any(w.stopped.is_set() for w in FakeWatchdog.made)


def test_one_tunnels_failure_stays_with_that_tunnel(up, caplog):
    FakeWatchdog.fail_next = [RuntimeError("boom")]
    manager = up(TWO, retry_delay=0.05)
    wait(lambda: len(FakeWatchdog.made) == 3)
    wait(lambda: all(running(manager).values()))
    assert "This tunnel's watchdog failed; starting it again" in caplog.text and "boom" in caplog.text
    assert sum(1 for w in FakeWatchdog.made if not w.failure and not w.stopped.is_set()) == 2


def test_a_missing_cloudflared_is_retried_without_a_traceback(up, caplog):
    FakeWatchdog.fail_next = [cloudflared.CannotRun("can't run cloudflared (/nope)")]
    manager = up("[tunnels.api]\nport = 8000\n", settled=False)
    wait(lambda: "can't run cloudflared (/nope)" in caplog.text)
    assert "Traceback" not in caplog.text
    manager.tunnels["api"].wake.set()  # instead of waiting out the minute
    wait(lambda: len(FakeWatchdog.made) == 2)


def test_stopping_stops_every_tunnel_and_removes_the_pid_file(up):
    manager = up(TWO)
    pid_file = manager.config.pid_file
    assert open(pid_file).read().strip() == str(os.getpid())
    manager.stop()
    wait(lambda: all(w.stopped.is_set() for w in FakeWatchdog.made))
    wait(lambda: not os.path.exists(pid_file))


def test_a_second_up_for_the_same_file_is_refused(up, tmp_path):
    manager = up(TWO)
    second = Manager(manager.path, cli.config_check, cli.config_setup, watchdog=FakeWatchdog,
                     port_in_use=lambda address: False)
    with pytest.raises(AlreadyRunning, match=f"already running .* \\(pid {os.getpid()}\\)"):
        second.run()
    assert open(manager.config.pid_file).read().strip() == str(os.getpid())  # the first one's file is untouched


def test_a_stale_pid_file_does_not_block_a_start(up, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    up.path.write_text(TWO)
    from cfq_tunnel import config
    pid_file = config.load(str(up.path)).pid_file
    os.makedirs(os.path.dirname(pid_file))
    open(pid_file, "w").write(f"{os.getppid()}\n")  # left by a crash; the number now belongs to a live program
    manager = up(TWO)
    assert open(manager.config.pid_file).read().strip() == str(os.getpid())


def test_reload_never_signals_the_number_in_a_pid_file_nobody_holds(up, monkeypatch):
    from cfq_tunnel import config
    up.path.write_text(TWO)
    loaded = config.load(str(up.path))
    os.makedirs(os.path.dirname(loaded.pid_file), exist_ok=True)
    open(loaded.pid_file, "w").write(f"{os.getppid()}\n")  # a live program that is not cfq-tunnel
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    with pytest.raises(LookupError, match="isn't running"):
        signal_reload(loaded)
    assert sent == []


def test_each_tunnel_logs_to_its_own_file_and_is_named_on_the_console(up):
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append((record.tunnel, record.getMessage()))

    capture = Capture()
    capture.addFilter(logs.Label())
    logger = logging.getLogger("cfq-tunnel")
    logger.addHandler(capture)
    logger.setLevel(logging.INFO)
    try:
        manager = up(TWO)
        wait(lambda: len([r for r in records if r[1].startswith("watching")]) == 2)
    finally:
        logger.removeHandler(capture)
    assert ("api", "watching http://127.0.0.1:8000") in records and ("web", "watching http://127.0.0.1:3000") in records
    assert any(tunnel == "up" and message.startswith("Running 2 tunnels") for tunnel, message in records)
    api_log = open(manager.config.log_file("api")).read()
    assert "watching http://127.0.0.1:8000" in api_log and "3000" not in api_log


def test_signal_reload_reaches_the_running_process(up, monkeypatch):
    manager = up(TWO)
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    assert signal_reload(manager.config) == os.getpid()
    assert sent == [(os.getpid(), signal.SIGHUP)]
    monkeypatch.undo()
    os.remove(manager.config.pid_file)
    with pytest.raises(LookupError, match="isn't running"):
        signal_reload(manager.config)
    manager._claimed_pid_file = False
