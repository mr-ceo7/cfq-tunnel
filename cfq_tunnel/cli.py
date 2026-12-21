"""Command line: run one tunnel or a config file of them, show addresses and logs, or print a systemd unit."""

import argparse
import json
import logging
import os
import shlex
import signal
import sys

from cfq_tunnel import __version__, cloudflared, config as config_file, logs, state
from cfq_tunnel.gate import Gate
from cfq_tunnel.manager import AlreadyRunning, Manager, signal_reload
from cfq_tunnel.publishers import Command, EdgeConfig, File, Webhook
from cfq_tunnel.watchdog import Settings, Watchdog, force_ipv4

DEFAULT_METRICS = "127.0.0.1:20242"


def normalize_target_url(target: str) -> str:
    """Normalizes a port number or raw host into a valid http(s) URL."""
    target = target.strip()
    if target.isdigit():
        return f"http://127.0.0.1:{target}"
    if not target.startswith(("http://", "https://")):
        return f"http://{target}"
    return target


def file_mode(text):
    """An octal permission such as 0644 or 640."""
    try:
        mode = int(text, 8)
    except ValueError:
        mode = -1
    if not 0 <= mode <= 0o777:
        raise argparse.ArgumentTypeError(f"{text!r} is not an octal mode such as 0644")
    return mode


def standby_metrics(args):
    """The standby tunnel's metrics address, "" when --standby wasn't asked for."""
    if not (args.standby or args.standby_metrics):
        return ""
    address = args.standby_metrics
    if not address:
        host, _, port = args.metrics.rpartition(":")
        try:
            address = f"{host}:{int(port) + 1}"
        except ValueError:
            raise ValueError(f"--metrics {args.metrics!r} has no port number") from None
    if address == args.metrics:
        raise ValueError("--standby-metrics must differ from --metrics: each tunnel needs its own")
    return address


def _env(name):
    return os.environ.get(name, "") if name else ""


def build_publishers(args):
    publishers = []
    if args.edge_config:
        publishers.append(EdgeConfig(args.edge_config, _env(args.vercel_token_env), key=args.edge_config_key,
                                     team_id=args.vercel_team or _env("VERCEL_TEAM_ID"),
                                     standby_key=args.edge_config_standby_key))
    for endpoint in args.webhook or []:
        publishers.append(Webhook(endpoint, _env(args.webhook_token_env)))
    for path in args.write_file or []:
        publishers.append(File(path, args.file_mode))
    for command in args.on_change or []:
        publishers.append(Command(command))
    return publishers


