"""
`cfq-tunnel up`: one process running a watchdog per tunnel in the config file, each in its own thread.

A reload (SIGHUP) re-reads the file and restarts only the tunnels whose options changed, because every
restart costs that tunnel its address.
"""

import logging
import os

try:
    import fcntl
except ImportError:  # not on Windows
    fcntl = None
import signal
import threading
import time

from cfq_tunnel import cloudflared, config as config_file, logs
from cfq_tunnel.watchdog import Watchdog

log = logging.getLogger("cfq-tunnel")


class AlreadyRunning(Exception):
    pass


class Tunnel:
    """One running tunnel: its options as last read, its metrics address and its thread."""

    def __init__(self, name, options, metrics):
        self.name, self.options, self.metrics = name, options, metrics
        self.watchdog = None
        self.thread = None
        self.handler = None
        self.stopping = False
        self.wake = threading.Event()

    def stop(self):
        self.stopping = True
        self.wake.set()
        if self.watchdog:
            self.watchdog.stop()


class Manager:
    def __init__(self, path, check, setup, *, watchdog=Watchdog, port_in_use=cloudflared.port_in_use,
                 retry_delay=5.0):
        """
        check(options) validates one tunnel's options. setup(options, metrics, state_file) turns them into
        (settings, publishers); metrics is None when the tunnel names its own.
        """
        self.path, self.check, self.setup = path, check, setup
        self._watchdog, self._port_in_use, self.retry_delay = watchdog, port_in_use, retry_delay
        self.config = config_file.load(path, check)
        self.tunnels = {}
        self.running = True
        self.reload_requested = False
        self._claimed_pid_file = False

    # -- metrics addresses ------------------------------------------------------------------
    def _ports_taken(self):
        taken = set()
        for tunnel in self.tunnels.values():
            for address in (tunnel.metrics, tunnel.options.get("metrics"), tunnel.options.get("standby_metrics")):
                try:
                    port = int(str(address).rpartition(":")[2])
                except ValueError:
                    continue
                taken.update((port, port + 1))
        return taken

    def _free_metrics(self):
        """Two ports in a row that nothing uses: the tunnel's and its standby's."""
        taken, port = self._ports_taken(), self.config.metrics_base
        while (port in taken or port + 1 in taken or self._port_in_use(f"127.0.0.1:{port}")
               or self._port_in_use(f"127.0.0.1:{port + 1}")):
            port += 2
            if port > 65534:
                raise RuntimeError("no free metrics ports")
        return f"127.0.0.1:{port}"

    # -- one tunnel -------------------------------------------------------------------------
    def _start(self, name, options):
        tunnel = Tunnel(name, options, None if options.get("metrics") else self._free_metrics())
        self.tunnels[name] = tunnel
        try:
            tunnel.handler = logs.file_handler(self.config.log_file(name), name)
            log.addHandler(tunnel.handler)
        except OSError as exc:
            log.warning("No log file for %s: %s", name, exc)
        tunnel.thread = threading.Thread(target=self._run, args=(tunnel,), name=logs.thread_name(name), daemon=True)
        tunnel.thread.start()

    def _run(self, tunnel):
        """Keep one tunnel's watchdog going. Whatever goes wrong here stays with this tunnel."""
        while not tunnel.stopping:
            delay = self.retry_delay
            try:
                settings, publishers = self.setup(tunnel.options, tunnel.metrics, self.config.state_file(tunnel.name))
                tunnel.watchdog = self._watchdog(settings, publishers)
                if not tunnel.stopping:
                    tunnel.watchdog.run()
            except cloudflared.CannotRun as exc:
                log.error("%s", exc)
                delay = 60
            except Exception:  # noqa: BLE001 - one tunnel's failure must not take the others down
                log.exception("This tunnel's watchdog failed; starting it again")
            tunnel.watchdog = None
            if not tunnel.stopping:
                tunnel.wake.wait(delay)

    def _stop(self, names):
        """Stop several tunnels at once and wait for them."""
        stopping = [self.tunnels.pop(name) for name in names]
        for tunnel in stopping:
            tunnel.stop()
        for tunnel in stopping:
            tunnel.thread.join()
            if tunnel.handler:
                log.removeHandler(tunnel.handler)
                tunnel.handler.close()

    # -- all of them ------------------------------------------------------------------------
    def reload(self):
        try:
            new = config_file.load(self.path, self.check)
        except config_file.ConfigError as exc:
            log.error("Reload failed, nothing was changed: %s", exc)
            return
        if new.process_wide() != self.config.process_wide():
            log.warning("state_dir, log_dir, metrics_base and ipv4 only change when cfq-tunnel up is restarted")
        removed = [name for name in self.tunnels if name not in new.tunnels]
        changed = [name for name, tunnel in self.tunnels.items()
                   if name in new.tunnels and new.tunnels[name] != tunnel.options]
        added = [name for name in new.tunnels if name not in self.tunnels]
        self.config.tunnels = new.tunnels
        self._stop(removed + changed)
        for name in changed + added:
            self._start(name, new.tunnels[name])
        kept = len(self.tunnels) - len(changed) - len(added)
        log.info("Reloaded %s: %s", self.path, "; ".join(
            f"{label} {', '.join(names)}" for label, names in
            (("started", added), ("restarted", changed), ("stopped", removed)) if names) or "nothing changed")
        if kept and (added or changed or removed):
            log.info("%d other tunnel%s kept running with the same address", kept, "" if kept == 1 else "s")

    def _claim_pid_file(self):
        """
        Write our pid and keep the file locked for as long as we run. The lock is what says "running": a pid
        alone can't, because after a crash the number left in the file goes to some other program.
        """
        path = self.config.pid_file
        os.makedirs(self.config.state_dir, exist_ok=True)
        if fcntl is None:
            pid = running_pid(path)
            if pid and pid != os.getpid():
                raise AlreadyRunning(self._already(pid))
            handle = open(path, "w")
        else:
            handle = open(path, "a+")
            for attempt in range(5):  # a `reload` or `list` looking at the file holds it for a moment
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                handle.seek(0)
                pid = handle.read().strip()
                handle.close()
                raise AlreadyRunning(self._already(pid or "unknown"))
            handle.seek(0)
            handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._pid_handle = handle
        self._claimed_pid_file = True

    def _already(self, pid):
        return f"cfq-tunnel up is already running for {self.path} (pid {pid}); use cfq-tunnel reload to apply changes"

    def stop(self, *_):
        self.running = False

    def request_reload(self, *_):
        self.reload_requested = True

    def run(self):
        self._claim_pid_file()
        try:
            log.info("Running %d tunnel%s from %s", len(self.config.tunnels),
                     "" if len(self.config.tunnels) == 1 else "s", self.path)
            for name, options in self.config.tunnels.items():
                self._start(name, options)
            while self.running:
                if self.reload_requested:
                    self.reload_requested = False
                    self.reload()
                time.sleep(0.2)
        finally:
            self._stop(list(self.tunnels))
            if self._claimed_pid_file:
                try:
                    os.remove(self.config.pid_file)
                except OSError:
                    pass
                self._pid_handle.close()  # which lets go of the lock


def running_pid(pid_file):
    """
    The pid of the `up` that owns this pid file, or 0 when none is running. A running `up` keeps the file
    locked; a file nobody holds was left by one that crashed, and its number may by now belong to any program.
    """
    try:
        with open(pid_file) as handle:
            if fcntl is None:
                pid = int(handle.read().strip())
                os.kill(pid, 0)
                return pid
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return int(handle.read().strip())
            return 0
    except (OSError, ValueError):
        return 0


def signal_reload(config):
    """Ask the `up` running this config to reload. Returns its pid; raises LookupError when none runs."""
    pid = running_pid(config.pid_file)
    try:
        if not pid:
            raise ProcessLookupError
        os.kill(pid, signal.SIGHUP)
    except OSError:
        raise LookupError(f"cfq-tunnel up isn't running for {config.path}") from None
    return pid
