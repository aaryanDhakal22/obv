"""Routing v2 of the cloud copy (CARD-445; .dev/notes/swarm-20261208/METRICS-ROUTING.md): behind ONE flag, CLOUD_ROUTING,
whose default (v1) is what left home before the flag existed.

    uv run --with pytest --with pyyaml pytest observability/tests/test_cloud_routing.py -q

v2 adds metrics/cloud_v2 (the SLO histograms folded to the store, and the health series added after CARD-213) and moves
traces from traces/cloud (failed only) to traces/cloud_v2 (failed OR slow OR a baseline percent), so a trace goes once.

Pure checks: the gates, the v2 allowlist kept apart from v1's, the settings' defaults in the config, the compose file and
the README. With the stack's collector binary (test_cloud_pipelines.otelcol()): `otelcol validate` of home's and the box's
files under v2; a live collector with the flag unset sends exactly v1's share (no v2 series, no slow trace, a failed trace
once); with v2: the v2 series arrive folded (labels, summed counts and buckets), traces are failed + slow (+ baseline),
each once, and the whole cloud set stays inside its series budget.
"""
from __future__ import annotations

import re
import time

import pytest

import cloud_sample
from test_cloud_pipelines import (ALLOW, BOX, CLOUD, CLOUD_CFG, COLLECTOR, HOME_CFG, OBS, TOKEN, Collector, _pattrs, _res,
                                  metric_points, needs_docker, otelcol_validate, span_names, wait_until)

V2 = set(CLOUD["processors"]["filter/cloud_v2_metrics"]["metrics"]["include"]["metric_names"])
SLO = {"orders.pickup.latency", "orders.dispatch.latency", "orders.print.seconds", "floor.accept.seconds",
       "lease.renew.duration", "storefront.request.duration"}
DEFAULTS = {"CLOUD_ROUTING": "v1", "CLOUD_TRACE_SLOW_MS": "2000", "CLOUD_TRACE_BASELINE_PERCENT": "1"}
# The cloud's whole metric set (v1 + v2) on the modelled prod sample. Grafana Cloud's free tier is 10,000 active series;
# home's other copy (the homelab watcher, INFRA Q2) may share the stack, so Quicc keeps to a tenth of it.
SERIES_BUDGET = 1000
STORE = {"deployment.environment", "tenant", "location", "site"}


# ---------------------------------------------------------------------------------------------------- pure checks

def test_the_v2_pipelines_open_only_on_the_flag():
    p = CLOUD["service"]["pipelines"]
    assert p["traces/cloud_v2"]["processors"] == ["memory_limiter", "filter/routing_v2", "filter/only_prod",
                                                  "tail_sampling/cloud_v2", "batch/cloud"]
    assert p["metrics/cloud_v2"]["processors"] == ["memory_limiter", "filter/routing_v2", "filter/only_prod",
                                                   "filter/cloud_v2_metrics", "transform/cloud_labels",
                                                   "transform/cloud_slo", "interval/cloud", "batch/cloud"]
    # v1's metrics and logs are as they were; its traces close under v2 (traces/cloud_v2 sends the failed ones then)
    assert "filter/routing_v1" in p["traces/cloud"]["processors"]
    assert not any(x.startswith("filter/routing") for x in p["metrics/cloud"]["processors"] + p["logs/cloud"]["processors"])
    pr = CLOUD["processors"]
    off_unless_v2 = '"${env:CLOUD_ROUTING:-v1}" != "v2"'
    assert pr["filter/routing_v2"]["traces"]["span"] == [off_unless_v2]
    assert pr["filter/routing_v2"]["metrics"]["datapoint"] == [off_unless_v2]
    assert pr["filter/routing_v1"] == {"error_mode": "ignore", "traces": {"span": ['"${env:CLOUD_ROUTING:-v1}" == "v2"']}}
    # v2's sampler keeps v1's rule (errors) first: under v2 no failed trace is lost
    pol = pr["tail_sampling/cloud_v2"]["policies"]
    assert pol[0] == pr["tail_sampling/only_failed"]["policies"][0]
    assert [x["type"] for x in pol] == ["status_code", "latency", "probabilistic"]


def test_the_v2_series_are_not_v1_series():
    """A name in both allowlists would reach Grafana twice (two pipelines, one exporter): duplicate samples."""
    assert not V2 & ALLOW, V2 & ALLOW
    assert SLO <= V2
    # every SLO histogram has its fold, and nothing else is folded there
    stm = " ".join(CLOUD["processors"]["transform/cloud_slo"]["metric_statements"][0]["statements"])
    assert set(re.findall(r'metric\.name == "([^"]+)"', stm)) == SLO
    for s in CLOUD["processors"]["transform/cloud_slo"]["metric_statements"][0]["statements"]:
        kept = set(re.findall(r'"([a-z_.]+)"', s.split("]")[0].split("[")[1]))
        assert "deployment.environment" in kept and len(kept - STORE) <= 1, s


