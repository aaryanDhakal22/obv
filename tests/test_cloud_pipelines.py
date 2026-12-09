"""The cloud pipelines (CARD-213, DEC-214): what leaves home for Grafana Cloud, and that home never waits on it.

    uv run --with pytest --with pyyaml pytest observability/tests/test_cloud_pipelines.py -q

Pure checks: home's own pipelines are unchanged; the cloud pipelines have the named filters; the secrets come from env;
the box's copy of otel-cloud.yaml is the same bytes; the home stack keeps 1 week.

With Docker (the stack's own collector image's binary, copied out once and run as a process on free loopback ports:
otelcol() below): `otelcol validate` of home's and the box's config; a live collector fed sample
telemetry (prod + dev + staging; logs at every level; an ok trace, a failed trace, a dev failed trace; the modelled prod
metric sample of cloud_sample.py) with every exporter swapped for a file, asserting what each one received, that the
cloud's metrics stay under 1,000 series and that a series gets one point per interval; the real Grafana exporter sends
Basic auth to its endpoint and only the prod share; a Grafana that never answers (or none set) holds up nothing of
home's; the box's collector refuses a request without the devices' token and filters the same way.
"""
from __future__ import annotations

import base64
import fcntl
import gzip
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

import cloud_sample

OBS = Path(__file__).resolve().parents[1]
OPS = OBS.parent                       # the quicc-ops checkout this repo sits in (deploy/standby is there)
BOX = OPS / "deploy" / "standby"
HOME_CFG = OBS / "otel-collector-config.yaml"
CLOUD_CFG = OBS / "otel-cloud.yaml"
COMPOSE = yaml.safe_load((OBS / "docker-compose.yml").read_text())
COLLECTOR = COMPOSE["services"]["otel-collector"]
IMG = COLLECTOR["image"]
HOME = yaml.safe_load(HOME_CFG.read_text())
CLOUD = yaml.safe_load(CLOUD_CFG.read_text())
TOKEN = "test-otlp-token"
ALLOW = set(CLOUD["processors"]["filter/health_metrics_only"]["metrics"]["include"]["metric_names"])


def _docker() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


DOCKER = _docker()
needs_docker = pytest.mark.skipif(not DOCKER, reason="no Docker here (the gate runs these on grace)")


def wait_until(fn, secs: float = 60, what: str = ""):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    raise AssertionError(f"timed out after {secs:.0f} s waiting for {what}")


# ---------------------------------------------------------------------------------------------------- pure checks

def test_home_pipelines_are_unchanged():
    """Home's own traces / metrics / logs pipelines still take everything to Tempo / Prometheus / Loki: the cloud file
    only adds */cloud pipelines (and the merge of the two files keeps home's lists, maps merge)."""
    p = HOME["service"]["pipelines"]
    # the dev trim (CARD-216, test_dev_trim.py) added one filter that drops dev; prod / staging keep everything else
    assert p["traces"] == {"receivers": ["otlp"], "processors": ["memory_limiter", "resource", "filter/not_dev", "batch"],
                           "exporters": ["otlp/tempo"]}
    assert p["metrics"] == {"receivers": ["otlp"], "processors": ["memory_limiter", "resource", "filter/not_dev", "batch"],
                            "exporters": ["prometheusremotewrite"]}
    assert p["logs"] == {"receivers": ["otlp"], "processors": ["memory_limiter", "resource", "filter/not_dev", "batch"],
                         "exporters": ["otlphttp/loki"]}
    assert set(p) == {"traces", "metrics", "logs", "traces/dev", "metrics/dev", "logs/dev"}
    assert set(CLOUD["service"]) == {"pipelines"}, "the cloud file must not replace home's extensions / telemetry lists"
    # + the routing v2 pipelines (CARD-445), empty unless CLOUD_ROUTING=v2 (test_cloud_routing.py)
    assert set(CLOUD["service"]["pipelines"]) == {"traces/cloud", "metrics/cloud", "logs/cloud", "traces/cloud_v2",
                                                  "metrics/cloud_v2"}
    assert not set(CLOUD.get("receivers", {})) and not set(CLOUD.get("extensions", {}))
    assert not set(CLOUD["processors"]) & set(HOME["processors"]), "no home processor is redefined"


