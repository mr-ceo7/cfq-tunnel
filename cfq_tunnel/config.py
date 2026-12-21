"""
The config file for `cfq-tunnel up`: several tunnels, each taking the options of `cfq-tunnel run`.

    [defaults]            # applied to every tunnel unless it says otherwise
    standby = true

    [tunnels.api]
    port = 8000
    health_path = "/health"
"""

import hashlib
import os
import re
import sys

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
TOP_LEVEL = {"state_dir", "log_dir", "metrics_base", "ipv4", "defaults", "tunnels"}
PER_TUNNEL_ONLY = ("port", "url", "metrics", "standby_metrics")
CANDIDATES = ("cfq-tunnel.toml", "~/.config/cfq-tunnel/config.toml")


class ConfigError(ValueError):
    pass


def _toml():
    try:
        import tomllib
        return tomllib
    except ImportError:
        try:
            import tomli
            return tomli
        except ImportError:
            raise ConfigError("config files need Python 3.11 or newer (this is %d.%d), or the tomli package"
                              % sys.version_info[:2]) from None


def find(path=""):
    """The config file to use: the one named, else the first of CANDIDATES that exists."""
    if path:
        return os.path.abspath(os.path.expanduser(path))
    for candidate in CANDIDATES:
        candidate = os.path.abspath(os.path.expanduser(candidate))
        if os.path.exists(candidate):
            return candidate
    raise ConfigError("no config file: pass --config FILE, or create ./cfq-tunnel.toml "
                      "or ~/.config/cfq-tunnel/config.toml")


class Config:
    def __init__(self, path, tunnels, state_dir, log_dir, metrics_base, ipv4):
        self.path = path
        self.tunnels = tunnels          # name -> options (defaults merged in), in file order
        self.state_dir = state_dir
        self.log_dir = log_dir
        self.metrics_base = metrics_base
        self.ipv4 = ipv4

    def state_file(self, name):
        return os.path.join(self.state_dir, f"{name}.json")

    def log_file(self, name):
        return os.path.join(self.log_dir, f"{name}.log")

    @property
    def pid_file(self):
        return os.path.join(self.state_dir, "up.pid")

    def process_wide(self):
        """Settings that can't change while `up` runs."""
        return (self.state_dir, self.log_dir, self.metrics_base, self.ipv4)


def load(path, check=None):
    """
    Read and validate a config file. `check(options)` is called with each tunnel's merged options and
    raises ValueError for ones `cfq-tunnel run` wouldn't accept.
    """
    toml = _toml()
    try:
        with open(path, "rb") as handle:
            data = toml.load(handle)
    except OSError as exc:
        raise ConfigError(f"can't read {path}: {exc.strerror}") from None
    except toml.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None

    unknown = sorted(set(data) - TOP_LEVEL)
    if unknown:
        raise ConfigError(f"unknown top-level setting {unknown[0]!r}; tunnel options go under [defaults] "
                          "or [tunnels.<name>]")
    defaults = data.get("defaults", {})
    tunnels = data.get("tunnels", {})
    if not isinstance(defaults, dict) or not isinstance(tunnels, dict):
        raise ConfigError("[defaults] and [tunnels] must be tables")
    for key in PER_TUNNEL_ONLY:
        if key in defaults:
            raise ConfigError(f"{key!r} belongs to one tunnel, not to [defaults]")
    if not tunnels:
        raise ConfigError("no tunnels: add at least one [tunnels.<name>] table")

    merged, metrics, edge_items = {}, {}, {}
    for name, table in tunnels.items():
        if not NAME.match(name):
            raise ConfigError(f"tunnel name {name!r}: use letters, digits, '.', '_' and '-'")
        if not isinstance(table, dict):
            raise ConfigError(f"[tunnels.{name}] must be a table")
        options = {**defaults, **table}
        if check:
            try:
                check(options)
            except ValueError as exc:
                raise ConfigError(f"[tunnels.{name}] {exc}") from None
        for address in (options.get("metrics"), options.get("standby_metrics")):
            if address and metrics.setdefault(address, name) != name:
                raise ConfigError(f"[tunnels.{name}] metrics address {address} is also used by "
                                  f"[tunnels.{metrics[address]}]")
        if options.get("edge_config"):
            item = (options["edge_config"], options.get("edge_config_key", "api_origin"))
            if edge_items.setdefault(item, name) != name:
                raise ConfigError(f"[tunnels.{name}] writes the same Edge Config item as [tunnels.{edge_items[item]}]; "
                                  "give one of them its own edge_config_key")
        merged[name] = options

    for key, kind in (("state_dir", str), ("log_dir", str), ("metrics_base", int), ("ipv4", bool)):
        if key in data and (not isinstance(data[key], kind) or isinstance(data[key], bool) != (kind is bool)):
            raise ConfigError(f"{key} must be {'true or false' if kind is bool else 'a number' if kind is int else 'a path'}")
    path = os.path.realpath(path)
    # A relative directory is relative to the config file: `up`, `list`, `logs` and `reload` have to agree on
    # it wherever each of them is run from.
    here = os.path.dirname(path)
    home = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    # Per config file, so two configs with a tunnel of the same name don't share files.
    state_dir = os.path.expanduser(data.get("state_dir") or os.path.join(
        home, "cfq-tunnel", hashlib.sha1(path.encode()).hexdigest()[:12]))
    state_dir = os.path.normpath(os.path.join(here, state_dir))
    log_dir = os.path.expanduser(data.get("log_dir") or os.path.join(state_dir, "logs"))
    log_dir = os.path.normpath(os.path.join(here, log_dir))
    return Config(path, merged, state_dir, log_dir,
                  data.get("metrics_base", 20242), data.get("ipv4", False))
