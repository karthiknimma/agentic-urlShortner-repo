"""Behavioural tests for the orchestration engine's control features."""
from __future__ import annotations

import time

from agentic_sdlc.orchestrator.engine import Budget
from agentic_sdlc.orchestrator.models import (GateFailure, LLMUnavailable, NeedsClarification, RunStatus, StageSpec,
                                              StageStatus, TransientError)

from .conftest import FnAgent, events, sleeper, writer


def S(id, agent=None, deps=(), **kw):
    return StageSpec(id, agent or id, list(deps), **kw)


def test_parallel_branches_run_concurrently_and_join(make_orch):
    stages = [S("a"), S("b", deps=["a"]), S("c", deps=["a"]), S("d", deps=["a"]), S("join", deps=["b", "c", "d"])]
    agents = [FnAgent("a", lambda c: {}), FnAgent("b", sleeper(0.4)), FnAgent("c", sleeper(0.4)),
              FnAgent("d", sleeper(0.4)), FnAgent("join", lambda c: {"seen": sorted(c.inputs)})]
    o = make_orch(stages, agents, max_parallel=3)
    t = time.time()
    assert o.run() is RunStatus.SUCCEEDED
    assert time.time() - t < 1.0  # 3 x 0.4s ran in parallel, not 1.2s serially
    assert o.stages["join"].output["seen"] == ["b", "c", "d"]
    started = {e["stage"]: e["seq"] for e in events(o, "stage_started")}
    done = {e["stage"]: e["seq"] for e in events(o, "stage_succeeded")}
    assert started["join"] > max(done["b"], done["c"], done["d"])  # synchronisation point


def test_bounded_retry_then_success_rolls_back_failed_attempt(make_orch, tmp_path):
    def flaky(ctx):
        ctx.changes.write("out/file.txt", f"attempt {ctx.attempt}")
        if ctx.attempt == 1:
            raise TransientError("503")
        return {"ok": True}
    o = make_orch([S("x", max_attempts=3, write_scope=["out/"])], [FnAgent("x", flaky)])
    assert o.run() is RunStatus.SUCCEEDED
    assert (tmp_path / "repo/out/file.txt").read_text() == "attempt 2"
    assert len(events(o, "retry_scheduled")) == 1 and len(events(o, "rollback")) == 1
    assert o.metrics.recovery_times  # MTTR measured


def test_retries_are_bounded_then_fallback_then_safe_stop(make_orch):
    def always_fail(ctx):
        raise TransientError("boom")
    prim, fb = FnAgent("prim", always_fail), FnAgent("fb", always_fail)
    o = make_orch([S("x", agent="prim", fallback_agent="fb", max_attempts=2), S("y", deps=["x"])],
                  [prim, fb, FnAgent("y", lambda c: {})])
    assert o.run() is RunStatus.HALTED
    assert prim.calls == 2 and fb.calls == 1
    assert o.stages["x"].status is StageStatus.FAILED and o.stages["y"].status is StageStatus.PENDING
    assert events(o, "safe_stop")


def test_non_retryable_error_goes_straight_to_fallback(make_orch):
    def unavailable(ctx):
        raise LLMUnavailable("no llm")
    prim = FnAgent("prim", unavailable)
    o = make_orch([S("x", agent="prim", fallback_agent="fb", max_attempts=3)], [prim, FnAgent("fb", lambda c: {})])
    assert o.run() is RunStatus.SUCCEEDED and prim.calls == 1
    assert events(o, "fallback")[0]["data"]["to_agent"] == "fb"


def test_policy_violation_blocks_commit_and_feedback_drives_self_correction(make_orch, tmp_path):
    def agent(ctx):
        bad = any("CHG-001" in f for f in ctx.feedback)
        ctx.changes.write("db/schema.sql", "CREATE TABLE IF NOT EXISTS t (id INT);" if bad else "DROP TABLE t;")
        return {}
    o = make_orch([S("x", write_scope=["db/"], max_attempts=2)], [FnAgent("x", agent)])
    assert o.run() is RunStatus.SUCCEEDED
    assert events(o, "policy_violation")[0]["data"]["rule"] == "CHG-001-destructive-ddl"
    assert "DROP" not in (tmp_path / "repo/db/schema.sql").read_text()


def test_write_scope_enforced(make_orch):
    o = make_orch([S("x", write_scope=["allowed/"], max_attempts=1)], [FnAgent("x", writer("elsewhere/f.py"))])
    assert o.run() is RunStatus.HALTED
    assert "may not write" in o.stages["x"].attempts[0].error


def test_pre_stage_approval_denied_halts(make_orch):
    o = make_orch([S("deploy", requires_approval=True)], [FnAgent("deploy", lambda c: {})],
                  approvals={"stage:deploy": {"approve": False, "comment": "not today"}})
    assert o.run() is RunStatus.HALTED
    assert o.stages["deploy"].status is StageStatus.BLOCKED and not o.stages["deploy"].attempts
    assert events(o, "approval_denied")[0]["data"]["comment"] == "not today"


