"""The dev trim in home's collector (CARD-216): dev telemetry is sampled / dropped / relabelled, prod and staging are not.

    uv run --with pytest --with pyyaml pytest observability/tests/test_dev_trim.py -q

Why: measured 2026-11-28, dev = 162k series and ~80M spans a day (grace's test runs) against prod's 19k and 1.5M.

Pure checks: the dev pipelines and the one filter prod / staging pass through; every setting is in the config with its
default, in docker-compose.yml with the same default, and in the README.

With Docker (the stack's own collector image, host network, every exporter swapped for a file: the helpers of
test_cloud_pipelines.py): `otelcol validate`; a live collector fed dev, staging, prod and unlabelled spans / logs / metrics
asserting dev is sampled (whole traces), logs below warn dropped, per-test labels dropped and series that collapse sent
once, and prod / staging / unlabelled byte-for-byte what was sent; and the knobs: sampling 100 and severity 1 keep
dev whole, DEV_TELEMETRY_ENV moves what counts as dev.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time

import pytest
import yaml

import cloud_sample
from test_cloud_pipelines import (CLOUD_CFG, COLLECTOR, HOME, HOME_CFG, IMG, OBS, TOKEN, Collector, _pattrs, _res, log_bodies,
                                  metric_points, needs_docker, span_names, wait_until)

DEFAULTS = {"DEV_TELEMETRY_ENV": "dev", "DEV_TRACE_SAMPLE_PERCENT": "2", "DEV_LOG_MIN_SEVERITY": "13",
            "DEV_METRICS_INTERVAL": "60s", "DEV_METRIC_DROP_VALUES": "^t-"}
DEV_PIPES = {"traces/dev", "metrics/dev", "logs/dev"}


# ---------------------------------------------------------------------------------------------------- pure checks

def test_dev_has_its_own_pipelines_and_the_rest_pass_one_filter():
    p = HOME["service"]["pipelines"]
    assert set(p) >= DEV_PIPES
    assert p["traces/dev"]["processors"] == ["memory_limiter", "resource", "filter/only_dev", "probabilistic_sampler/dev", "batch"]
    assert p["metrics/dev"]["processors"] == ["memory_limiter", "resource", "filter/only_dev", "transform/dev_labels",
                                              "interval/dev", "batch"]
    assert p["logs/dev"]["processors"] == ["memory_limiter", "resource", "filter/only_dev", "filter/dev_logs_min_severity", "batch"]
    for sig in ("traces", "metrics", "logs"):
        # `resource` first (it copies deployment.environment.name), then the filter that drops dev only, then nothing else
        assert p[sig]["processors"] == ["memory_limiter", "resource", "filter/not_dev", "batch"], sig
        assert p[f"{sig}/dev"]["exporters"] == p[sig]["exporters"], "dev goes to the same stores"
        assert p[sig]["receivers"] == p[f"{sig}/dev"]["receivers"] == ["otlp"]
    procs = HOME["processors"]
    for sig, path in (("traces", "span"), ("metrics", "datapoint"), ("logs", "log_record")):
        assert len(procs["filter/not_dev"][sig][path]) == 1 and "== " in procs["filter/not_dev"][sig][path][0]
        assert len(procs["filter/only_dev"][sig][path]) == 1 and "!= " in procs["filter/only_dev"][sig][path][0]


def test_the_cloud_file_is_untouched_by_the_trim():
    """The cloud pipelines (CARD-213) take the raw feed; the trim must not be in their file or their processors."""
    cloud = yaml.safe_load(CLOUD_CFG.read_text())
    assert "DEV_" not in CLOUD_CFG.read_text()
    assert not set(cloud["processors"]) & set(HOME["processors"])


def test_every_setting_has_a_default_in_the_config_the_compose_file_and_the_readme():
    cfg = HOME_CFG.read_text()
    env = COLLECTOR["environment"]
    readme = (OBS / "README.md").read_text()
    names = set(re.findall(r"\$\{env:(DEV_[A-Z_]+):-", cfg))
    assert names == {"DEV_TELEMETRY_ENV", "DEV_TRACE_SAMPLE_PERCENT", "DEV_LOG_MIN_SEVERITY", "DEV_METRIC_DROP_LABELS",
                     "DEV_METRIC_DROP_VALUES", "DEV_METRICS_INTERVAL"}
    for n in names:
        defaults = set(re.findall(r"\$\{env:%s:-([^}]*)\}" % n, cfg))
        assert len(defaults) == 1, f"{n}: one default in the config, not {defaults}"
        assert env[n] == "${%s:-%s}" % (n, defaults.pop()), f"{n}: the compose default differs from the config's"
        assert f"`{n}`" in readme, f"{n} is not documented in observability/README.md"
    for n, v in DEFAULTS.items():
        assert env[n] == "${%s:-%s}" % (n, v)
    assert "OTLP_BEARER_TOKEN" in env, "the sibling settings are still there"


# ---------------------------------------------------------------------------------------------------- the feed

def _tid(i: int, tag: str) -> str:
    return hashlib.sha256(f"{tag}-{i}".encode()).hexdigest()[:32]


def _spans(env: str | None, n: int, tag: str) -> dict:
    """n traces of two spans each (a root, and a child from another service) for one environment."""
    now = time.time_ns()

    def sp(t, s, name, parent=""):
        d = {"traceId": t, "spanId": s, "name": name, "kind": 2, "startTimeUnixNano": str(now - 1_000_000),
             "endTimeUnixNano": str(now), "status": {"code": 1}}
        if parent:
            d["parentSpanId"] = parent
        return d
    roots, kids = [], []
    for i in range(n):
        t = _tid(i, tag)
        roots.append(sp(t, f"{i:016x}", f"{tag} root {i}"))
        kids.append(sp(t, f"{i + 10**7:016x}", f"{tag} child {i}", f"{i:016x}"))
    res = _res(env, "quicc-main") if env else {"attributes": cloud_sample.kv({"service.name": "nolabel"})}
    res2 = _res(env, "quicc-agent") if env else {"attributes": cloud_sample.kv({"service.name": "nolabel2"})}
    return {"resourceSpans": [{"resource": res, "scopeSpans": [{"scope": {"name": "t"}, "spans": roots}]},
                              {"resource": res2, "scopeSpans": [{"scope": {"name": "t"}, "spans": kids}]}]}


def _logs(env: str | None, tag: str, key: str = "deployment.environment.name") -> dict:
    def rec(sev, text):
        return {"timeUnixNano": str(time.time_ns()), "severityNumber": sev, "severityText": text,
                "body": {"stringValue": f"{tag} {text.lower()} {sev}"}}
    res = _res(env, "quicc-main", key=key) if env else {"attributes": cloud_sample.kv({"service.name": "nolabel"})}
    return {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [
        rec(1, "TRACE"), rec(5, "DEBUG"), rec(9, "INFO"), rec(12, "INFO4"), rec(13, "WARN"), rec(17, "ERROR"), rec(21, "FATAL"),
        rec(0, "error"), rec(0, "debug")]}]}]}


KEPT_AT_WARN = {"warn 13", "error 17", "fatal 21", "error 0"}


def _suffixes(batches, tag):
    return {b[len(tag) + 1:] for b in log_bodies(batches) if b.startswith(tag + " ")}


def _gauge(name: str, rattrs: dict, points: list[tuple[dict, float]], kind="gauge") -> dict:
    dps = [{"attributes": cloud_sample.kv(a), "timeUnixNano": str(time.time_ns()), "asDouble": v} for a, v in points]
    body = {"gauge": {"dataPoints": dps}}
    return {"resourceMetrics": [{"resource": {"attributes": cloud_sample.kv({"service.name": "quicc-main", **rattrs})},
                                 "scopeMetrics": [{"scope": {"name": "t"}, "metrics": [{"name": name, **body}]}]}]}


def _series(batches, name):
    """{sorted point labels + resource labels: [values in arrival order]} for one metric."""
    out = {}
    for r, n, _, p in metric_points(batches):
        if n == name:
            out.setdefault(tuple(sorted({**r, **_pattrs(p)}.items())), []).append(p["asDouble"])
    return out


def _collector(tmp_path, **env):
    return Collector(tmp_path, [HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": TOKEN, **env}, cloud_to_file=False)


# ---------------------------------------------------------------------------------------------------- with Docker

@needs_docker
def test_otelcol_validates_with_the_defaults_and_with_every_setting_changed():
    def validate(env: dict):
        envargs = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        cmd = ["docker", "run", "--rm", "--network", "none", *envargs,
               "-v", f"{HOME_CFG}:/cfg/home.yaml:ro", "-v", f"{CLOUD_CFG}:/cfg/cloud.yaml:ro", IMG,
               "validate", "--config=/cfg/home.yaml", "--config=/cfg/cloud.yaml"]
        # a validate takes ~1 s; nightly 20261202-030009 saw one `docker run` stall past 120 s on a loaded grace (config
        # fine: the first call and the retry passed). A stalled docker is retried once; a real refusal is never retried.
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    r = validate({"OTLP_BEARER_TOKEN": TOKEN})
    assert r.returncode == 0, r.stdout + r.stderr
    r = validate({"OTLP_BEARER_TOKEN": TOKEN, "DEV_TELEMETRY_ENV": "test", "DEV_TRACE_SAMPLE_PERCENT": "0.5",
                  "DEV_LOG_MIN_SEVERITY": "17", "DEV_METRICS_INTERVAL": "30s", "DEV_METRIC_DROP_VALUES": "^(t|x)-",
                  "DEV_METRIC_DROP_LABELS": "^(host[.]name)"})
    assert r.returncode == 0, r.stdout + r.stderr


@needs_docker
def test_dev_is_trimmed_and_prod_staging_and_unlabelled_are_untouched(tmp_path):
    c = _collector(tmp_path, DEV_METRICS_INTERVAL="2s")      # the other settings stay at their defaults
    n_dev, n_other = 2000, 60
    try:
        # spans: dev 2 % (whole traces), the rest all of it; the old key (deployment.environment) counts for dev too
        for env, tag, n in (("dev", "dev", n_dev), ("prod", "prod", n_other), ("staging", "stg", n_other), (None, "nolabel", n_other)):
            assert c.post("traces", _spans(env, n, tag)) == 200
        # logs, every level, for each
        for env, tag in (("dev", "dev"), ("prod", "prod"), ("staging", "stg"), (None, "nolabel")):
            assert c.post("logs", _logs(env, tag)) == 200
        assert c.post("logs", _logs("dev", "devold", key="deployment.environment")) == 200
        assert c.post("logs", _logs("prod", "prodold", key="deployment.environment")) == 200

        wait_until(lambda: len([n for n in span_names(c.read("home_traces")) if n.startswith("nolabel root")]) == n_other, 60,
                   "the unlabelled spans")
        wait_until(lambda: "prodold" in {b.split()[0] for b in log_bodies(c.read("home_logs"))} and
                   "devold" in {b.split()[0] for b in log_bodies(c.read("home_logs"))}, 30, "the logs")
        time.sleep(3)    # a second look for anything late: the batch window is 5 s, the file flushes in 100 ms

        names = span_names(c.read("home_traces"))
        for tag in ("prod", "stg", "nolabel"):
            assert sum(1 for n in names if n.startswith(f"{tag} root")) == n_other
            assert sum(1 for n in names if n.startswith(f"{tag} child")) == n_other
        roots = {n.split()[-1] for n in names if n.startswith("dev root")}
        kids = {n.split()[-1] for n in names if n.startswith("dev child")}
        assert roots == kids, "a kept dev trace keeps its spans from every service (and only those)"
        assert 5 <= len(roots) <= 100, f"2 % of {n_dev} is about 40, kept {len(roots)}"

        # logs: dev drops below warn (and judges a record with no number by its text); the others keep every level
        logs = c.read("home_logs")
        every = EVERY
        assert _suffixes(logs, "dev") == KEPT_AT_WARN
        assert _suffixes(logs, "devold") == KEPT_AT_WARN
        for tag in ("prod", "prodold", "stg", "nolabel"):
            assert _suffixes(logs, tag) == every, tag

        # metrics
        def feed(env: str, tag: str, **extra):
            return _gauge(f"trim.probe", {"deployment.environment.name": env, "service.instance.id": f"{tag}-inst-{extra.get('n', 0)}",
                                         "host.name": f"{tag}-host", "container.id": f"{tag}-ctr", "tenant": extra.get("rt", "lombardis")},
                          [({"tenant": "lombardis", "k": "stable"}, extra.get("v", 1.0)),
                           ({"tenant": f"t-{tag}{extra.get('n', 0)}", "k": "perTest"}, extra.get("v", 1.0)),
                           ({"tenant": "lombardis", "k": "withId", "container.id": f"c{extra.get('n', 0)}"}, extra.get("v", 1.0))])
        sent = {}
        for env in ("prod", "staging"):
            sent[env] = feed(env, env)
            assert c.post("metrics", sent[env]) == 200
        # dev: three instances / tests post the same series, then a later value from the last: one series, last value
        for i, v in enumerate((1.0, 2.0, 3.0)):
            assert c.post("metrics", feed("dev", "dev", n=i, v=v, rt=f"t-run{i}")) == 200
        wait_until(lambda: any(r.get("deployment.environment") == "dev" for r, *_ in metric_points(c.read("home_metrics"))),
                   30, "the dev metrics")
        time.sleep(5)
        series = _series(c.read("home_metrics"), "trim.probe")
        dev = {k: v for k, v in series.items() if dict(k).get("deployment.environment") == "dev"}
        assert dev, series
        for k in dev:
            labels = dict(k)
            assert not any(str(v).startswith("t-") for v in labels.values()), labels
            assert not {"service.instance.id", "host.name", "container.id"} & set(labels), labels
        # what is left: the stable tenant kept; the per-test points lost their tenant; the per-id point lost its id
        assert {dict(k).get("k") for k in dev} == {"stable", "perTest", "withId"}
        assert any(dict(k).get("tenant") == "lombardis" and dict(k)["k"] == "stable" for k in dev)
        assert all("tenant" not in dict(k) for k in dev if dict(k)["k"] == "perTest")
        # (stable, perTest, withId) came from 3 instances: 3 series, not 9, each at the last value sent
        assert len(dev) == 3, list(dev)
        assert all(v[-1] == 3.0 for v in dev.values()), dev

        # prod and staging: every label as sent
        for env in ("prod", "staging"):
            got = {k: v for k, v in series.items() if dict(k).get("deployment.environment") == env}
            assert len(got) == 3
            for k in got:
                labels = dict(k)
                assert labels["service.instance.id"] == f"{env}-inst-0" and labels["host.name"] == f"{env}-host"
                assert labels["container.id"] in (f"{env}-ctr", "c0")
            assert {dict(k).get("tenant") for k in got} == {"lombardis", f"t-{env}0"}, "a t- tenant outside dev is kept"
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


EVERY = {"trace 1", "debug 5", "info 9", "info4 12", "warn 13", "error 17", "fatal 21", "error 0", "debug 0"}


@needs_docker
def test_100_percent_and_severity_1_keep_dev_whole(tmp_path):
    c = _collector(tmp_path, DEV_TRACE_SAMPLE_PERCENT="100", DEV_LOG_MIN_SEVERITY="1")
    try:
        assert c.post("traces", _spans("dev", 300, "dev")) == 200
        assert c.post("logs", _logs("dev", "dev")) == 200
        wait_until(lambda: _suffixes(c.read("home_logs"), "dev") == EVERY, 30, "dev logs, all levels (severity 1)")
        wait_until(lambda: sum(1 for n in span_names(c.read("home_traces")) if n.startswith("dev ")) == 600, 30,
                   "dev spans at 100 %")
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


@needs_docker
def test_the_environment_name_and_the_other_settings_move_the_trim(tmp_path):
    """DEV_TELEMETRY_ENV=staging: staging is the trimmed one (severity 17, 50 %, labels), dev passes untouched."""
    c = _collector(tmp_path, DEV_TELEMETRY_ENV="staging", DEV_TRACE_SAMPLE_PERCENT="50", DEV_LOG_MIN_SEVERITY="17",
                   DEV_METRICS_INTERVAL="1s")
    try:
        assert c.post("traces", _spans("dev", 50, "dev")) == 200
        assert c.post("traces", _spans("staging", 2000, "stg")) == 200
        assert c.post("logs", _logs("dev", "dev")) == 200
        assert c.post("logs", _logs("staging", "stg")) == 200
        for env in ("dev", "staging"):
            assert c.post("metrics", _gauge("trim.probe", {"deployment.environment.name": env, "service.instance.id": "i1"},
                                            [({"k": "x"}, 1.0)])) == 200
        wait_until(lambda: _suffixes(c.read("home_logs"), "dev") == EVERY, 30, "dev logs, untouched")
        wait_until(lambda: sum(1 for n in span_names(c.read("home_traces")) if n.startswith("dev ")) == 100, 30, "dev spans")
        wait_until(lambda: {r.get("deployment.environment") for r, n, *_ in metric_points(c.read("home_metrics"))
                            if n == "trim.probe"} == {"dev", "staging"}, 30, "both metrics")
        time.sleep(3)
        assert _suffixes(c.read("home_logs"), "stg") == {"error 17", "fatal 21", "error 0"}
        roots = sum(1 for n in span_names(c.read("home_traces")) if n.startswith("stg root"))
        assert 700 <= roots <= 1300, f"50 % of 2000, kept {roots}"
        pts = [r for r, n, *_ in metric_points(c.read("home_metrics")) if n == "trim.probe"]
        assert all("service.instance.id" not in r for r in pts if r["deployment.environment"] == "staging")
        assert all(r["service.instance.id"] == "i1" for r in pts if r["deployment.environment"] == "dev")
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()
