#!/usr/bin/env python3
"""Grafana Cloud alert rules, generated from home's rule files (CARD-214, DEC-214).

    python3 observability/grafana_cloud_rules.py --write     # rewrite grafana-cloud/alert-rules.json
    python3 observability/grafana_cloud_rules.py --check     # exit 1 when the committed file is stale

Home's `grafana/provisioning/alerting/rules.yaml` is the one place a rule is written. This script picks the rules that
only read series the cloud set carries (the metric allowlist of `otel-cloud.yaml`; a rule that reads anything else is
refused, never silently sent), rewrites them for Grafana Cloud (one environment, `prod`; the cloud's own Prometheus
datasource) and adds the few rules only the cloud side can have: main silent, the dead-man's switch (no data from home's
collector), a Pi not connected, the storefront's errors and outbox. Output: `grafana-cloud/alert-rules.json` (rule
groups + the Pushover contact point + the policy), applied by the owner through Grafana's provisioning API (README
"Paging from outside"). A test fails when the committed file differs from what this script makes, so a rule file change
without regenerating cannot land.

Every window and threshold is a setting (SETTINGS below; `--set NAME=VALUE` or the env var QUICC_CLOUD_ALERT_<NAME> when
regenerating; the committed file is always the defaults).
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from pathlib import Path

import yaml

OBS = Path(__file__).resolve().parent
HOME_RULES = OBS / "grafana" / "provisioning" / "alerting" / "rules.yaml"
CLOUD_FILTER = OBS / "otel-cloud.yaml"
OUT = OBS / "grafana-cloud" / "alert-rules.json"

# name: (default, what it is)
SETTINGS: dict[str, tuple[str, str]] = {
    "FOLDER_UID": ("quicc-prod", "the Grafana Cloud folder the rule groups live in (create it first)"),
    "FOLDER_TITLE": ("Quicc prod", "its title"),
    "DATASOURCE_UID": ("grafanacloud-prom", "the cloud stack's managed Prometheus datasource uid (UNKNOWN until read off the stack: Connections > Data sources)"),
    "MAIN_SILENT_WINDOW": ("5m", "no sse_clients_active for this long = main is down (home's or the box's)"),
    "DEADMAN_WINDOW": ("5m", "no main_info for this long = no data from home's collector at all (the dead-man's switch)"),
    "PI_OFFLINE_FOR": ("5m", "a Pi's sse_connected stays 0 this long = Pi offline"),
    "STOREFRONT_ERRORS_WINDOW": ("10m", "storefront_errors_total is counted over this window"),
    "STOREFRONT_ERRORS_MAX": ("0", "more than this many storefront errors in the window = page"),
    "STOREFRONT_OUTBOX_AGE_S": ("120", "the storefront's oldest waiting order older than this = page"),
    "STOREFRONT_OUTBOX_FOR": ("2m", "...and still so after this long"),
    "EVAL_INTERVAL_S": ("60", "every rule group is evaluated this often"),
    "CONTACT_POINT": ("pushover-prod-outside", "the Pushover contact point's name"),
    "PUSHOVER_DEVICE": ("", "a Pushover device name to ring (empty = every device of the user key)"),
    "REPEAT_INTERVAL": ("1h", "an open problem is repeated this often"),
}

# The environment first in every Pushover title (the owner, 2026-12-10: "I should at least be able to tell myself if
# it's from staging or prod"): the alert group's deployment_environment label in capitals ("PROD · ..."), "ENV?" when
# the group has none. Home's contact point (grafana/provisioning/alerting/contactpoints.yaml) starts with the same text;
# tests/test_alert_env.py holds both to it.
ENV_PREFIX = '{{ with .CommonLabels.deployment_environment }}{{ toUpper . }}{{ else }}ENV?{{ end }} · '

# Rules of home's rules.yaml that are carried over (uid -> cloud group). Each must read only allowlisted series.
CARRIED = {
    "quicc-ord-main-dispatch": "orders", "quicc-ord-main-outbox-stuck": "orders", "quicc-ord-agent-print": "orders",
    "quicc-ord-rpc-timeout": "orders", "quicc-ord-sse-down": "orders", "quicc-floor-sync-stalled": "orders",
    "quicc-ord-unacked": "orders", "quicc-ord-placement-expired": "orders", "quicc-ord-placement-voided": "orders",
    "quicc-counter-sync-age": "payments",
    "quicc-counter-payment-errors": "payments", "quicc-money-card-hold-failed": "payments",
    "quicc-money-flagged": "payments",
    "quicc-hub-pi-down": "devices", "quicc-hub-feed-stalled": "devices", "quicc-silence-pi": "devices",
    "quicc-pi-crash-loop": "devices", "quicc-runtime-panics": "devices",
}
GROUPS = {"orders": "Orders", "payments": "Payments and money", "devices": "Pis, printers and hub", "silence": "Silence (main, collector)", "storefront": "Storefront"}

# Names that are PromQL, not metrics.
PROMQL_WORDS = set(
    "sum min max avg count by without on ignoring group_left group_right bool and or unless offset increase rate irate "
    "resets delta deriv abs absent absent_over_time max_over_time min_over_time avg_over_time sum_over_time "
    "count_over_time last_over_time histogram_quantile time vector scalar label_replace clamp_min clamp_max round "
    "floor ceil".split())


def settings(env: dict | None = None, overrides: dict | None = None) -> dict[str, str]:
    out = {k: v[0] for k, v in SETTINGS.items()}
    for k in out:
        if env and env.get("QUICC_CLOUD_ALERT_" + k) not in (None, ""):
            out[k] = env["QUICC_CLOUD_ALERT_" + k]
    for k, v in (overrides or {}).items():
        if k not in out:
            raise SystemExit(f"unknown setting {k}")
        out[k] = v
    return out


def allowlist() -> set[str]:
    """The cloud set's metric names, as Prometheus sees them (dots to underscores)."""
    c = yaml.safe_load(CLOUD_FILTER.read_text())
    names = c["processors"]["filter/health_metrics_only"]["metrics"]["include"]["metric_names"]
    return {n.replace(".", "_") for n in names}


