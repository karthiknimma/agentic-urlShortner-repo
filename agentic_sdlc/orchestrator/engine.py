"""The orchestration engine.

Non-linear, stateful execution of an SDLC dependency graph:

* ready-set scheduling with parallel branches and join (synchronisation) points
* entry / exit gates per stage
* human approval checkpoints (pre-stage, pre-commit for high-risk changesets,
  clarification of ambiguous requirements)
* bounded retries with backoff -> fallback agent -> safe-stop
* transactional changesets with rollback; committed changesets are reverted when a
  stage is invalidated
* repair loops (e.g. validation failure re-opens implementation with feedback)
* dynamic re-planning when upstream outputs change (fingerprint-based invalidation)
* safe-stop (operator STOP file / SIGINT / budget) and resume from persisted state
* hash-chained audit trail + reliability metrics
"""
from __future__ import annotations

import hashlib
import json
import signal
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .approvals import ApprovalProvider
from .audit import AuditLog
from .context import Agent, GateRegistry, StageContext
from .graph import DependencyGraph
from .metrics import MetricsCollector
from .models import (AgentError, ApprovalRequest, AttemptRecord, Decision, FatalError, GateFailure,
                     NeedsClarification, PolicyViolation, Risk, RunStatus, StageSpec, StageState,
                     StageStatus, TransientError, to_jsonable)
from .policy import PolicyEngine, PolicyResult
from .workspace import ChangeSet

Planner = Callable[[dict[str, Any], dict[str, Any] | None], list[StageSpec]]


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(to_jsonable(obj), sort_keys=True, default=str).encode()).hexdigest()[:16]


@dataclass
class Budget:
    max_wall_seconds: float = 900.0
    max_total_attempts: int = 60
    max_llm_calls: int = 40


@dataclass
class _Outcome:
    stage: str
    agent: str
    attempt: int
    ok: bool
    output: dict[str, Any] | None
    changeset: ChangeSet
    error: AgentError | None
    policy: PolicyResult | None
    decisions: list[Decision]
    started: float
    ended: float = field(default_factory=time.time)


