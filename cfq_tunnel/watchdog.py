"""
The supervisor: run cloudflared, check the origin through the tunnel, start a fresh tunnel after
repeated failures, and publish every new address.
"""

import http.client
import logging
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from cfq_tunnel import cloudflared, state

log = logging.getLogger("cfq-tunnel")


@dataclass
class Settings:
    origin: str                       # what the tunnel points at, e.g. http://127.0.0.1:8000
    health_path: str = "/"            # checked through the tunnel; any 2xx/3xx/4xx below 500 counts as up
    interval: float = 15.0            # seconds between health checks
    failures: int = 3                 # failed checks in a row before starting a fresh tunnel
    metrics: str = "127.0.0.1:20242"  # cloudflared metrics address (each tunnel on a machine needs its own)
    binary: str = ""
    startup_timeout: float = 60.0     # how long cloudflared may take to report an address
    # How long a new hostname may take to start answering. Usually seconds, but Cloudflare has been seen taking
    # over 15 minutes to create the DNS record (cloudflare/cloudflared#1835). Giving up early only starts that
    # wait again with another hostname.
    settle_timeout: float = 1800.0
    # Successful checks in a row before a new address counts as answering. While its DNS record is still
    # spreading, a hostname can answer one client and fail the next.
    settle_checks: int = 3
    retry_delay: float = 5.0          # wait after a failed launch; doubles each time in a row...
    max_retry_delay: float = 300.0    # ...up to this
    standby_metrics: str = ""         # metrics address of a second, standby tunnel; "" for none
    gate: object = None               # origin protection (cfq_tunnel.gate.Gate) in front of the origin, or None
    state_file: str = ""              # where the active address is recorded for `status`; "" for nowhere
    extra_args: list = field(default_factory=list)


def force_ipv4():
    """Resolve over IPv4 only. Some networks route IPv6 badly and make fresh tunnels look dead."""
    original = socket.getaddrinfo

    def ipv4_only(host, port, family=0, *args, **kwargs):
        return original(host, port, socket.AF_INET, *args, **kwargs)

    socket.getaddrinfo = ipv4_only