def add_run_arguments(parser, url_required=True):
    if url_required:
        parser.add_argument("--url", required=True, help="origin the tunnel serves, e.g. http://127.0.0.1:8000")
    else:
        parser.add_argument("port_or_url", nargs="?", default="",
                            help="port or URL the tunnel serves (e.g. 3000, http://127.0.0.1:3000)")
        parser.add_argument("--url", default="", help="origin the tunnel serves (optional when port_or_url is given)")

    parser.add_argument("--health-path", default="/", help="path checked through the tunnel (default: /)")
    parser.add_argument("--interval", type=float, default=15, help="seconds between health checks (default: 15)")
    parser.add_argument("--failures", type=int, default=3, help="failed checks before a fresh tunnel (default: 3)")
    parser.add_argument("--settle-timeout", type=float, default=1800, metavar="SECONDS",
                        help="how long a new address may take to answer before trying another tunnel (default: 1800)")
    parser.add_argument("--metrics", default=DEFAULT_METRICS,
                        help=f"cloudflared metrics address; unique per tunnel (default: {DEFAULT_METRICS})")
    parser.add_argument("--standby", action="store_true",
                        help="keep a second tunnel running and switch to it when the active one dies")
    parser.add_argument("--standby-metrics", default="", metavar="HOST:PORT",
                        help="metrics address of the standby tunnel (default: the --metrics port plus one)")
    parser.add_argument("--state-file", default="", metavar="PATH",
                        help="where the active address is recorded for `status` "
                             "(default: ~/.local/state/cfq-tunnel/<metrics address>.json)")
    parser.add_argument("--cloudflared", default="", help="path to cloudflared (default: from PATH)")
    parser.add_argument("--ipv4", action="store_true", help="resolve over IPv4 only for health checks")
    guard = parser.add_argument_group("origin protection")
    guard.add_argument("--protect", action="store_true",
                       help="only pass requests that carry the shared secret in a header")
    guard.add_argument("--secret-env", default="CFQ_ORIGIN_SECRET", metavar="NAME",
                       help="environment variable holding the secret (default: CFQ_ORIGIN_SECRET)")
    guard.add_argument("--secret-header", default="X-Tunnel-Secret", metavar="NAME",
                       help="header that has to carry it (default: X-Tunnel-Secret)")
    guard.add_argument("--open-path", action="append", metavar="PATH",
                       help="path that needs no secret, with everything under it, e.g. /ws (repeatable)")
    pub = parser.add_argument_group("publishing a new address")
    pub.add_argument("--edge-config", metavar="ID", help="Vercel Edge Config id (ecfg_...) to upsert the URL into")
    pub.add_argument("--edge-config-key", default="api_origin", help="Edge Config item key (default: api_origin)")
    pub.add_argument("--edge-config-standby-key", default="", metavar="KEY",
                     help="Edge Config item key for the standby address (default: the item key plus _standby)")
    pub.add_argument("--vercel-team", default="", help="Vercel team id, if the Edge Config belongs to a team")
    pub.add_argument("--vercel-token-env", default="VERCEL_TOKEN",
                     help="environment variable holding the Vercel token (default: VERCEL_TOKEN)")
    pub.add_argument("--webhook", action="append", metavar="URL", help='POST {"url", "hostname"} here (repeatable)')
    pub.add_argument("--webhook-token-env", default="CFQ_WEBHOOK_TOKEN",
                     help="environment variable with a bearer token for webhooks (default: CFQ_WEBHOOK_TOKEN)")
    pub.add_argument("--write-file", action="append", metavar="PATH", help="write the URL to this file (repeatable)")
    pub.add_argument("--file-mode", type=file_mode, default=0o644, metavar="MODE",
                     help="permissions of the files written by --write-file (default: 0644)")
    pub.add_argument("--on-change", action="append", metavar="CMD",
                     help="shell command run with $CFQ_URL / $CFQ_HOSTNAME / {url} (repeatable)")


def tunnel_setup(args, origin):
    """(settings, publishers) for parsed run options; ValueError when they don't add up."""
    publishers = build_publishers(args)
    gate = None
    if args.protect:
        secret = _env(args.secret_env)
        if not secret:
            raise ValueError(f"--protect needs the secret in the environment variable {args.secret_env}")
        gate = Gate(origin, secret, args.secret_header, args.open_path or ())
    elif args.open_path:
        raise ValueError("--open-path only means something with --protect")
    settings = Settings(origin=origin, gate=gate, health_path=args.health_path, interval=args.interval,
                        failures=args.failures, metrics=args.metrics, binary=args.cloudflared,
                        standby_metrics=standby_metrics(args),
                        state_file=args.state_file or state.default_path(args.metrics),
                        settle_timeout=args.settle_timeout)
    return settings, publishers


# -- config files ---------------------------------------------------------------------------

class _OptionsParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


NOT_PER_TUNNEL = {"state_file": "set state_dir at the top of the file", "ipv4": "set ipv4 at the top of the file"}


