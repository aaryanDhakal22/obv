"""What a Quicc page says (CARD-479/480/481, round trust-1; the owner 2026-12-12: "these alerts have very less meaning
and feel very untrustworthy").

    uv run --with pytest --with pyyaml pytest observability/tests/test_alert_texts.py -q

On 2026-12-12 (ISS-351) the cloud box served prod 15:55-16:39 and its starved collector sent nothing. Home's per-source
silence rules paged "store hub stopped reporting ... Order callouts are silent — restart it on iris" and "a prod Pi
stopped reporting", the outside dead-man's switch paged "the box is not serving either": all false. The rules now:

- a page claims only what its query measured (a deny list of the unmeasured consequences and retired paths);
- telemetry silence is ONE low-priority rule that says only telemetry is affected (home: quicc-telemetry-silent; the
  cloud: the dead-man's switch), and no page-severity rule fires on absence alone;
- every rule names the side serving prod: query S (main's lease.serving) + the `serving` annotation, printed by both
  contact points.

The pure checks lint home's rules.yaml and the generated cloud rules. Two checks run the stack's own images (they skip
without Docker): promtool evaluates S and the telemetry rule's queries over made-up series, and a real Grafana + a real
Prometheus evaluate two rules and render their annotations (S joined to a rule whose series carry a tenant).
"""
from __future__ import annotations

import base64
import http.server
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from test_observability import (IMG, _free_port, _http, _name, _wait, image_binary, needs_docker,
                                run_promtool)

OBS = Path(__file__).resolve().parents[1]
ALERTING = OBS / "grafana" / "provisioning" / "alerting"
sys.path.insert(0, str(OBS))
import grafana_cloud_rules as g  # noqa: E402

PAGE = ("page", "critical")
GONE = ("quicc-silence-collector", "quicc-silence-main", "quicc-silence-pi", "quicc-hub-silent")

# Words a page may not use. Each is a consequence no rule measures, or a path that is gone; a rule that really measures
# one may say it in other words (the hub's own stall report keeps its restart steps: it measured the stall).
DENY = [
    ("grace", "grace is no backup receiver or test target of prod any more"),
    ("home server", "observability moved to the NAS; say which box"),
    ("docker compose ps", "the home stack's command; the NAS runs it now"),
    ("callouts are silent", "nothing measures callouts (ISS-351 16:11)"),
    ("callouts silently", "nothing measures callouts"),
    ("not printing", "no rule measures printing stopped (orders_print_failed counts misses)"),
    ("not serving", "telemetry cannot tell who serves (ISS-351 16:20)"),
    ("is down", "a rule measures a signal, not that a box is down"),
    ("may not be reaching", "a guess"),
    ("may be missing", "a guess"),
    ("may be charged", "a guess"),
    ("someone is guessing", "a guess: the rule counts lockouts"),
    ("the tablets show", "a guess"),
    ("can't take orders", "a guess"),
    ("stopped reporting", "silence is telemetry only: quicc-telemetry-silent"),
]


def home_doc() -> dict:
    return yaml.safe_load((ALERTING / "rules.yaml").read_text())


def home_rules() -> list[dict]:
    return [r for grp in home_doc()["groups"] for r in grp["rules"]]


def cloud_rules() -> list[dict]:
    return [r for grp in json.loads(g.OUT.read_text())["ruleGroups"] for r in grp["rules"]]


def texts(rule: dict) -> str:
    a = rule.get("annotations") or {}
    return " ".join([rule.get("title", ""), *(str(v) for v in a.values())])


def queries(rule: dict) -> list[str]:
    return [d["model"].get("expr", "") for d in rule["data"] if d["datasourceUid"] != "__expr__"]


