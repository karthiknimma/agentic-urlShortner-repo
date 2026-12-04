# Testing approach, risks, trade-offs, limitations

## Testing approach

There are two separate test layers.

**A. The orchestrator itself** (`tests/`, 50 tests, ~15 s)

| Suite | Covers |
|---|---|
| `test_engine.py` | Parallel execution is *actually concurrent* and joins correctly; bounded retries; fallback; non-retryable error skips retries; safe-stop on exhaustion; policy block with self-correcting retry; write-scope enforcement; pre-stage approval denial; HIGH-risk changeset rejection restores deleted files; entry gate block; crashing gate fails closed; repair loop + bound; clarification checkpoint; re-plan adds stage; requirement change invalidates and re-runs; memoisation when output unchanged; timeout seals the changeset (late writes rejected); STOP file + resume without redoing work; attempt budget; metrics + audit produced |
| `test_components.py` | DAG validation (cycles, unknown deps, repair target must be an ancestor), parallel waves; audit tamper/deletion detection and chain continuation on resume; changeset scope, path-escape, rollback, seal, unique anchors; each policy rule; placeholder/test exemptions; risk classification; scripted + interactive approvers; latest-statement-wins parsing; AST impact analysis pinpoints the BUG-142 call site |
| `test_llm_paths.py` | LLM code generation with a fake client: success; malformed JSON leads to retry then fallback; out-of-scope file proposal rejected; LLM enrichment never resolves blocking ambiguity |
| `test_e2e_scenarios.py` | All three scenarios through the real agents, with assertions on the key governance events and final artifacts |

**B. The generated / changed system** (run by the `validation` stage, in a subprocess)
- Contract, integration and unit tests written from the design (40 to 52 depending on features), with a coverage gate of ≥ 85%.
- OpenAPI export and **contract conformance**: every endpoint in the approved design must exist in the implementation.
- A repo-wide policy scan, then security probes (SSRF, scheme, auth, rate limit, headers, PII) and a perf micro-benchmark.
- Brownfield: the regression test must be **red before** and **green after** the fix; legacy tests confirm backward compatibility.

## Risks and failure scenarios (of the orchestrator)

| Failure scenario | Control | Evidence |
|---|---|---|
| Agent produces unsafe or destructive change | Policy engine blocks, changeset rolled back, feedback-driven retry | brownfield run; `test_policy_violation_blocks_commit…` |
| LLM unavailable, rate-limited or returns garbage | `LLMUnavailable` goes to fallback immediately; transient errors get bounded retry with backoff | greenfield run; `test_llm_malformed_output…` |
| Agent writes outside its remit / path traversal | ChangeSet scope allow-list + resolved-path check | `test_write_scope_enforced`, `test_changeset_scope…` |
| Agent hangs | Per-stage timeout, then changeset sealed and rolled back | `test_stage_timeout_seals_changeset` |
| Infinite repair/retry loops | `max_attempts`, `max_repair_cycles`, global attempt/time/LLM budgets | `test_repair_loop_is_bounded`, `test_attempt_budget…` |
| Upstream change leaves downstream stale | Fingerprint invalidation + "all ancestors succeeded" readiness rule | ambiguous run; `test_requirement_change…` |
| Silent artifact drift with unchanged summary | Output hash includes artifact digest | found and fixed during development (ADR-4); `test_rerun_with_identical_output…` |
| Audit tampering | SHA-256 hash chain; `verify-audit` | `test_audit_chain_detects_tamper…` |
| Operator needs to stop now | STOP file / SIGINT / `--stop-after`; in-flight work discarded; resumable | `test_operator_stop_file_and_resume` |
| Human unavailable for approval | `--approver deny` (unattended default posture): high-impact actions refused, safe halt | CLI demo |

## Trade-offs

| Decision | Benefit | Cost |
|---|---|---|
| Custom in-process engine | Every control visible and unit-tested; no framework lock-in | Not distributed or durable across machine loss. Production: Temporal / Step Functions host for the same model |
| Threads, not processes, for agents | Simple shared context; cheap | Python can't kill a thread. Mitigated by sealing the changeset on timeout and running untrusted code (tests, probes) in subprocesses |
| Deterministic template codegen as offline default | Reproducible, testable, demo-safe | Less flexible than LLM generation for novel features; new features need templates |
| Regex policy rules on introduced lines | Fast, explainable, low false-positive on legacy code | Not a full SAST. Production: add Semgrep/Bandit/secret scanners as additional gates |
| Risk-based approvals | Humans see only what matters | Risk heuristics can misclassify; thresholds are configurable and the classification reasons are shown to the approver |
| Revert-then-rerun on invalidation | Repo always consistent with committed stage outputs | Re-runs cost time; memoisation limits it to genuinely changed stages |
| SQLite for the generated service | Zero-ops, fully testable | Single writer; rate limit and cache are per instance (documented in ADR-2/ADR-5) |

## Assumptions

- A single operator workstation or CI runner; Python 3.11+.
- Scripted approvals stand in for humans in demos and CI and are **labelled as scripted** in the audit trail.
  Real use is `--approver interactive` (or an approval-service adapter implementing `ApprovalProvider`).
- Fault injection is declared in scenario YAML and is visible in the audit trail. It isn't hidden behaviour.
- "Production-ready" for the generated service means validated input, rate limiting, health check, structured
  errors, a container image and ≥ 85% coverage, *not* HA deployment.

## Limitations

- The LLM code-generation path is tested with a fake client; I haven't benchmarked live-model quality here.
- Impact analysis is static (AST) and Python-only; dynamic dispatch and cross-service calls aren't traced.
- Resume restores stage state and counters; in-flight attempts at stop time are discarded and re-run.
- The perf check is an in-process micro-benchmark (TestClient), not a load test.
- Brownfield patches are specific to the BUG-142 / FEAT-77 change requests (anchored edits). A general brownfield
  coder would be the LLM agent working under the same gates.
