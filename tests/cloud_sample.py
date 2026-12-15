"""A modelled prod sample of the telemetry the collector receives (CARD-213), as OTLP/JSON, for the cloud pipelines' test.

MODELLED, not recorded: the agent that wrote this could not read home's Prometheus (no box access). Every metric name is one
the apps really emit (main / agent / hub meters.go, callcenter metrics.ts, weborder otel/core.ts) with the attributes they
set; the counts of values (routes, printers, devices, reasons) are generous guesses, and three main instances stand for
blue-green churn. Unfiltered it makes ~20k Prometheus series for prod alone (home measured 19,426 on 2026-11-28,
ARTIFACTS-PLAN.md section 1.6), so it is over Grafana's free 10k the way prod is. The same services in dev and staging ride
along, and must all stay home.

prom_series() counts what a Prometheus-style store holds for a payload: one series per sum / gauge point, buckets + 3
(_sum, _count, +Inf) per histogram point, one target_info per resource. With labels=resource+point (home's
resource_to_telemetry_conversion) or point only plus target_info (what Grafana Cloud's OTLP gateway does).
"""
from __future__ import annotations

import itertools
import json
import time

BOUNDS = [5, 10, 25, 50, 75, 100, 250, 500, 750, 1000, 2500, 5000, 7500, 10000]


def kv(d: dict) -> list:
    return [{"key": k, "value": {"stringValue": str(v)}} for k, v in d.items()]


def _points(dims: dict) -> list[dict]:
    keys = list(dims)
    return [dict(zip(keys, combo)) for combo in itertools.product(*(dims[k] for k in keys))] if keys else [{}]


def _vals(prefix: str, n: int) -> list[str]:
    return [f"{prefix}{i}" for i in range(n)]


# (name, kind, dims): kind = gauge | sum | hist. dims: attribute -> values.
def _main(tenants: list[str]) -> list:
    t = {"tenant": tenants}
    return [
        ("sse.clients.active", "gauge", t), ("main.info", "gauge", {"version": ["4.1.0"]}),
        ("main.panics", "sum", {**t, "where": ["http", "loop", "rpc"]}),
        ("orders.placements", "sum", {**t, "result": ["ok", "expired", "refused", "duplicate", "failed"],
                                      "channel": ["storefront", "callcenter", "counter", "terminal"]}),
        ("orders.placements.sweeps", "sum", {**t, "action": ["expired", "voided", "parked_expired", "kept"]}),
        ("orders.refusals", "sum", {**t, "reason": _vals("r", 6)}),
        ("orders.unacked", "gauge", t),
        ("outbox.events.failed", "sum", {**t, "handler": _vals("h", 4)}),
        ("outbox.events.pending", "gauge", {**t, "handler": _vals("h", 4)}),
        ("sse.events.broadcast", "sum", {**t, "event_type": ["order", "command", "config", "menu"],
                                         "result": ["ok", "no_subscribers", "dropped"]}),
        ("floor.events.received", "sum", {**t, "type": _vals("order.t", 20)}),
        ("rpc.timeouts", "sum", {**t, "type": _vals("rpc.t", 8)}), ("rpc.offline", "sum", {**t, "type": _vals("rpc.t", 8)}),
        ("card_holds.failed", "sum", {**t, "op": ["authorize", "capture", "void"]}),
        ("money.flags", "sum", {**t, "type": _vals("m", 4), "code": _vals("c", 5)}),
        # routing v2 (CARD-445): SLO histograms + the newer health series
        ("orders.pickup.latency", "hist", {**t, "channel": ["web", "operator", "vendor", "none"]}),
        ("lease.renew.duration", "hist", {"result": ["ok", "lost", "error"]}),
        ("auth.refused", "sum", {"surface": _vals("s", 8), "reason": _vals("a", 4)}),
        # stays home: latency, auth, menu, runtime
        ("http.server.request.duration", "hist", {"http.route": _vals("/r", 25), "http.request.method": ["GET", "POST"],
                                                  "http.response.status_code": ["200", "400", "404", "500"]}),
        ("db.client.operation.duration", "hist", {"db.operation.name": _vals("q", 25)}),
        ("rpc.roundtrip.duration", "hist", {**t, "type": _vals("rpc.t", 8)}),
        ("orders.dispatch.latency", "hist", t), ("floor.sync.latency", "hist", {**t, "type": _vals("order.t", 20)}),
        ("menu.reads", "sum", {**t, "route": _vals("/m", 10)}), ("menu.mutations", "sum", {**t, "op": _vals("o", 12)}),
        ("auth.store.denied", "sum", {**t, "reason": _vals("a", 4)}),
        ("auth.operator.denied", "sum", {**t, "reason": _vals("a", 4)}),
        ("rpc.requests", "sum", {**t, "type": _vals("rpc.t", 8)}), ("rpc.replies", "sum", {**t, "type": _vals("rpc.t", 8)}),
    ] + [(f"go.runtime.g{i}", "gauge", {}) for i in range(20)]


