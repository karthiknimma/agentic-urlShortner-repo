"""Policy guardrails: security, compliance and change control.

The policy engine is deliberately *outside* the agents: agents propose a ChangeSet,
the engine evaluates it, and only a clean (or human-approved) change is committed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import Risk
from .workspace import ChangeSet


@dataclass
class Violation:
    rule: str
    category: str        # security | compliance | change_control
    severity: str        # block | warn
    path: str
    message: str
    line: int | None = None


@dataclass
class PolicyResult:
    violations: list[Violation] = field(default_factory=list)
    risk: Risk = Risk.LOW
    risk_reasons: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> list[Violation]:
        return [v for v in self.violations if v.severity == "block"]

    @property
    def ok(self) -> bool:
        return not self.blocking


_PLACEHOLDER = re.compile(r"test|example|dummy|changeme|placeholder|fake", re.I)

SECURITY_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("SEC-001-hardcoded-secret",
     re.compile(r"""(?i)\b(api[_-]?key|secret|password|passwd|token)\b\s*[:=]\s*["']([^"'\s]{12,})["']"""),
     "Hard-coded credential; load from environment / secret store instead"),
    ("SEC-002-aws-key", re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key id committed"),
    ("SEC-003-private-key", re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"), "Private key committed"),
    ("SEC-004-eval-exec", re.compile(r"(?<![\w.])(eval|exec)\s*\("), "Dynamic code execution"),
    ("SEC-005-shell-injection", re.compile(r"shell\s*=\s*True|os\.system\s*\("), "Shell command injection risk"),
    ("SEC-006-unsafe-deserialise", re.compile(r"pickle\.loads?\(|yaml\.load\((?![^)]*SafeLoader)"),
     "Unsafe deserialisation"),
    ("SEC-007-sql-string-format",
     re.compile(r"""execute\(\s*f["']|execute\([^)]*%\s*\(|execute\([^)]*\.format\("""),
     "SQL built with string formatting (injection risk); use parameters"),
    ("SEC-008-tls-disabled", re.compile(r"verify\s*=\s*False"), "TLS verification disabled"),
]

COMPLIANCE_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("CMP-001-raw-ip-persisted",
     re.compile(r"(?is)CREATE TABLE[^;]*?\b(ip|ip_address|client_ip|remote_addr)\b\s+(TEXT|VARCHAR)"),
     "Data-minimisation policy: raw client IPs must not be persisted"),
]

CHANGE_CONTROL_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("CHG-001-destructive-ddl",
     re.compile(r"(?i)\bDROP\s+(TABLE|COLUMN|INDEX)\b|\bTRUNCATE\b|ALTER\s+TABLE\s+\w+\s+DROP"),
     "Destructive schema change; only additive, backward-compatible migrations are allowed"),
]


class PolicyEngine:
    def __init__(self, *, max_files: int = 40, max_lines: int = 3000,
                 protected_paths: tuple[str, ...] = (".github/", "deploy/", "infra/prod/"),
                 high_risk_line_threshold: int = 250):
        self.max_files = max_files
        self.max_lines = max_lines
        self.protected_paths = protected_paths
        self.high_risk_line_threshold = high_risk_line_threshold

    # ---------------------------------------------------------------- content scan
    def scan_text(self, path: str, text: str) -> list[Violation]:
        out: list[Violation] = []
        is_test = path.startswith("tests/") or "/tests/" in path
        for rule_set, cat in ((SECURITY_RULES, "security"), (COMPLIANCE_RULES, "compliance"),
                              (CHANGE_CONTROL_RULES, "change_control")):
            for rule, rx, msg in rule_set:
                for m in rx.finditer(text):
                    if rule == "SEC-001-hardcoded-secret" and (is_test or _PLACEHOLDER.search(m.group(2))):
                        continue
                    line = text.count("\n", 0, m.start()) + 1
                    snippet = text.splitlines()[line - 1] if text else ""
                    if "policy: allow" in snippet:  # explicit, reviewable waiver
                        continue
                    out.append(Violation(rule, cat, "block", path, msg, line))
        return out

    # ---------------------------------------------------------------- changesets
    def evaluate(self, cs: ChangeSet) -> PolicyResult:
        res = PolicyResult()
        reasons: list[str] = []
        risk = Risk.LOW
        total_lines = 0
        for rel, ch in cs.changes.items():
            if any(rel.startswith(p) for p in self.protected_paths):
                res.violations.append(Violation("CHG-002-protected-path", "change_control", "block",
                                                rel, "Protected path requires a manual change request"))
            if ch.after is not None and rel.endswith((".py", ".sql", ".yaml", ".yml", ".toml", ".cfg", ".env")):
                # Only scan what the agent *introduced*: lines not present before.
                before_lines = set((ch.before or "").splitlines())
                added = "\n".join(ln if ln not in before_lines else "" for ln in ch.after.splitlines())
                res.violations.extend(self.scan_text(rel, added))
            lines = ch.lines_changed()
            total_lines += lines
            if ch.kind == "delete":
                risk = Risk.HIGH
                reasons.append(f"deletes existing file {rel}")
            elif ch.kind == "modify":
                if risk is Risk.LOW:
                    risk = Risk.MEDIUM
                    reasons.append("modifies existing code")
                if re.search(r"(?i)CREATE TABLE|ALTER TABLE|CREATE INDEX", ch.after or "") and \
                        (ch.after or "").count("CREATE") != (ch.before or "").count("CREATE"):
                    risk = Risk.HIGH
                    reasons.append(f"schema change in existing module {rel} (data migration)")
                if re.search(r"(?i)auth|security|permission", rel):
                    risk = Risk.HIGH
                    reasons.append(f"touches security-sensitive module {rel}")
        if len(cs.changes) > self.max_files:
            res.violations.append(Violation("CHG-003-blast-radius", "change_control", "block", "*",
                                            f"{len(cs.changes)} files > limit {self.max_files}"))
        if total_lines > self.max_lines:
            res.violations.append(Violation("CHG-004-change-size", "change_control", "block", "*",
                                            f"{total_lines} lines > limit {self.max_lines}"))
        modified_lines = sum(c.lines_changed() for c in cs.changes.values() if c.kind == "modify")
        if modified_lines > self.high_risk_line_threshold:
            risk = Risk.HIGH
            reasons.append(f"{modified_lines} lines modified in existing files")
        res.risk, res.risk_reasons = risk, reasons
        return res