def lint(rules: list[dict]) -> list[str]:
    """Every problem with the rules' words and serving side, one line each ([] = clean)."""
    out = []
    for r in rules:
        t = texts(r).lower()
        for phrase, why in DENY:
            if phrase in t:
                out.append(f"{r['uid']}: says {phrase!r} ({why})")
        if "restart it" in t and not any("hub_feed_stalled" in q for q in queries(r)):
            out.append(f"{r['uid']}: tells to restart something it did not measure stopping")
        sev = (r.get("labels") or {}).get("severity")
        serving = (r.get("annotations") or {}).get("serving", "")
        if "lease_serving" not in " ".join(queries(r)) or "Serving prod" not in serving:
            out.append(f"{r['uid']}: does not name the side serving prod (query S + annotation serving)")
        if sev in PAGE and any("absent" in q or " unless " in q for q in queries(r)):
            out.append(f"{r['uid']}: a {sev} rule that fires on telemetry absence (CARD-480: one warn rule says that)")
    return out


# ------------------------------------------------------------------------------------------------ the words


def test_every_home_and_cloud_rule_says_only_what_it_measured_and_names_the_serving_side():
    problems = lint(home_rules()) + lint(cloud_rules())
    assert problems == [], "\n".join(problems)
    assert len(home_rules()) >= 25 and len(cloud_rules()) >= 20


def test_the_lint_catches_the_2026_12_12_pages():
    """The three false pages of ISS-351, as their rules read then: each is caught."""
    def rule(uid, sev, summary, expr, serving=True):
        data = [{"refId": "A", "datasourceUid": "prometheus", "model": {"expr": expr}}]
        ann = {"summary": summary}
        if serving:
            data.append({"refId": "S", "datasourceUid": "prometheus", "model": {"expr": "max(lease_serving) or vector(0)"}})
            ann["serving"] = "Serving prod: home."
        return {"uid": uid, "title": uid, "labels": {"severity": sev}, "annotations": ann, "data": data}
    old = [
        rule("hub", "critical", "the store hub sent nothing for 10 minutes. Order callouts are silent — restart it on iris",
             "(max(hub_info) * 0 + 1) unless max(max_over_time(hub_info[10m]))"),
        rule("dead", "critical", "Nothing from prod's collector: home is down and the box is not serving either.",
             "absent_over_time(main_info[5m])"),
        rule("pi", "critical", "its Pi sent no heartbeat for 15 minutes", "absent_over_time(agent_disk_free[15m])", serving=False),
    ]
    got = "\n".join(lint(old))
    for want in ("hub: says 'callouts are silent'", "hub: tells to restart", "hub: a critical rule that fires on telemetry absence",
                 "dead: says 'not serving'", "dead: says 'is down'", "pi: does not name the side", "pi: a critical rule"):
        assert want in got, got


def test_telemetry_silence_is_one_low_priority_rule_that_says_telemetry_only():
    doc = home_doc()
    rules = {r["uid"]: r for r in home_rules()}
    gone = {d["uid"] for d in doc["deleteRules"]}
    for uid in GONE:
        assert uid not in rules and uid in gone, uid
    t = rules["quicc-telemetry-silent"]
    assert t["labels"]["severity"] == "warn" and t["labels"]["module"] == "telemetry"
    assert "tenant" not in t["labels"]     # one instance: the policy groups by tenant, so a tenant label would split it
    summary = t["annotations"]["summary"]
    assert "telemetry only" in summary and "may be working" in summary
    for ref in ("K", "M", "P", "H"):   # each names its source only when it is silent
        assert f"$values.{ref}.Value 0.0" in summary, ref
    exprs = {d["refId"]: d["model"].get("expr", d["model"].get("expression")) for d in t["data"]}
    for ref in ("K", "M", "P", "H", "S"):  # never empty: an empty query would read as NoData
        assert re.search(r"or vector\([01]\)\)?$", exprs[ref]), (ref, exprs[ref])
    assert exprs["D"] == "$K + $M + $P + $H"
    # the only rules left that read absence are this one (home) and the dead-man's switch (cloud), both warn
    absent = [r["uid"] for r in home_rules() + cloud_rules() if any("absent" in q or " unless " in q for q in queries(r))]
    assert sorted(absent) == ["cloud-deadman", "quicc-telemetry-silent"]
    dead = {r["uid"]: r for r in cloud_rules()}["cloud-deadman"]
    assert dead["labels"]["severity"] == "warn"
    assert "telemetry path only" in dead["annotations"]["summary"] and "main.quiccpos.com/status" in dead["annotations"]["summary"]