def _agent() -> list:
    printers = {"printer": ["kitchen", "pizza", "bar", "online", "receipt"]}
    devices = {"device": _vals("term", 4)}
    return [
        ("sse.connected", "gauge", {}), ("agent.info", "gauge", {"version": ["2.6.0"], "app_version": ["1.9.0"]}),
        ("agent.uptime.seconds", "gauge", {}), ("agent.panics", "sum", {"where": ["http", "loop", "print"]}),
        ("agent.sd.errors", "gauge", {}), ("agent.disk.free", "gauge", {}),
        ("printer.status", "gauge", printers), ("orders.print.failed", "sum", {**printers, "reason": ["dial", "write", "paper"]}),
        ("terminal.connected", "gauge", devices),
        ("terminal.payments", "sum", {**devices, "result": ["ok", "duplicate", "declined", "error", "timeout", "manager_required"]}),
        ("floor.orders.open", "gauge", {}), ("floor.sync.backlog", "gauge", {"class": ["money", "order", "other"]}),
        ("floor.sync.oldest_age", "gauge", {"class": ["money", "order", "other"]}),
        ("dayclose.z.difference.cents", "gauge", {"source": ["drawer", "card"]}),
        # routing v2 (CARD-445): the newer health series
        ("agent.backup.last_success", "gauge", {}), ("agent.backup.runs", "sum", {"result": ["ok", "failed"]}),
        ("agent.update.last_success", "gauge", {}), ("agent.clock.skew.seconds", "gauge", {}),
        ("host.uptime.seconds", "gauge", {}),
        ("pushover.messages", "sum", {"result": ["sent", "refused", "failed", "suppressed", "unconfigured"]}),
        ("main.client.retries", "sum", {"kind": ["alternate", "gateway"]}),
        ("main.client.ride_through", "sum", {"result": ["recovered", "gave_up"]}),
        # stays home
        ("http.server.request.duration", "hist", {"http.route": _vals("/f", 30), "http.request.method": ["GET", "POST"],
                                                  "http.response.status_code": ["200", "400", "500"]}),
        ("orders.print.seconds", "hist", {"result": ["ok", "partial", "failed"], "source": ["online", "web", "counter"]}),
        ("floor.accept.seconds", "hist", {"source": ["online", "web", "counter"]}),
        ("terminal.net.rtt", "hist", devices), ("terminal.clock.offset", "hist", devices),
        ("terminal.ui.actions", "sum", {**devices, "action": _vals("ui", 30)}),
        ("terminal.ui.keys", "sum", {**devices, "key": _vals("k", 20)}),
    ] + [(f"go.runtime.g{i}", "gauge", {}) for i in range(20)]


def _hub() -> list:
    return [("hub.info", "gauge", {"version": ["1.2.0"]}), ("hub.agent.up", "gauge", {}), ("hub.feed.stalled", "gauge", {}),
            ("hub.feed.lag.seconds", "gauge", {})] + [(f"go.runtime.g{i}", "gauge", {}) for i in range(20)]


def _callcenter() -> list:
    agents = {"agent": _vals("op", 8)}
    return [
        ("callcenter.main.up", "gauge", {"main_version": ["4.1.0"]}),
        ("callcenter.build.info", "gauge", {"version": ["1.4.0"], "build": ["abc123"]}),
        ("callcenter.card.attempts", "sum", {"stage": ["tokenize", "authorize", "capture"],
                                             "outcome": ["ok", "invalid", "error", "declined", "no_answer", "refused",
                                                         "rate_limited", "unreachable", "blocked"],
                                             "code": _vals("sq", 4), "store": ["lombardis"], "device": _vals("d", 3),
                                             "country": ["US", "unknown"]}),
        # stays home
        ("callcenter.ui.actions", "sum", {**agents, "action": _vals("ui", 30)}),
        ("callcenter.ui.keys", "sum", {**agents, "key": _vals("k", 20)}),
        ("callcenter.ui.order.duration", "hist", agents), ("callcenter.ui.step.duration", "hist", {**agents, "step": _vals("s", 6)}),
        ("callcenter.client.request.duration", "hist", {"route": _vals("/c", 15)}),
    ]