def test_cloud_pipelines_have_the_filters_in_order():
    p = CLOUD["service"]["pipelines"]
    # filter/routing_v1 drops nothing unless CLOUD_ROUTING=v2 (then traces/cloud_v2 sends the failed traces: CARD-445)
    assert p["traces/cloud"]["processors"] == ["memory_limiter", "filter/routing_v1", "filter/only_prod",
                                               "tail_sampling/only_failed", "batch/cloud"]
    assert p["metrics/cloud"]["processors"] == ["memory_limiter", "filter/only_prod", "filter/health_metrics_only",
                                                "transform/cloud_labels", "interval/cloud", "batch/cloud"]
    assert p["logs/cloud"]["processors"] == ["memory_limiter", "filter/only_prod", "filter/warn_and_up", "batch/cloud"]
    for name in p:
        assert p[name]["receivers"] == ["otlp"] and p[name]["exporters"] == ["otlphttp/grafana_cloud"]
    pol = CLOUD["processors"]["tail_sampling/only_failed"]["policies"]
    assert pol == [{"name": "errors", "type": "status_code", "status_code": {"status_codes": ["ERROR"]}}]
    assert CLOUD["processors"]["interval/cloud"]["interval"] == "${env:CLOUD_METRICS_INTERVAL:-60s}"
    assert 20 <= len(ALLOW) <= 100, len(ALLOW)
    assert not any(n.endswith((".duration", ".latency", ".seconds_hist", ".rtt")) for n in ALLOW), "no latency histogram"


def test_grafana_secrets_come_from_env_with_safe_defaults():
    """Endpoint + token from env, never a literal; the compose file defaults both, because the collector does not default
    an EMPTY variable (`at least one endpoint must be specified` would stop home's whole collector)."""
    exp = CLOUD["exporters"]["otlphttp/grafana_cloud"]
    assert exp["endpoint"] == "${env:GRAFANA_CLOUD_OTLP_ENDPOINT:-http://127.0.0.1:9}"
    assert exp["headers"] == {"Authorization": "Basic ${env:GRAFANA_CLOUD_OTLP_AUTH:-not-set}"}
    assert exp["sending_queue"]["enabled"] is True
    env = COLLECTOR["environment"]
    assert env["GRAFANA_CLOUD_OTLP_ENDPOINT"] == "${GRAFANA_CLOUD_OTLP_ENDPOINT:-http://127.0.0.1:9}"
    assert env["GRAFANA_CLOUD_OTLP_AUTH"] == "${GRAFANA_CLOUD_OTLP_AUTH:-not-set}"
    assert env["CLOUD_METRICS_INTERVAL"] == "${CLOUD_METRICS_INTERVAL:-60s}"
    assert env["CLOUD_TRACE_DECISION_WAIT"] == "${CLOUD_TRACE_DECISION_WAIT:-10s}"
    assert COLLECTOR["command"] == ["--config=/etc/otelcol/config.yaml", "--config=/etc/otelcol/cloud.yaml"]
    assert "./otel-cloud.yaml:/etc/otelcol/cloud.yaml:ro" in COLLECTOR["volumes"]


def test_the_box_runs_the_same_filter_file():
    if not BOX.is_dir():
        pytest.skip("no quicc-ops checkout around observability/")
    assert (BOX / "otel-cloud.yaml").read_bytes() == CLOUD_CFG.read_bytes(), \
        "deploy/standby/otel-cloud.yaml differs: cp observability/otel-cloud.yaml deploy/standby/otel-cloud.yaml"
    box = yaml.safe_load((BOX / "docker-compose.standby.yml").read_text())["services"]["otel-collector"]
    assert box["image"] == IMG, "the box runs the same collector as home"


def test_the_home_stack_keeps_one_week():
    """DEC-214: logs, metrics and traces kept 1 week at home (logs and metrics were 30 days)."""
    prom = COMPOSE["services"]["prometheus"]["command"]
    assert "--storage.tsdb.retention.time=7d" in prom and "--storage.tsdb.retention.size=8GB" in prom
    loki = yaml.safe_load((OBS / "loki.yaml").read_text())
    assert loki["limits_config"]["retention_period"] == "168h"
    tempo = yaml.safe_load((OBS / "tempo.yaml").read_text())
    assert tempo["compactor"]["compaction"]["block_retention"] == "168h"