def options_to_args(options):
    """
    A tunnel's options from a config file, parsed as the `run` options they are named after
    (health_path = "/x" is --health-path /x), so both accept exactly the same things.
    """
    parser = _OptionsParser(add_help=False)
    add_run_arguments(parser)
    actions = {action.dest: action for action in parser._actions}
    options = dict(options)
    port, url = options.pop("port", None), options.pop("url", None)
    if (port is None) == (url is None):
        raise ValueError("needs either port or url")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError(f"port must be a number from 1 to 65535, not {port!r}")
        url = str(port)
    elif not isinstance(url, str) or not url:
        raise ValueError("url must be text")
    origin = normalize_target_url(url)
    argv = [f"--url={origin}"]
    for key, value in options.items():
        dest = key.replace("-", "_")
        if dest in NOT_PER_TUNNEL:
            raise ValueError(f"{key} can't be set per tunnel: {NOT_PER_TUNNEL[dest]}")
        action = actions.get(dest)
        if action is None:
            raise ValueError(f"unknown setting {key!r}")
        flag = action.option_strings[0]
        if isinstance(action, argparse._StoreTrueAction):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            if value:
                argv.append(flag)
            continue
        repeatable = isinstance(action, argparse._AppendAction)
        for item in value if repeatable and isinstance(value, list) else [value]:
            if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                raise ValueError(f"{key} must be text or a number" + (", or a list of them" if repeatable else ""))
            if dest == "file_mode" and not isinstance(item, str):
                raise ValueError('file_mode must be text, such as "0640"')
            argv.append(f"{flag}={item}")
    args = parser.parse_args(argv)
    args.url = origin
    return args


def config_check(options):
    args = options_to_args(options)
    tunnel_setup(args, args.url)


def config_setup(options, metrics, state_file):
    """What the manager needs to run one tunnel. `metrics` is the address it picked, None if the file names one."""
    args = options_to_args(options)
    if metrics:
        args.metrics = metrics
    args.state_file = state_file
    return tunnel_setup(args, args.url)


def load_config(args, check=config_check):
    try:
        return config_file.load(config_file.find(args.config), check)
    except config_file.ConfigError as exc:
        sys.exit(f"cfq-tunnel: {exc}")


def cmd_up(args):
    try:
        manager = Manager(config_file.find(args.config), config_check, config_setup)
    except config_file.ConfigError as exc:
        sys.exit(f"cfq-tunnel: {exc}")
    if manager.config.ipv4:
        force_ipv4()
    signal.signal(signal.SIGTERM, manager.stop)
    signal.signal(signal.SIGINT, manager.stop)
    signal.signal(signal.SIGHUP, manager.request_reload)
    try:
        manager.run()
    except AlreadyRunning as exc:
        sys.exit(f"cfq-tunnel: {exc}")


def cmd_reload(args):
    config = load_config(args)  # a file with mistakes is refused here, where the mistake can be read
    try:
        pid = signal_reload(config)
    except LookupError as exc:
        sys.exit(f"cfq-tunnel: {exc}")
    print(f"Asked cfq-tunnel up (pid {pid}) to reload {config.path}. Its log says what changed.")