def check(url, timeout=10, headers=None):
    """True when the URL answers with anything below 500 (Cloudflare answers 502/530 for a dead tunnel)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "cfq-tunnel", **(headers or {})}),
                                    timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (OSError, http.client.HTTPException):
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_origin(origin, health_path, timeout=10):
    """
    Ask the origin directly, to tell "the app is down" from "the tunnel is down".

    Like cloudflared, this talks to the machine itself: no proxy, and no redirects followed (they may lead
    back through the tunnel). Certificates aren't verified, as local ones are often self-signed and an
    origin wrongly reported as down would keep a dead tunnel.
    """
    parts = urllib.parse.urlsplit(origin)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect,
                                         urllib.request.HTTPSHandler(context=context))
    request = urllib.request.Request(f"{parts.scheme}://{parts.netloc}{health_path}",
                                     headers={"User-Agent": "cfq-tunnel"})
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (OSError, http.client.HTTPException):
        return False


RATE_LIMITED = ("Cloudflare is refusing new quick tunnels from this address for now (HTTP 429: too many were "
                "created recently). Tunnels that are already running are not affected")


def terminate(process):
    """Stop a cloudflared, if it is still running."""
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(10)
        except Exception:  # noqa: BLE001 - a stuck cloudflared just gets killed
            process.kill()
            process.wait()


class Standby:
    """
    A second quick tunnel to the same origin, kept running so that the watchdog can switch to an address that
    already answers when the active tunnel dies. tick() does one small piece of work and never waits: the
    watchdog calls it once per pass, between the active tunnel's health checks.
    """

    def __init__(self, watchdog, metrics):
        self.watchdog = watchdog
        self.metrics = metrics
        self.process = None
        self.host = ""
        self.ready = False        # the address has answered, settle_checks times in a row
        self.answered = 0
        self.failures = 0
        self.deadline = 0.0       # for the current stage: reporting an address, then answering
        self.retry_at = 0.0
        self.failed_launches = 0  # in a row

    @property
    def url(self):
        """The standby address clients may fall back to; "" until it has answered."""
        return f"https://{self.host}" if self.ready else ""

    def tick(self):
        w = self.watchdog
        now = w._clock()
        if self.process is None:
            if now < self.retry_at:
                return
            try:
                self.process = w._start(self.metrics)
            except cloudflared.PortInUse as exc:
                log.error("Standby tunnel: %s", str(exc).replace("--metrics", "--standby-metrics"))
                self._retry_later()
                return
            log.info("Starting a standby tunnel")
            self.deadline = now + w.settings.startup_timeout
            return
        if self.process.poll() is not None:
            if cloudflared.rate_limited(self.process):
                log.error("Standby tunnel: %s", RATE_LIMITED)
                self._drop(backoff=True, limited=True)
                return
            log.warning("The standby cloudflared exited with %s", self.process.poll())
            for line in cloudflared.recent_output(self.process):
                log.warning("cloudflared: %s", line)
            self._drop(backoff=not self.ready)
            return
        if not self.host:
            self.host = w._hostname(self.metrics)
            if not self.host:
                if now >= self.deadline:
                    log.error("The standby cloudflared reported no address")
                    self._drop(backoff=True)
                return
            self.deadline = now + w.settings.settle_timeout
        if w._healthy(self.host):
            self.failures = 0
            if not self.ready:
                self.answered += 1
                if self.answered < w.settings.settle_checks:
                    return
                log.info("Standby tunnel ready at https://%s", self.host)
            self.ready = True
            self.failed_launches = 0
            return
        self.answered = 0
        if not w._origin_up():
            # Nothing can be learned about the tunnel while the app is down.
            self.failures = 0
            if not self.ready:
                self.deadline = now + w.settings.settle_timeout
            return
        if not self.ready:
            if now >= self.deadline:
                log.warning("The standby tunnel %s never answered; replacing it", self.host)
                self._drop(backoff=True)
            return
        self.failures += 1
        if self.failures >= w.settings.failures:
            log.warning("The standby tunnel %s stopped answering; replacing it", self.host)
            self._drop(backoff=False)

    def take(self):
        """Hand the running tunnel over as (process, host, ready) and forget it; None if nothing is running."""
        if self.process is None or self.process.poll() is not None:
            return None
        taken = (self.process, self.host, self.ready)
        self.process = None
        self._reset()
        return taken

    def stop(self):
        terminate(self.process)
        self.process = None
        self._reset()

    def _reset(self):
        self.host, self.ready, self.failures, self.retry_at, self.answered = "", False, 0, 0.0, 0

    def _drop(self, backoff, limited=False):
        self.stop()
        if backoff:
            self._retry_later(limited)

    def _retry_later(self, limited=False):
        settings = self.watchdog.settings
        delay = min(settings.retry_delay * 2 ** min(self.failed_launches, 30), settings.max_retry_delay)
        if limited:
            delay = settings.max_retry_delay
        self.failed_launches += 1
        self.retry_at = self.watchdog._clock() + delay


def attempt(publisher, *args):
    """
    publisher.publish(*args), with an exception counted as a failed publish. A publisher that raises must not
    end the watchdog: its restart would throw away a working tunnel and ask Cloudflare for another.
    """
    try:
        return publisher.publish(*args)
    except Exception:  # noqa: BLE001
        log.exception("Publishing to %s failed", publisher.name)
        return False


class Watchdog:
    def __init__(self, settings, publishers, *, start=None, hostname=None, healthy=None, origin_up=None, sleep=None,
                 clock=None):
        self.settings = settings
        self.publishers = list(publishers)
        binary = cloudflared.find_binary(settings.binary)
        gate = settings.gate
        # With a gate, cloudflared serves the gate and the gate serves the origin. Health checks through the
        # tunnel carry what the gate asks for; the direct check of the origin goes around it.
        self._start = start or (lambda metrics: cloudflared.start(binary, gate.url if gate else settings.origin,
                                                                  metrics, settings.extra_args))
        self._hostname = hostname or cloudflared.hostname
        self._healthy = healthy or (lambda host: check(f"https://{host}{settings.health_path}",
                                                       headers=gate.headers if gate else None))
        self._origin_up = origin_up or (lambda: check_origin(settings.origin, settings.health_path))
        self._sleep = sleep or self._pause
        self._clock = clock or time.monotonic
        self.running = True
        self.process = None
        self.host = ""
        self.published = ""
        self.pending = []  # publishers that still need the current address
        self.restarts = 0
        self.failures = 0
        self.origin_down = False
        self.failed_launches = 0  # in a row
        # The two tunnels swap metrics addresses at each switch: a promoted standby keeps the one it started with.
        self.metrics = settings.metrics
        self.standby = Standby(self, settings.standby_metrics) if settings.standby_metrics else None
        self.published_standby = None  # standby address the publishers were last given; None without a standby
        self.recorded = None           # what the state file says

    def _pause(self, seconds):
        """Sleep in short slices: time.sleep() resumes after a signal, which would delay stop()."""
        deadline = time.monotonic() + seconds
        while self.running:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.2))

    # -- one tunnel's life ------------------------------------------------------------------
    def _launch(self):
        log.info("Starting a quick tunnel to %s", self.settings.origin)
        try:
            self.process = self._start(self.metrics)
        except cloudflared.PortInUse as exc:
            log.error("%s", exc)
            return ""
        return self._await_host()

    def _await_host(self):
        deadline = self._clock() + self.settings.startup_timeout
        while self.running and self._clock() < deadline and self.process.poll() is None:
            host = self._hostname(self.metrics)
            if host:
                return host
            self._sleep(1)
        return ""

    def _settle(self, host):
        """
        Wait for a brand-new hostname to answer before publishing it. While the origin itself is down the
        hostname can't prove itself, so that time doesn't count.
        """
        started = self._clock()
        deadline = started + self.settings.settle_timeout
        slow = False
        answered = 0  # checks in a row
        while self.running and self.process.poll() is None and self._clock() < deadline:
            if self._healthy(host):
                self._origin_recovered()
                answered += 1
                if answered >= self.settings.settle_checks:
                    return True
                self._sleep(3)
                continue
            answered = 0
            if not self._origin_up():
                if not self.origin_down:
                    log.warning("%s isn't answering; waiting for it before publishing", self.settings.origin)
                self.origin_down = True
                deadline = self._clock() + self.settings.settle_timeout
            elif not slow and self._clock() - started >= 60:
                slow = True
                log.info("%s isn't answering yet; Cloudflare can take several minutes to set up a new hostname. "
                         "Waiting up to %.0f min", host, (deadline - started) / 60)
            self._sleep(3)
        return False

    def _origin_recovered(self):
        if self.origin_down:
            log.info("%s is answering again", self.settings.origin)
            self.origin_down = False

    def _retry_later(self, limited=False):
        """Wait longer after each launch in a row that failed, to go easy on Cloudflare."""
        delay = min(self.settings.retry_delay * 2 ** min(self.failed_launches, 30), self.settings.max_retry_delay)
        if limited:  # every further request may keep the limit in place
            delay = self.settings.max_retry_delay
        self.failed_launches += 1
        log.info("Next attempt in %.0f s", delay)
        self._sleep(delay)

    def _log_output(self):
        for line in cloudflared.recent_output(self.process):
            log.warning("cloudflared: %s", line)

    def _stop_process(self, log_output=False):
        terminate(self.process)
        if log_output and self.process:
            self._log_output()
        self.process = None

    def _record(self, standby_url):
        """Keep the state file in step with the tunnels. A file that can't be written only costs `status`."""
        if not self.settings.state_file:
            return
        record = {"url": f"https://{self.host}", "hostname": self.host, "metrics": self.metrics,
                  "standby_url": standby_url or "", "standby_metrics": self.standby.metrics if self.standby else "",
                  "pid": os.getpid()}
        if record == self.recorded:
            return
        try:
            state.write(self.settings.state_file, record)
        except OSError as exc:
            if self.recorded is not False:
                log.warning("Couldn't write the state file %s: %s", self.settings.state_file, exc)
            self.recorded = False
            return
        self.recorded = record

    def _adopt_standby(self):
        """Make the standby the active tunnel. True if it was already answering, None if there is none to take."""
        taken = self.standby.take() if self.standby else None
        if taken is None:
            return None
        self.process, self.host, ready = taken
        self.metrics, self.standby.metrics = self.standby.metrics, self.metrics
        if ready:
            log.info("Switching to the standby tunnel at https://%s", self.host)
        else:
            log.info("Switching to the standby tunnel, which isn't answering yet")
        return ready

    def _publish(self, host, standby_url, publishers):
        """Publish to each of `publishers`; returns the ones that failed."""
        url = f"https://{host}"
        failed = [p for p in publishers if not attempt(p, url, standby_url)]
        done = [p.name for p in publishers if p not in failed]
        if done:
            log.info("Published %s%s to %s", url, f" (standby {standby_url})" if standby_url else "", ", ".join(done))
        if failed:
            log.warning("Couldn't publish %s to %s (will retry)", url, ", ".join(p.name for p in failed))
        return failed

    # -- the loop ---------------------------------------------------------------------------
    def step(self):
        """One pass: (re)start if needed, publish if the address changed, then one health check."""
        if self.process is None or self.process.poll() is not None:
            if self.process is not None:
                log.warning("cloudflared exited with %s", self.process.poll())
                self._log_output()
                self.process = None
                self.restarts += 1
            ready = self._adopt_standby()
            if ready is None:
                self.host = self._launch()
            elif not self.host:
                self.host = self._await_host()
            process = self.process
            if not self.running:
                return
            if not self.host:
                limited = False
                if self.process is not None:
                    self._stop_process()  # before reading its output: all of it is in by then
                    limited = cloudflared.rate_limited(process)
                    if limited:
                        log.error(RATE_LIMITED)
                    else:
                        log.error("cloudflared reported no address; trying again")
                        for line in cloudflared.recent_output(process):
                            log.warning("cloudflared: %s", line)
                self._retry_later(limited)
                return
            if not ready and not self._settle(self.host):
                if not self.running:
                    return
                exited = self.process.poll() is not None
                log.warning("%s %s; not publishing it", self.host,
                            "went away before it answered" if exited else "never answered")
                self._stop_process(log_output=exited)
                self._retry_later()
                return
            self.failures = self.failed_launches = 0
        standby_url = None
        if self.standby:
            self.standby.tick()
            standby_url = self.standby.url
        if self.host != self.published:
            self.published = self.host
            self.pending = list(self.publishers)
            if not self.publishers:
                log.info("Tunnel address: https://%s (no publishers configured)", self.host)
        elif standby_url != self.published_standby:
            self.pending += [p for p in self.publishers if getattr(p, "uses_standby", False) and p not in self.pending]
        self.published_standby = standby_url
        self._record(standby_url)
        if self.pending:
            self.pending = self._publish(self.host, standby_url, self.pending)
        self._sleep(self.settings.interval)
        if not self.running:
            return
        if self._healthy(self.host):
            self.failures = 0
            self._origin_recovered()
            return
        if not self._origin_up():
            # A fresh tunnel wouldn't help, and would cost a working address.
            if not self.origin_down:
                log.warning("%s isn't answering; keeping the tunnel at %s", self.settings.origin, self.host)
            self.origin_down = True
            self.failures = 0
            return
        self.origin_down = False
        self.failures += 1
        log.warning("Health check through %s failed (%s/%s)", self.host, self.failures, self.settings.failures)
        if self.failures >= self.settings.failures:
            self._stop_process()
            self.restarts += 1

    def run(self):
        try:
            if self.settings.gate:
                self.settings.gate.start()
            while self.running:
                self.step()
        finally:
            self._stop_process()
            if self.settings.gate:
                self.settings.gate.stop()
            if self.standby:
                self.standby.stop()
            if self.recorded:  # only a file this run wrote
                state.remove(self.settings.state_file)

    def stop(self, *_):
        self.running = False
