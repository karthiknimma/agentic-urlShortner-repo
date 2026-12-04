"""Unit tests for graph, audit, workspace, policy, approvals and the requirements / impact agents."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agentic_sdlc.agents.requirements import _numbers
from agentic_sdlc.orchestrator.approvals import InteractiveApprover, ScriptedApprover
from agentic_sdlc.orchestrator.audit import AuditLog
from agentic_sdlc.orchestrator.graph import DependencyGraph, GraphError
from agentic_sdlc.orchestrator.models import ApprovalRequest, Risk, StageSpec
from agentic_sdlc.orchestrator.policy import PolicyEngine
from agentic_sdlc.orchestrator.workspace import ChangeSet, ScopeViolation
from agentic_sdlc.planner import plan

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------------------ graph
def test_graph_detects_cycles_and_unknown_deps():
    with pytest.raises(GraphError, match="cycle"):
        DependencyGraph([StageSpec("a", "x", ["b"]), StageSpec("b", "x", ["a"])])
    with pytest.raises(GraphError, match="unknown"):
        DependencyGraph([StageSpec("a", "x", ["zzz"])])


def test_graph_repair_target_must_be_ancestor():
    with pytest.raises(GraphError, match="ancestors"):
        DependencyGraph([StageSpec("a", "x"), StageSpec("b", "x", reopen_on_failure=["a"])])


def test_graph_levels_expose_parallel_waves():
    g = DependencyGraph(plan({"kind": "greenfield"}, None))
    assert g.levels()[2] == ["documentation", "implementation", "test_authoring"]
    assert "release" in g.descendants("requirements")


def test_brownfield_plan_orders_regression_test_before_fix():
    g = DependencyGraph(plan({"kind": "brownfield"}, None))
    assert "regression_test" in g.ancestors("implementation")


# ------------------------------------------------------------------------------ audit
def test_audit_chain_detects_tamper_and_deletion(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", "r")
    for i in range(5):
        log.emit("e", n=i)
    assert AuditLog.verify(tmp_path / "a.jsonl")[0]
    lines = (tmp_path / "a.jsonl").read_text().splitlines()
    (tmp_path / "b.jsonl").write_text("\n".join(lines[:2] + lines[3:]) + "\n")
    assert not AuditLog.verify(tmp_path / "b.jsonl")[0]
    ev = json.loads(lines[1])
    ev["data"]["n"] = 99
    (tmp_path / "c.jsonl").write_text("\n".join([lines[0], json.dumps(ev)] + lines[2:]) + "\n")
    assert not AuditLog.verify(tmp_path / "c.jsonl")[0]


def test_audit_resume_continues_chain(tmp_path):
    AuditLog(tmp_path / "a.jsonl", "r").emit("one")
    AuditLog(tmp_path / "a.jsonl", "r").emit("two")
    ok, msg = AuditLog.verify(tmp_path / "a.jsonl")
    assert ok and msg.startswith("2 events")


# ------------------------------------------------------------------------------ workspace
def test_changeset_scope_rollback_and_seal(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/a.py").write_text("old")
    cs = ChangeSet(tmp_path, "s", ["app/"])
    cs.write("app/a.py", "new")
    cs.write("app/b.py", "added")
    with pytest.raises(ScopeViolation):
        cs.write("other/c.py", "x")
    with pytest.raises(ScopeViolation):
        cs.write("app/../../escape.py", "x")
    assert cs.summary()["files"] == {"app/a.py": "modify", "app/b.py": "add"}
    cs.rollback()
    assert (tmp_path / "app/a.py").read_text() == "old" and not (tmp_path / "app/b.py").exists()
    with pytest.raises(ScopeViolation):
        cs.write("app/a.py", "after seal")


def test_anchor_edit_requires_unique_match(tmp_path):
    (tmp_path / "f.py").write_text("a\na\n")
    cs = ChangeSet(tmp_path, "s", [])
    with pytest.raises(ValueError):
        cs.edit("f.py", "a", "b")


# ------------------------------------------------------------------------------ policy
@pytest.mark.parametrize("code,rule", [
    ('API_KEY = "sk_live_51HxQz2eZvKYlo2C9"', "SEC-001-hardcoded-secret"),
    ("x = eval(user_input)", "SEC-004-eval-exec"),
    ("subprocess.run(cmd, shell=True)", "SEC-005-shell-injection"),
    ('conn.execute(f"SELECT * FROM t WHERE id={uid}")', "SEC-007-sql-string-format"),
    ("CREATE TABLE clicks (code TEXT, ip_address TEXT)", "CMP-001-raw-ip-persisted"),
    ("ALTER TABLE links DROP COLUMN hits", "CHG-001-destructive-ddl"),
])
def test_policy_rules_fire(code, rule):
    assert rule in [v.rule for v in PolicyEngine().scan_text("app/x.py", code)]


def test_policy_allows_placeholders_and_test_fixtures():
    p = PolicyEngine()
    assert not p.scan_text("app/x.py", 'api_key = "example-placeholder-key"')
    assert not p.scan_text("tests/test_x.py", 'password = "hunter2hunter2hunter2"')


def test_policy_risk_classification(tmp_path):
    (tmp_path / "store.py").write_text('SCHEMA = """CREATE TABLE a (x INT);"""\n')
    cs = ChangeSet(tmp_path, "s", [])
    cs.write("store.py", 'SCHEMA = """CREATE TABLE a (x INT); CREATE TABLE IF NOT EXISTS b (y INT);"""\n')
    res = PolicyEngine().evaluate(cs)
    assert res.ok and res.risk is Risk.HIGH and any("schema" in r for r in res.risk_reasons)
    cs2 = ChangeSet(tmp_path, "s", [])
    cs2.write("new_module.py", "x = 1\n")
    assert PolicyEngine().evaluate(cs2).risk is Risk.LOW


# ------------------------------------------------------------------------------ approvals
def test_scripted_approver_sequence_and_default_deny():
    a = ScriptedApprover({"stage:x": [{"approve": False}, {"approve": True}]})
    req = ApprovalRequest("r", "x", "stage", "s")
    assert not a.request(req).approved and a.request(req).approved
    assert not a.request(ApprovalRequest("r", "y", "stage", "s")).approved  # unmatched => deny


def test_interactive_approver(tmp_path):
    import io
    inp = io.StringIO("faster please\nalice\ny\nlgtm\n")
    req = ApprovalRequest("r", "req", "clarification", "q", questions=[{"id": "Q", "question": "?", "default": "d"}])
    d = InteractiveApprover(inp, io.StringIO()).request(req)
    assert d.approved and d.approver == "human:alice" and d.answers == {"Q": "faster please"}


# ------------------------------------------------------------------------------ agents
def test_numbers_latest_statement_wins():
    text = "Default expiry 90 days, maximum 365 days.\nAmendment: maximum 180 days; default expiry 30 days. p95 under 40 ms"
    assert _numbers(text) == {"default_ttl_days": 30, "max_ttl_days": 180, "p95_redirect_ms": 40}


def test_impact_analysis_finds_bug_site(tmp_path, make_orch):
    from agentic_sdlc.agents.impact import ImpactAnalysisAgent
    from .conftest import FnAgent

    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "examples/legacy_shortener", repo)
    spec = {"spec": {"change_requests": [{"id": "BUG-142", "type": "bug", "text": ""},
                                         {"id": "FEAT-77", "type": "feature", "text": ""}]}}
    agent = ImpactAnalysisAgent()
    o = make_orch([StageSpec("requirements", "req"), StageSpec("impact", "impact_analysis", ["requirements"],
                                                                write_scope=["spec/"])],
                  [FnAgent("req", lambda c: spec), agent])
    o.run()
    out = o.stages["impact"].output
    bug = [i for i in out["impacted"] if i["cr"] == "BUG-142"]
    assert bug and bug[0]["symbol"] == "build_app.go" and bug[0]["file"] == "shortener/app.py"
    assert out["tables"] == {"links": "shortener/store.py"}
    assert any("expired" in g for g in out["test_gaps"])
