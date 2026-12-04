"""Cross-stage context handed to agents, plus the agent / gate interfaces."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from .models import Decision

if TYPE_CHECKING:
    from ..llm import LLMClient
    from .audit import AuditLog
    from .workspace import ChangeSet


@dataclass
class StageContext:
    run_id: str
    stage: str
    attempt: int
    agent: str
    params: dict[str, Any]
    repo: Path                         # read access to the target codebase
    changes: "ChangeSet"               # the only write path
    inputs: dict[str, dict[str, Any]]  # outputs of direct dependencies
    shared: dict[str, Any]             # run-level context (requirement text, clarifications, ...)
    all_outputs: dict[str, dict[str, Any]]  # read-only view of every completed stage
    llm: "LLMClient"
    audit: "AuditLog"
    feedback: list[str] = field(default_factory=list)
    injected_faults: list[str] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    lineage_parents: list[str] = field(default_factory=list)  # decision ids of upstream stages

    # ------------------------------------------------------------------ helpers
    @property
    def spec(self) -> dict[str, Any]:
        """The normalised requirement spec (output of the requirements stage)."""
        return self.all_outputs.get("requirements", {}).get("spec", {})

    def output_of(self, stage: str) -> dict[str, Any]:
        return self.all_outputs.get(stage, {})

    def decide(self, summary: str, rationale: str = "", *, inputs: list[str] | None = None) -> Decision:
        d = Decision(stage=self.stage, summary=summary, rationale=rationale,
                     inputs=list(inputs if inputs is not None else self.lineage_parents),
                     actor=f"agent:{self.agent}")
        self.decisions.append(d)
        return d

    def log(self, message: str, **data: Any) -> None:
        self.audit.emit("agent_log", stage=self.stage, actor=f"agent:{self.agent}",
                        attempt=self.attempt, message=message, **data)

    def fault(self, kind: str) -> bool:
        return kind in self.injected_faults


class Agent(Protocol):
    name: str

    def run(self, ctx: StageContext) -> dict[str, Any]: ...


# A gate returns (passed, message). Entry gates get output=None.
Gate = Callable[[StageContext, "dict[str, Any] | None"], "tuple[bool, str]"]


class GateRegistry:
    def __init__(self) -> None:
        self._gates: dict[str, Gate] = {}

    def register(self, name: str, fn: Gate) -> None:
        self._gates[name] = fn

    def get(self, name: str) -> Gate:
        if name not in self._gates:
            raise KeyError(f"unknown gate '{name}'")
        return self._gates[name]

    def names(self) -> list[str]:
        return sorted(self._gates)
