"""Grafana Cloud alert rules (CARD-214): generated from home's rules, never drifting.

    uv run --with pytest --with pyyaml pytest observability/tests/test_cloud_alert_rules.py -q

Pure: no Docker, no Grafana. The committed `grafana-cloud/alert-rules.json` is what `grafana_cloud_rules.py` makes from
home's `rules.yaml` + the cloud filter's allowlist; every rule reads only series the cloud set carries.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

OBS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OBS))
import grafana_cloud_rules as g  # noqa: E402

DEFAULTS = g.settings({}, {})


def test_committed_file_is_what_the_rules_make():
    assert g.OUT.read_text() == g.render(DEFAULTS), "run: python3 observability/grafana_cloud_rules.py --write"
    assert g.main(["--check"]) == 0


def test_a_home_rule_change_without_regenerating_fails(tmp_path, monkeypatch):
    home = yaml.safe_load(g.HOME_RULES.read_text())
    for grp in home["groups"]:
        for r in grp["rules"]:
            if r["uid"] == "quicc-ord-agent-print":
                r["for"] = "17m"  # an edit of home's rule
    edited = tmp_path / "rules.yaml"
    edited.write_text(yaml.safe_dump(home))
    monkeypatch.setattr(g, "HOME_RULES", edited)
    assert g.render(DEFAULTS) != g.OUT.read_text()
    assert g.main(["--check"]) == 1


def test_every_rule_reads_only_the_cloud_set():
    allow = g.allowlist()
    d = json.loads(g.OUT.read_text())
    n = 0
    for grp in d["ruleGroups"]:
        for r in grp["rules"]:
            for q in r["data"]:
                if q["datasourceUid"] == "__expr__":
                    continue
                n += 1
                assert g.foreign(q["model"]["expr"], allow) == [], (r["uid"], q["model"]["expr"])
                assert "staging" not in q["model"]["expr"]
                assert q["datasourceUid"] == DEFAULTS["DATASOURCE_UID"]
    assert n >= 20


def test_a_rule_reading_a_series_the_cloud_lacks_is_refused(monkeypatch):
    home = yaml.safe_load(g.HOME_RULES.read_text())
    for grp in home["groups"]:
        for r in grp["rules"]:
            if r["uid"] == "quicc-ord-agent-print":
                r["data"][0]["model"]["expr"] = "sum(increase(orders_pickup_latency_bucket[10m]))"
    monkeypatch.setattr(g.yaml, "safe_load", lambda t, _l=g.yaml.safe_load, _h=home: _h if "groups" in t else _l(t))
    with pytest.raises(SystemExit, match="does not carry"):
        g.build(DEFAULTS)


def test_the_four_pages_the_owner_asked_for_exist():
    d = json.loads(g.OUT.read_text())
    rules = {r["uid"]: r for grp in d["ruleGroups"] for r in grp["rules"]}
    # CARD-480: main-silent folded into the dead-man's switch (one telemetry-silence page, never two for one gap)
    assert "cloud-main-silent" not in rules and "cloud-silence-pi" not in rules
    dead = rules["cloud-deadman"]
    assert "absent_over_time(main_info" in dead["data"][0]["model"]["expr"] and "[5m]" in dead["data"][0]["model"]["expr"]
    assert dead["noDataState"] == "OK" and dead["for"] == "0m"  # absent returns 1 when missing; no rows when healthy
    assert "cloud-pi-offline" in rules and "sse_connected" in rules["cloud-pi-offline"]["data"][0]["model"]["expr"]
    for uid in ("cloud-ord-agent-print", "cloud-counter-payment-errors", "cloud-money-card-hold-failed", "cloud-storefront-errors"):
        assert uid in rules, uid
    # prod only, routed to the Pushover policy
    for r in rules.values():
        assert r["labels"]["deployment_environment"] == "prod" and r["labels"]["team"] == "orders"
    assert d["policy"]["receiver"] == d["contactPoint"]["name"] and d["contactPoint"]["type"] == "pushover"


def test_every_window_is_a_setting():
    st = g.settings({}, {"DEADMAN_WINDOW": "12m", "PI_OFFLINE_FOR": "7m", "STOREFRONT_OUTBOX_AGE_S": "99"})
    d = g.build(st)
    rules = {r["uid"]: r for grp in d["ruleGroups"] for r in grp["rules"]}
    assert "[12m]" in rules["cloud-deadman"]["data"][0]["model"]["expr"]
    assert rules["cloud-pi-offline"]["for"] == "7m"
    stuck = rules["cloud-storefront-outbox-stuck"]
    assert next(q for q in stuck["data"] if q["refId"] == "C")["model"]["conditions"][0]["evaluator"]["params"] == [99.0]
    with pytest.raises(SystemExit):
        g.settings({}, {"NOT_A_SETTING": "1"})
    with pytest.raises(SystemExit):
        g.build(g.settings({}, {"DEADMAN_WINDOW": "five minutes"}))


def test_env_overrides_apply_only_to_a_regeneration():
    assert g.settings({"QUICC_CLOUD_ALERT_REPEAT_INTERVAL": "2h"})["REPEAT_INTERVAL"] == "2h"
    assert DEFAULTS["REPEAT_INTERVAL"] == "1h"


def test_secrets_are_placeholders_never_values():
    text = g.OUT.read_text()
    assert "${PUSHOVER_APP_TOKEN}" in text and "${PUSHOVER_USER_KEY}" in text


def test_an_absent_rule_never_turns_no_data_into_a_page():
    """ISS: the cloud's dead-man and main-silent rules fired while prod was healthy: absent_over_time() returns no rows
    when the series is there, Grafana reads that as NoData, and noDataState Alerting paged. absent already returns 1
    when the series is missing, so such a rule must say NoData = OK."""
    doc = g.build(DEFAULTS)
    absent = [r for grp in doc["ruleGroups"] for r in grp["rules"]
              if any(g._bare_absent(d["model"].get("expr", "")) for d in r["data"] if d["datasourceUid"] != "__expr__")]
    assert {r["uid"] for r in absent} >= {"cloud-deadman"}
    assert all(r["noDataState"] == "OK" for r in absent)


def test_the_generator_refuses_an_absent_rule_with_no_data_alerting(monkeypatch):
    real = g.cloud_only_rules
    def bad(st):
        rs = real(st)
        rs[0]["noDataState"] = "Alerting"
        return rs
    monkeypatch.setattr(g, "cloud_only_rules", bad)
    with pytest.raises(SystemExit, match="noDataState"):
        g.build(DEFAULTS)


def test_the_storefront_page_names_the_route_and_skips_the_posthog_relay():
    """ISS-382: the page said only "more than 0 error(s)" and fired every night PostHog's hours timer stopped it."""
    d = json.loads(g.OUT.read_text())
    r = next(r for grp in d["ruleGroups"] for r in grp["rules"] if r["uid"] == "cloud-storefront-errors")
    expr = r["data"][0]["model"]["expr"]
    assert "by (deployment_environment, route, kind)" in expr and 'route!~"/api/ph/.*"' in expr
    assert "$labels.route" in r["annotations"]["summary"] and "$values.A" in r["annotations"]["summary"]
    off = g.build(g.settings({}, {"STOREFRONT_ERRORS_IGNORE_ROUTES": ""}))
    r2 = next(r for grp in off["ruleGroups"] for r in grp["rules"] if r["uid"] == "cloud-storefront-errors")
    assert "route!~" not in r2["data"][0]["model"]["expr"]
    assert "alertname" in d["contactPoint"]["settings"]["title"] and "problem(s)" not in d["contactPoint"]["settings"]["title"]