def cmd_list(args):
    config = load_config(args, check=None)  # reading addresses needs no tokens
    if args.name and args.name not in config.tunnels:
        sys.exit(f"cfq-tunnel: no tunnel named {args.name!r} in {config.path} (there: {', '.join(config.tunnels)})")
    rows = []
    for name, options in config.tunnels.items():
        url, standby_url = recorded_addresses(config.state_file(name))
        origin = normalize_target_url(str(options.get("port") or options.get("url") or ""))
        rows.append({"name": name, "url": url, "standby_url": standby_url, "origin": origin})
    if args.name:
        url = next(row["url"] for row in rows if row["name"] == args.name)
        if not url:
            print(f"{args.name} is not running", file=sys.stderr)
            return 1
        print(url)
        return 0
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    table = [("NAME", "ADDRESS", "STANDBY", "SERVICE")]
    table += [(row["name"], row["url"] or "not running", row["standby_url"] or "-", row["origin"]) for row in rows]
    widths = [max(len(line[column]) for line in table) for column in range(4)]
    for line in table:
        print("  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())
    return 0


def cmd_logs(args):
    config = load_config(args, check=None)
    if args.name not in config.tunnels:
        sys.exit(f"cfq-tunnel: no tunnel named {args.name!r} in {config.path} (there: {', '.join(config.tunnels)})")
    path = config.log_file(args.name)
    if not os.path.exists(path):
        sys.exit(f"cfq-tunnel: no log for {args.name} yet at {path}; has cfq-tunnel up been run?")

    def write(line):
        sys.stdout.write(line)
        sys.stdout.flush()

    try:
        logs.tail(path, args.lines, args.follow, write)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_run(args):
    # Resolve target URL from either positional port_or_url or --url
    origin_url = getattr(args, "url", None)
    port_or_url = getattr(args, "port_or_url", None)

    if not origin_url and port_or_url:
        origin_url = normalize_target_url(port_or_url)
    elif origin_url:
        origin_url = normalize_target_url(origin_url)
    else:
        sys.exit("cfq-tunnel: specify a port or URL to tunnel (e.g. cfq-tunnel http 3000 or cfq-tunnel run --url http://127.0.0.1:8000)")

    if args.ipv4:
        force_ipv4()
    try:
        settings, publishers = tunnel_setup(args, origin_url)
    except ValueError as exc:
        sys.exit(f"cfq-tunnel: {exc}")
    watchdog = Watchdog(settings, publishers)
    signal.signal(signal.SIGTERM, watchdog.stop)
    signal.signal(signal.SIGINT, watchdog.stop)
    try:
        watchdog.run()
    except cloudflared.CannotRun as exc:
        sys.exit(f"cfq-tunnel: {exc}")


def recorded_addresses(path):
    """(url, standby_url) from a state file that is still true; ("", "") otherwise."""
    record = state.read(path)
    if record and cloudflared.hostname(record["metrics"]) == record["hostname"]:
        return record["url"], record.get("standby_url") or ""
    return "", ""


def cmd_status(args):
    # The state file knows which tunnel is active. It is trusted only while that tunnel's cloudflared still
    # reports the same hostname: a file left behind by a killed run must not be believed.
    url, standby_url = recorded_addresses(args.state_file or state.default_path(args.metrics))
    if not url:
        host = cloudflared.hostname(args.metrics)
        url, standby_url = (f"https://{host}" if host else ""), ""
    if args.standby:
        if not standby_url:
            print("No standby tunnel is ready", file=sys.stderr)
            return 1
        print(standby_url)
        return 0
    if not url:
        print(f"No quick tunnel answering on {args.metrics}", file=sys.stderr)
        return 1
    print(url)
    return 0


def cmd_systemd(args, run_args):
    executable = os.path.abspath(sys.argv[0]) if os.path.basename(sys.argv[0]).startswith("cfq-tunnel") else "cfq-tunnel"
    reload_line = []
    if args.config:
        if run_args:
            sys.exit("cfq-tunnel systemd: give either --config or run options after --, not both")
        cmd_parts = ["up", "--config", load_config(args).path]
        reload_line = ["ExecReload=/bin/kill -HUP $MAINPID"]
    elif not run_args:
        sys.exit("cfq-tunnel systemd: pass --config FILE, or the run options after --, "
                 "e.g. cfq-tunnel systemd -- --url http://127.0.0.1:8000")
    else:
        cmd_parts = expand_shorthand(run_args)
        if cmd_parts[0].startswith("-"):
            cmd_parts = ["run"] + cmd_parts
        parsed = build_parser().parse_args(cmd_parts)  # exits with an explanation when the options are wrong
        if parsed.command not in ("run", "http"):
            sys.exit(f"cfq-tunnel systemd: a unit can only run 'run' or 'http', not '{parsed.command}'")
        if not (parsed.url or getattr(parsed, "port_or_url", "")):
            sys.exit("cfq-tunnel systemd: specify a port or URL to tunnel, e.g. cfq-tunnel systemd -- http 8000")

    lines = [
        "[Unit]",
        f"Description=Cloudflare quick tunnel ({args.name})",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        f"User={args.user}",
    ]
    if args.env_file:
        lines.append(f"EnvironmentFile=-{args.env_file}")
    lines += [
        f"ExecStart={executable} {' '.join(shlex.quote(a) for a in cmd_parts)}",
        *reload_line,
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ]
    print("\n".join(lines))


def expand_shorthand(argv):
    """`3000` or a URL as the first argument means `http 3000`."""
    if argv and (argv[0].isdigit() or argv[0].startswith(("http://", "https://", "localhost:"))):
        return ["http"] + list(argv)
    return list(argv)


def build_parser():
    parser = argparse.ArgumentParser(prog="cfq-tunnel",
                                     description="Keep a Cloudflare quick tunnel alive and publish its address.")
    parser.add_argument("--version", action="version", version=f"cfq-tunnel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # "http" shorthand command: e.g. cfq-tunnel http 3000
    http_parser = sub.add_parser("http", help="run a quick tunnel to a local port or URL (e.g. cfq-tunnel http 3000)")
    add_run_arguments(http_parser, url_required=False)

    # "run" full command: e.g. cfq-tunnel run --url http://127.0.0.1:8000
    add_run_arguments(sub.add_parser("run", help="run the tunnel and the watchdog"))

    status = sub.add_parser("status", help="print the current tunnel URL")
    status.add_argument("--metrics", default=DEFAULT_METRICS, help="the --metrics address the tunnel was run with")
    status.add_argument("--state-file", default="", metavar="PATH", help="the --state-file the tunnel was run with")
    status.add_argument("--standby", action="store_true", help="print the standby tunnel's URL instead")

    def config_option(command):
        command.add_argument("-c", "--config", default="", metavar="FILE",
                             help="config file (default: ./cfq-tunnel.toml, then ~/.config/cfq-tunnel/config.toml)")
        return command

    config_option(sub.add_parser("up", help="run every tunnel in a config file"))
    config_option(sub.add_parser("reload", help="apply config file changes, restarting only the tunnels that changed"))
    listing = config_option(sub.add_parser("list", help="show the tunnels in a config file and their addresses"))
    listing.add_argument("name", nargs="?", default="", help="print only this tunnel's URL")
    listing.add_argument("--json", action="store_true", help="print the table as JSON")
    log_parser = config_option(sub.add_parser("logs", help="show one tunnel's log"))
    log_parser.add_argument("name", help="tunnel name from the config file")
    log_parser.add_argument("-n", "--lines", type=int, default=50, help="how many lines back to start (default: 50)")
    log_parser.add_argument("-f", "--follow", action="store_true", help="keep printing new lines")

    unit = sub.add_parser("systemd", help="print a systemd unit for --config FILE, or for the run options after --")
    unit.add_argument("--config", default="", metavar="FILE", help="make the unit run `cfq-tunnel up` on this file")
    unit.add_argument("--name", default="cfq-tunnel")
    unit.add_argument("--user", default=os.environ.get("USER", "root"))
    unit.add_argument("--env-file", default="", help="EnvironmentFile for tokens (VERCEL_TOKEN, ...)")
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    run_args = []
    if "--" in argv:
        index = argv.index("--")
        argv, run_args = argv[:index], argv[index + 1:]

    args = build_parser().parse_args(expand_shorthand(argv))

    if args.command == "up":
        logging.basicConfig(level=logging.INFO, handlers=[logs.console_handler(sys.stdout)])
    else:
        logging.basicConfig(level=logging.INFO, format=logs.FORMAT, stream=sys.stdout)
    if args.command in ("run", "http"):
        cmd_run(args)
    elif args.command == "up":
        cmd_up(args)
    elif args.command == "reload":
        cmd_reload(args)
    elif args.command in ("status", "list", "logs"):
        sys.exit({"status": cmd_status, "list": cmd_list, "logs": cmd_logs}[args.command](args))
    else:
        cmd_systemd(args, run_args)


if __name__ == "__main__":
    main()
