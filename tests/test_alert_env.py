"""Every page says its environment first, and only prod pages (the owner, 2026-12-10: "a lot of the times the alerts
I'm actually getting are from staging and not even prod ... so I don't get a false trigger at 3 a.m.").

    uv run --with pytest --with pyyaml pytest observability/tests/test_alert_env.py -q

A ratchet over home's alerting provisioning and the generated Grafana Cloud file:
  - every Pushover contact point's title starts with the environment (ENV_PREFIX: "PROD · ...", "STAGING · ...");
  - every route that reaches a Pushover contact point is pinned to deployment_environment = prod (staging and dev
    route nowhere: the owner, 2026-11-13), and groups by the environment, so the title's label is the group's;
  - every rule can name its environment: a static deployment_environment label, or every query keeps the label
    (`by (... deployment_environment ...)`, or an absent*() selector with deployment_environment="...");
  - every Grafana Cloud rule is labelled prod and the cloud policy groups by the environment.
A new contact point, route or rule that breaks one of these fails here. Pure: no Docker, no Grafana.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

OBS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OBS))
import grafana_cloud_rules as g  # noqa: E402

ALERTING = OBS / "grafana" / "provisioning" / "alerting"
CONTACTS = yaml.safe_load((ALERTING / "contactpoints.yaml").read_text())
POLICIES = yaml.safe_load((ALERTING / "policies.yaml").read_text())
RULES = yaml.safe_load((ALERTING / "rules.yaml").read_text())
CLOUD = json.loads(g.OUT.read_text())


def pushover_receivers() -> set[str]:
    return {cp["name"] for cp in CONTACTS["contactPoints"] for r in cp["receivers"] if r["type"] == "pushover"}


def test_every_pushover_title_starts_with_the_environment():
    titles = [(cp["name"], r["settings"].get("title", "")) for cp in CONTACTS["contactPoints"] for r in cp["receivers"]
              if r["type"] == "pushover"]
    titles.append((CLOUD["contactPoint"]["name"], CLOUD["contactPoint"]["settings"].get("title", "")))
    assert titles, "no Pushover contact point found"
    for name, title in titles:
        assert title.startswith(g.ENV_PREFIX), f"{name}: the title must start with the environment ({g.ENV_PREFIX!r})"


def _routes(node: dict, inherited: list | None = None):
    """Every route, with the matchers of its parents (a child matches only what its parents matched)."""
    inherited = inherited or []
    for r in node.get("routes") or []:
        m = inherited + [tuple(x) for x in r.get("object_matchers") or []]
        yield r, m
        yield from _routes(r, m)


def test_only_prod_reaches_a_phone():
    pushers = pushover_receivers()
    root = POLICIES["policies"][0]
    assert root["receiver"] not in pushers, "the root route would page for anything (staging and unlabelled too)"
    reach = [(r, m) for r, m in _routes(root) if r.get("receiver") in pushers]
    assert reach, "no route pages at all"
    for r, m in reach:
        assert ("deployment_environment", "=", "prod") in m, f"a route to {r['receiver']} is not pinned to prod: {m}"
        assert "deployment_environment" in (r.get("group_by") or []), \
            f"a route to {r['receiver']} does not group by the environment: its title could read ENV?"


def test_a_silent_telemetry_path_is_not_paged_every_hour_and_everything_else_still_is():
    """ISS-330: "prod telemetry not reaching home" stands for as long as the cloud box serves; it paged every hour."""
    def lands(labels: dict) -> dict:
        """The first route whose matchers all fit (Grafana's rule for routes without `continue`)."""
        return next(r for r in POLICIES["policies"][0]["routes"]
                    if all(op == "=" and labels.get(k) == v for k, op, v in r["object_matchers"]))
    home = yaml.safe_load((ALERTING / "rules.yaml").read_text())
    rules = {r["uid"]: {"deployment_environment": "prod", **r["labels"]} for g in home["groups"] for r in g["rules"]}
    quiet = {uid for uid, lb in rules.items() if lands(lb)["repeat_interval"] == "12h"}
    assert quiet == {"quicc-telemetry-silent"}
    assert all(lands(lb)["repeat_interval"] == "1h" for uid, lb in rules.items() if uid not in quiet)
    assert lands(rules["quicc-telemetry-silent"])["receiver"] in pushover_receivers(), "it is still paged"


def test_the_cloud_pages_prod_only_and_names_it():
    for grp in CLOUD["ruleGroups"]:
        for r in grp["rules"]:
            assert r["labels"].get("deployment_environment") == "prod", r["uid"]
    assert "deployment_environment" in CLOUD["policy"]["group_by"]


def _queries(rule: dict) -> list[str]:
    # S (the serving side, CARD-481) is one unlabelled number that only feeds the `serving` words, never the condition:
    # it gives an alert no label, so it has no environment to keep.
    return [d["model"].get("expr", "") for d in rule["data"] if d["datasourceUid"] != "__expr__" and d.get("refId") != "S"]


_BY_ENV = re.compile(r"\bby\s*\([^)]*\bdeployment_environment\b[^)]*\)")
_ABSENT_ENV = re.compile(r"^\s*absent(_over_time)?\(.*deployment_environment\s*=\s*\"[a-z]+\"", re.S)


def names_its_env(rule: dict) -> bool:
    if (rule.get("labels") or {}).get("deployment_environment"):
        return True
    return all(_BY_ENV.search(q) or _ABSENT_ENV.search(q) for q in _queries(rule))


@pytest.mark.parametrize("rule", [r for grp in RULES["groups"] for r in grp["rules"]], ids=lambda r: r["uid"])
def test_every_rule_can_name_its_environment(rule):
    assert names_its_env(rule), (
        f"{rule['uid']}: its series lose deployment_environment (sum it `by (deployment_environment, ...)` or give the "
        "rule a static deployment_environment label): its page would read ENV? and route nowhere")


def test_the_ratchet_catches_a_rule_without_its_environment():
    bad = {"uid": "x", "labels": {"team": "orders"},
           "data": [{"datasourceUid": "prometheus", "model": {"expr": "sum(increase(orders_print_failed_total[10m]))"}}]}
    assert not names_its_env(bad)
    bad["data"][0]["model"]["expr"] = "sum by (tenant) (increase(orders_print_failed_total[10m]))"
    assert not names_its_env(bad)
    bad["data"][0]["model"]["expr"] = "sum by (deployment_environment, tenant) (increase(orders_print_failed_total[10m]))"
    assert names_its_env(bad)


def test_the_generator_refuses_a_cloud_rule_without_prod(monkeypatch):
    real = g.cloud_only_rules

    def unlabelled(st):
        rs = real(st)
        rs[0]["labels"].pop("deployment_environment")
        return rs
    monkeypatch.setattr(g, "cloud_only_rules", unlabelled)
    with pytest.raises(SystemExit, match="deployment_environment=prod"):
        g.build(g.settings({}, {}))
