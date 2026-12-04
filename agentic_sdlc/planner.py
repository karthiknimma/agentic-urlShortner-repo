"""Planner: turns (scenario, normalised spec) into an explicit SDLC dependency graph.

The plan is a *function of the spec*: when the requirements output changes (clarification,
amendment), the engine calls the planner again and merges the new graph (dynamic re-plan).
"""
from __future__ import annotations

from typing import Any

from .orchestrator.models import StageSpec

SPEC_SCOPE = ["spec/requirements.json", "spec/requirements.md"]
APP_SCOPE = ["app/", "requirements.txt", "Dockerfile", "pytest.ini"]
DOC_SCOPE = ["README.md", "docs/", "CHANGELOG.md"]


def _requirements() -> StageSpec:
    return StageSpec("requirements", "requirements", [], exit_gates=["spec_complete", "requirements_clear"],
                     write_scope=SPEC_SCOPE, max_attempts=3, params={"replan_on_change": True},
                     description="Interpret intent, detect ambiguity, normalise into a spec")


def _release_tail(deps: list[str], version: str, factory: str) -> list[StageSpec]:
    return [
        StageSpec("release_readiness", "release_readiness", deps, exit_gates=["release_checklist"],
                  write_scope=["reports/release_readiness.md"], params={"min_coverage": 85},
                  description="Checklist: tests, coverage, contract, policy, security, perf, docs, audit"),
        StageSpec("release", "release", ["release_readiness"], entry_gates=["audit_chain_intact"],
                  requires_approval=True, approval_reason=f"Promote build {version} to release (high impact)",
                  write_scope=["dist/"], params={"version": version},
                  description="Seal release manifest (file digests, approvals, audit head)"),
    ]


def plan(scenario: dict[str, Any], requirements_output: dict[str, Any] | None) -> list[StageSpec]:
    kind = scenario["kind"]
    spec = (requirements_output or {}).get("spec", {})
    features = set(spec.get("features", []))
    version = scenario.get("version", "1.0.0")
    if kind == "brownfield":
        return _brownfield(scenario, spec, version)

    factory = "app.main:create_app"
    stages = [
        _requirements(),
        StageSpec("design", "design", ["requirements"], exit_gates=["design_traceability"],
                  requires_approval=scenario.get("approve_design", True),
                  approval_reason="Architecture sign-off: approve API contract, data model and ADRs",
                  write_scope=["spec/design.md", "spec/api_contract.json"],
                  params={"features": sorted(features)},
                  description="Architecture, API contract, ADRs, risk register, traceability"),
        StageSpec("implementation", "llm_codegen", ["design"], fallback_agent="template_codegen",
                  entry_gates=["design_available"], exit_gates=["python_compiles"], write_scope=APP_SCOPE,
                  max_attempts=2, params={"version": version},
                  description="Generate service code (LLM primary, deterministic template fallback)"),
        StageSpec("test_authoring", "test_author", ["design"], exit_gates=["python_compiles"],
                  write_scope=["tests/"], description="Contract + unit + feature tests from the design"),
        StageSpec("documentation", "docs", ["design"], write_scope=DOC_SCOPE, max_attempts=3,
                  params={"version": version}, description="README, API, runbook, CHANGELOG"),
        StageSpec("validation", "validation", ["implementation", "test_authoring", "documentation"],
                  exit_gates=["tests_green", "coverage_threshold", "contract_conformance", "repo_policy_clean"],
                  reopen_on_failure=["implementation"], max_repair_cycles=2, max_attempts=2, timeout_s=300,
                  write_scope=["reports/validation.json", "reports/test_output.txt", "spec/openapi.json"],
                  params={"src": "app", "factory": factory, "min_coverage": 85},
                  description="Join: compile, tests+coverage, policy scan, OpenAPI contract conformance"),
    ]
    tail_deps = ["validation"]
    if requirements_output is not None:  # optional stages are planned from the *spec*
        stages.append(StageSpec("security_review", "security_review", ["validation"], exit_gates=["security_clean"],
                                write_scope=["reports/security_review.md"], params={"factory": factory},
                                description="Probe SSRF/scheme/auth/rate-limit/header controls"))
        tail_deps.append("security_review")
        if "p95_redirect_ms" in spec.get("params", {}):
            stages.append(StageSpec("perf_check", "perf_check", ["validation"], exit_gates=["perf_budget"],
                                    write_scope=["reports/perf.json"], params={"requests": 400},
                                    description="Micro-benchmark redirect latency against the NFR budget"))
            tail_deps.append("perf_check")
    return stages + _release_tail(tail_deps, version, factory)


def _brownfield(scenario: dict[str, Any], spec: dict[str, Any], version: str) -> list[StageSpec]:
    factory = "shortener.app:build_app"
    stages = [
        _requirements(),
        StageSpec("impact_analysis", "impact_analysis", ["requirements"], exit_gates=["impact_identified"],
                  write_scope=["spec/impact_analysis.md"], description="AST map of modules/routes/tables/call sites"),
        StageSpec("design", "design", ["impact_analysis"], exit_gates=["design_traceability"],
                  write_scope=["spec/design.md", "spec/api_contract.json"],
                  description="Minimal additive change design + rollback plan"),
        StageSpec("regression_test", "regression_test", ["design"], exit_gates=["regression_reproduces"],
                  write_scope=["tests/test_bug142_expired_redirect.py"],
                  description="Write a failing test that reproduces BUG-142 (red)"),
        StageSpec("feature_tests", "feature_tests", ["design"], exit_gates=["python_compiles"],
                  write_scope=["tests/test_analytics.py"], description="Analytics tests from the change design"),
        StageSpec("implementation", "brownfield_patch", ["design", "regression_test"],
                  exit_gates=["python_compiles"], write_scope=["shortener/"], max_attempts=3,
                  description="Anchored patch to store.py / app.py (no whole-file rewrites)"),
        StageSpec("documentation", "docs", ["design"], write_scope=DOC_SCOPE, description="CHANGELOG + docs"),
        StageSpec("validation", "validation", ["implementation", "feature_tests", "documentation"],
                  exit_gates=["tests_green", "coverage_threshold", "contract_conformance", "repo_policy_clean"],
                  reopen_on_failure=["implementation"], timeout_s=300,
                  write_scope=["reports/validation.json", "reports/test_output.txt", "spec/openapi.json"],
                  params={"src": "shortener", "factory": factory, "min_coverage": 85},
                  description="Full suite (old + new tests = backward compatibility) + contract"),
        StageSpec("security_review", "security_review", ["validation"], exit_gates=["security_clean"],
                  write_scope=["reports/security_review.md"], params={"factory": factory},
                  description="PII + input checks; pre-existing issues logged as tech debt"),
    ]
    return stages + _release_tail(["validation", "security_review"], version, factory)