def test_the_modelled_prod_sample_is_over_the_free_limit_unfiltered():
    """The sample must be a hard case: unfiltered, prod alone is well over Grafana's free 10k series, near the 19,426
    home measured (ARTIFACTS-PLAN.md section 1.6)."""
    n = len(cloud_sample.prom_series([cloud_sample.metrics_payload(envs=("prod",))], with_resource_labels=True))
    assert 15_000 <= n <= 30_000, n


# ---------------------------------------------------------------------------------------------------- a live collector

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _post(url: str, body: dict, token: str | None = TOKEN, timeout: float = 15) -> int:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _get(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


# The stack's own collector, run as a process, not a container (CARD-396). Every `docker run` here once went through
# dockerd, and in a Warden (20261207-234123, the observability step's first minutes) dockerd answered none of four
# `docker run`s inside 120 s while the other lanes started their containers; a validate takes ~1 s. The image's binary
# is copied out once per image tag and kept (the only docker call left, and a one-off), so a run starts no container:
# the tests are about the config files, and the binary is the image's own. `--network host` on free loopback ports was
# what the containers used, so nothing about what they talk to changes.
OTELCOL_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "quicc-tests" / "otelcol"
OTELCOL_IN_IMAGE = "/otelcol-contrib"     # the image's entrypoint


def otelcol() -> Path:
    """The collector binary of IMG, copied out of the image the first time any test asks (one worker copies, the others
    wait on the lock) and kept under ~/.cache for the next runs."""
    dest = OTELCOL_CACHE / IMG.replace("/", "_").replace(":", "_") / "otelcol-contrib"
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest.parent / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if dest.exists():
            return dest
        name = f"tc-obs-otelcol-copy-{uuid.uuid4().hex[:8]}"
        tmp = dest.with_name(f".{name}")
        # a hang guard, not a speed bound: this is the one docker call, made once per image tag on a machine
        subprocess.run(["docker", "create", "--network", "none", "--name", name, IMG], check=True, capture_output=True,
                       timeout=900)
        try:
            subprocess.run(["docker", "cp", f"{name}:{OTELCOL_IN_IMAGE}", str(tmp)], check=True, capture_output=True,
                           timeout=900)
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=900)
        tmp.chmod(0o755)
        os.replace(tmp, dest)
    return dest


def otelcol_validate(configs: list[Path], env: dict) -> subprocess.CompletedProcess:
    """`otelcol validate` of these files with exactly this environment (as `docker run -e` gave it: nothing of ours
    leaks in). A hang guard of 120 s: a validate takes about a second."""
    return subprocess.run([str(otelcol()), "validate", *[f"--config={c}" for c in configs]],
                          capture_output=True, text=True, timeout=120, env=dict(env))


SINKS = ("home_traces", "home_metrics", "home_logs", "cloud_traces", "cloud_metrics", "cloud_logs")


