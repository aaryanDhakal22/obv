"""The stack's public doors stay shut at start (SEC-web-ops-b, 2026-12-09).

    uv run --with pytest --with pyyaml pytest observability/tests/test_secrets_guard.py -q

Grafana is public (metrics.quiccpos.com) and compose defaults GRAFANA_ADMIN_PASSWORD to `admin`: a Grafana whose database
is new (a `task reset`, a new box) started without Doppler's value opens as admin / admin on the internet. `task up` now
runs check-secrets.sh under the same `doppler run` first; it refuses an unset / default password, anonymous access, and
a missing OTLP token, and never prints a value. With Docker: the home collector itself refuses an empty OTLP token
(collector-contrib's bearertokenauth: "no bearer token provided"), so the public receiver can never run open.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test_cloud_pipelines import CLOUD_CFG, HOME_CFG, TOKEN, needs_docker, otelcol_validate

OBS = Path(__file__).resolve().parents[1]
GUARD = OBS / "check-secrets.sh"
GOOD = {"GRAFANA_ADMIN_PASSWORD": "a-long-random-secret-value", "OTLP_BEARER_TOKEN": "tok-xyz",
        "GF_AUTH_ANONYMOUS_ENABLED": "false"}


def guard(env: dict) -> subprocess.CompletedProcess:
    base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    return subprocess.run(["sh", str(GUARD)], capture_output=True, text=True, timeout=30, env={**base, **env})


def test_task_up_runs_the_guard_first_under_doppler():
    tf = yaml.safe_load((OBS / "Taskfile.yml").read_text())
    cmds = [c if isinstance(c, str) else c.get("cmd", "") for c in tf["tasks"]["up"]["cmds"]]
    up = next(i for i, c in enumerate(cmds) if "up -d" in c)
    g = next((i for i, c in enumerate(cmds) if "check-secrets.sh" in c), None)
    assert g is not None and g < up, "task up must run check-secrets.sh before compose up"
    assert cmds[g].startswith("{{.DRUN}}"), "the guard reads the same Doppler values the stack gets"


def test_guard_passes_real_settings():
    r = guard(GOOD)
    assert r.returncode == 0, r.stderr
    r = guard({k: v for k, v in GOOD.items() if k != "GF_AUTH_ANONYMOUS_ENABLED"})  # unset = compose's false
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("pw", [None, "", "admin", "ADMIN", "Admin", "password", "changeme", "grafana"])
def test_guard_refuses_a_missing_or_default_grafana_password(pw):
    env = {k: v for k, v in GOOD.items() if k != "GRAFANA_ADMIN_PASSWORD"}
    if pw is not None:
        env["GRAFANA_ADMIN_PASSWORD"] = pw
    r = guard(env)
    assert r.returncode == 1
    assert "GRAFANA_ADMIN_PASSWORD" in r.stderr


@pytest.mark.parametrize("v", ["true", "TRUE", "1", "yes", "on"])
def test_guard_refuses_anonymous_grafana(v):
    r = guard({**GOOD, "GF_AUTH_ANONYMOUS_ENABLED": v})
    assert r.returncode == 1 and "GF_AUTH_ANONYMOUS_ENABLED" in r.stderr


def test_guard_refuses_a_missing_otlp_token():
    for env in ({k: v for k, v in GOOD.items() if k != "OTLP_BEARER_TOKEN"}, {**GOOD, "OTLP_BEARER_TOKEN": ""}):
        r = guard(env)
        assert r.returncode == 1 and "OTLP_BEARER_TOKEN" in r.stderr


def test_guard_never_prints_a_value():
    secret_pw, secret_tok = "s3cr3t-pw-should-not-show", "s3cr3t-token-should-not-show"
    for env in ({**GOOD, "GRAFANA_ADMIN_PASSWORD": secret_pw, "OTLP_BEARER_TOKEN": secret_tok},
                {"GRAFANA_ADMIN_PASSWORD": "admin", "OTLP_BEARER_TOKEN": secret_tok, "GF_AUTH_ANONYMOUS_ENABLED": "true"}):
        r = guard(env)
        out = r.stdout + r.stderr
        assert secret_pw not in out and secret_tok not in out


def test_every_reason_is_said_at_once():
    r = guard({"GF_AUTH_ANONYMOUS_ENABLED": "true"})
    assert r.returncode == 1
    for name in ("GRAFANA_ADMIN_PASSWORD", "GF_AUTH_ANONYMOUS_ENABLED", "OTLP_BEARER_TOKEN"):
        assert name in r.stderr


@needs_docker
def test_home_collector_refuses_an_empty_otlp_token():
    """The public receiver fails closed: no token = the collector does not start (not `Bearer ` accepted)."""
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": ""})
    assert r.returncode != 0 and "no bearer token provided" in (r.stdout + r.stderr)
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], {})
    assert r.returncode != 0 and "no bearer token provided" in (r.stdout + r.stderr)
    r = otelcol_validate([HOME_CFG, CLOUD_CFG], {"OTLP_BEARER_TOKEN": TOKEN})
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("password, starts", [(None, False), ("", False), ("admin", False), ("a-long-random-secret-value", True)])
def test_grafana_itself_refuses_the_default_password_however_it_is_started(tmp_path, password, starts):
    """ISS-306: a plain `docker compose up` never asks check-secrets.sh. The container's own entrypoint does."""
    grafana = yaml.safe_load((OBS / "docker-compose.yml").read_text())["services"]["grafana"]
    sh, dash_c, script, arg0 = grafana["entrypoint"]
    ran = tmp_path / "run.sh"
    ran.write_text("#!/bin/sh\necho started\n")
    ran.chmod(0o755)
    script = script.replace("$$", "$").replace("exec /run.sh", f"exec {ran}")
    assert str(ran) in script, "it ends in the image's own start script"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **({} if password is None else {"GF_SECURITY_ADMIN_PASSWORD": password})}
    r = subprocess.run([sh, dash_c, script, arg0], capture_output=True, text=True, timeout=30, env=env)
    assert (r.returncode == 0 and "started" in r.stdout) == starts, r.stdout + r.stderr
    assert starts or "REFUSED" in r.stderr


def test_every_start_command_in_the_readme_asks_the_guard_first():
    lines = [ln for ln in (OBS / "README.md").read_text().splitlines() if "doppler run --" in ln and "compose up" in ln]
    assert lines and all("./check-secrets.sh && docker compose up" in ln for ln in lines), lines


@needs_docker
def test_the_grafana_image_still_starts_through_run_sh():
    image = yaml.safe_load((OBS / "docker-compose.yml").read_text())["services"]["grafana"]["image"]
    subprocess.run(["docker", "pull", "-q", image], capture_output=True, timeout=900)
    r = subprocess.run(["docker", "image", "inspect", "-f", "{{json .Config.Entrypoint}}", image], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == '["/run.sh"]', r.stdout + r.stderr
