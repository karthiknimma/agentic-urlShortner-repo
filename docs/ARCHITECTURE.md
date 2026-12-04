# Architecture

## 1. Components

```mermaid
flowchart LR
  subgraph Control plane
    CLI[CLI / scenario YAML] --> ORCH[Orchestrator engine]
    PLAN[Planner\n spec -> DAG] <--> ORCH
    ORCH --> GATES[Gate registry\n entry/exit]
    ORCH --> POL[Policy engine\n security · compliance · change control]
    ORCH --> APR[Approval provider\n interactive · scripted · deny-all]
    ORCH --> AUD[(Audit log\n hash-chained JSONL)]
    ORCH --> MET[(Metrics)]
    ORCH --> ST[(state.json\n resumable)]
  end
  subgraph Execution plane
    ORCH -- StageContext + ChangeSet --> AG[Agents\n requirements · impact · design · codegen\n tests · docs · validation · security · perf · release]
    AG --> LLM[LLM client\n offline · Anthropic · OpenAI]
    AG -- scoped, journaled writes --> WS[(Target repo\n URL shortener)]
    AG -- subprocess --> PYT[pytest / probes\n isolated]
  end
```

| Component | Responsibility | Key file |
|---|---|---|
| **Orchestrator engine** | Ready-set scheduling, parallelism, gates, approvals, retries/fallback, rollback, repair loops, invalidation and re-plan, safe-stop, resume | `orchestrator/engine.py` |
| **Dependency graph** | Validates the DAG (unknown deps, cycles, repair targets must be ancestors); topological order, parallel waves, descendants | `orchestrator/graph.py` |
| **Planner** | `plan(scenario, requirements_output) -> [StageSpec]`. The plan is a *function of the spec*, so re-planning is just calling it again | `planner.py` |
| **ChangeSet / workspace** | The *only* write path for agents. It enforces the stage's write scope, journals before-images (rollback) and can be sealed (timeout) | `orchestrator/workspace.py` |
| **Policy engine** | Scans what an agent *introduced* (SEC-001..008, CMP-001, CHG-001..004) and classifies change risk (LOW/MEDIUM/HIGH) | `orchestrator/policy.py` |
| **Approval providers** | Human checkpoints. Scripted decisions are attributed as `scripted:<name>`, never as a human | `orchestrator/approvals.py` |
| **Audit log** | Append-only JSONL with `prev_hash`/`hash` chain. `verify()` detects edits, deletions and re-orders | `orchestrator/audit.py` |
| **Agents** | Stateless workers: `run(ctx) -> output dict`. All state lives in the engine | `agents/*` |
| **LLM clients** | Pluggable; offline client reports *unavailable* so LLM agents fail fast to their fallback | `llm.py` |

## 2. Orchestration model

Each stage is a declarative `StageSpec`:

```python
StageSpec(id="validation", agent="validation",
          deps=["implementation", "test_authoring", "documentation"],    # join point
          exit_gates=["tests_green", "coverage_threshold", "contract_conformance", "repo_policy_clean"],
          reopen_on_failure=["implementation"], max_repair_cycles=2,       # bounded repair loop
          write_scope=["reports/validation.json", "spec/openapi.json"],   # least privilege
          max_attempts=2, timeout_s=300)
```

Other fields: `fallback_agent`, `entry_gates`, `requires_approval` and `approval_reason`, and `params`. Setting
`replan_on_change` in `params` makes the engine call the planner again when that stage's output changes.

**Greenfield graph after re-planning** (the requirements output added `security_review`; the ambiguous scenario also adds `perf_check`):

```mermaid
graph LR
  requirements --> design["design 🔒"]
  design --> implementation & test_authoring & documentation
  implementation & test_authoring & documentation --> validation
  validation -. repair .-> implementation
  validation --> security_review & perf_check
  security_review & perf_check --> release_readiness --> release["release 🔒"]
```

**Brownfield graph.** The regression test must be red *before* the fix:

```mermaid
graph LR
  requirements --> impact_analysis --> design
  design --> regression_test & feature_tests & documentation
  regression_test --> implementation
  design --> implementation
  implementation & feature_tests & documentation --> validation
  validation -. repair .-> implementation
  validation --> security_review --> release_readiness --> release["release 🔒"]
```

## 3. Control flow (one stage)

