# Scenarios

Each scenario is a YAML file in `scenarios/` containing the requirement, the scripted reviewer decisions,
external events and deterministic fault injection. Faults are injected on purpose, so that every reliability
control is exercised on every run and the demo stays reproducible. In the audit trail each injected fault is
labelled `injected_faults=[...]` on the attempt it affected.

---

## 1. Greenfield: build the URL shortener

**Requirement (well-defined):** create, redirect, metadata and click counts, delete; reject unsafe URLs;
rate-limit 60/min; "production-ready".

**Requirement understanding**
- 5 functional requirements, each with an acceptance criterion. Features are `core` and `rate_limit`.
- "production-ready" is detected as **non-blocking** ambiguity `AMB-prodready`. It is resolved by a documented
  *assumption* (validation, rate limiting, health check, container, ≥ 85% coverage) rather than by stopping for a human.
- "60 requests per minute" becomes `params.rate_limit_per_minute = 60`, which flows into the generated config.

**Decomposition and orchestration**

| Wave | Stages | Notes |
|---|---|---|
| 1 | requirements | Output triggers **re-plan v2**, adding `security_review` (public-facing service) |
| 2 | design 🔒 | **Architecture sign-off** approval *before* the stage runs |
| 3 | implementation ∥ test_authoring ∥ documentation | Run in parallel with disjoint write scopes. Tests are written from the *design contract*, not the implementation |
| 4 | validation | **Join**: compile, pytest + coverage, repo-wide policy scan, OpenAPI export, contract conformance |
| 5 | security_review | SSRF / scheme / header / rate-limit probes against the running app (subprocess) |
| 6 | release_readiness → release 🔒 | 11-point checklist, **release approval**, sealed manifest |

**Reliability events you'll see**
- `implementation`: `llm_codegen` raises `LLMUnavailable` (offline), so the engine goes straight to the
  **fallback** `template_codegen`. This error is non-retryable, so it doesn't waste retries.
- `documentation`: injected transient 503, then **bounded retry** with backoff, then success. MTTR is recorded.

**Validation evidence:** 40 tests pass, ~95% coverage, 0 contract gaps, 0 policy findings, security 4/4,
readiness 10/10 applicable.

---

## 2. Brownfield: BUG-142 + FEAT-77 on a legacy codebase

**Baseline:** `examples/legacy_shortener` is a different code style, with 3 existing tests. **The defect is
real**: `GET /{code}` calls `store.get()`, while `GET /api/links/{code}` uses `store.get_active()`.

**Codebase reasoning (`impact_analysis`, AST-based, no LLM):**
- Inventories modules, routes (with handler and line), SQL tables (with the owning module) and call sites.
- Finds the **exact defect site**: `shortener/app.py:build_app.go` calls `store.get()` without an expiry check, while sibling handlers use `get_active`.
- Maps FEAT-77 to the additive migration in `store.py`, event capture in the redirect handler, and a new route.
- Detects **test gaps**: no test asserted that an expired link does *not* redirect, which is why the bug escaped.
- Classifies overall change risk as **HIGH** because of the schema change.

**Decomposition and orchestration**

| Stage | Notes |
|---|---|
| requirements → impact_analysis → design | Change plan with compatibility notes and a **rollback plan** |
| regression_test | Writes `test_bug142_expired_redirect.py` and **runs it against the unfixed code**. Exit gate `regression_reproduces` requires it to be **red** (2 failing, 1 passing control). This proves the test detects the bug |
| feature_tests ∥ documentation | Parallel with the regression test |
| implementation | Depends on design **and** regression_test. Anchored edits only (no whole-file rewrites) |
| validation | Old + new tests together, so it doubles as **backward-compatibility** proof |
| security_review | PII and input checks. A **pre-existing** weakness (legacy code accepts private-network targets) is recorded as **tech debt** and not silently "fixed" outside the change scope |
| release_readiness → release 🔒 | |

**Governance events you'll see**
1. Attempt 1 of `implementation` (injected naive behaviour) drops and recreates the `clicks` table and stores
   `ip_address`. The **policy engine blocks** it with `CHG-001-destructive-ddl` and `CMP-001-raw-ip-persisted`.
2. The changeset is **rolled back** (files restored byte-for-byte), and the violations are passed to attempt 2 as feedback.
3. Attempt 2 produces an additive, PII-free migration. Policy passes, but risk is **HIGH** (schema change in an
   existing module), so there is a **pre-commit changeset approval** showing files, lines changed and risk reasons.
4. Validation is green (10 tests), and the release is approved.

---

## 3. Ambiguous: "secure and fast… see how links perform… shouldn't live forever"

**Requirement understanding**
- Four **blocking** ambiguities are detected: `AMB-secure`, `AMB-fast`, `AMB-perform`, `AMB-expiry`. Each has a
  specific question and a proposed default.
- The `requirements_clear` exit gate raises `NeedsClarification`, which becomes a **clarification checkpoint**:
  a human (scripted product owner, or *you* with `--approver interactive`) answers the questions.
- The answers are merged into the requirement context and requirements re-runs. Features become `core`,
  `rate_limit`, `api_key_auth`, `redirect_cache`, `analytics` and `default_expiry`, with `params`
  {default 90d, max 365d, p95 50 ms}.
- An LLM, when configured, can add *non-blocking* ambiguities and acceptance criteria. It can **never resolve a
  blocking one**; only a human can.

**Dynamic re-planning**
- **Plan v2** is derived from the clarified spec: `+security_review` (auth feature) and `+perf_check` (latency NFR).
- **Repair loop:** the fallback generator's first output has an injected off-by-one (`<` instead of `<=` at the
  expiry boundary). Validation fails `test_expired_link_returns_410_and_is_not_counted`. The engine **reverts
  implementation's committed changeset**, re-opens it with the failing test as feedback (cycle 1 of 2), and the
  re-run passes 52 tests.
- **Mid-run amendment:** after validation, compliance changes the policy to "max 180 days, default 30". The engine:
  1. invalidates `requirements`, which re-runs, and its output hash changes. That triggers **plan v3** (no structural change);
  2. `design` is invalidated, its changes are reverted, and it **needs re-approval** because the design changed;
  3. `implementation`, `test_authoring` and `documentation` are invalidated because their input fingerprints changed, and re-run in parallel;
  4. `validation` re-runs on the new build digest, followed by `security_review` and `perf_check`.
- The generated `app/config.py` ends with `default_ttl_days = 30`, `max_ttl_days = 180`, and the tests assert the new values.

**Validation evidence:** 52 tests, ~96% coverage. Security 5/5, including "writes require API key" and "fail
closed with no keys". Perf p95 ≈ 3 ms against a 50 ms budget (in-process micro-benchmark).
