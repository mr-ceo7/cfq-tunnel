import pytest

from cfq_tunnel import cli, config
from cfq_tunnel.publishers import File, Webhook


def write(tmp_path, text):
    path = tmp_path / "cfq-tunnel.toml"
    path.write_text(text)
    return str(path)


def load(tmp_path, text):
    return config.load(write(tmp_path, text), cli.config_check)


GOOD = '''
[defaults]
standby = true
interval = 20

[tunnels.api]
port = 8000
health_path = "/health"
write_file = ["/run/a", "/run/b"]
webhook = "https://example.com/hook"

[tunnels.web]
url = "localhost:3000"
standby = false
'''


def test_tunnels_inherit_defaults_and_keep_file_order(tmp_path):
    loaded = load(tmp_path, GOOD)
    assert list(loaded.tunnels) == ["api", "web"]
    assert loaded.tunnels["api"] == {"standby": True, "interval": 20, "port": 8000, "health_path": "/health",
                                     "write_file": ["/run/a", "/run/b"], "webhook": "https://example.com/hook"}
    assert loaded.tunnels["web"]["standby"] is False and loaded.tunnels["web"]["interval"] == 20


def test_options_mean_what_the_run_flags_mean(tmp_path):
    loaded = load(tmp_path, GOOD)
    settings, publishers = cli.config_setup(loaded.tunnels["api"], "127.0.0.1:30000", "/s/api.json")
    assert (settings.origin, settings.health_path, settings.interval) == ("http://127.0.0.1:8000", "/health", 20)
    assert (settings.metrics, settings.standby_metrics, settings.state_file) == \
        ("127.0.0.1:30000", "127.0.0.1:30001", "/s/api.json")
    assert [type(p) for p in publishers] == [Webhook, File, File]
    settings, _ = cli.config_setup(loaded.tunnels["web"], "127.0.0.1:30002", "/s/web.json")
    assert (settings.origin, settings.standby_metrics) == ("http://localhost:3000", "")


def test_a_tunnel_can_name_its_own_metrics_address(tmp_path):
    loaded = load(tmp_path, '[tunnels.a]\nport = 1\nmetrics = "127.0.0.1:7000"\nstandby = true\n')
    settings, _ = cli.config_setup(loaded.tunnels["a"], None, "/s/a.json")
    assert (settings.metrics, settings.standby_metrics) == ("127.0.0.1:7000", "127.0.0.1:7001")


def test_files_live_in_a_directory_per_config_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    one = load(tmp_path, "[tunnels.a]\nport = 1\n")
    (tmp_path / "other").mkdir()
    two = load(tmp_path / "other", "[tunnels.a]\nport = 1\n")
    assert one.state_dir != two.state_dir and one.state_dir.startswith(str(tmp_path / "state" / "cfq-tunnel"))
    assert one.state_file("a") == one.state_dir + "/a.json" and one.log_file("a") == one.state_dir + "/logs/a.log"
    assert one.pid_file == one.state_dir + "/up.pid"


def test_relative_directories_are_relative_to_the_config_file(tmp_path, monkeypatch):
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    project.mkdir(), elsewhere.mkdir()
    (project / "c.toml").write_text('state_dir = "state"\nlog_dir = "../logs"\n[tunnels.a]\nport = 1\n')
    seen = set()
    for cwd, path in ((project, "c.toml"), (elsewhere, "../project/c.toml"), (tmp_path, str(project / "c.toml"))):
        monkeypatch.chdir(cwd)
        loaded = config.load(path)
        seen.add((loaded.state_dir, loaded.log_dir))
    assert seen == {(str(project / "state"), str(tmp_path / "logs"))}
    three = load(tmp_path, 'state_dir = "/var/lib/cfq"\nlog_dir = "/var/log/cfq"\nmetrics_base = 9000\nipv4 = true\n'
                           "[tunnels.a]\nport = 1\n")
    assert three.process_wide() == ("/var/lib/cfq", "/var/log/cfq", 9000, True)


