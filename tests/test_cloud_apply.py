"""grafana-cloud/apply.py never puts the rules on a stack prod does not send to (ISS-329): a fake Grafana answers.

    uv run --with pytest --with pyyaml pytest observability/tests/test_cloud_apply.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("cloud_apply", Path(__file__).resolve().parents[1] / "grafana-cloud" / "apply.py")
apply = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(apply)

ROWS = {"status": "success", "data": {"result": [{"metric": {}, "value": [1, "2"]}]}}
EMPTY = {"status": "success", "data": {"result": []}}


@pytest.fixture
def stack(monkeypatch):
    seen: list[tuple[str, str]] = []
    answer = {"query": (200, ROWS)}

    def call(url, token, method, path, body=None):
        seen.append((method, path))
        if path == "/api/health":
            return 200, {"database": "ok"}
        if "/api/v1/query?" in path:
            return answer["query"]
        return 200, []
    monkeypatch.setattr(apply, "call", call)
    monkeypatch.setattr(apply, "secret", lambda name: "x")
    return seen, answer


def writes(seen):
    return [p for m, p in seen if m != "GET"]


@pytest.mark.parametrize("query, words", [((200, EMPTY), "no main_info from prod"), ((502, "bad gateway"), "could not be looked up")])
def test_an_empty_or_silent_stack_gets_no_rule(stack, capsys, query, words):
    seen, answer = stack
    answer["query"] = query
    assert apply.main([]) == 4 and writes(seen) == []
    out = capsys.readouterr().out
    assert words in out and "nothing applied" in out
    assert apply.main(["--no-data-ok"]) == 0 and writes(seen)


def test_a_stack_prod_sends_to_gets_every_group(stack):
    seen, _ = stack
    assert apply.main([]) == 0
    groups = json.loads(apply.RULES.read_text())["ruleGroups"]
    assert len([p for p in writes(seen) if "/rule-groups/" in p]) == len(groups)
    asked = next(p for m, p in seen if "/api/v1/query?" in p)
    assert "/uid/grafanacloud-prom/" in asked and "main_info" in asked