```mermaid
stateDiagram-v2
  [*] --> PENDING
  PENDING --> BLOCKED: entry gate fails / approval denied
  PENDING --> RUNNING: all ancestors SUCCEEDED, entry gates pass, pre-stage approval
  RUNNING --> RUNNING: retryable error, attempts left (backoff, rollback, feedback)
  RUNNING --> RUNNING: retries exhausted or non-retryable -> fallback agent
  RUNNING --> PENDING: NeedsClarification -> human answers -> retry
  RUNNING --> SUCCEEDED: policy ok, exit gates pass, HIGH-risk diff approved -> commit
  RUNNING --> FAILED: fallback exhausted -> safe-stop
  SUCCEEDED --> STALE: upstream output changed / repair loop / requirement amended (committed changeset reverted)
  STALE --> RUNNING
  SUCCEEDED --> REMOVED: re-plan dropped the stage (changes reverted)
```

Within an attempt, the order is:

1. **Worker thread** runs the agent, which writes only through its `ChangeSet`.
2. **Policy** evaluates the changeset. Blocking violations raise `PolicyViolation`, and the violation text becomes the retry feedback.
3. **Exit gates** run and fail closed if a gate itself crashes.
4. **Main thread.** If the changeset risk is HIGH, it requests a pre-commit approval showing the diff summary and risk reasons.
5. **Commit.** The journal and diff are saved, and the output hash becomes `hash(output + artifact digest)`.
6. **Re-plan** (if `replan_on_change`), then **invalidate** children whose input fingerprint changed.

## 4. Key mechanisms and why

| Requirement | Mechanism | Why this design |
|---|---|---|
| Explicit dependency graph with entry/exit gates | `StageSpec` + `DependencyGraph` + `GateRegistry` | Declarative, validated before execution, printable (`plan` command) |
| Sequential + parallel paths with synchronisation | Ready-set scheduler on a `ThreadPoolExecutor`; stage ready only when **all ancestors** succeeded | Parallel stages get **disjoint write scopes**, so they can't clobber each other. "All ancestors" prevents building on a stale foundation during re-plans |
| Cross-stage context + decision lineage | `StageContext.inputs` / `all_outputs` / `shared`; `Decision(inputs=[parent decision ids])` | Every decision is traceable to the upstream decisions and requirement hash it came from (report: *Decision lineage*) |
| Human approval checkpoints | Pre-stage (`requires_approval`), pre-commit for HIGH-risk changesets, clarification of blocking ambiguity | Approval is driven by *risk*, not by stage name. A small greenfield file add doesn't need sign-off, but a schema change to existing code does |
| Bounded retries, fallback, rollback, safe-stop | Per-agent attempt limits with exponential backoff, then fallback once, then safe-stop. Global attempt, wall-clock and LLM-call budgets. Rollback by changeset journal | Failure is contained to one stage's changeset. Safe-stop discards in-flight work and leaves the repo at the last committed (consistent) state |
| Policy guardrails | Regex rules evaluated on *introduced lines only*, plus diff-based risk classification | Fast, explainable and deterministic. Explicit waiver via `# policy: allow` is visible in review |
| Audit-grade observability | Every state transition is a hash-chained event with actor, stage, attempt and data | Tamper-evident, and attributes every action to `agent:<x>`, `human:<x>`, `scripted:<x>` or `orchestrator` |
| Reliability metrics | Attempt success rate, first-pass yield, retry/rollback rate, MTTR (first failure to recovery per stage), e2e latency, approval wait | Per run (`metrics.json`) and fleet-wide (`metrics` command) |
| Dynamic re-planning | Planner re-invoked on spec change; graph diff merged (added / changed / removed). Fingerprint invalidation: `fingerprint = hash(stage signature + dep output hashes)` | Only what actually changed is re-run (memoisation). Reverting a stale stage's committed changeset keeps the repo consistent |
| Controlled autonomy | Write scopes, policy, gates, budgets, risk-based approvals; LLM can enrich but never resolve a *blocking* ambiguity | Agents act freely *inside* boundaries; humans own scope decisions, high-risk changes and release |

## 5. Key decisions (ADRs)

1. **Custom engine instead of LangGraph/Temporal.** Every governance control is a few lines of visible, unit-tested
   code, and none of these needs a framework escape hatch: approval-on-risk, journaled rollback, fingerprint
   invalidation and repair loops. *Trade-off:* it's in-process and single-node with no distributed durability. In
   production, I'd host the same model on Temporal or Step Functions (durable timers, retries, signals for approvals).
2. **Deterministic agents first, LLM as an optional primary.** Reproducible demos and tests, and the LLM path is
   exercised with a fake client. *Trade-off:* offline code generation is template-based, so it's not "creative".
   It *is* spec-driven, though: the same spec always produces byte-identical code.
3. **Validation in a subprocess.** Generated code never executes inside the orchestrator process.
4. **Output identity = output + artifact digest.** This came from a bug the scenarios caught. An agent's summary can
   be identical while its file contents changed. Hashing artifacts closes that hole.
5. **Approval keyed on risk classification.** Approvals are gated on what changed, not on a static list of stages.
   This reduces approval fatigue and focuses human attention.
