import fcntl
import json
import os
import threading
import time

import pytest

from cfq_tunnel import cli, logs
from tests.test_standby import A, B, url


def collect(path, lines, follow=False, **kwargs):
    out = []
    logs.tail(str(path), lines, follow, out.append, **kwargs)
    return out


def test_tail_prints_the_last_lines(tmp_path):
    path = tmp_path / "a.log"
    path.write_text("".join(f"line {i}\n" for i in range(10)))
    assert collect(path, 3) == ["line 7\n", "line 8\n", "line 9\n"]
    assert collect(path, 50) == [f"line {i}\n" for i in range(10)]
    assert collect(path, 0) == []


def test_follow_prints_new_lines_and_survives_rotation(tmp_path):
    path = tmp_path / "a.log"
    path.write_text("old\n")
    out, going = [], [True]
    thread = threading.Thread(target=logs.tail, args=(str(path), 1, True, out.append),
                              kwargs={"keep_going": lambda: going[0], "poll": 0.01})
    thread.start()

    def seen(count):
        deadline = time.monotonic() + 5
        while len(out) < count:
            assert time.monotonic() < deadline, out
            time.sleep(0.01)

    seen(1)
    with open(path, "a") as handle:
        handle.write("new\n")
    seen(2)
    os.rename(path, tmp_path / "a.log.1")  # what the rotating handler does
    path.write_text("after rotation\n")
    seen(3)
    going[0] = False
    thread.join(5)
    assert out == ["old\n", "new\n", "after rotation\n"]


def test_file_handler_takes_only_its_tunnels_lines(tmp_path):
    import logging
    logger = logging.getLogger("cfq-tunnel.test-only")
    logger.setLevel(logging.INFO)
    handler = logs.file_handler(str(tmp_path / "logs" / "api.log"), "api")
    logger.addHandler(handler)
    try:
        for name in ("api", "web"):
            thread = threading.Thread(target=lambda: logger.info("from %s", logs.current_tunnel()),
                                      name=logs.thread_name(name))
            thread.start()
            thread.join()
        logger.info("from the manager")
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert [line.split(" INFO ")[1] for line in open(tmp_path / "logs" / "api.log")] == ["from api\n"]


# -- commands -------------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "cfq-tunnel.toml"
    path.write_text('[tunnels.api]\nport = 8000\nedge_config = "ecfg_1"\n\n[tunnels.web]\nurl = "localhost:3000"\n')
    from cfq_tunnel import config
    loaded = config.load(str(path))
    hosts = {}
    monkeypatch.setattr(cli.cloudflared, "hostname", lambda metrics, timeout=3: hosts.get(metrics, ""))

    def run(*argv):
        code = 0
        try:
            cli.main([argv[0], "--config", str(path), *argv[1:]])
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run, loaded, hosts


def test_list_shows_every_tunnel_without_needing_tokens(project, monkeypatch):
    run, loaded, hosts = project
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    os.makedirs(loaded.state_dir)
    with open(loaded.state_file("api"), "w") as handle:
        json.dump({"url": url(A), "hostname": A, "metrics": "127.0.0.1:20242", "standby_url": url(B)}, handle)
    hosts["127.0.0.1:20242"] = A
    code, out, _ = run("list")
    assert code == 0
    assert [line.split() for line in out.splitlines()] == [
        ["NAME", "ADDRESS", "STANDBY", "SERVICE"],
        ["api", url(A), url(B), "http://127.0.0.1:8000"],
        ["web", "not", "running", "-", "http://localhost:3000"]]
    assert run("list", "api") == (0, url(A) + "\n", "")
    code, out, err = run("list", "web")
    assert (code, out) == (1, "") and "web is not running" in err
    assert json.loads(run("list", "--json")[1])[0] == {"name": "api", "url": url(A), "standby_url": url(B),
                                                       "origin": "http://127.0.0.1:8000"}
    hosts.clear()  # the recorded tunnel is gone: its file is no longer believed
    assert "not running" in run("list")[1].splitlines()[1]
    assert "no tunnel named 'nope'" in str(run("list", "nope")[0])


def test_logs_command(project):
    run, loaded, _ = project
    assert "no log for api yet" in str(run("logs", "api")[0])
    os.makedirs(loaded.log_dir)
    with open(loaded.log_file("api"), "w") as handle:
        handle.write("".join(f"line {i}\n" for i in range(100)))
    assert run("logs", "api", "-n", "2") == (0, "line 98\nline 99\n", "")
    assert len(run("logs", "api")[1].splitlines()) == 50
    assert "no tunnel named 'nope'" in str(run("logs", "nope")[0])


def test_reload_command_checks_the_file_first(project, monkeypatch):
    run, loaded, _ = project
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    assert "needs a config id and a Vercel token" in str(run("reload")[0])  # refused before any signal
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    assert "isn't running" in str(run("reload")[0])
    sent = []
    os.makedirs(loaded.state_dir)
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    with open(loaded.pid_file, "w") as held:
        held.write("4242\n")
        held.flush()
        fcntl.flock(held, fcntl.LOCK_EX)  # as a running `up` holds it
        code, out, _ = run("reload")
        assert code == 0 and "pid 4242" in out and sent == [(4242, 1)]
    # Once nobody holds the file, its number is not to be trusted.
    assert "isn't running" in str(run("reload")[0]) and sent == [(4242, 1)]


def test_up_refuses_a_bad_file_and_a_second_copy(project, monkeypatch):
    run, loaded, _ = project
    monkeypatch.delenv("VERCEL_TOKEN", raising=False)
    assert "[tunnels.api] Edge Config publishing needs" in str(run("up")[0])
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    os.makedirs(loaded.state_dir)
    with open(loaded.pid_file, "w") as held:
        held.write("4242\n")
        held.flush()
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "already running for" in str(run("up")[0])


def test_systemd_unit_for_a_config_file(project, monkeypatch):
    run, loaded, _ = project
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    code, out, _ = run("systemd")
    assert code == 0 and f"cfq-tunnel up --config {loaded.path}\n" in out
    assert "ExecReload=/bin/kill -HUP $MAINPID\n" in out
    cli.main(["systemd", "--", "http", "3000"])  # the single-tunnel form has no reload line


def test_no_config_file_is_explained(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SystemExit) as exc:
        cli.main(["list"])
    assert "no config file" in str(exc.value)