def _storefront() -> list:
    routes = {"route": _vals("/s", 15)}
    return [
        ("storefront.errors", "sum", {"kind": ["exception", "http_5xx", "upstream"], **routes}),
        ("storefront.outbox.waiting", "gauge", {}), ("storefront.outbox.oldest_age", "gauge", {}),
        # routing v2 (CARD-445): the newer health series
        ("storefront.outbox.resends", "sum", {"host": ["lombardis"], "outcome": ["ok", "failed", "gave_up"]}),
        ("storefront.menu.acks", "sum", {"host": ["lombardis"], "outcome": ["ok", "failed"]}),
        ("storefront.events.connected", "gauge", {}),
        # stays home
        ("storefront.request.duration", "hist", {**routes, "status": ["200", "404", "500"]}),
        ("storefront.upstream.duration", "hist", routes),
    ]


def resources(env: str) -> list[tuple[dict, list]]:
    """(resource attributes, metric specs) for every process of one environment."""
    tenants = ["lombardis"] if env == "prod" else ["lombardis", "golden-dragon", "taco-fiesta"]
    base = {"deployment.environment.name": env, "telemetry.sdk.language": "go", "telemetry.sdk.name": "opentelemetry",
            "telemetry.sdk.version": "1.33.0"}
    out = []
    for i, colour in enumerate(["blue", "green", "blue-old"]):     # blue-green churn inside the active-series window
        out.append(({**base, "service.name": "quicc-main", "service.version": f"4.1.{i}",
                     "service.instance.id": f"{env}-main-{colour}-{i:012x}", "host.name": f"c{i:011x}"}, _main(tenants)))
    for t in tenants:
        out.append(({**base, "service.name": "quicc-agent", "service.version": "2.6.0", "tenant": t, "location": t,
                     "service.instance.id": f"{t}-pi-{env}", "host.name": f"{t}-pi"}, _agent()))
    out.append(({**base, "service.name": "quicc-hub", "service.instance.id": f"hub-{env}", "tenant": "lombardis"}, _hub()))
    out.append(({**base, "telemetry.sdk.language": "nodejs", "service.name": "quicc-callcenter",
                 "service.instance.id": f"cc-{env}"}, _callcenter()))
    out.append(({**base, "telemetry.sdk.language": "nodejs", "service.name": "quicc-storefront",
                 "service.instance.id": f"sf-{env}"}, _storefront()))
    return out


def metrics_payload(envs=("prod", "dev", "staging"), now_ns: int | None = None) -> dict:
    now = now_ns or time.time_ns()
    start = now - 3_600_000_000_000
    rms = []
    for env in envs:
        for res, specs in resources(env):
            ms = []
            for name, kind, dims in specs:
                pts = []
                for i, attrs in enumerate(_points(dims)):
                    p = {"attributes": kv(attrs), "timeUnixNano": str(now)}
                    if kind == "gauge":
                        p["asDouble"] = 1.0
                    elif kind == "sum":
                        p.update(startTimeUnixNano=str(start), asDouble=float(i + 1))
                    else:
                        p.update(startTimeUnixNano=str(start), count="3", sum=30.0, explicitBounds=BOUNDS,
                                 bucketCounts=["1", "1", "1"] + ["0"] * (len(BOUNDS) - 2))
                    pts.append(p)
                if kind == "gauge":
                    ms.append({"name": name, "gauge": {"dataPoints": pts}})
                elif kind == "sum":
                    ms.append({"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": pts}})
                else:
                    ms.append({"name": name, "histogram": {"aggregationTemporality": 2, "dataPoints": pts}})
            rms.append({"resource": {"attributes": kv(res)}, "scopeMetrics": [{"scope": {"name": "quicc"}, "metrics": ms}]})
    return {"resourceMetrics": rms}


def _attrs(lst) -> tuple:
    return tuple(sorted((a["key"], json.dumps(a["value"], sort_keys=True)) for a in lst or []))


def prom_series(payloads: list[dict], with_resource_labels: bool) -> set:
    """The distinct series a Prometheus-style store holds for these OTLP/JSON metric payloads."""
    series = set()
    for pl in payloads:
        for rm in pl.get("resourceMetrics", []):
            ra = _attrs(rm.get("resource", {}).get("attributes"))
            job = dict(ra).get("service.name", "")
            series.add(("target_info", ra))
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for kind in ("gauge", "sum", "histogram"):
                        for p in m.get(kind, {}).get("dataPoints", []):
                            labels = _attrs(p.get("attributes")) + ((("res", ra),) if with_resource_labels else (("job", job),))
                            if kind == "histogram":
                                for b in range(len(p.get("explicitBounds", [])) + 1):
                                    series.add((m["name"] + "_bucket", labels, b))
                                series.add((m["name"] + "_sum", labels))
                                series.add((m["name"] + "_count", labels))
                            else:
                                series.add((m["name"], labels))
    return series
