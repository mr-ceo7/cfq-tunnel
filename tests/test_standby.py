import json

import pytest

from cfq_tunnel import cli
from cfq_tunnel.publishers import Command, EdgeConfig, Webhook
from tests.test_watchdog import MAIN, SPARE, Harness, Recorder, StandbyRecorder

A, B, C, D = (f"{name}.trycloudflare.com" for name in "abcd")


def url(host):
    return f"https://{host}"


def harness(hosts, **kwargs):
    kwargs.setdefault("publisher", StandbyRecorder())
    return Harness(hosts, standby=True, **kwargs)


def test_without_standby_there_is_one_tunnel_and_no_standby_address():
    h = Harness([A, B])
    h.steps(4)
    assert len(h.processes) == 1
    assert h.publisher.standbys == [None]


def test_the_standby_starts_after_the_active_address_is_published():
    h = harness([A, B])
    h.watchdog.step()
    assert [p.metrics for p in h.processes] == [MAIN, SPARE]
    assert (h.publisher.urls, h.publisher.standbys) == ([url(A)], [""])
    h.watchdog.step()
    assert h.watchdog.standby.ready
    assert (h.publisher.urls, h.publisher.standbys) == ([url(A)] * 2, ["", url(B)])
    h.steps(5)
    assert len(h.publisher.urls) == 2 and len(h.processes) == 2  # nothing more to say or start


def test_a_standby_change_only_reaches_publishers_that_use_it():
    plain, aware = Recorder(), StandbyRecorder()
    h = harness([A, B], publisher=plain, more_publishers=[aware])
    h.steps(4)
    assert plain.urls == [url(A)]
    assert aware.standbys == ["", url(B)]


def test_a_crashed_active_tunnel_is_replaced_by_the_standby_at_once():
    h = harness([A, B, C])
    h.steps(2)
    before = h.now
    h.processes[0].code = 1
    h.watchdog.step()
    assert h.now - before == 15  # no launch or settle wait, only the usual pause between checks
    assert h.watchdog.host == B and h.watchdog.process is h.processes[1]
    assert not h.processes[1].terminated
    assert (h.publisher.urls[-1], h.publisher.standbys[-1]) == (url(B), "")
    # the next standby takes over the metrics address the dead tunnel had
    assert h.processes[2].metrics == MAIN and h.watchdog.metrics == SPARE
    h.watchdog.step()
    assert (h.publisher.urls[-1], h.publisher.standbys[-1]) == (url(B), url(C))


def test_an_active_tunnel_that_stops_answering_is_replaced_by_the_standby():
    h = harness([A, B, C])
    h.steps(2)
    h.health[A] = False
    h.steps(3)
    assert h.processes[0].terminated and h.watchdog.host == A  # given up on, not yet replaced
    h.watchdog.step()
    assert h.watchdog.host == B and h.publisher.urls[-1] == url(B)
    assert len(h.processes) == 3


def test_a_standby_that_has_not_answered_yet_is_still_used_rather_than_a_third_tunnel():
    h = harness([A, B, C])
    h.health[B] = False
    h.steps(2)
    assert not h.watchdog.standby.ready
    h.processes[0].code = 1
    h.health[B] = True
    h.watchdog.step()
    assert h.watchdog.host == B and h.publisher.urls[-1] == url(B)
    assert [p.host for p in h.processes] == [A, B, C]  # C is the new standby


def test_a_standby_still_waiting_for_its_address_is_used_too():
    h = harness([A, ""])
    h.watchdog.step()
    assert h.watchdog.standby.process is h.processes[1] and not h.watchdog.standby.host
    h.processes[1].host = B
    h.processes[0].code = 1
    h.hosts = [C]
    h.watchdog.step()
    assert h.watchdog.host == B and h.publisher.urls[-1] == url(B)


def test_a_standby_that_never_answers_is_replaced_without_touching_the_active_tunnel():
    h = harness([A, B, C])
    h.health[B] = False
    h.steps(3)  # settle_timeout is 10 s in the harness, a pass takes 15 s
    assert h.processes[1].terminated and not h.processes[0].terminated
    assert h.publisher.urls == [url(A)]  # an address that never answered is never offered
    h.steps(2)
    assert h.watchdog.standby.host == C and h.watchdog.standby.ready
    assert h.publisher.standbys[-1] == url(C)


def test_a_standby_that_dies_is_withdrawn_and_replaced():
    h = harness([A, B, C])
    h.steps(2)
    h.processes[1].code = 1
    h.watchdog.step()
    assert h.publisher.standbys[-1] == "" and h.publisher.urls[-1] == url(A)
    h.steps(2)
    assert h.publisher.standbys[-1] == url(C)
    assert len(h.processes) == 3 and not h.processes[0].terminated


def test_a_standby_that_stops_answering_is_replaced_after_repeated_failures():
    h = harness([A, B, C])
    h.steps(2)
    h.health[B] = False
    h.steps(2)
    assert not h.processes[1].terminated
    h.watchdog.step()
    assert h.processes[1].terminated


def test_both_tunnels_are_kept_while_the_app_is_down():
    h = harness([A, B, C, D])
    h.steps(2)
    h.health[A] = h.health[B] = h.origin_up = False
    h.steps(10)
    assert len(h.processes) == 2 and not any(p.terminated for p in h.processes)
    assert len(h.publisher.urls) == 2