def test_every_rule_carries_the_same_serving_query_and_words():
    s_query, s_words = g.serving_side()
    assert "main.quiccpos.com/status" in s_words      # not known = where to look, never a guess
    for r in home_rules():
        s = next(d for d in r["data"] if d["refId"] == "S")
        assert s == s_query and r["annotations"]["serving"] == s_words, r["uid"]
    for r in cloud_rules():
        s = next(d for d in r["data"] if d["refId"] == "S")
        assert s["model"]["expr"] == s_query["model"]["expr"] and r["annotations"]["serving"] == s_words, r["uid"]
        assert s["datasourceUid"] == g.settings({}, {})["DATASOURCE_UID"]
    assert "lease_serving" in g.allowlist()


def test_both_contact_points_print_the_serving_line():
    cp = yaml.safe_load((ALERTING / "contactpoints.yaml").read_text())
    home = next(rc for c in cp["contactPoints"] for rc in c["receivers"] if rc["type"] == "pushover")
    assert '{{ with index .Annotations "serving" }}' in home["settings"]["message"]
    cloud = json.loads(g.OUT.read_text())["contactPoint"]
    assert '{{ with index .Annotations "serving" }}' in cloud["settings"]["message"]


def test_the_box_s_collector_gets_the_same_allowlist():
    box = OBS.parent / "deploy" / "standby" / "otel-cloud.yaml"
    if not box.exists():
        pytest.skip("no ops repo beside observability/")
    assert box.read_text() == (OBS / "otel-cloud.yaml").read_text()


# ------------------------------------------------------------------------------------------------ the queries


def _query(uid: str, ref: str) -> str:
    r = next(r for r in home_rules() if r["uid"] == uid)
    return next(d["model"]["expr"] for d in r["data"] if d["refId"] == ref)