class Collector:
    """The stack's collector (the image's binary, otelcol()) with the real config files plus a test overlay (ports,
    file sinks)."""

    def __init__(self, tmp: Path, configs: list[Path], env: dict, *, box: bool = False, cloud_to_file: bool = True):
        self.dir = tmp
        self.out = tmp / "out"
        self.out.mkdir()
        self.http, hc, metrics = _free_port(), _free_port(), _free_port()
        exporters = {f"file/{s}": {"path": str(self.out / f"{s}.json"), "flush_interval": "100ms"} for s in SINKS}
        pipes = {}
        if not box:
            pipes.update({"traces": {"exporters": ["file/home_traces"]}, "metrics": {"exporters": ["file/home_metrics"]},
                          "logs": {"exporters": ["file/home_logs"]},
                          "traces/dev": {"exporters": ["file/home_traces"]}, "metrics/dev": {"exporters": ["file/home_metrics"]},
                          "logs/dev": {"exporters": ["file/home_logs"]}})
        if cloud_to_file:
            # every cloud pipeline (the routing v2 ones too, CARD-445) into its signal's file: one sink per signal, as one
            # Grafana exporter is in the real file, so a trace sent by two pipelines shows up twice
            for name in CLOUD["service"]["pipelines"]:
                pipes[name] = {"exporters": [f"file/cloud_{name.split('/')[0]}"]}
        protocols = {"http": {"endpoint": f"127.0.0.1:{self.http}"}}
        if not box:
            protocols["grpc"] = {"endpoint": f"127.0.0.1:{_free_port()}"}
        overlay = {"receivers": {"otlp": {"protocols": protocols}},
                   "extensions": {"health_check": {"endpoint": f"127.0.0.1:{hc}"}},
                   "exporters": exporters,
                   "service": {"pipelines": pipes,
                               "telemetry": {"metrics": {"level": "none"} if box else {"address": f"127.0.0.1:{metrics}"}}}}
        cfgdir = tmp / "cfg"
        cfgdir.mkdir()
        args = []
        for i, c in enumerate(configs):
            shutil.copy(c, cfgdir / f"{i}.yaml")
            args.append(f"--config={cfgdir / f'{i}.yaml'}")
        (cfgdir / "overlay.yaml").write_text(yaml.safe_dump(overlay))
        args.append(f"--config={cfgdir / 'overlay.yaml'}")
        self.log = tmp / "otelcol.log"
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen([str(otelcol()), *args], stdout=log, stderr=subprocess.STDOUT, env=dict(env),
                                         start_new_session=True)
        try:
            # a hang guard: the process is ours, so a collector that stops says so at once (_gone)
            wait_until(lambda: _get(f"http://127.0.0.1:{hc}/") == 200 or self._gone(), 90, "the collector's health check")
            assert not self._gone(), f"the collector stopped:\n{self.logs()}"
        except BaseException:
            print(self.logs())
            self.stop()
            raise

    def _gone(self) -> bool:
        return self.proc.poll() is not None

    def logs(self) -> str:
        try:
            return "\n".join(self.log.read_text(errors="replace").splitlines()[-60:])[-6000:]
        except OSError:
            return ""

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def post(self, signal: str, body: dict, token: str | None = TOKEN) -> int:
        return _post(f"http://127.0.0.1:{self.http}/v1/{signal}", body, token)

    def read(self, sink: str) -> list[dict]:
        f = self.out / f"{sink}.json"
        if not f.exists():
            return []
        out = []
        for line in f.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass                 # a line still being written
        return out


def _res(env: str, service: str, key: str = "deployment.environment.name", **extra) -> dict:
    return {"attributes": cloud_sample.kv({key: env, "service.name": service, "service.instance.id": f"{service}-x", **extra})}


def logs_payload() -> dict:
    def rec(sev: int, text: str, body: str) -> dict:
        return {"timeUnixNano": str(time.time_ns()), "severityNumber": sev, "severityText": text, "body": {"stringValue": body}}
    return {"resourceLogs": [
        {"resource": _res("prod", "quicc-main"), "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [
            rec(5, "DEBUG", "prod debug"), rec(9, "INFO", "prod info"), rec(13, "WARN", "prod warn"),
            rec(17, "ERROR", "prod error"), rec(0, "error", "prod error by text only"), rec(21, "FATAL", "prod fatal")]}]},
        # deployment.environment (no .name): the old key counts too
        {"resource": _res("prod", "quicc-agent", key="deployment.environment", tenant="lombardis"),
         "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [rec(17, "ERROR", "prod agent error"), rec(9, "INFO", "prod agent info")]}]},
        {"resource": _res("dev", "quicc-main"), "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [rec(17, "ERROR", "dev error")]}]},
        {"resource": _res("staging", "quicc-main"), "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [rec(13, "WARN", "staging warn")]}]},
        {"resource": {"attributes": cloud_sample.kv({"service.name": "nolabel"})},
         "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [rec(17, "ERROR", "no env error")]}]},
    ]}


def _span(trace: str, span: str, name: str, error: bool, parent: str = "") -> dict:
    now = time.time_ns()
    s = {"traceId": trace, "spanId": span, "name": name, "kind": 2, "startTimeUnixNano": str(now - 1_000_000),
         "endTimeUnixNano": str(now), "status": {"code": 2 if error else 1}}
    if parent:
        s["parentSpanId"] = parent
    return s


OK_TRACE, FAILED_TRACE, DEV_FAILED = "a" * 32, "b" * 32, "c" * 32


def traces_payload() -> dict:
    return {"resourceSpans": [
        {"resource": _res("prod", "quicc-main"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(OK_TRACE, "1" * 16, "ok root", False), _span(OK_TRACE, "2" * 16, "ok child", False, "1" * 16),
            _span(FAILED_TRACE, "3" * 16, "failed root (ok itself)", False)]}]},
        # the failing span is another service's: the whole trace must still go
        {"resource": _res("prod", "quicc-agent"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(FAILED_TRACE, "4" * 16, "print failed", True, "3" * 16)]}]},
        {"resource": _res("dev", "quicc-main"), "scopeSpans": [{"scope": {"name": "t"}, "spans": [
            _span(DEV_FAILED, "5" * 16, "dev failed", True)]}]},
    ]}


