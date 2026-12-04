# Final engineering summary

## Problem, normalised
The assignment asks for a system that turns a requirement into a reviewable engineering outcome through agents,
with humans in control. The differentiator is the **orchestration layer**. I treated the URL shortener as the
*workload* that proves the orchestrator, not as the product.

## Plan and rationale
1. **Engine first.** I built the control features before any agent: graph, gates, approvals, retries/fallback,
   rollback, safe-stop, invalidation and re-plan, audit, metrics. Each was unit-tested with trivial agents. That
   made each control provable in isolation, independent of any LLM.
2. **Deterministic agents, LLM optional.** The offline path makes runs reproducible and the demo safe. The LLM
   path is wired as the *primary* implementation agent with the deterministic generator as *fallback*, and every
   LLM output passes the same scope, policy, compile and test gates.
3. **Three scenarios chosen to hit every control.** Greenfield covers decomposition, parallelism, fallback and
   retry. Brownfield covers impact analysis, red-before-green, guardrail block and rollback, and risk-based
   approval. Ambiguous covers clarification, re-plan, the repair loop and mid-run amendment.

## Artifacts produced per run
- **Code:** a FastAPI service (layered HTTP → service → repository), plus Dockerfile and requirements.
- **API/schema:** `spec/api_contract.json` (design) and `spec/openapi.json` (implementation, verified to match).
- **Tests:** contract, integration, unit and feature tests; a regression test for the bug fix.
- **Docs:** requirements (FRs, NFRs, acceptance criteria, ambiguity table, assumptions), design (components, ADRs,
  risk register, traceability), impact analysis, README, API, runbook, CHANGELOG.
- **Evidence:** validation, security and perf reports, release readiness checklist, release manifest (file digests,
  approvals, audit head).
- **Governance record:** a hash-chained audit trail, decision lineage, changeset journals and diffs, a metrics
  file, and an HTML report.

## Validation and risk control
- Gates at every stage: spec completeness, traceability, compile, regression red, tests green, coverage, contract
  conformance, policy, security, perf and the readiness checklist. Gates fail closed.
- Guardrails: secrets, dangerous calls, SQL string building, TLS off, PII persistence, destructive DDL, protected
  paths, and blast radius / change size.
- Humans own architecture sign-off, clarifications, HIGH-risk diffs and the release. Agents never self-approve.
- Every reliability path is exercised in the scenarios and in the tests (see `TESTING_AND_TRADEOFFS.md`).

## Representative results (offline mode)

| Scenario | Stages | Tests (generated system) | Coverage | Notable controls exercised |
|---|---|---|---|---|
| Greenfield | 9 | 40 | ~95% | fallback, retry, 2 approvals, re-plan |
| Brownfield | 11 | 10 (3 legacy + 3 regression + 4 feature) | ~95% | 2 policy blocks → rollback → retry, changeset approval |
| Ambiguous | 10 | 52 | ~96% | clarification, re-plan (+2 stages) and re-plan after amendment, repair loop, amendment cascade, 4 approvals |

## What I'd do next (production path)
1. Host the engine on a durable workflow runtime (Temporal) and keep `StageSpec` as the contract; approvals become signals.
2. An approval-service adapter (Slack/ServiceNow) implementing `ApprovalProvider`, with RBAC on who can approve which risk level.
3. Add Semgrep, Bandit and a secrets scanner as policy plugins; OPA/Rego for org-level rules.
4. Use a git-backed workspace (branch per run, a commit per changeset, PR as the final artifact).
5. Export OpenTelemetry traces (one span per attempt) alongside the audit log; SLOs on MTTR and first-pass yield.
6. Run a live-LLM evaluation harness: the same scenarios across models, scoring first-pass yield and repair cycles.