@needs_docker
def test_the_serving_query_and_the_telemetry_queries_over_made_up_series(tmp_path):
    """S: 1 home, 2 the box, 3 both (a change-over), 0 when no main's last value in 3 min says 1 (a stale 1 is not
    believed, nor a 1 a main has since taken back). The telemetry rule's K / M / P / H: one number each, 0 or the count, never empty."""
    S = _query("quicc-ord-unacked", "S")
    K, M, P, H = (_query("quicc-telemetry-silent", x) for x in "KMPH")
    env = 'deployment_environment="prod"'

    def serving(side: str, values: str) -> dict:
        return {"series": f'lease_serving{{{env}, side="{side}", service_name="quicc-main"}}', "values": values}

    cases = [
        # home serves the whole hour
        ([serving("home", "1x60"), serving("cloud", "0x60")], "60m", 1),
        # the box serves; home's main stepped down (0)
        ([serving("home", "0x60"), serving("cloud", "1x60")], "60m", 2),
        # a change-over: both mains say 1 now
        ([serving("home", "1x60"), serving("cloud", "0x58 1 1")], "60m", 3),
        # home stepped down a minute ago (its last value 0), the box took over: the box
        ([serving("home", "1x58 0 0"), serving("cloud", "0x58 1 1")], "60m", 2),
        # nothing from either main for 10 min: not known (a 1 older than 3 min is not believed)
        ([serving("home", "1x50 _x10")], "60m", 0),
        ([], "60m", 0),
    ]
    tests = [{"interval": "1m", "input_series": series,
              "promql_expr_test": [{"expr": S, "eval_time": at, "exp_samples": [{"labels": "{}", "value": want}]}]}
             for series, at, want in cases]
    # The telemetry rule: a Pi and a hub seen earlier and silent for 20 min, main silent, the collector scraped.
    silent = [
        {"series": 'up{job="otel-collector"}', "values": "1x90"},
        {"series": f'agent_disk_free_bytes{{{env}, tenant="lombardis"}}', "values": "5e9x60 _x30"},
        {"series": f'agent_disk_free_bytes{{{env}, tenant="other"}}', "values": "5e9x90"},
        {"series": f'hub_info{{{env}, tenant="lombardis"}}', "values": "1x60 _x30"},
        {"series": f'main_info{{{env}, version="4.0.19"}}', "values": "1x60 _x30"},
    ]
    tests.append({"interval": "1m", "input_series": silent, "promql_expr_test": [
        {"expr": K, "eval_time": "90m", "exp_samples": [{"labels": "{}", "value": 0}]},
        {"expr": M, "eval_time": "90m", "exp_samples": [{"labels": "{}", "value": 1}]},
        {"expr": P, "eval_time": "90m", "exp_samples": [{"labels": "{}", "value": 1}]},
        {"expr": H, "eval_time": "90m", "exp_samples": [{"labels": "{}", "value": 1}]},
        # all reporting at minute 50: every number 0 (the rule stays quiet)
        {"expr": M, "eval_time": "50m", "exp_samples": [{"labels": "{}", "value": 0}]},
        {"expr": P, "eval_time": "50m", "exp_samples": [{"labels": "{}", "value": 0}]},
        {"expr": H, "eval_time": "50m", "exp_samples": [{"labels": "{}", "value": 0}]},
    ]})
    # The collector not scraped at all (no up series): K is 1, not empty.
    tests.append({"interval": "1m", "input_series": [{"series": f'main_info{{{env}}}', "values": "1x10"}],
                  "promql_expr_test": [{"expr": K, "eval_time": "5m", "exp_samples": [{"labels": "{}", "value": 1}]}]})
    (tmp_path / "t.yaml").write_text(yaml.safe_dump({"tests": tests}, width=10_000))
    r = run_promtool(tmp_path, "test", "rules", "t.yaml")
    assert r.returncode == 0, f"promtool test rules:\n{r.stdout}{r.stderr}"


# ------------------------------------------------------------------------------- floor changes not reaching main (ISS-477)

def _as_prometheus_alert(uid: str) -> dict:
    """A Grafana rule (query A, threshold C, `for`) as the Prometheus alert that fires at the same times."""
    r = next(x for x in home_rules() if x["uid"] == uid)
    a = next(d for d in r["data"] if d["refId"] == "A")["model"]["expr"]
    ev = next(d for d in r["data"] if d["refId"] == "C")["model"]["conditions"][0]["evaluator"]
    assert ev["type"] == "gt", ev
    return {"alert": "R", "expr": f"({a}) > {ev['params'][0]}", "for": r["for"]}