_SUFFIXES = ("_total", "_ratio", "_seconds", "_bytes", "_celsius", "_milliseconds", "_count", "_sum", "_bucket")


def metric_names(expr: str) -> set[str]:
    """The metric names a PromQL expression reads (a `__name__=~"a|b"` matcher counts)."""
    names: set[str] = set()
    for m in re.finditer(r'__name__\s*=~?\s*"([^"]+)"', expr):
        for alt in re.split(r"\|", m.group(1)):
            names.add(re.sub(r"[()?]", "", alt.replace("(_bytes)?", "").replace("(_seconds)?", "")))
            names.add(re.sub(r"\(_[a-z]+\)\?$", "", alt))
    bare = re.sub(r'"[^"]*"', '""', expr)
    bare = re.sub(r"\{[^}]*\}", "", bare)
    bare = re.sub(r"\[[^\]]*\]", "", bare)
    bare = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", bare)
    for t in re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", bare):
        if t not in PROMQL_WORDS:
            names.add(t)
    # a `{__name__=~"..."}` selector: its names were added above; the empty token left behind is no name
    names.discard("")
    names.discard("__name__")
    return names


def covered(name: str, allow: set[str]) -> bool:
    if name in allow:
        return True
    for s in _SUFFIXES:
        if name.endswith(s) and name[: -len(s)] in allow:
            return True
    return False


def foreign(expr: str, allow: set[str]) -> list[str]:
    """Metric names in expr the cloud set does not carry (the optional-suffix regexes `(_x)?` are reduced first)."""
    out = []
    for n in sorted(metric_names(expr)):
        base = n
        if not covered(base, allow):
            out.append(n)
    return out


def _prod_only(expr: str) -> str:
    return expr.replace('=~"prod|staging"', '="prod"')


def _cloud_rule(rule: dict, group: str, st: dict[str, str]) -> dict:
    r = copy.deepcopy(rule)
    data = []
    for d in r["data"]:
        if d["datasourceUid"] == "__expr__":
            data.append(d)
            continue
        d["datasourceUid"] = st["DATASOURCE_UID"]
        d["model"]["expr"] = _prod_only(d["model"]["expr"])
        d["model"]["datasource"] = {"type": "prometheus", "uid": st["DATASOURCE_UID"]}
        data.append(d)
    labels = dict(r.get("labels") or {})
    labels["deployment_environment"] = "prod"
    labels["team"] = "orders"
    return {
        "uid": "cloud-" + r["uid"].removeprefix("quicc-"), "title": r["title"], "ruleGroup": GROUPS[group],
        "folderUID": st["FOLDER_UID"], "orgID": 1, "condition": r["condition"], "data": data,
        "noDataState": r["noDataState"], "execErrState": "Alerting" if r["execErrState"] == "Error" else r["execErrState"],
        "for": r["for"], "labels": labels, "annotations": r.get("annotations") or {}, "isPaused": False,
    }