def test_every_routing_setting_has_one_default_in_the_config_the_compose_file_and_the_readme():
    cfg = CLOUD_CFG.read_text()
    env = COLLECTOR["environment"]
    readme = (OBS / "README.md").read_text()
    for n, v in DEFAULTS.items():
        assert set(re.findall(r"\$\{env:%s:-([^}]*)\}" % n, cfg)) == {v}, n
        assert env[n] == "${%s:-%s}" % (n, v), f"{n}: the compose default differs from the config's"
        assert f"`{n}`" in readme, f"{n} is not documented in observability/README.md"


# ---------------------------------------------------------------------------------------------------- a live collector

def _span(trace: str, span: str, name: str, *, error: bool = False, ms: int = 1, parent: str = "") -> dict:
    now = time.time_ns()
    s = {"traceId": trace, "spanId": span, "name": name, "kind": 2, "startTimeUnixNano": str(now - ms * 1_000_000),
         "endTimeUnixNano": str(now), "status": {"code": 2 if error else 1}}
    if parent:
        s["parentSpanId"] = parent
    return s


FAST, SLOW, FAILED, DEV_SLOW = "1" * 32, "2" * 32, "3" * 32, "4" * 32


def traces_payload() -> dict:
    """A fast ok trace, a slow ok trace (5 s), a failed one (the error in the agent's span) and a slow dev one."""
    return {"resourceSpans": [
        {"resource": _res("prod", "quicc-main"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(FAST, "a" * 16, "fast ok"),
            _span(SLOW, "b" * 16, "slow ok root", ms=5000), _span(SLOW, "c" * 16, "slow ok child", ms=10, parent="b" * 16),
            _span(FAILED, "d" * 16, "failed root")]}]},
        {"resource": _res("prod", "quicc-agent"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(FAILED, "e" * 16, "print failed", error=True, parent="d" * 16)]}]},
        {"resource": _res("dev", "quicc-main"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(DEV_SLOW, "f" * 16, "dev slow", ms=5000)]}]},
    ]}


def fence(n: int) -> dict:
    """A failed prod trace of its own: once it reaches the cloud, everything posted before it has had its turn too."""
    t = f"{n:032x}"
    return {"resourceSpans": [{"resource": _res("prod", "quicc-main"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
        _span(t, f"{n:016x}", f"fence {n}", error=True)]}]}]}


def _env(**extra) -> dict:
    # the dev trim off and short windows: this is about the cloud
    return {"OTLP_BEARER_TOKEN": TOKEN, "CLOUD_METRICS_INTERVAL": "3s", "CLOUD_TRACE_DECISION_WAIT": "1s",
            "DEV_TRACE_SAMPLE_PERCENT": "100", "DEV_LOG_MIN_SEVERITY": "1", "DEV_METRICS_INTERVAL": "1s", **extra}


def _send(c: Collector) -> dict:
    sample = cloud_sample.metrics_payload(envs=("prod", "dev"))
    assert c.post("metrics", sample) == 200
    assert c.post("traces", traces_payload()) == 200
    return sample


def _settle(c: Collector, n: int):
    assert c.post("traces", fence(n)) == 200
    wait_until(lambda: f"fence {n}" in span_names(c.read("cloud_traces")), 40, f"fence {n} at the cloud")


@needs_docker
def test_otelcol_validates_v2_at_home_and_on_the_box():
    env = {"OTLP_BEARER_TOKEN": TOKEN, "CLOUD_ROUTING": "v2", "CLOUD_TRACE_SLOW_MS": "1500",
           "CLOUD_TRACE_BASELINE_PERCENT": "0"}
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], env)
    assert r.returncode == 0, r.stdout + r.stderr
    if BOX.is_dir():
        r = otelcol_validate([BOX / "otel-collector-box.yaml", BOX / "otel-cloud.yaml"], env)
        assert r.returncode == 0, r.stdout + r.stderr


@needs_docker
def test_without_the_flag_the_cloud_gets_exactly_v1(tmp_path):
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], _env())
    try:
        _send(c)
        wait_until(lambda: span_names(c.read("cloud_traces")) == ["failed root", "print failed"], 30, "the failed trace")
        wait_until(lambda: {n for _, n, _, _ in metric_points(c.read("cloud_metrics"))} >= {"orders.unacked", "sse.connected"},
                   30, "v1's metrics")
        _settle(c, 1)
        # the failed trace once (not once per pipeline), no slow or fast ok trace, no v2 series, no histogram
        assert span_names(c.read("cloud_traces")) == ["failed root", "fence 1", "print failed"]
        pts = list(metric_points(c.read("cloud_metrics")))
        assert {n for _, n, _, _ in pts} <= ALLOW
        assert {k for _, _, k, _ in pts} <= {"gauge", "sum"}
        # home still gets everything, the v2 series included
        assert SLO <= {n for _, n, _, _ in metric_points(c.read("home_metrics"))}
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