@needs_docker
def test_floor_changes_caught_mid_send_do_not_page_and_a_stuck_one_does(tmp_path):
    """ISS-477. 2026-12-22, prod: floor_sync_backlog was 1 in three single 30 s samples (15:50:00, 16:28:00, 16:34:30;
    the oldest change 45, 66 and 133 ms old) and 0 in between, and the owner's phone said "waiting to reach main for
    15m+" at 16:44: the rule's max_over_time held each sample for 10 min. Those very samples must never page; a change
    that really stays on the Pi pages 15 to 17 min after it was made, whatever its class."""
    (tmp_path / "r.yaml").write_text(yaml.safe_dump(
        {"groups": [{"name": "g", "interval": "30s", "rules": [_as_prometheus_alert("quicc-floor-sync-stalled")]}]}, width=10_000))
    who = 'deployment_environment="prod", tenant="lombardis"'

    def series(name: str, values: list[float], more: str = "") -> dict:
        return {"series": f"{name}{{{who}{more}}}", "values": " ".join(str(v) for v in values)}

    n = 180  # 90 min of 30 s samples; the first is 15:45:00
    blips = {10: 0.045, 86: 0.066, 99: 0.133}
    calm = [series("floor_sync_backlog", [1 if i in blips else 0 for i in range(n)]),
            series("floor_sync_oldest_age_seconds", [blips.get(i, 0) for i in range(n)], ', class="floor"'),
            series("floor_sync_oldest_age_seconds", [0] * n, ', class="money"')]
    firing = {"exp_labels": {"deployment_environment": "prod", "tenant": "lombardis"}}
    tests = [{"interval": "30s", "input_series": calm, "alert_rule_test": [
        {"eval_time": f"{m}m", "alertname": "R", "exp_alerts": []} for m in range(0, 90)]}]
    for cls, other in (("floor", "money"), ("money", "floor")):
        since = 20  # a change made at minute 10 never leaves the Pi
        stuck = [series("floor_sync_backlog", [0 if i < since else 1 for i in range(n)]),
                 series("floor_sync_oldest_age_seconds", [max(0, i - since) * 30 for i in range(n)], f', class="{cls}"'),
                 series("floor_sync_oldest_age_seconds", [0] * n, f', class="{other}"')]
        tests.append({"interval": "30s", "input_series": stuck, "alert_rule_test": [
            {"eval_time": "24m", "alertname": "R", "exp_alerts": []},
            {"eval_time": "27m", "alertname": "R", "exp_alerts": [firing]},
            {"eval_time": "80m", "alertname": "R", "exp_alerts": [firing]}]})
    (tmp_path / "t.yaml").write_text(yaml.safe_dump({"rule_files": ["r.yaml"], "evaluation_interval": "30s", "tests": tests},
                                                    width=10_000))
    r = run_promtool(tmp_path, "test", "rules", "t.yaml")
    assert r.returncode == 0, f"promtool test rules:\n{r.stdout}{r.stderr}"


# ------------------------------------------------------------------------------------------------ a real Grafana


class _Metrics(http.server.BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):
        pass