def log_bodies(batches: list[dict]) -> list[str]:
    return sorted(r["body"]["stringValue"] for b in batches for rl in b.get("resourceLogs", [])
                  for sl in rl.get("scopeLogs", []) for r in sl.get("logRecords", []))


def span_names(batches: list[dict]) -> list[str]:
    return sorted(s["name"] for b in batches for rs in b.get("resourceSpans", []) for ss in rs.get("scopeSpans", [])
                  for s in ss.get("spans", []))


def metric_points(batches: list[dict]):
    """(resource attrs, metric name, kind, point) for every point."""
    for b in batches:
        for rm in b.get("resourceMetrics", []):
            ra = {a["key"]: next(iter(a["value"].values())) for a in rm.get("resource", {}).get("attributes", [])}
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for kind in ("gauge", "sum", "histogram", "exponentialHistogram", "summary"):
                        for p in m.get(kind, {}).get("dataPoints", []):
                            yield ra, m["name"], kind, p


def _pattrs(p) -> dict:
    return {a["key"]: next(iter(a["value"].values())) for a in p.get("attributes", [])}


def _unacked(value: float) -> dict:
    return {"resourceMetrics": [{"resource": _res("prod", "quicc-main"), "scopeMetrics": [{"scope": {"name": "t"}, "metrics": [
        {"name": "orders.unacked", "gauge": {"dataPoints": [
            {"attributes": cloud_sample.kv({"tenant": "interval-probe"}), "timeUnixNano": str(time.time_ns()), "asDouble": value}]}}]}]}]}


@needs_docker
def test_otelcol_validates_home_and_box_configs():
    """`otelcol validate` of home's two files (with and without the Grafana variables) and the box's two files."""
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": TOKEN})
    assert r.returncode == 0, r.stdout + r.stderr
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": TOKEN, "GRAFANA_CLOUD_OTLP_ENDPOINT": "https://otlp.example/otlp",
                                                  "GRAFANA_CLOUD_OTLP_AUTH": "eDp5", "CLOUD_METRICS_INTERVAL": "30s"})
    assert r.returncode == 0, r.stdout + r.stderr
    if BOX.is_dir():
        r = otelcol_validate([BOX / "otel-collector-box.yaml", BOX / "otel-cloud.yaml"], {"OTLP_BEARER_TOKEN": TOKEN})
        assert r.returncode == 0, r.stdout + r.stderr
        # no devices' token = the box's collector does not start (fails closed; nothing else on the box depends on it)
        r = otelcol_validate([BOX / "otel-collector-box.yaml", BOX / "otel-cloud.yaml"], {})
        assert r.returncode != 0 and "bearer token" in (r.stdout + r.stderr)


