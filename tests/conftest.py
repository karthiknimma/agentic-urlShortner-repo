"""Helpers to drive the engine with tiny in-memory agents (no LLM, no subprocesses)."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from agentic_sdlc.llm import OfflineLLM
from agentic_sdlc.orchestrator.approvals import ScriptedApprover
from agentic_sdlc.orchestrator.context import GateRegistry, StageContext
from agentic_sdlc.orchestrator.engine import Budget, Orchestrator
from agentic_sdlc.orchestrator.models import StageSpec
from agentic_sdlc.orchestrator.policy import PolicyEngine


class FnAgent:
    def __init__(self, name: str, fn: Callable[[StageContext], dict[str, Any]]):
        self.name = name
        self.fn = fn
        self.calls = 0
        self.lock = threading.Lock()

    def run(self, ctx: StageContext) -> dict[str, Any]:
        with self.lock:
            self.calls += 1
        return self.fn(ctx)


def writer(path: str, text: str = "x", out: dict | None = None):
    def _f(ctx: StageContext):
        ctx.changes.write(path, text)
        return dict(out or {"summary": f"wrote {path}"})
    return _f


@pytest.fixture
def make_orch(tmp_path: Path):
    def _make(stages: list[StageSpec] | Callable, agents: list[FnAgent], *, approvals: dict | None = None,
              gates: dict | None = None, scenario: dict | None = None, **kw) -> Orchestrator:
        reg = GateRegistry()
        for name, fn in (gates or {}).items():
            reg.register(name, fn)
        planner = stages if callable(stages) else (lambda sc, req: [StageSpec(**s.__dict__) for s in stages])
        sc = {"name": "t", "kind": "greenfield", "requirement": "r", **(scenario or {})}
        return Orchestrator(run_id="t", run_dir=tmp_path / "run", repo_dir=tmp_path / "repo", scenario=sc,
                            planner=planner, agents={a.name: a for a in agents}, gates=reg,
                            approver=ScriptedApprover(approvals or {"stage:*": {"approve": True},
                                                                    "changeset:*": {"approve": True}}),
                            policy=PolicyEngine(), llm=OfflineLLM(), budget=kw.pop("budget", Budget()),
                            retry_backoff=0.01, **kw)
    return _make


def events(orch: Orchestrator, name: str) -> list[dict]:
    return [e for e in orch.audit.events if e["event"] == name]


def sleeper(seconds: float, out: dict | None = None):
    def _f(ctx):
        time.sleep(seconds)
        return dict(out or {"t": time.time()})
    return _f
