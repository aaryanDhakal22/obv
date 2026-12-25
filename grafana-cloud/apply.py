#!/usr/bin/env python3
"""Apply grafana-cloud/alert-rules.json to the Grafana Cloud stack (the README's owner step 2 and 3, automated).

    DOPPLER: obv/prd holds GRAFANA_CLOUD_API_TOKEN (a service-account token, glsa_), PUSHOVER_APP_TOKEN, PUSHOVER_USER_KEY.
    python3 grafana-cloud/apply.py [--url https://quiccpos.grafana.net] [--dry-run] [--no-data-ok]

- first: does prod's data arrive there? Rules put onto an empty stack page at once and every hour (ISS-329: "nothing from
  prod" is true). None in the last hour, or not readable = nothing is applied (exit 4); --no-data-ok applies all the same;

- each rule group: PUT /api/v1/provisioning/folder/<folderUid>/rule-groups/<title> (replaces the group: a rule left out of
  the file leaves the stack, e.g. cloud-main-silent / cloud-silence-pi after CARD-480);
- the contact point: PUT /api/v1/provisioning/contact-points/<uid> of the one with the file's name (POST if none), with the
  Pushover keys filled from Doppler in memory (never printed, never written);
- the notification policy is NOT touched (it replaces the whole tree; the README's step 4 stays a person's).
Secrets come from Doppler (`doppler secrets get ... --plain`, the logged-in CLI or DOPPLER_TOKEN) and are never printed.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
RULES = HERE / "alert-rules.json"
DEFAULT_URL = "https://quiccpos.grafana.net"


def secret(name: str) -> str:
    r = subprocess.run(["doppler", "secrets", "get", name, "--project", "obv", "--config", "prd", "--plain"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        sys.exit(f"apply: Doppler obv/prd has no {name} (or the CLI is not logged in)")
    return r.stdout.strip()


def call(url: str, token: str, method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "X-Disable-Provenance": "true"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            txt = resp.read().decode() or "null"
            return resp.status, json.loads(txt)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


DATA_QUERY = 'count(last_over_time(main_info{deployment_environment="prod"}[1h]))'


def prod_data(url: str, token: str, doc: dict) -> tuple[bool, str]:
    """(prod's main.info reached the stack within the hour, words), asked of the datasource the rules read."""
    uid = next(d["datasourceUid"] for g in doc["ruleGroups"] for r in g["rules"] for d in r["data"] if d["datasourceUid"] != "__expr__")
    st, out = call(url, token, "GET", f"/api/datasources/proxy/uid/{uid}/api/v1/query?query={urllib.parse.quote(DATA_QUERY)}")
    if st != 200 or not isinstance(out, dict) or out.get("status") != "success":
        return False, f"prod's data could not be looked up on the stack ({st}: {str(out)[:160]})"
    rows = out["data"]["result"]
    if not rows or float(rows[0]["value"][1]) < 1:
        return False, "no main_info from prod reached the stack in the last hour: every silence rule would page at once"
    return True, "prod's data arrives"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-data-ok", action="store_true", help="put the rules on a stack prod does not send to yet")
    a = ap.parse_args(argv)
    doc = json.loads(RULES.read_text())
    token = secret("GRAFANA_CLOUD_API_TOKEN")
    st, health = call(a.url, token, "GET", "/api/health")
    if st != 200 or not isinstance(health, dict) or "database" not in health:
        print(f"apply: the stack is not ready ({st}: {health}); a free stack wakes in a minute or two, run again")
        return 3
    there, words = prod_data(a.url, token, doc)
    print(f"apply: {words}")
    if not there and not a.no_data_ok:
        print("apply: nothing applied. Data first, then rules (README \"Paging from outside\"); --no-data-ok applies them all the same")
        return 4
    ok = True
    for g in doc["ruleGroups"]:
        path = f"/api/v1/provisioning/folder/{g['folderUid']}/rule-groups/{urllib.parse.quote(g['title'], safe='')}"
        if a.dry_run:
            print(f"would PUT {path} ({len(g['rules'])} rules)")
            continue
        st, out = call(a.url, token, "PUT", path, g)
        print(f"rule group {g['title']!r}: {st} ({len(g['rules'])} rules)")
        ok &= st == 200
    cp = json.loads(json.dumps(doc["contactPoint"]))
    st, existing = call(a.url, token, "GET", "/api/v1/provisioning/contact-points?name=" + urllib.parse.quote(cp["name"]))
    uid = existing[0]["uid"] if st == 200 and isinstance(existing, list) and existing else None
    if a.dry_run:
        print(f"would {'PUT' if uid else 'POST'} the contact point {cp['name']!r}")
        return 0
    s = cp["settings"]
    s["apiToken"] = s["apiToken"].replace("${PUSHOVER_APP_TOKEN}", secret("PUSHOVER_APP_TOKEN"))
    s["userKey"] = s["userKey"].replace("${PUSHOVER_USER_KEY}", secret("PUSHOVER_USER_KEY"))
    if uid:
        cp["uid"] = uid
        st, _ = call(a.url, token, "PUT", f"/api/v1/provisioning/contact-points/{uid}", cp)
    else:
        st, _ = call(a.url, token, "POST", "/api/v1/provisioning/contact-points", cp)
    print(f"contact point {cp['name']!r}: {st} ({'updated' if uid else 'created'})")
    ok &= st in (200, 202)
    st, rules = call(a.url, token, "GET", "/api/v1/provisioning/alert-rules")
    if st == 200 and isinstance(rules, list):
        folders = {g["folderUid"] for g in doc["ruleGroups"]}
        ours = sorted(r["uid"] for r in rules if r.get("folderUID") in folders)
        print(f"{', '.join(sorted(folders))} now holds {len(ours)} rule(s): {', '.join(ours)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