def test_failed_standby_launches_back_off():
    h = harness([A])  # every later tunnel reports no address
    h.steps(40)
    starts = len(h.processes) - 1
    assert 2 <= starts <= 8  # 40 passes of 15 s; a new try each pass would be about 20
    assert not h.processes[0].terminated


def test_stopping_stops_both_tunnels():
    h = harness([A, B])
    h.steps(2)
    h.watchdog.stop()
    h.watchdog.run()
    assert h.processes[0].terminated and h.processes[1].terminated


def test_a_failed_publish_is_retried_with_the_latest_standby_address():
    publisher = StandbyRecorder(ok=False)
    h = harness([A, B], publisher=publisher)
    h.steps(2)
    publisher.ok = True
    h.steps(2)
    assert publisher.standbys == ["", url(B), url(B)]


# -- publishers -----------------------------------------------------------------------------

def test_edge_config_writes_both_addresses_in_one_request(monkeypatch):
    sent = []
    monkeypatch.setattr("cfq_tunnel.publishers._request", lambda url, body, headers, **kw: sent.append(body) or 200)
    edge = EdgeConfig("ecfg_1", "tok", key="api_origin")
    assert edge.publish(url(A), url(B)) and edge.publish(url(A), "") and edge.publish(url(A))
    assert sent[0]["items"] == [{"operation": "upsert", "key": "api_origin", "value": url(A)},
                                {"operation": "upsert", "key": "api_origin_standby", "value": url(B)}]
    assert sent[1]["items"][1]["value"] == ""
    assert len(sent[2]["items"]) == 1  # no standby in use: the second item is left alone
    assert EdgeConfig("ecfg_1", "tok", standby_key="spare").standby_key == "spare"


def test_webhook_body_carries_the_standby(monkeypatch):
    sent = []
    monkeypatch.setattr("cfq_tunnel.publishers._request", lambda url, body, headers, **kw: sent.append(body) or 200)
    hook = Webhook("http://x")
    hook.publish(url(A), url(B))
    hook.publish(url(A), "")
    hook.publish(url(A))
    assert sent[0] == {"url": url(A), "hostname": A, "standby_url": url(B), "standby_hostname": B}
    assert sent[1]["standby_url"] == "" and "standby_url" not in sent[2]
    json.dumps(sent)


def test_hook_sees_the_standby(tmp_path):
    out = tmp_path / "out"
    Command(f'echo "$CFQ_STANDBY_URL $CFQ_STANDBY_HOSTNAME" > {out}').publish(url(A), url(B))
    assert out.read_text().split() == [url(B), B]
    assert not Command.__dict__.get("uses_standby")  # hooks often restart things: not rerun for a standby change


# -- command line ---------------------------------------------------------------------------

def settings_for(monkeypatch, *argv):
    seen = []
    monkeypatch.setattr(cli.Watchdog, "run", lambda self: seen.append(self.settings))
    cli.main(list(argv))
    return seen[0]


def test_standby_is_off_by_default(monkeypatch):
    assert settings_for(monkeypatch, "http", "3000").standby_metrics == ""


def test_standby_flag_uses_the_next_metrics_port(monkeypatch):
    assert settings_for(monkeypatch, "http", "3000", "--standby").standby_metrics == "127.0.0.1:20243"
    assert settings_for(monkeypatch, "http", "3000", "--standby", "--metrics", "127.0.0.1:9000").standby_metrics \
        == "127.0.0.1:9001"
    assert settings_for(monkeypatch, "http", "3000", "--standby-metrics", "127.0.0.1:7").standby_metrics == "127.0.0.1:7"


def test_standby_needs_its_own_metrics_address():
    with pytest.raises(SystemExit) as exc:
        cli.main(["http", "3000", "--standby-metrics", "127.0.0.1:20242"])
    assert "must differ" in str(exc.value)


def test_systemd_unit_accepts_standby(capsys):
    cli.main(["systemd", "--", "http", "3000", "--standby"])
    assert "http 3000 --standby\n" in capsys.readouterr().out


def test_a_standby_is_not_offered_until_it_has_answered_three_passes_in_a_row():
    h = harness([A, B], checks=3)
    h.watchdog.settings.settle_timeout = 600  # the harness default of 10 s is shorter than one pass
    h.health[B] = False
    h.steps(2)
    h.health[B] = True
    h.steps(2)
    h.health[B] = False
    h.watchdog.step()   # a miss: the count starts again
    h.health[B] = True
    h.steps(2)
    assert not h.watchdog.standby.ready and set(h.publisher.standbys) == {""}
    h.watchdog.step()
    assert h.watchdog.standby.ready and h.publisher.standbys[-1] == url(B)


def test_a_rate_limited_standby_waits_the_longest_delay_and_leaves_the_active_tunnel_alone(monkeypatch, caplog):
    h = harness([A, B, C])
    h.watchdog.step()
    monkeypatch.setattr("cfq_tunnel.cloudflared.rate_limited", lambda process: True)
    h.processes[1].code = 1
    h.watchdog.step()
    assert "Standby tunnel: Cloudflare is refusing new quick tunnels" in caplog.text
    h.steps(18)   # 270 s: still waiting
    assert len(h.processes) == 2 and not h.processes[0].terminated
    monkeypatch.setattr("cfq_tunnel.cloudflared.rate_limited", lambda process: False)
    h.steps(3)
    assert len(h.processes) == 3 and h.publisher.urls == [url(A)] * len(h.publisher.urls)