@needs_docker
def test_each_exporter_receives_its_share(tmp_path):
    """Home's exporters get everything; the cloud gets prod only: warn-and-up logs, failed traces (whole), the health
    series without per-container labels, under 1,000 series, one point per series per interval."""
    # the dev trim is off here (100 %, every severity, interval 1s): this test is about the cloud; test_dev_trim.py is the trim
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": TOKEN, "CLOUD_METRICS_INTERVAL": "3s",
                                                     "CLOUD_TRACE_DECISION_WAIT": "1s", "DEV_TRACE_SAMPLE_PERCENT": "100",
                                                     "DEV_LOG_MIN_SEVERITY": "1", "DEV_METRICS_INTERVAL": "1s"})
    try:
        assert c.post("logs", logs_payload(), token=None) == 401, "the devices' token is still required"
        assert c.post("logs", logs_payload()) == 200
        assert c.post("traces", traces_payload()) == 200
        sample = [cloud_sample.metrics_payload(envs=(env,)) for env in ("prod", "dev", "staging")]
        for s in sample:
            assert c.post("metrics", s) == 200
        for v in range(1, 6):
            assert c.post("metrics", _unacked(float(v))) == 200

        all_logs = log_bodies([logs_payload()])
        wait_until(lambda: log_bodies(c.read("home_logs")) == all_logs, 30, "home's logs")
        cloud_logs = ["prod agent error", "prod error", "prod error by text only", "prod fatal", "prod warn"]
        wait_until(lambda: log_bodies(c.read("cloud_logs")) == cloud_logs, 30, "the cloud's logs")

        wait_until(lambda: len(span_names(c.read("home_traces"))) == 5, 30, "home's traces")
        wait_until(lambda: span_names(c.read("cloud_traces")) == ["failed root (ok itself)", "print failed"], 30,
                   "the failed prod trace, whole")

        want_home = sum(1 for _ in metric_points([sample[0], sample[2]])) + 5
        wait_until(lambda: sum(1 for _ in metric_points(c.read("home_metrics"))) >= want_home, 60, "home's metrics")
        wait_until(lambda: any(r.get("deployment.environment") == "dev" for r, *_ in metric_points(c.read("home_metrics"))),
                   30, "home's dev metrics")
        probe = lambda: [p for _, n, _, p in metric_points(c.read("cloud_metrics"))  # noqa: E731
                         if n == "orders.unacked" and _pattrs(p).get("tenant") == "interval-probe"]
        wait_until(lambda: any(p["asDouble"] == 5.0 for p in probe()), 30, "the interval's last value")
        wait_until(lambda: len({n for _, n, _, _ in metric_points(c.read("cloud_metrics"))}) >= 30, 30, "the cloud's metrics")

        # the logs and traces: not a line more
        assert log_bodies(c.read("cloud_logs")) == cloud_logs
        assert "dev failed" not in span_names(c.read("cloud_traces"))

        # home: everything, untouched (dev + staging, histograms, the per-container labels)
        home_pts = list(metric_points(c.read("home_metrics")))
        assert {r.get("deployment.environment") for r, *_ in home_pts} >= {"prod", "dev", "staging"}
        assert any(k == "histogram" for _, _, k, _ in home_pts)
        assert all("service.instance.id" in r for r, *_ in home_pts if r.get("deployment.environment") != "dev")

        # the cloud: prod health series only, no per-container label anywhere
        cloud = c.read("cloud_metrics")
        pts = list(metric_points(cloud))
        assert pts
        assert {r.get("deployment.environment") for r, *_ in pts} == {"prod"}
        assert {_pattrs(p).get("deployment.environment") for *_, p in pts} == {"prod"}
        assert {n for _, n, _, _ in pts} <= ALLOW
        assert {k for _, _, k, _ in pts} <= {"gauge", "sum"}, "no histogram leaves home"
        for r, n, _, p in pts:
            assert set(r) <= {"service.name", "deployment.environment"}, (n, r)
            assert not {"service.instance.id", "host.name", "service.version"} & set(_pattrs(p)), (n, _pattrs(p))
        series = cloud_sample.prom_series(cloud, with_resource_labels=False)
        unfiltered = cloud_sample.prom_series([sample[0]], with_resource_labels=True)
        print(f"modelled prod sample: {len(unfiltered)} series at home, {len(series)} to Grafana Cloud")
        assert len(series) < 1000, len(series)
        assert len(unfiltered) > 10_000

        # what CARD-214 pages on is there, per store
        def has(name: str, **attrs) -> bool:
            return any(n == name and all(_pattrs(p).get(k) == v for k, v in attrs.items()) for _, n, _, p in pts)
        assert has("sse.clients.active", tenant="lombardis")
        assert has("sse.connected", tenant="lombardis", location="lombardis")
        assert has("orders.placements", tenant="lombardis", result="expired")
        assert has("terminal.payments", tenant="lombardis", result="declined")
        assert {_pattrs(p)["printer"] for _, n, _, p in pts if n == "printer.status"} == {"kitchen", "pizza", "bar", "online", "receipt"}
        # Hermes's card attempts summed over device / country / code: stage x outcome
        cards = {tuple(sorted(_pattrs(p).items())) for _, n, _, p in pts if n == "callcenter.card.attempts"}
        assert len(cards) == 3 * 9, len(cards)
        assert not any(dict(a).keys() & {"device", "country", "code"} for a in cards)
        # one point a series per interval: 5 posts inside 3 s reach home 5 times, the cloud at most twice (last = 5)
        assert len(probe()) <= 2 and probe()[-1]["asDouble"] == 5.0
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()


class FakeGrafana:
    """An OTLP/HTTP endpoint that records what arrives (path, Authorization, body length) and answers 200."""

    def __init__(self):
        got = self.got = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                got.append((self.path, self.headers.get("Authorization"), body))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@needs_docker
