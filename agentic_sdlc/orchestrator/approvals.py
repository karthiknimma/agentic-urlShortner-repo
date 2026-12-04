"""Human-in-the-loop approval providers.

* ``InteractiveApprover`` – prompts on the terminal (default for real use).
* ``ScriptedApprover``    – replays decisions from the scenario file so demos and CI are
                            deterministic. Every decision is attributed to
                            ``scripted:<name>`` in the audit trail; it is never presented
                            as a real human sign-off.
* ``DenyAllApprover``     – safe default for unattended runs: anything high-impact stops.
"""
from __future__ import annotations

import sys
from typing import Protocol

from .models import ApprovalDecision, ApprovalRequest


class ApprovalProvider(Protocol):
    def request(self, req: ApprovalRequest) -> ApprovalDecision: ...


class DenyAllApprover:
    def request(self, req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(False, "policy:deny-all",
                                "unattended run: high-impact actions require a human")


class ScriptedApprover:
    """Decisions keyed by ``<kind>:<stage>`` (or ``<kind>:*``); unmatched => deny."""

    def __init__(self, script: dict[str, dict], name: str = "reviewer"):
        self.script = script or {}
        self.name = name
        self.consumed: dict[str, int] = {}

    def request(self, req: ApprovalRequest) -> ApprovalDecision:
        for key in (f"{req.kind}:{req.stage}", f"{req.kind}:*"):
            if key in self.script:
                entry = self.script[key]
                # A list scripts successive decisions for repeated requests.
                if isinstance(entry, list):
                    i = self.consumed.get(key, 0)
                    self.consumed[key] = i + 1
                    entry = entry[min(i, len(entry) - 1)]
                return ApprovalDecision(
                    approved=bool(entry.get("approve", True)),
                    approver=f"scripted:{entry.get('approver', self.name)}",
                    comment=entry.get("comment", ""),
                    answers=dict(entry.get("answers", {})),
                )
        return ApprovalDecision(False, f"scripted:{self.name}", f"no scripted decision for {req.kind}:{req.stage}")


class InteractiveApprover:
    def __init__(self, stream_in=None, stream_out=None):
        self.inp = stream_in or sys.stdin
        self.out = stream_out or sys.stdout

    def _ask(self, prompt: str) -> str:
        self.out.write(prompt)
        self.out.flush()
        return self.inp.readline().strip()

    def request(self, req: ApprovalRequest) -> ApprovalDecision:
        w = self.out.write
        w("\n" + "=" * 72 + f"\n APPROVAL REQUIRED  [{req.kind}]  stage={req.stage}  risk={req.risk.value}\n")
        w(f" {req.summary}\n")
        for k, v in req.details.items():
            w(f"   - {k}: {v}\n")
        answers: dict[str, str] = {}
        for q in req.questions:
            default = q.get("default", "")
            a = self._ask(f"\n Q[{q['id']}] {q['question']}\n   (default: {default})\n   > ")
            answers[q["id"]] = a or default
        name = self._ask(" Your name (approver): ") or "anonymous"
        verdict = self._ask(" Approve? [y/N]: ").lower()
        comment = self._ask(" Comment (optional): ")
        w("=" * 72 + "\n")
        return ApprovalDecision(verdict in ("y", "yes"), f"human:{name}", comment, answers)