def _prom(refid: str, expr: str, st: dict[str, str], seconds: int) -> dict:
    return {"refId": refid, "relativeTimeRange": {"from": seconds, "to": 0}, "datasourceUid": st["DATASOURCE_UID"],
            "model": {"refId": refid, "instant": True, "expr": expr,
                      "datasource": {"type": "prometheus", "uid": st["DATASOURCE_UID"]}}}


def _threshold(op: str, value: float) -> dict:
    return {"refId": "C", "datasourceUid": "__expr__",
            "model": {"refId": "C", "type": "threshold", "expression": "A",
                      "conditions": [{"evaluator": {"type": op, "params": [value]}}]}}


def _seconds(w: str) -> int:
    m = re.fullmatch(r"(\d+)([smhd])", w)
    if not m:
        raise SystemExit(f"{w!r}: a window like 5m")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _new(uid: str, title: str, group: str, expr: str, op: str, value: float, for_: str, no_data: str, module: str,
         severity: str, summary: str, st: dict[str, str], lookback: int, labels: dict | None = None) -> dict:
    return {
        "uid": "cloud-" + uid, "title": title, "ruleGroup": GROUPS[group], "folderUID": st["FOLDER_UID"], "orgID": 1,
        "condition": "C", "data": [_prom("A", expr, st, lookback), _threshold(op, value)],
        "noDataState": no_data, "execErrState": "Alerting", "for": for_,
        "labels": {"team": "orders", "module": module, "severity": severity, "deployment_environment": "prod", **(labels or {})},
        "annotations": {"summary": summary}, "isPaused": False,
    }


def cloud_only_rules(st: dict[str, str]) -> list[dict]:
    w, d = st["MAIN_SILENT_WINDOW"], st["DEADMAN_WINDOW"]
    sw = st["STOREFRONT_ERRORS_WINDOW"]
    return [
        _new("main-silent", "prod main is down (no SSE gauge)", "silence",
             f'absent_over_time(sse_clients_active{{deployment_environment="prod"}}[{w}])', "gt", 0, "0m", "OK",
             "main", "critical",
             f"No sse_clients_active from prod for {w}: main is not reporting (home's or the box's). If home is down the box should have taken over: check the box.",
             st, _seconds(w) + 60),
        _new("deadman", "no data from home's collector (dead-man's switch)", "silence",
             f'absent_over_time(main_info{{deployment_environment="prod"}}[{d}])', "gt", 0, "0m", "OK",
             "collector", "critical",
             f"Nothing from prod's collector for {d}: home (or its connection to Grafana Cloud) is down and the box is not serving either.",
             st, _seconds(d) + 60),
        _new("pi-offline", "a Pi is not connected to main", "devices",
             'min by (deployment_environment, tenant) (sse_connected{deployment_environment="prod"})', "lt", 1,
             st["PI_OFFLINE_FOR"], "OK", "agent", "page",
             f"The Pi of {{{{ $labels.tenant }}}} has had no SSE link to main for {st['PI_OFFLINE_FOR']}: the store runs on its offline mode.",
             st, 600),
        _new("storefront-errors", "storefront errors", "storefront",
             f'sum by (deployment_environment) (increase(storefront_errors_total{{deployment_environment="prod"}}[{sw}]))',
             "gt", float(st["STOREFRONT_ERRORS_MAX"]), "0m", "OK", "storefront", "page",
             f"The storefront logged more than {st['STOREFRONT_ERRORS_MAX']} error(s) in {sw}.", st, _seconds(sw)),
        _new("storefront-outbox-stuck", "storefront orders waiting too long", "storefront",
             'max by (deployment_environment) (storefront_outbox_oldest_age{deployment_environment="prod"})',
             "gt", float(st["STOREFRONT_OUTBOX_AGE_S"]), st["STOREFRONT_OUTBOX_FOR"], "OK", "storefront", "page",
             f"A storefront order has waited more than {st['STOREFRONT_OUTBOX_AGE_S']} s for main to place it.", st, 300),
    ]


def _bare_absent(expr: str) -> bool:
    """An expression that is only absent()/absent_over_time(): no rows at all while the series is there."""
    return bool(re.fullmatch(r"\s*absent(_over_time)?\(.*\)\s*", expr, re.S)) and " or " not in expr