def test_the_cloud_exporter_sends_basic_auth_and_only_prod(tmp_path):
    fake = FakeGrafana()
    auth = base64.b64encode(b"123456:glc_test").decode()
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], {
        "OTLP_BEARER_TOKEN": TOKEN, "GRAFANA_CLOUD_OTLP_ENDPOINT": f"http://127.0.0.1:{fake.port}/otlp",
        "GRAFANA_CLOUD_OTLP_AUTH": auth}, cloud_to_file=False)
    try:
        assert c.post("logs", logs_payload()) == 200
        got = wait_until(lambda: [g for g in fake.got if g[0] == "/otlp/v1/logs"], 40, "the logs at Grafana")
        assert got[0][1] == f"Basic {auth}"
        body = b"".join(g[2] for g in got)
        assert b"prod error" in body and b"prod warn" in body
        assert b"dev error" not in body and b"staging warn" not in body and b"prod info" not in body
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()
        fake.close()


@needs_docker
@pytest.mark.parametrize("grafana", ["silent", "unset"])
def test_home_never_waits_on_grafana(tmp_path, grafana):
    """A Grafana that accepts the connection and never answers, or none set at all (the default dead port): every post is
    answered at once and home's exporters still get everything."""
    env = {"OTLP_BEARER_TOKEN": TOKEN, "DEV_TRACE_SAMPLE_PERCENT": "100"}   # the dev trim off: this is about Grafana
    silent = None
    if grafana == "silent":
        silent = socket.socket()
        silent.bind(("127.0.0.1", 0))
        silent.listen(64)            # never accepted: the client connects, then waits for an answer that never comes
        env["GRAFANA_CLOUD_OTLP_ENDPOINT"] = f"http://127.0.0.1:{silent.getsockname()[1]}"
    c = Collector(tmp_path, [HOME_CFG, CLOUD_CFG], env, cloud_to_file=False)
    try:
        for _ in range(3):
            t0 = time.time()
            assert c.post("logs", logs_payload(), ) == 200
            assert c.post("traces", traces_payload()) == 200
            assert c.post("metrics", cloud_sample.metrics_payload(envs=("prod",))) == 200
            assert time.time() - t0 < 10, "a post waited on Grafana"
        all_logs = log_bodies([logs_payload()]) * 3
        wait_until(lambda: log_bodies(c.read("home_logs")) == sorted(all_logs), 30, "home's logs")
        wait_until(lambda: len(span_names(c.read("home_traces"))) == 15, 30, "home's traces")
        want = 3 * sum(1 for _ in metric_points([cloud_sample.metrics_payload(envs=("prod",))]))
        wait_until(lambda: sum(1 for _ in metric_points(c.read("home_metrics"))) >= want, 60, "home's metrics")
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()
        if silent:
            silent.close()


@needs_docker
def test_the_box_collector_checks_the_token_and_filters_the_same(tmp_path):
    if not BOX.is_dir():
        pytest.skip("no quicc-ops checkout around observability/")
    c = Collector(tmp_path, [BOX / "otel-collector-box.yaml", BOX / "otel-cloud.yaml"],
                  {"OTLP_BEARER_TOKEN": TOKEN, "CLOUD_TRACE_DECISION_WAIT": "1s", "CLOUD_METRICS_INTERVAL": "2s"}, box=True)
    try:
        assert c.post("logs", logs_payload(), token=None) == 401
        assert c.post("logs", logs_payload(), token="wrong") == 401
        assert c.post("logs", logs_payload()) == 200
        assert c.post("traces", traces_payload()) == 200
        assert c.post("metrics", cloud_sample.metrics_payload(envs=("prod", "dev"))) == 200
        wait_until(lambda: log_bodies(c.read("cloud_logs")) ==
                   ["prod agent error", "prod error", "prod error by text only", "prod fatal", "prod warn"], 30, "the box's logs")
        wait_until(lambda: span_names(c.read("cloud_traces")) == ["failed root (ok itself)", "print failed"], 30, "the box's traces")
        pts = wait_until(lambda: list(metric_points(c.read("cloud_metrics"))), 30, "the box's metrics")
        assert {r.get("deployment.environment") for r, *_ in pts} == {"prod"} and {n for _, n, _, _ in pts} <= ALLOW
    except BaseException:
        print(c.logs())
        raise
    finally:
        c.stop()