@pytest.mark.parametrize("text, message", [
    ("", "no tunnels"),
    ("[tunnels.a]\n", "[tunnels.a] needs either port or url"),
    ('[tunnels.a]\nport = 1\nurl = "http://x"\n', "needs either port or url"),
    ("[tunnels.a]\nport = 70000\n", "port must be a number from 1 to 65535"),
    ('[tunnels.a]\nport = "8000"\n', "port must be a number"),
    ("[tunnels.a]\nport = 1\nhealthpath = 1\n", "[tunnels.a] unknown setting 'healthpath'"),
    ("[tunnels.a]\nport = 1\nstandby = 1\n", "standby must be true or false"),
    ('[tunnels.a]\nport = 1\ninterval = "soon"\n', "interval"),
    ("[tunnels.a]\nport = 1\nfile_mode = 416\n", 'file_mode must be text, such as "0640"'),
    ("[tunnels.a]\nport = 1\nhealth_path = ['/a']\n", "health_path must be text or a number"),
    ('[tunnels.a]\nport = 1\nstate_file = "/x"\n', "set state_dir at the top of the file"),
    ("[tunnels.a]\nport = 1\nipv4 = true\n", "set ipv4 at the top of the file"),
    ("[defaults]\nport = 1\n[tunnels.a]\n", "'port' belongs to one tunnel"),
    ("interval = 5\n[tunnels.a]\nport = 1\n", "unknown top-level setting 'interval'"),
    ('[tunnels."my api"]\nport = 1\n', "tunnel name 'my api'"),
    ('[tunnels.a]\nport = 1\nmetrics = "127.0.0.1:5"\n[tunnels.b]\nport = 2\nmetrics = "127.0.0.1:5"\n', "also used by [tunnels.a]"),
    ('[tunnels.a]\nport = 1\nstandby_metrics = "127.0.0.1:20242"\n', "must differ"),
    ('metrics_base = "x"\n[tunnels.a]\nport = 1\n', "metrics_base must be a number"),
    ("ipv4 = 1\n[tunnels.a]\nport = 1\n", "ipv4 must be true or false"),
    ("[tunnels.a\nport = 1\n", "cfq-tunnel.toml"),
])
def test_mistakes_are_refused_with_their_place(tmp_path, text, message):
    with pytest.raises(config.ConfigError) as exc:
        load(tmp_path, text)
    assert message in str(exc.value)


def test_two_tunnels_may_not_write_the_same_edge_config_item(tmp_path, monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    both = '[defaults]\nedge_config = "ecfg_1"\n[tunnels.a]\nport = 1\n[tunnels.b]\nport = 2\n'
    with pytest.raises(config.ConfigError, match="same Edge Config item"):
        load(tmp_path, both)
    assert load(tmp_path, both + 'edge_config_key = "b_origin"\n')
    monkeypatch.delenv("VERCEL_TOKEN")
    with pytest.raises(config.ConfigError, match="needs a config id and a Vercel token"):
        load(tmp_path, '[tunnels.a]\nport = 1\nedge_config = "ecfg_1"\n')


def test_values_that_look_like_flags_stay_values(tmp_path):
    loaded = load(tmp_path, '[tunnels.a]\nport = 1\non_change = ["--version", "-h"]\n')
    _, publishers = cli.config_setup(loaded.tunnels["a"], "127.0.0.1:1", "/s")
    assert [p.command for p in publishers] == ["--version", "-h"]


def test_find(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with pytest.raises(config.ConfigError, match="no config file"):
        config.find()
    home = tmp_path / "home" / ".config" / "cfq-tunnel"
    home.mkdir(parents=True)
    (home / "config.toml").write_text("")
    assert config.find() == str(home / "config.toml")
    (tmp_path / "cfq-tunnel.toml").write_text("")
    assert config.find() == str(tmp_path / "cfq-tunnel.toml")
    assert config.find("x/y.toml") == str(tmp_path / "x" / "y.toml")


def test_a_missing_file_is_explained(tmp_path):
    with pytest.raises(config.ConfigError, match="can't read"):
        config.load(str(tmp_path / "nope.toml"))


def test_the_example_config_is_valid(monkeypatch):
    import os
    monkeypatch.setenv("VERCEL_TOKEN", "tok")
    monkeypatch.setenv("CFQ_ORIGIN_SECRET", "0123456789abcdef0123")
    example = os.path.join(os.path.dirname(__file__), "..", "examples", "cfq-tunnel.toml")
    loaded = config.load(example, cli.config_check)
    assert list(loaded.tunnels) == ["api", "admin"]
    assert loaded.tunnels["admin"]["standby"] is False and loaded.tunnels["api"]["standby"] is True