class Orchestrator:
    def __init__(self, *, run_id: str, run_dir: Path, repo_dir: Path, scenario: dict[str, Any],
                 planner: Planner, agents: dict[str, Agent], gates: GateRegistry,
                 approver: ApprovalProvider, policy: PolicyEngine, llm: Any,
                 budget: Budget | None = None, max_parallel: int = 3,
                 echo: Callable[[dict], None] | None = None, stop_after: str | None = None,
                 retry_backoff: float = 0.2):
        self.run_id = run_id
        self.run_dir = Path(run_dir)
        self.repo = Path(repo_dir)
        self.scenario = scenario
        self.planner = planner
        self.agents = agents
        self.gates = gates
        self.approver = approver
        self.policy = policy
        self.llm = llm
        self.budget = budget or Budget()
        self.max_parallel = max_parallel
        self.stop_after = stop_after
        self.retry_backoff = retry_backoff
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(self.run_dir / "audit.jsonl", run_id, echo=echo)
        self.metrics = MetricsCollector()
        self.status = RunStatus.RUNNING
        self.halt_reason: str | None = None
        self.shared: dict[str, Any] = {
            "scenario": scenario.get("name"),
            "kind": scenario.get("kind"),
            "requirement": scenario.get("requirement", ""),
            "clarifications": {},
            "amendments": [],
        }
        self.stages: dict[str, StageState] = {}
        self.graph: DependencyGraph | None = None
        self.decisions: list[Decision] = []
        self.plan_history: list[dict[str, Any]] = []
        self.changesets: dict[str, ChangeSet] = {}
        self.pending_events = list(scenario.get("events", []))
        self.faults: dict[str, list[dict[str, Any]]] = scenario.get("fault_injection", {}) or {}
        self._stop = threading.Event()
        self._total_attempts = 0

    # ================================================================ planning
    def _apply_plan(self, specs: list[StageSpec], reason: str) -> None:
        new_graph = DependencyGraph(specs)  # validates: unknown deps, cycles, repair targets
        added, changed, removed = [], [], []
        for s in specs:
            if s.id not in self.stages:
                self.stages[s.id] = StageState(spec=s)
                added.append(s.id)
            else:
                st = self.stages[s.id]
                if st.status is StageStatus.REMOVED:
                    st.status = StageStatus.PENDING
                    added.append(s.id)
                if st.spec.signature() != s.signature():
                    changed.append(s.id)
                    st.spec = s
                    if st.status is StageStatus.SUCCEEDED:
                        self._invalidate(s.id, "stage definition changed by re-plan", cascade=False)
                else:
                    st.spec = s
        for sid, st in self.stages.items():
            if sid not in new_graph.stages and st.status is not StageStatus.REMOVED:
                if st.status is StageStatus.SUCCEEDED:
                    self._revert_stage(sid)
                st.status = StageStatus.REMOVED
                removed.append(sid)
        self.graph = new_graph
        entry = {"version": len(self.plan_history) + 1, "reason": reason, "added": added,
                 "changed": changed, "removed": removed, "levels": new_graph.levels(),
                 "ts": time.time()}
        self.plan_history.append(entry)
        if len(self.plan_history) > 1 and (added or changed or removed):
            self.metrics.inc("replans")
        self.audit.emit("plan_created" if len(self.plan_history) == 1 else "replanned", **entry,
                        stages=[s.id for s in specs])

    # ================================================================ public API
    def run(self) -> RunStatus:
        self.metrics.started = time.time()
        self.audit.emit("run_started", scenario=self.scenario.get("name"),
                        kind=self.scenario.get("kind"), llm=getattr(self.llm, "name", "?"),
                        approver=type(self.approver).__name__, budget=self.budget.__dict__)
        if self.graph is None:
            self._apply_plan(self.planner(self.scenario, None), "initial plan from scenario")
        prev_handler = None
        if threading.current_thread() is threading.main_thread():
            prev_handler = signal.signal(signal.SIGINT, lambda *_: self.request_stop("SIGINT"))
        try:
            self._loop()
        finally:
            if prev_handler is not None:
                signal.signal(signal.SIGINT, prev_handler)
        self.metrics.ended = time.time()
        self._persist()
        self.audit.emit("run_completed", status=self.status.value, reason=self.halt_reason,
                        metrics=self.metrics_snapshot())
        self._persist()
        return self.status

    def request_stop(self, reason: str = "operator") -> None:
        self.halt_reason = self.halt_reason or f"safe-stop requested ({reason})"
        self._stop.set()

    # ================================================================ main loop
    def _loop(self) -> None:
        running: dict[Future, tuple[str, ChangeSet, float]] = {}
        retry_at: dict[str, float] = {}
        next_agent: dict[str, tuple[str, int]] = {}  # stage -> (agent, attempt#) for retries/fallback
        with ThreadPoolExecutor(max_workers=self.max_parallel, thread_name_prefix="agent") as pool:
            while True:
                self._check_stop_conditions()
                if self._stop.is_set():
                    self._safe_stop(running)
                    return
                if not running:
                    self._process_events()

                # ---------------------------------------------- schedule ready stages
                now = time.time()
                for sid in self._ready_stages():
                    if len(running) >= self.max_parallel:
                        break
                    if retry_at.get(sid, 0) > now:
                        continue
                    st = self.stages[sid]
                    if sid not in next_agent:  # fresh start (not a retry)
                        if not self._enter(st):
                            if self.status is not RunStatus.RUNNING:
                                self._safe_stop(running)
                                return
                            continue
                        next_agent[sid] = (st.spec.agent, 1)
                    agent, attempt = next_agent[sid]
                    fut, cs = self._submit(pool, st, agent, attempt)
                    running[fut] = (sid, cs, time.time())

                if not running:
                    if any(retry_at.get(s, 0) > time.time() for s in self._ready_stages()):
                        time.sleep(0.05)
                        continue
                    self._finish_if_done()
                    return

                done, _ = wait(list(running), timeout=0.25, return_when=FIRST_COMPLETED)
                # ---------------------------------------------- timeouts
                for fut, (sid, cs, started) in list(running.items()):
                    if fut in done:
                        continue
                    if time.time() - started > self.stages[sid].spec.timeout_s:
                        cs.seal()
                        running.pop(fut)
                        agent, attempt = next_agent[sid]
                        out = _Outcome(sid, agent, attempt, False, None, cs,
                                       TransientError(f"stage timed out after {self.stages[sid].spec.timeout_s}s"),
                                       None, [], started)
                        self._handle_failure(out, next_agent, retry_at)
                # ---------------------------------------------- completions
                for fut in done:
                    sid, cs, started = running.pop(fut)
                    out: _Outcome = fut.result()
                    if out.ok:
                        next_agent.pop(sid, None)
                        self._handle_success(out)
                    else:
                        self._handle_failure(out, next_agent, retry_at)
                    if self.status is not RunStatus.RUNNING:
                        self._safe_stop(running)
                        return

    # ================================================================ scheduling helpers
    def _ready_stages(self) -> list[str]:
        assert self.graph is not None
        ready = []
        for sid in self.graph.topological_order():
            st = self.stages[sid]
            if st.status not in (StageStatus.PENDING, StageStatus.STALE):
                continue
            # Never build on a stale foundation: every *ancestor* (not just direct deps) must be done.
            if all(self.stages[a].status is StageStatus.SUCCEEDED for a in self.graph.ancestors(sid)):
                ready.append(sid)
        return ready

    def _fingerprint(self, st: StageState) -> str:
        deps = {d: self.stages[d].output_hash for d in st.spec.deps}
        base = {"sig": st.spec.signature(), "deps": deps}
        if not st.spec.deps:  # root stages depend on the requirement bundle
            base["req"] = {k: self.shared[k] for k in ("requirement", "clarifications", "amendments")}
        return _hash(base)

    def _make_ctx(self, st: StageState, agent: str, attempt: int, cs: ChangeSet) -> StageContext:
        parents = [d.id for d in self.decisions if d.stage in st.spec.deps]
        faults = [f["type"] for f in self.faults.get(st.spec.id, [])
                  if f.get("attempt", 1) == attempt and f.get("agent", agent) == agent
                  and f.get("run", 1) == st.runs]
        return StageContext(
            run_id=self.run_id, stage=st.spec.id, attempt=attempt, agent=agent,
            params=dict(st.spec.params), repo=self.repo, changes=cs,
            inputs={d: self.stages[d].output or {} for d in st.spec.deps},
            shared=self.shared,
            all_outputs={k: v.output for k, v in self.stages.items()
                         if v.output is not None and v.status is StageStatus.SUCCEEDED},
            llm=self.llm, audit=self.audit, feedback=list(st.feedback),
            injected_faults=faults, lineage_parents=parents)

    # ---------------------------------------------------------------- entry
    def _enter(self, st: StageState) -> bool:
        """Entry gates + pre-stage approval. Returns False if the stage cannot start."""
        sid = st.spec.id
        st.runs += 1
        probe = ChangeSet(self.repo, sid, st.spec.write_scope)
        ctx = self._make_ctx(st, st.spec.agent, 0, probe)
        for g in st.spec.entry_gates:
            ok, msg = self._run_gate(g, ctx, None)
            self.audit.emit("gate_checked", stage=sid, gate=g, phase="entry", passed=ok, message=msg)
            if not ok:
                st.status = StageStatus.BLOCKED
                self._halt(f"entry gate '{g}' failed for {sid}: {msg}")
                return False
        if st.spec.requires_approval:
            req = ApprovalRequest(self.run_id, sid, "stage", st.spec.approval_reason or f"Run stage {sid}?",
                                  Risk.HIGH, details=self._approval_details(sid))
            if not self._approve(req):
                st.status = StageStatus.BLOCKED
                self._halt(f"approval denied for stage {sid}")
                return False
        st.status = StageStatus.RUNNING
        return True

    def _approval_details(self, sid: str) -> dict[str, Any]:
        st = self.stages[sid]
        details: dict[str, Any] = {"depends_on": st.spec.deps}
        for d in st.spec.deps:
            o = self.stages[d].output or {}
            if "summary" in o:
                details[f"{d}.summary"] = o["summary"]
        return details

    def _approve(self, req: ApprovalRequest) -> bool:
        self.metrics.inc("approvals_requested")
        self.audit.emit("approval_requested", stage=req.stage, approval_id=req.id, kind=req.kind,
                        summary=req.summary, risk=req.risk.value, details=req.details,
                        questions=req.questions)
        t0 = time.time()
        decision = self.approver.request(req)
        self.metrics.approval_wait.append(time.time() - t0)
        self.audit.emit("approval_granted" if decision.approved else "approval_denied", stage=req.stage,
                        actor=decision.approver, approval_id=req.id, kind=req.kind,
                        comment=decision.comment, answers=decision.answers)
        self.decisions.append(Decision(stage=req.stage, actor=decision.approver,
                                       summary=f"{'APPROVED' if decision.approved else 'DENIED'} {req.kind}: {req.summary}",
                                       rationale=decision.comment))
        if not decision.approved:
            self.metrics.inc("approvals_denied")
        if decision.answers:
            self.shared["clarifications"].update(decision.answers)
        return decision.approved

    # ---------------------------------------------------------------- execution
    def _submit(self, pool: ThreadPoolExecutor, st: StageState, agent: str, attempt: int):
        cs = ChangeSet(self.repo, st.spec.id, st.spec.write_scope)
        st.status = StageStatus.RUNNING
        ctx = self._make_ctx(st, agent, attempt, cs)
        st.input_fingerprint = self._fingerprint(st)
        self._total_attempts += 1
        self.metrics.inc("stage_attempts")
        self.audit.emit("stage_started", stage=st.spec.id, agent=agent, attempt=attempt,
                        run=st.runs, input_fingerprint=st.input_fingerprint,
                        injected_faults=ctx.injected_faults, feedback=ctx.feedback[-3:])
        return pool.submit(self._execute, st.spec, agent, ctx), cs

    def _execute(self, spec: StageSpec, agent_name: str, ctx: StageContext) -> _Outcome:
        """Runs in a worker thread. Never raises; returns an _Outcome."""
        started = time.time()
        try:
            if "transient" in ctx.injected_faults:
                raise TransientError("injected transient fault (simulated upstream 503)")
            agent = self.agents[agent_name]
            output = agent.run(ctx) or {}
            policy = self.policy.evaluate(ctx.changes)
            if policy.violations:
                self.metrics.inc("policy_violations", len(policy.violations))
                for v in policy.violations:
                    self.audit.emit("policy_violation", stage=spec.id, rule=v.rule, category=v.category,
                                    severity=v.severity, path=v.path, line=v.line, message=v.message)
            if not policy.ok:
                fb = "; ".join(f"{v.rule} at {v.path}:{v.line}: {v.message}" for v in policy.blocking)
                raise PolicyViolation(f"{len(policy.blocking)} blocking policy violation(s)", feedback=fb)
            for g in spec.exit_gates:
                ok, msg = self._run_gate(g, ctx, output)
                self.audit.emit("gate_checked", stage=spec.id, gate=g, phase="exit", passed=ok, message=msg)
                if not ok:
                    raise GateFailure(f"exit gate '{g}' failed: {msg}", feedback=msg)
            return _Outcome(spec.id, agent_name, ctx.attempt, True, output, ctx.changes, None, policy,
                            ctx.decisions, started)
        except AgentError as e:
            return _Outcome(spec.id, agent_name, ctx.attempt, False, None, ctx.changes, e, None,
                            ctx.decisions, started)
        except Exception as e:  # unexpected agent crash => treat as retryable fault
            err = TransientError(f"{type(e).__name__}: {e}")
            return _Outcome(spec.id, agent_name, ctx.attempt, False, None, ctx.changes, err, None,
                            ctx.decisions, started)

    def _run_gate(self, name: str, ctx: StageContext, output: dict | None) -> tuple[bool, str]:
        try:
            return self.gates.get(name)(ctx, output)
        except NeedsClarification:
            raise
        except Exception as e:  # a crashing gate is a failed gate (fail closed)
            return False, f"gate error: {type(e).__name__}: {e}"

    # ---------------------------------------------------------------- success path
    def _handle_success(self, out: _Outcome) -> None:
        st = self.stages[out.stage]
        if st.status is not StageStatus.RUNNING:   # invalidated or removed while running
            out.changeset.rollback()
            self.audit.emit("result_discarded", stage=out.stage, reason=f"stage is {st.status.value}")
            return
        cs, policy = out.changeset, out.policy
        if policy and policy.risk is Risk.HIGH and cs.changes:
            req = ApprovalRequest(self.run_id, out.stage, "changeset",
                                  f"Commit HIGH-risk changeset {cs.id} from {out.stage}",
                                  Risk.HIGH, details={**cs.summary(), "risk_reasons": policy.risk_reasons})
            if not self._approve(req):
                cs.rollback()
                self.metrics.inc("rollbacks")
                self.audit.emit("rollback", stage=out.stage, changeset=cs.id, reason="changeset rejected by reviewer")
                st.status = StageStatus.BLOCKED
                self._halt(f"high-risk changeset from {out.stage} rejected")
                return
        self._record_attempt(st, out, ok=True)
        cs.committed = True
        if cs.changes:
            cs.save_journal(self.run_dir / "changesets")
            self.changesets[cs.id] = cs
            st.committed_changesets.append(cs.id)
        old_hash = st.output_hash
        st.output = out.output
        # Output identity = what the agent *said* + what it *wrote*: a re-run that produces different
        # file content must invalidate downstream stages even if its summary is identical.
        st.output_hash = _hash({"output": out.output, "artifacts": cs.digest() if cs.changes else None})
        st.status = StageStatus.SUCCEEDED
        st.feedback.clear()
        for d in out.decisions:
            self.decisions.append(d)
            self.audit.emit("decision", stage=out.stage, actor=d.actor, decision_id=d.id,
                            summary=d.summary, rationale=d.rationale, inputs=d.inputs)
        if st.first_failure_ts and not st.recovered_ts:
            st.recovered_ts = time.time()
            self.metrics.recovery_times.append(st.recovered_ts - st.first_failure_ts)
        self.metrics.inc("stage_successes")
        self.audit.emit("stage_succeeded", stage=out.stage, agent=out.agent, attempt=out.attempt,
                        output_hash=st.output_hash, changed=old_hash != st.output_hash,
                        changeset=cs.summary() if cs.changes else None,
                        risk=policy.risk.value if policy else None,
                        summary=(out.output or {}).get("summary"))
        self._persist()

        # --- dynamic re-planning: the plan is a function of the requirement spec
        if st.spec.params.get("replan_on_change") and old_hash != st.output_hash:
            self._apply_plan(self.planner(self.scenario, out.output),
                             f"output of '{out.stage}' changed ({old_hash} -> {st.output_hash})")
        # --- invalidate downstream stages whose inputs changed
        self._invalidate_stale_children(out.stage)
        if self.stop_after and out.stage == self.stop_after:
            self.request_stop(f"stop_after={self.stop_after}")

    def _invalidate_stale_children(self, sid: str) -> None:
        assert self.graph is not None
        for child in self.graph.children(sid):
            cst = self.stages[child]
            if cst.status is StageStatus.SUCCEEDED and cst.input_fingerprint != self._fingerprint(cst):
                self._invalidate(child, f"upstream '{sid}' output changed")

    def _invalidate(self, sid: str, reason: str, cascade: bool = True) -> None:
        st = self.stages[sid]
        if st.status is not StageStatus.SUCCEEDED:
            return
        reverted = self._revert_stage(sid)
        st.status = StageStatus.STALE
        st.output = None
        self.metrics.inc("stale_invalidations")
        self.audit.emit("stage_invalidated", stage=sid, reason=reason, reverted_changesets=reverted)
        # Grandchildren are re-checked when this stage re-succeeds (memoised if output unchanged).

    def _revert_stage(self, sid: str) -> list[str]:
        st = self.stages[sid]
        reverted = []
        for cs_id in reversed(st.committed_changesets):
            cs = self.changesets.get(cs_id) or ChangeSet.load_journal(
                self.repo, self.run_dir / "changesets" / f"{cs_id}.json")
            cs.rollback()
            reverted.append(cs_id)
            self.metrics.inc("rollbacks")
        st.committed_changesets.clear()
        if reverted:
            self.audit.emit("rollback", stage=sid, changesets=reverted, reason="revert committed work")
        return reverted

    # ---------------------------------------------------------------- failure path
    def _record_attempt(self, st: StageState, out: _Outcome, ok: bool) -> None:
        rec = AttemptRecord(out.attempt, out.agent, out.started, out.ended, ok,
                            None if ok else str(out.error), None if ok else type(out.error).__name__)
        st.attempts.append(rec)
        self.metrics.observe_stage(st.spec.id, rec.duration)

    def _handle_failure(self, out: _Outcome, next_agent: dict, retry_at: dict) -> None:
        st = self.stages[out.stage]
        err = out.error or FatalError("unknown failure")
        n = out.changeset.rollback()
        self._record_attempt(st, out, ok=False)
        st.attempts[-1].rolled_back = n > 0
        self.metrics.inc("stage_failures")
        st.first_failure_ts = st.first_failure_ts or time.time()
        st.recovered_ts = None
        if n:
            self.metrics.inc("rollbacks")
            self.audit.emit("rollback", stage=out.stage, changeset=out.changeset.id, files=n,
                            reason="failed attempt")
        self.audit.emit("stage_attempt_failed", stage=out.stage, agent=out.agent, attempt=out.attempt,
                        error_type=type(err).__name__, error=str(err), feedback=err.feedback)
        if st.status is not StageStatus.RUNNING:
            next_agent.pop(out.stage, None)
            return

        # 1) ambiguity -> human clarification -> retry the same stage
        if isinstance(err, NeedsClarification):
            req = ApprovalRequest(self.run_id, out.stage, "clarification", str(err), Risk.MEDIUM,
                                  questions=err.questions)
            if self._approve(req) and self.shared["clarifications"]:
                st.feedback.append("clarifications received: " + json.dumps(self.shared["clarifications"]))
                next_agent[out.stage] = (out.agent, out.attempt + 1)
                st.status = StageStatus.PENDING
                return
            st.status = StageStatus.BLOCKED
            self._halt(f"clarification not provided for {out.stage}")
            return

        # 2) repair loop: a verification stage re-opens the producing stages with feedback
        if isinstance(err, GateFailure) and st.spec.reopen_on_failure:
            if st.repair_cycles < st.spec.max_repair_cycles:
                st.repair_cycles += 1
                self.metrics.inc("repair_cycles")
                for target in st.spec.reopen_on_failure:
                    tst = self.stages[target]
                    tst.feedback.append(f"[{out.stage}] {err.feedback}")
                    self._invalidate(target, f"repair loop from '{out.stage}' (cycle {st.repair_cycles})")
                st.status = StageStatus.PENDING
                next_agent.pop(out.stage, None)
                self.audit.emit("repair_loop", stage=out.stage, reopened=st.spec.reopen_on_failure,
                                cycle=st.repair_cycles, max=st.spec.max_repair_cycles)
                return

        # 3) bounded retry of the same agent
        attempts_by_agent = sum(1 for a in st.attempts if a.agent == out.agent)
        max_for_agent = st.spec.max_attempts if out.agent == st.spec.agent else max(1, st.spec.max_attempts - 1)
        if err.retryable and attempts_by_agent < max_for_agent and self._total_attempts < self.budget.max_total_attempts:
            delay = self.retry_backoff * (2 ** (attempts_by_agent - 1))
            st.feedback.append(err.feedback)
            next_agent[out.stage] = (out.agent, out.attempt + 1)
            retry_at[out.stage] = time.time() + delay
            st.status = StageStatus.PENDING
            self.metrics.inc("retries")
            self.audit.emit("retry_scheduled", stage=out.stage, agent=out.agent, next_attempt=out.attempt + 1,
                            backoff_s=round(delay, 3), reason=type(err).__name__)
            return

        # 4) fallback agent (once)
        if st.spec.fallback_agent and out.agent != st.spec.fallback_agent:
            st.feedback.append(err.feedback)
            next_agent[out.stage] = (st.spec.fallback_agent, out.attempt + 1)
            st.status = StageStatus.PENDING
            self.metrics.inc("fallbacks")
            self.audit.emit("fallback", stage=out.stage, from_agent=out.agent, to_agent=st.spec.fallback_agent,
                            reason=str(err))
            return

        # 5) give up -> safe stop
        st.status = StageStatus.FAILED
        next_agent.pop(out.stage, None)
        self._halt(f"stage {out.stage} failed after {len(st.attempts)} attempt(s): {err}")

    # ================================================================ events / stop / finish
    def _process_events(self) -> None:
        """Apply external events (e.g. requirement change) at quiescent points."""
        for ev in list(self.pending_events):
            after = ev.get("after_stage")
            if after and self.stages.get(after, None) and self.stages[after].status is StageStatus.SUCCEEDED:
                self.pending_events.remove(ev)
                if ev["type"] == "requirement_change":
                    self.shared["amendments"].append({"text": ev["text"], "by": ev.get("actor", "stakeholder")})
                    self.audit.emit("requirement_changed", actor=ev.get("actor", "stakeholder"),
                                    text=ev["text"], after_stage=after)
                    root = ev.get("invalidate", "requirements")
                    if root not in self.stages:
                        self.audit.emit("event_ignored", reason=f"unknown stage '{root}'", event=ev)
                        continue
                    self._invalidate(root, "requirement amended")
                    self.stages[root].feedback.append(f"amendment: {ev['text']}")

    def _check_stop_conditions(self) -> None:
        if (self.run_dir / "STOP").exists():
            self.request_stop("STOP file present")
        if self.metrics.started and time.time() - self.metrics.started > self.budget.max_wall_seconds:
            self.request_stop("wall-clock budget exhausted")
        if self._total_attempts >= self.budget.max_total_attempts:
            self.request_stop("attempt budget exhausted")
        if getattr(self.llm, "calls", 0) > self.budget.max_llm_calls:
            self.request_stop("LLM call budget exhausted")

    def _halt(self, reason: str) -> None:
        self.status = RunStatus.HALTED
        self.halt_reason = reason
        self._stop.set()

    def _safe_stop(self, running: dict) -> None:
        """Stop scheduling, discard in-flight work (rolled back), persist resumable state."""
        for fut, (sid, cs, _) in list(running.items()):
            cs.seal()
            try:
                fut.result(timeout=self.stages[sid].spec.timeout_s)
            except Exception:
                pass
            cs.rollback()
            self.stages[sid].status = StageStatus.PENDING
            self.audit.emit("rollback", stage=sid, changeset=cs.id, reason="in-flight work discarded by safe-stop")
            running.pop(fut)
        if self.status is RunStatus.RUNNING:
            self.status = RunStatus.HALTED
        self.metrics.inc("safe_stops")
        self.audit.emit("safe_stop", reason=self.halt_reason,
                        resumable=[s for s, st in self.stages.items()
                                   if st.status in (StageStatus.PENDING, StageStatus.STALE)])

    def _finish_if_done(self) -> None:
        live = {s: st.status for s, st in self.stages.items() if st.status is not StageStatus.REMOVED}
        if all(v is StageStatus.SUCCEEDED for v in live.values()):
            self.status = RunStatus.SUCCEEDED
        else:
            self.status = RunStatus.HALTED
            stuck = {s: v.value for s, v in live.items() if v is not StageStatus.SUCCEEDED}
            self.halt_reason = self.halt_reason or f"no runnable stages; unfinished: {stuck}"

    # ================================================================ persistence / reporting
    def metrics_snapshot(self) -> dict[str, Any]:
        snap = self.metrics.snapshot()
        live = [st for st in self.stages.values() if st.status is not StageStatus.REMOVED and st.attempts]
        if live:
            snap["first_pass_yield"] = round(sum(1 for st in live if st.attempts[0].ok) / len(live), 3)
        snap["run_status"] = self.status.value
        return snap

    def state_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "halt_reason": self.halt_reason,
            "scenario": self.scenario.get("name"),
            "shared": self.shared,
            "plan_history": self.plan_history,
            "graph_mermaid": self.graph.to_mermaid({s: st.status.value for s, st in self.stages.items()})
            if self.graph else "",
            "stages": {sid: to_jsonable(st) for sid, st in self.stages.items()},
            "decisions": [to_jsonable(d) for d in self.decisions],
            "pending_events": self.pending_events,
        }

    def _persist(self) -> None:
        (self.run_dir / "state.json").write_text(json.dumps(self.state_dict(), indent=2, default=str))
        (self.run_dir / "metrics.json").write_text(json.dumps(self.metrics_snapshot(), indent=2))

    # ---------------------------------------------------------------- resume
    def load_state(self) -> None:
        data = json.loads((self.run_dir / "state.json").read_text())
        self.shared = data["shared"]
        self.plan_history = data["plan_history"]
        self.pending_events = data.get("pending_events", [])
        for sid, raw in data["stages"].items():
            spec = StageSpec(**raw["spec"])
            st = StageState(spec=spec, status=StageStatus(raw["status"]), output=raw["output"],
                            output_hash=raw["output_hash"], input_fingerprint=raw["input_fingerprint"],
                            committed_changesets=raw["committed_changesets"], runs=raw["runs"],
                            repair_cycles=raw["repair_cycles"], feedback=raw["feedback"])
            st.attempts = [AttemptRecord(**a) for a in raw["attempts"]]
            if st.status in (StageStatus.RUNNING, StageStatus.AWAITING_APPROVAL, StageStatus.BLOCKED,
                             StageStatus.FAILED):
                st.status = StageStatus.PENDING
            self.stages[sid] = st
        self.decisions = [Decision(**d) for d in data["decisions"]]
        live = [st.spec for st in self.stages.values() if st.status is not StageStatus.REMOVED]
        self.graph = DependencyGraph(live)
        self.status = RunStatus.RUNNING
        self.halt_reason = None
        (self.run_dir / "STOP").unlink(missing_ok=True)
        prev = self.run_dir / "metrics.json"
        if prev.exists():  # carry reliability counters across the stop/resume boundary
            for k, v in json.loads(prev.read_text())["counters"].items():
                self.metrics.counters[k] = v
        self.audit.emit("run_resumed", completed=[s for s, st in self.stages.items()
                                                  if st.status is StageStatus.SUCCEEDED])