def test_high_risk_changeset_requires_approval_and_rejection_rolls_back(make_orch, tmp_path):
    (tmp_path / "repo/src").mkdir(parents=True)
    (tmp_path / "repo/src/old.py").write_text("x = 1\n")
    agent = FnAgent("x", lambda c: (c.changes.delete("src/old.py"), {})[1])
    o = make_orch([S("x", write_scope=["src/"])], [agent], approvals={"changeset:x": {"approve": False}})
    assert o.run() is RunStatus.HALTED
    assert (tmp_path / "repo/src/old.py").read_text() == "x = 1\n"  # restored
    assert events(o, "approval_requested")[0]["data"]["kind"] == "changeset"


def test_entry_gate_failure_blocks(make_orch):
    o = make_orch([S("x", entry_gates=["ready"])], [FnAgent("x", lambda c: {})],
                  gates={"ready": lambda c, o: (False, "nope")})
    assert o.run() is RunStatus.HALTED and o.stages["x"].status is StageStatus.BLOCKED


def test_crashing_gate_fails_closed(make_orch):
    def boom(c, o):
        raise RuntimeError("gate bug")
    o = make_orch([S("x", exit_gates=["g"], max_attempts=1)], [FnAgent("x", lambda c: {})], gates={"g": boom})
    assert o.run() is RunStatus.HALTED


def test_repair_loop_reopens_producer_with_feedback(make_orch, tmp_path):
    def impl(ctx):
        fixed = any("off-by-one" in f for f in ctx.feedback)
        ctx.changes.write("app/code.py", "OK" if fixed else "BUG")
        return {}

    def verify(ctx, out):
        good = (ctx.repo / "app/code.py").read_text() == "OK"
        return good, "ok" if good else "off-by-one at boundary"
    stages = [S("impl", write_scope=["app/"]), S("validate", deps=["impl"], exit_gates=["v"],
                                                  reopen_on_failure=["impl"], max_repair_cycles=2)]
    o = make_orch(stages, [FnAgent("impl", impl), FnAgent("validate", lambda c: {})], gates={"v": verify})
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["validate"].repair_cycles == 1 and (tmp_path / "repo/app/code.py").read_text() == "OK"


def test_repair_loop_is_bounded(make_orch):
    stages = [S("impl"), S("validate", deps=["impl"], exit_gates=["v"], reopen_on_failure=["impl"],
                           max_repair_cycles=2, max_attempts=1)]
    impl = FnAgent("impl", lambda c: {})
    o = make_orch(stages, [impl, FnAgent("validate", lambda c: {})], gates={"v": lambda c, o: (False, "never")})
    assert o.run() is RunStatus.HALTED and impl.calls == 3


def test_clarification_checkpoint_feeds_answers_back(make_orch):
    def gate(ctx, out):
        if not ctx.shared["clarifications"]:
            raise NeedsClarification("ambiguous", [{"id": "Q1", "question": "how fast?", "default": "50ms"}])
        return True, "clear"
    agent = FnAgent("req", lambda c: {"answers": dict(c.shared["clarifications"])})
    o = make_orch([S("req", exit_gates=["clear"])], [agent], gates={"clear": gate},
                  approvals={"clarification:req": {"approve": True, "answers": {"Q1": "p95 < 50ms"}}})
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["req"].output["answers"] == {"Q1": "p95 < 50ms"}


def test_dynamic_replan_adds_stage_from_upstream_output(make_orch):
    def planner(sc, req_out):
        stages = [S("req", params={"replan_on_change": True}), S("build", deps=["req"])]
        if req_out and req_out.get("needs_security"):
            stages.append(S("security", deps=["build"]))
        return stages
    agents = [FnAgent("req", lambda c: {"needs_security": True}), FnAgent("build", lambda c: {}),
              FnAgent("security", lambda c: {})]
    o = make_orch(planner, agents)
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["security"].status is StageStatus.SUCCEEDED
    assert events(o, "replanned")[0]["data"]["added"] == ["security"]


def test_requirement_change_invalidates_only_changed_downstream(make_orch, tmp_path):
    def req(ctx):
        return {"ttl": 30 if ctx.shared["amendments"] else 90}

    def design(ctx):
        return {"ttl": ctx.inputs["req"]["ttl"]}

    def docs(ctx):  # does not depend on ttl -> output identical -> memoised
        ctx.changes.write("docs/x.md", "static")
        return {"doc": 1}
    stages = [S("req"), S("design", deps=["req"]), S("docs", deps=["req"], write_scope=["docs/"]),
              S("verify", deps=["design", "docs"])]
    agents = [FnAgent("req", req), FnAgent("design", design), FnAgent("docs", docs), FnAgent("verify", lambda c: {})]
    o = make_orch(stages, agents, scenario={"events": [{"after_stage": "verify", "type": "requirement_change", "invalidate": "req",
                                                        "text": "ttl 30"}]})
    assert o.run() is RunStatus.SUCCEEDED
    calls = {a.name: a.calls for a in agents}
    assert calls == {"req": 2, "design": 2, "docs": 2, "verify": 2}
    assert o.stages["design"].output == {"ttl": 30}
    assert events(o, "requirement_changed")


