"""Entry / exit gates. A gate returns (passed, message); gates fail closed on error."""
from __future__ import annotations

import py_compile
import tempfile
from typing import Any

from .orchestrator.audit import AuditLog
from .orchestrator.context import GateRegistry, StageContext
from .orchestrator.models import NeedsClarification

Out = "dict[str, Any] | None"


def requirements_clear(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    unresolved = (out or {}).get("unresolved", [])
    if unresolved:
        raise NeedsClarification(
            f"{len(unresolved)} blocking ambiguities must be resolved by a human",
            [{"id": a["id"], "question": a["question"], "default": a["default"], "term": a["term"]}
             for a in unresolved])
    return True, "no blocking ambiguity"


def spec_complete(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    spec = (out or {}).get("spec", {})
    if not spec.get("functional"):
        return False, "no functional requirements extracted"
    if len(spec.get("acceptance_criteria", [])) < len(spec["functional"]):
        return False, "every functional requirement needs an acceptance criterion"
    return True, f"{len(spec['functional'])} FRs with acceptance criteria"


def design_traceability(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    trace = (out or {}).get("traceability", {})
    missing = [fr["id"] for fr in ctx.spec.get("functional", []) if not trace.get(fr["id"])]
    return (not missing, "all FRs traced to components" if not missing else f"untraced FRs: {missing}")


def design_available(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    d = ctx.output_of("design")
    return (bool(d.get("endpoints")), "design contract available" if d.get("endpoints") else "no design contract")


def impact_identified(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    n = len((out or {}).get("impacted", []))
    return (n > 0, f"{n} impacted symbols" if n else "impact analysis found nothing to change")


def python_compiles(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    errs = []
    for rel, ch in ctx.changes.changes.items():
        if rel.endswith(".py") and ch.after is not None:
            try:
                py_compile.compile(str(ctx.repo / rel), doraise=True,
                                   cfile=tempfile.gettempdir() + "/gate.pyc")
            except py_compile.PyCompileError as e:
                errs.append(f"{rel}: {e.msg.splitlines()[-1]}")
    return (not errs, "all changed modules compile" if not errs else "; ".join(errs))


def regression_reproduces(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    ok = bool((out or {}).get("reproduced"))
    return ok, "regression test is red before the fix" if ok else "test does not reproduce the bug"


def tests_green(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    t = (out or {}).get("tests", {})
    if (out or {}).get("compile_errors"):
        return False, f"compile errors: {out['compile_errors']}"
    if t.get("failed") or t.get("errors") or not t.get("passed"):
        return False, f"{t.get('failed')} failed / {t.get('errors')} errors: {t.get('failures')}"
    return True, f"{t['passed']} tests passed"


def coverage_threshold(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    cov = ((out or {}).get("tests") or {}).get("coverage")
    need = ctx.params.get("min_coverage", 85)
    if cov is None:
        return False, "coverage not measured"
    return cov >= need, f"coverage {cov}% (min {need}%)"


def contract_conformance(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    missing = (out or {}).get("contract_missing")
    if (out or {}).get("openapi_error"):
        return False, f"could not export OpenAPI: {out['openapi_error'][:200]}"
    return (not missing, "implementation matches design contract" if not missing else f"missing endpoints: {missing}")


def repo_policy_clean(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    f = (out or {}).get("policy_findings", [])
    return (not f, "no policy findings" if not f else f"{len(f)} findings: {[x['rule'] for x in f]}")


def security_clean(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    b = (out or {}).get("blocking", [])
    return (not b, "no blocking findings" if not b else f"blocking: {[x['check'] for x in b]}")


def perf_budget(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    o = out or {}
    return bool(o.get("within_budget")), f"p95 {o.get('p95_ms')} ms vs {o.get('target_p95_ms')} ms"


def release_checklist(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    failed = (out or {}).get("mandatory_failed", [])
    return (not failed, "all mandatory checks pass" if not failed else f"failed: {failed}")


def audit_chain_intact(ctx: StageContext, out: dict[str, Any] | None) -> tuple[bool, str]:
    return AuditLog.verify(ctx.audit.path)


def build_registry() -> GateRegistry:
    reg = GateRegistry()
    for fn in (requirements_clear, spec_complete, design_traceability, design_available, impact_identified,
               python_compiles, regression_reproduces, tests_green, coverage_threshold, contract_conformance,
               repo_policy_clean, security_clean, perf_budget, release_checklist, audit_chain_intact):
        reg.register(fn.__name__, fn)
    return reg