@needs_docker
def test_a_real_grafana_renders_the_serving_side_and_the_silent_sources(tmp_path):
    """Grafana 11 (the stack's image) + Prometheus (its binary) scraping made-up series: the box serves
    (lease_serving{side="cloud"} 1), main has 2 unacked orders for one store, nothing else reports. Two rules from
    rules.yaml, as written (anchors expanded) but evaluated every 10 s with no `for`: quicc-ord-unacked renders
    "Serving prod: the box" beside a tenant-labelled series (S, which has no labels, joins it), and
    quicc-telemetry-silent fires ONCE naming home's collector and main, not the Pis or hubs."""
    body = ('lease_serving{deployment_environment="prod",side="cloud"} 1\n'
            'lease_serving{deployment_environment="prod",side="home"} 0\n'
            'orders_unacked{deployment_environment="prod",tenant="lombardis"} 2\n').encode()
    handler = type("H", (_Metrics,), {"body": body})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    prom_port, graf_port = _free_port(), _free_port()
    (tmp_path / "prometheus.yml").write_text(yaml.safe_dump({
        "global": {"scrape_interval": "1s"},
        "scrape_configs": [{"job_name": "made-up", "static_configs": [{"targets": [f"127.0.0.1:{srv.server_port}"]}]}]}))
    prom = subprocess.Popen([str(image_binary(IMG["prometheus"], "/bin/prometheus")),
                             f"--config.file={tmp_path / 'prometheus.yml'}", f"--storage.tsdb.path={tmp_path / 'tsdb'}",
                             f"--web.listen-address=127.0.0.1:{prom_port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    name = _name("grafana-alerts")
    tmp_path.chmod(0o755)
    prov = tmp_path / "provisioning"
    for sub in ("datasources", "alerting", "dashboards", "plugins", "notifiers"):
        (prov / sub).mkdir(parents=True)
    (prov / "datasources" / "ds.yaml").write_text(yaml.safe_dump({"apiVersion": 1, "datasources": [
        {"name": "Prometheus", "uid": "prometheus", "type": "prometheus", "access": "proxy",
         "url": f"http://127.0.0.1:{prom_port}", "isDefault": True}]}))
    picked = []
    for r in home_rules():
        if r["uid"] in ("quicc-ord-unacked", "quicc-telemetry-silent"):
            r = dict(r, **{"for": "0s"})
            picked.append(r)
    (prov / "alerting" / "rules.yaml").write_text(yaml.safe_dump({"apiVersion": 1, "groups": [
        {"orgId": 1, "name": "trust-e2e", "folder": "E2E", "interval": "10s", "rules": picked}]}, width=10_000))
    (prov / "alerting" / "cp.yaml").write_text(yaml.safe_dump({"apiVersion": 1, "contactPoints": [
        {"orgId": 1, "name": "noop", "receivers": [{"uid": "noop", "type": "webhook",
                                                    "settings": {"url": "http://127.0.0.1:9/noop"}}]}],
        "policies": [{"orgId": 1, "receiver": "noop"}]}))
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "--network", "host",
                    "--tmpfs", "/var/lib/grafana:rw,mode=1777,size=256m",
                    "-e", "GF_SERVER_HTTP_ADDR=127.0.0.1", "-e", f"GF_SERVER_HTTP_PORT={graf_port}",
                    "-e", "GF_SECURITY_ADMIN_USER=admin", "-e", "GF_SECURITY_ADMIN_PASSWORD=tc-test",
                    "-v", f"{prov}:/etc/grafana/provisioning:ro", IMG["grafana"]],
                   capture_output=True, text=True, check=True)
    try:
        _wait(f"http://127.0.0.1:{prom_port}/-/ready", 60)
        base = f"http://127.0.0.1:{graf_port}"
        try:
            _wait(f"{base}/api/health", 180, name)
        except AssertionError:
            print(subprocess.run(["docker", "logs", "--tail", "40", name], capture_output=True, text=True).stderr[-4000:])
            raise
        auth = {"Authorization": "Basic " + base64.b64encode(b"admin:tc-test").decode()}
        alerts: dict[str, list[dict]] = {}
        end = time.time() + 150
        while time.time() < end:
            code, txt = _http(f"{base}/api/prometheus/grafana/api/v1/rules", headers=auth)
            if code == 200:
                alerts = {r["name"]: [a for a in r.get("alerts") or [] if a.get("state", "").lower().startswith("alert")]
                          for grp in json.loads(txt)["data"]["groups"] for r in grp["rules"]}
                # every evaluation renders the words again: the first ones may predate the first scrape
                if all(alerts.get(t) and alerts[t][0]["annotations"].get("serving", "").startswith("Serving prod: the box")
                       for t in ("order not acknowledged by the agent", "prod telemetry not reaching home")):
                    break
            time.sleep(2)
        unacked = alerts.get("order not acknowledged by the agent") or []
        silent = alerts.get("prod telemetry not reaching home") or []
        if not (unacked and silent):
            print(subprocess.run(["docker", "logs", "--tail", "60", name], capture_output=True, text=True).stderr[-6000:])
        assert len(unacked) == 1 and len(silent) == 1, alerts
        a = unacked[0]["annotations"]
        assert a["serving"] == "Serving prod: the box (the cloud standby).", a
        assert a["summary"].startswith("main has 2 order(s) the Pi has not acknowledged"), a
        assert unacked[0]["labels"]["tenant"] == "lombardis"
        b = silent[0]["annotations"]
        assert "home's collector is not being scraped" in b["summary"] and "nothing from main for 10m" in b["summary"], b
        assert "Pi(s)" not in b["summary"] and "hub(s)" not in b["summary"], b
        assert "telemetry only" in b["summary"] and b["serving"] == "Serving prod: the box (the cloud standby).", b
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        prom.terminate()
        prom.wait(timeout=30)
        srv.shutdown()
        shutil.rmtree(tmp_path / "tsdb", ignore_errors=True)