@needs_docker
def test_v2_sends_the_slo_histograms_folded_and_the_newer_series(tmp_path):
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], _env(CLOUD_ROUTING="v2", CLOUD_TRACE_BASELINE_PERCENT="0"))
    try:
        sample = _send(c)
        want_v2 = {n for r, n, _, _ in metric_points([sample]) if r.get("deployment.environment.name") == "prod"} & V2
        assert want_v2 == V2, V2 - want_v2      # the model emits every v2 name (cloud_sample.py)
        wait_until(lambda: {n for _, n, _, _ in metric_points(c.read("cloud_metrics"))} >= V2 | {"orders.unacked"}, 40,
                   "v1 + v2 metrics")
        pts = list(metric_points(c.read("cloud_metrics")))
        assert {r.get("deployment.environment") for r, *_ in pts} == {"prod"}
        assert {n for _, n, _, _ in pts} <= ALLOW | V2
        for r, n, kind, p in pts:
            assert set(r) <= {"service.name", "deployment.environment"}, (n, r)
            if n in SLO:
                assert kind == "histogram", n
                assert set(_pattrs(p)) - STORE <= {"channel", "source", "result"}, (n, _pattrs(p))
            else:
                assert kind in ("gauge", "sum"), n

        def hist(name: str) -> list[dict]:
            return [p for _, n, _, p in pts if n == name]
        # one label of their own at most, the rest summed: counts and buckets add up (each modelled point counts 3)
        assert {_pattrs(p)["channel"] for p in hist("orders.pickup.latency")} == {"web", "operator", "vendor", "none"}
        assert all(_pattrs(p)["tenant"] == "lombardis" for p in hist("orders.pickup.latency"))
        prints = hist("orders.print.seconds")
        assert {_pattrs(p)["source"] for p in prints} == {"online", "web", "counter"}
        assert all("result" not in _pattrs(p) for p in prints)
        assert {int(p["count"]) for p in prints} == {9}, "3 results x 3 each, summed"
        for p in prints:
            assert sum(int(b) for b in p["bucketCounts"]) == 9
        sf = hist("storefront.request.duration")
        assert sf and all(set(_pattrs(p)) <= {"deployment.environment"} for p in sf)
        assert {int(p["count"]) for p in sf} == {15 * 3 * 3}, "15 routes x 3 statuses, 3 each"
        assert {_pattrs(p)["result"] for p in hist("lease.renew.duration")} == {"ok", "lost", "error"}

        series = cloud_sample.prom_series(c.read("cloud_metrics"), with_resource_labels=False)
        print(f"modelled prod sample: {len(series)} series to Grafana Cloud with routing v2")
        assert len(series) < SERIES_BUDGET, len(series)
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


@needs_docker
def test_v2_sends_failed_and_slow_traces_once_and_no_fast_ok_one(tmp_path):
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], _env(CLOUD_ROUTING="v2", CLOUD_TRACE_BASELINE_PERCENT="0"))
    try:
        _send(c)
        want = ["failed root", "print failed", "slow ok child", "slow ok root"]
        wait_until(lambda: sorted(span_names(c.read("cloud_traces"))) == sorted(want), 30, "the failed and slow traces")
        _settle(c, 2)
        assert sorted(span_names(c.read("cloud_traces"))) == sorted(want + ["fence 2"]), "each once, no fast ok, no dev"
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


@needs_docker
def test_v2_baseline_100_sends_every_prod_trace_once(tmp_path):
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], _env(CLOUD_ROUTING="v2", CLOUD_TRACE_BASELINE_PERCENT="100",
                                                        CLOUD_TRACE_SLOW_MS="600000"))
    try:
        _send(c)
        want = ["failed root", "fast ok", "print failed", "slow ok child", "slow ok root"]
        wait_until(lambda: sorted(span_names(c.read("cloud_traces"))) == sorted(want), 30, "every prod trace")
        _settle(c, 3)
        assert sorted(span_names(c.read("cloud_traces"))) == sorted(want + ["fence 3"]), "each once, no dev"
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


@needs_docker
def test_the_box_collector_under_v2_sends_the_slo_histograms(tmp_path):
    """Home down: the box's collector (the same cloud file) carries v2 when its env says so."""
    if not BOX.is_dir():
        pytest.skip("no quicc-ops checkout around observability/")
    c = Collector(tmp_path, [BOX / "otel-collector-box.yaml", BOX / "otel-cloud.yaml"],
                  {"OTLP_BEARER_TOKEN": TOKEN, "CLOUD_TRACE_DECISION_WAIT": "1s", "CLOUD_METRICS_INTERVAL": "2s",
                   "CLOUD_ROUTING": "v2"}, box=True)
    try:
        assert c.post("metrics", cloud_sample.metrics_payload(envs=("prod",))) == 200
        wait_until(lambda: {n for _, n, _, _ in metric_points(c.read("cloud_metrics"))} >= SLO, 30, "the box's SLO histograms")
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()

