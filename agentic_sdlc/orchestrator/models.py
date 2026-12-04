"""Core data model for the orchestration engine.

Everything the engine persists is a plain dataclass so a run's state can be
serialised to ``state.json`` and resumed after a safe-stop.
"""
from __future__ import annotations

import enum
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


class StageStatus(str, enum.Enum):
    PENDING = "PENDING"          # waiting for dependencies
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"            # exhausted retries + fallback
    BLOCKED = "BLOCKED"          # entry gate failed / approval denied
    STALE = "STALE"              # upstream output changed; must re-run
    REMOVED = "REMOVED"          # dropped by a re-plan


class RunStatus(str, enum.Enum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    HALTED = "HALTED"            # safe-stop (policy, failure, operator)
    FAILED = "FAILED"


class Risk(str, enum.Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


# --------------------------------------------------------------------------- errors
class AgentError(Exception):
    """Base class. ``retryable`` decides whether the engine retries the same agent."""

    retryable = True

    def __init__(self, message: str, *, feedback: str | None = None):
        super().__init__(message)
        self.feedback = feedback or message


class TransientError(AgentError):
    retryable = True


class GateFailure(AgentError):
    retryable = True


class PolicyViolation(AgentError):
    retryable = True  # the agent may self-correct using the violation as feedback


class LLMUnavailable(AgentError):
    retryable = False  # skip straight to the fallback agent


class FatalError(AgentError):
    retryable = False


class NeedsClarification(AgentError):
    """Raised (usually by an exit gate) when a human must resolve ambiguity first."""

    retryable = False

    def __init__(self, message: str, questions: list[dict[str, Any]]):
        super().__init__(message)
        self.questions = questions


# --------------------------------------------------------------------------- graph
@dataclass
class StageSpec:
    """Declarative description of one node in the SDLC dependency graph."""

    id: str
    agent: str
    deps: list[str] = field(default_factory=list)
    fallback_agent: str | None = None
    entry_gates: list[str] = field(default_factory=list)
    exit_gates: list[str] = field(default_factory=list)
    max_attempts: int = 2
    timeout_s: float = 120.0
    requires_approval: bool = False       # human sign-off before the stage runs
    approval_reason: str = ""
    write_scope: list[str] = field(default_factory=list)  # path prefixes the agent may write
    reopen_on_failure: list[str] = field(default_factory=list)  # repair loop targets
    max_repair_cycles: int = 2
    params: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def signature(self) -> dict[str, Any]:
        """Fields that, if changed by a re-plan, force the stage to re-run."""
        return {"agent": self.agent, "deps": sorted(self.deps), "params": self.params,
                "write_scope": sorted(self.write_scope)}


@dataclass
class Decision:
    """A recorded decision with lineage back to the inputs that produced it."""

    stage: str
    summary: str
    rationale: str = ""
    inputs: list[str] = field(default_factory=list)  # parent decision ids / artifact hashes
    actor: str = "agent"
    id: str = field(default_factory=lambda: "D-" + uuid.uuid4().hex[:8])
    ts: float = field(default_factory=time.time)


@dataclass
class AttemptRecord:
    attempt: int
    agent: str
    started: float
    ended: float = 0.0
    ok: bool = False
    error: str | None = None
    error_type: str | None = None
    rolled_back: bool = False

    @property
    def duration(self) -> float:
        return max(0.0, self.ended - self.started)


@dataclass
class StageState:
    spec: StageSpec
    status: StageStatus = StageStatus.PENDING
    output: dict[str, Any] | None = None
    output_hash: str | None = None
    input_fingerprint: str | None = None
    attempts: list[AttemptRecord] = field(default_factory=list)
    committed_changesets: list[str] = field(default_factory=list)  # changeset ids
    first_failure_ts: float | None = None
    recovered_ts: float | None = None
    repair_cycles: int = 0
    feedback: list[str] = field(default_factory=list)  # carried into the next attempt
    runs: int = 0  # how many times the stage has (re)started from PENDING


@dataclass
class ApprovalRequest:
    run_id: str
    stage: str
    kind: str          # "stage" | "changeset" | "clarification" | "release"
    summary: str
    risk: Risk = Risk.HIGH
    details: dict[str, Any] = field(default_factory=dict)
    questions: list[dict[str, Any]] = field(default_factory=list)
    id: str = field(default_factory=lambda: "A-" + uuid.uuid4().hex[:8])


@dataclass
class ApprovalDecision:
    approved: bool
    approver: str
    comment: str = ""
    answers: dict[str, str] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)


def to_jsonable(obj: Any) -> Any:
    if hasattr(obj, "__dataclass_fields__"):
        return {k: to_jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(v) for v in obj]
    return obj