def build(st: dict[str, str] | None = None) -> dict:
    st = st or settings()
    allow = allowlist()
    home = yaml.safe_load(HOME_RULES.read_text())
    by_uid = {r["uid"]: r for g in home["groups"] for r in g["rules"]}
    rules = []
    for uid, grp in CARRIED.items():
        if uid not in by_uid:
            raise SystemExit(f"{uid}: no longer in {HOME_RULES.name}; remove it from CARRIED")
        bad = []
        for d in by_uid[uid]["data"]:
            if d["datasourceUid"] != "__expr__":
                if "expr" not in d["model"] or "{service_name" in d["model"]["expr"] and "|~" in d["model"]["expr"]:
                    bad.append("a log query")
                else:
                    bad += foreign(d["model"]["expr"], allow)
        if bad:
            raise SystemExit(f"{uid}: reads {sorted(set(bad))}, which the cloud set does not carry (observability/otel-cloud.yaml)")
        rules.append(_cloud_rule(by_uid[uid], grp, st))
    rules += cloud_only_rules(st)
    for r in rules:
        if r["noDataState"] == "Alerting" and any(_bare_absent(dq["model"].get("expr", "")) for dq in r["data"] if dq["datasourceUid"] != "__expr__"):
            raise SystemExit(f"{r['uid']}: an absent*() rule with noDataState Alerting fires while the series is healthy "
                             "(absent returns no rows then); use noDataState OK (absent already returns 1 when it is missing)")
        for dq in r["data"]:
            if dq["datasourceUid"] != "__expr__":
                bad = foreign(dq["model"]["expr"], allow)
                if bad:
                    raise SystemExit(f"{r['uid']}: reads {bad}, which the cloud set does not carry")
    for r in rules:   # every cloud page names its environment, and it is prod (the cloud set is prod only)
        if (r.get("labels") or {}).get("deployment_environment") != "prod":
            raise SystemExit(f"{r['uid']}: no deployment_environment=prod label: its page could not say PROD first")
    rules.sort(key=lambda r: (r["ruleGroup"], r["uid"]))
    groups = []
    for title in GROUPS.values():
        rs = [r for r in rules if r["ruleGroup"] == title]
        if rs:
            groups.append({"title": title, "folderUid": st["FOLDER_UID"], "interval": int(st["EVAL_INTERVAL_S"]), "rules": rs})
    settings_pushover = {"apiToken": "${PUSHOVER_APP_TOKEN}", "userKey": "${PUSHOVER_USER_KEY}", "sound": "siren",
                         "priority": "1", "okPriority": "0", "retry": "60", "expire": "3600",
                         "title": ENV_PREFIX + '{{ if gt (len .Alerts.Firing) 0 }}Quicc OUTSIDE · {{ len .Alerts.Firing }} problem(s){{ else }}Quicc · back to normal{{ end }}',
                         "message": '{{ range .Alerts.Firing }}PROBLEM · {{ index .Labels "alertname" }}\n{{ index .Annotations "summary" }}\n{{ end }}{{ range .Alerts.Resolved }}FIXED · {{ index .Labels "alertname" }}\n{{ end }}'}
    if st["PUSHOVER_DEVICE"]:
        settings_pushover["device"] = st["PUSHOVER_DEVICE"]
    return {
        "_about": "Generated by observability/grafana_cloud_rules.py from grafana/provisioning/alerting/rules.yaml; do not edit by hand.",
        "settings": st,
        "folder": {"uid": st["FOLDER_UID"], "title": st["FOLDER_TITLE"]},
        "ruleGroups": groups,
        "contactPoint": {"name": st["CONTACT_POINT"], "type": "pushover", "settings": settings_pushover, "disableResolveMessage": False},
        "policy": {
            "receiver": st["CONTACT_POINT"], "group_by": ["deployment_environment", "alertname", "tenant"], "group_wait": "30s", "group_interval": "2m",
            "repeat_interval": st["REPEAT_INTERVAL"],
        },
    }


def render(st: dict[str, str] | None = None) -> str:
    return json.dumps(build(st), indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true", help="rewrite grafana-cloud/alert-rules.json")
    ap.add_argument("--check", action="store_true", help="exit 1 when the committed file is not what the rules make")
    ap.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a setting (see SETTINGS)")
    a = ap.parse_args(argv)
    ov = dict(s.split("=", 1) for s in a.set)
    text = render(settings(os.environ, ov))
    if a.check:
        if not OUT.exists() or OUT.read_text() != render(settings({}, {})):
            print(f"{OUT} is stale: run python3 observability/grafana_cloud_rules.py --write", file=sys.stderr)
            return 1
        return 0
    if a.write:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(text)
        print(f"wrote {OUT}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