def test_memoisation_when_upstream_output_unchanged(make_orch):
    stages = [S("req"), S("design", deps=["req"])]
    design = FnAgent("design", lambda c: {})
    o = make_orch(stages, [FnAgent("req", lambda c: {"same": True}), design],
                  scenario={"events": [{"after_stage": "design", "type": "requirement_change", "invalidate": "req", "text": "typo fix"}]})
    assert o.run() is RunStatus.SUCCEEDED
    assert design.calls == 1  # re-ran requirements, output identical -> design not re-run


def test_stage_timeout_seals_changeset(make_orch, tmp_path):
    def slow(ctx):
        time.sleep(0.6)
        try:
            ctx.changes.write("late/file.txt", "too late")
        except PermissionError:
            pass
        return {}
    o = make_orch([S("x", timeout_s=0.2, max_attempts=1, write_scope=["late/"])], [FnAgent("x", slow)])
    assert o.run() is RunStatus.HALTED
    time.sleep(0.6)
    assert not (tmp_path / "repo/late/file.txt").exists()


def test_operator_stop_file_and_resume(make_orch, tmp_path):
    stages = [S("a"), S("b", deps=["a"]), S("c", deps=["b"])]

    def a(ctx):
        (tmp_path / "run" / "STOP").write_text("operator")
        return {}
    agents = [FnAgent("a", a), FnAgent("b", lambda c: {}), FnAgent("c", lambda c: {})]
    o = make_orch(stages, agents)
    assert o.run() is RunStatus.HALTED
    assert o.stages["a"].status is StageStatus.SUCCEEDED and o.stages["c"].status is StageStatus.PENDING
    o2 = make_orch(stages, agents)
    o2.load_state()
    assert o2.run() is RunStatus.SUCCEEDED
    assert agents[0].calls == 1  # completed work is not redone


def test_attempt_budget_triggers_safe_stop(make_orch):
    def fail(ctx):
        raise TransientError("x")
    o = make_orch([S("x", max_attempts=50)], [FnAgent("x", fail)], budget=Budget(max_total_attempts=3))
    assert o.run() is RunStatus.HALTED and len(o.stages["x"].attempts) == 3


def test_metrics_and_audit_are_produced(make_orch, tmp_path):
    o = make_orch([S("a"), S("b", deps=["a"])], [FnAgent("a", lambda c: {}), FnAgent("b", lambda c: {})])
    o.run()
    m = o.metrics_snapshot()
    assert m["attempt_success_rate"] == 1.0 and m["run_status"] == "SUCCEEDED"
    from agentic_sdlc.orchestrator.audit import AuditLog
    ok, _ = AuditLog.verify(tmp_path / "run" / "audit.jsonl")
    assert ok and (tmp_path / "run" / "state.json").exists()


def test_gate_failure_without_repair_retries_with_feedback(make_orch):
    seen = []

    def agent(ctx):
        seen.append(list(ctx.feedback))
        return {"n": ctx.attempt}
    o = make_orch([S("x", exit_gates=["g"], max_attempts=2)], [FnAgent("x", agent)],
                  gates={"g": lambda c, out: (out["n"] > 1, "need attempt 2")})
    assert o.run() is RunStatus.SUCCEEDED
    assert seen[1] == ["need attempt 2"]
    assert isinstance(GateFailure("x"), Exception)


def test_rerun_with_identical_output_but_new_artifacts_invalidates_children(make_orch, tmp_path):
    """Regression: output identity must include what the agent wrote, not just what it reported."""
    def req(ctx):
        return {"amended": bool(ctx.shared["amendments"])}

    def build(ctx):
        ctx.changes.write("app/x.py", "V = 2\n" if ctx.shared["amendments"] else "V = 1\n")
        return {"summary": "built 1 file"}  # identical summary on both runs

    verify = FnAgent("verify", lambda c: {})
    stages = [S("req"), S("build", deps=["req"], write_scope=["app/"]), S("verify", deps=["build"])]
    o = make_orch(stages, [FnAgent("req", req), FnAgent("build", build), verify],
                  scenario={"events": [{"after_stage": "verify", "type": "requirement_change",
                                        "invalidate": "req", "text": "change"}]})
    assert o.run() is RunStatus.SUCCEEDED
    assert verify.calls == 2
    assert (tmp_path / "repo/app/x.py").read_text() == "V = 2\n"
