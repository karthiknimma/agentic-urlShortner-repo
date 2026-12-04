# Agentic SDLC Orchestrator: URL Shortener

A working prototype that turns a requirement into a reviewable, release-ready engineering outcome.
It does this with an **agentic orchestration layer**: an explicit dependency graph of SDLC stages, executed by
specialised agents under **governance**. That governance means gates, human approvals, policy guardrails, bounded
retries, fallback, rollback, safe-stop, dynamic re-planning, a hash-chained audit trail and reliability metrics.

The system it builds and changes is a **URL shortener** (FastAPI + SQLite), produced in three scenarios:

| Scenario | What it demonstrates |
|---|---|
| **Greenfield**: build the shortener from a clear requirement | Decomposition into a DAG; parallel implementation, tests and docs with a join; LLM to deterministic **fallback**; transient-fault **retry**; architecture and release **approvals** |
| **Brownfield**: BUG-142 + FEAT-77 on a legacy codebase | AST **impact analysis**; regression test written *red* before the fix; the **policy guardrail** blocks a destructive or PII migration, then **rollback** and a corrected retry; **high-risk changeset approval**; backward-compatibility validation |
| **Ambiguous**: "secure and fast… see how links perform… shouldn't live forever" | **Ambiguity detection** and a human **clarification checkpoint**; **re-plan** that adds security and perf stages; **repair loop** (validation re-opens implementation); a mid-run **requirement amendment** that invalidates and re-runs only affected stages |

Everything runs **offline and deterministically by default**, so the demo can't fail because of an API key or
model variance. Set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` to make the LLM agents primary. Their output is
treated as untrusted and passes through the same scope, policy, compile and test gates.

---

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate      # Python 3.11+
pip install -r requirements.txt

python -m agentic_sdlc demo                  # all three scenarios + fleet metrics (~20 s)
python -m agentic_sdlc run greenfield        # or: brownfield | ambiguous
python -m agentic_sdlc run ambiguous --approver interactive   # YOU answer clarifications / approvals
python -m agentic_sdlc plan greenfield       # print the initial DAG (Mermaid) without running

pytest                                        # 50 orchestrator tests (incl. 3 end-to-end scenarios)
```

Each run writes `runs/<run-id>/`:

| Path | Contents |
|---|---|
| `report.html` | **Open this.** It shows the DAG, a timeline of every attempt, governance events, decision lineage and metrics |
| `audit.jsonl` | Hash-chained audit trail (`python -m agentic_sdlc verify-audit runs/<id>`) |
| `state.json` / `metrics.json` | Resumable run state and reliability metrics |
| `changesets/` | Journal and unified diff of every committed change (rollback source) |
| `repo/` | The generated or changed **URL shortener**: `app/`, `tests/`, `spec/` (requirements, design, OpenAPI), `reports/` (validation, security, perf, readiness), `dist/release-manifest.json` |

Run the generated service itself:
```bash
cd runs/<greenfield-run>/repo && pip install -r requirements.txt
pytest && uvicorn app.main:create_app --factory --port 8000
curl -s -XPOST localhost:8000/api/v1/links -H 'content-type: application/json' -d '{"url":"https://example.com"}'
```

### Controls you can try

| Control | How |
|---|---|
| Human approvals | `--approver interactive` prompts on the terminal; `--approver deny` simulates an unattended run, so every high-impact action is refused and the run halts safely |
| Safe-stop | `touch runs/<id>/STOP`, Ctrl-C, or `--stop-after design` |
| Resume | `python -m agentic_sdlc resume runs/<id>`. Completed stages are not redone |
| Tamper check | Edit any line of `audit.jsonl`, then `verify-audit` reports exactly which line was changed |
| Fleet metrics | `python -m agentic_sdlc metrics` gives run success rate, retries, rollbacks, MTTR, and p50/p95 latency across runs |

---

## Documentation

Sample run reports (open in a browser, no setup needed):
[greenfield](docs/examples/greenfield-report.html) ·
[brownfield](docs/examples/brownfield-report.html) ·
[ambiguous](docs/examples/ambiguous-report.html)

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): components, orchestration model, control flow, key decisions
- [`docs/SCENARIOS.md`](docs/SCENARIOS.md): the three scenarios, each with decomposition, orchestration and validation
- [`docs/TESTING_AND_TRADEOFFS.md`](docs/TESTING_AND_TRADEOFFS.md): testing approach, risks, trade-offs, assumptions, limitations
- [`docs/ENGINEERING_SUMMARY.md`](docs/ENGINEERING_SUMMARY.md): final engineering summary (plan and rationale, artifacts, validation)

## Repository layout

```
agentic_sdlc/
  orchestrator/   engine.py (scheduler + governance), graph.py (DAG), policy.py (guardrails),
                  workspace.py (transactional scoped writes), approvals.py, audit.py, metrics.py, models.py
  agents/         requirements, design, impact (AST), builders (codegen/tests/docs/patch), verifiers
  codegen/        Jinja templates for the URL shortener (deterministic, spec-driven generator)
  planner.py      (scenario, spec) -> StageSpec graph; re-invoked on upstream change
  gates.py        entry/exit gates
  llm.py          Offline / Anthropic / OpenAI clients
  report.py, cli.py
scenarios/        greenfield.yaml, brownfield.yaml, ambiguous.yaml
examples/legacy_shortener/   brownfield baseline (contains the BUG-142 defect)
tests/            engine, components, LLM paths (fake client), end-to-end scenarios
```
