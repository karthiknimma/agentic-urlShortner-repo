"""Verification agents: validation, security review, performance check, release readiness, release."""
from __future__ import annotations

import hashlib
import json
import py_compile
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any

from ..orchestrator.audit import AuditLog
from ..orchestrator.context import StageContext
from ..orchestrator.models import TransientError
from ..orchestrator.policy import PolicyEngine
from .builders import run_pytest

IGNORED = ("dist/", "reports/", ".pytest_cache", "__pycache__")


def _py_files(repo: Path) -> list[Path]:
    return [p for p in sorted(repo.rglob("*.py")) if not any(i in p.as_posix() for i in IGNORED)]


def _probe(repo: Path, code: str, timeout: int = 90) -> dict[str, Any]:
    """Execute a probe script against the generated service in an isolated subprocess."""
    import os

    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(repo), "SHORTENER_DB": ":memory:"}
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
        fh.write(textwrap.dedent(code))
    try:
        p = subprocess.run([sys.executable, fh.name], cwd=repo, env=env, capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise TransientError(f"probe timed out after {timeout}s") from e
    finally:
        Path(fh.name).unlink(missing_ok=True)
    if p.returncode != 0:
        return {"error": (p.stderr or p.stdout)[-1500:]}
    return json.loads(p.stdout.strip().splitlines()[-1])


def _factory_snippet(factory: str, kwargs: str = "") -> str:
    mod, fn = factory.split(":")
    return f"import importlib\nfactory = getattr(importlib.import_module('{mod}'), '{fn}')\napp = factory({kwargs})\n"


class ValidationAgent:
    """Join point: compiles, runs the full test suite with coverage, scans policy over the whole
    repo, exports OpenAPI and checks the implementation conforms to the design contract."""

    name = "validation"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        repo, prm = ctx.repo, ctx.params
        compile_errors = []
        for p in _py_files(repo):
            try:
                py_compile.compile(str(p), doraise=True, cfile=str(Path(tempfile.gettempdir()) / "x.pyc"))
            except py_compile.PyCompileError as e:
                compile_errors.append(f"{p.relative_to(repo)}: {e.msg}")
        cov_json = Path(tempfile.mkdtemp()) / "cov.json"
        tests = run_pytest(repo, [], cov=prm.get("src", "app"), cov_out=cov_json,
                           timeout=int(prm.get("test_timeout", 180)))
        policy = PolicyEngine()
        findings = []
        for p in _py_files(repo):
            rel = p.relative_to(repo).as_posix()
            findings += [v.__dict__ for v in policy.scan_text(rel, p.read_text(encoding="utf-8"))]
        openapi = _probe(repo, _factory_snippet(prm["factory"]) +
                         "import json\nprint(json.dumps(app.openapi()))\n")
        missing = []
        if "error" not in openapi:
            ctx.changes.write("spec/openapi.json", json.dumps(openapi, indent=2) + "\n")
            paths = openapi.get("paths", {})
            for e in ctx.output_of("design").get("endpoints", []):
                if e["method"].lower() not in paths.get(e["path"], {}):
                    missing.append(f"{e['method']} {e['path']}")
        report = {"compile_errors": compile_errors, "tests": {k: tests[k] for k in
                                                              ("passed", "failed", "errors", "failures", "coverage")},
                  "policy_findings": findings, "contract_missing": missing,
                  "openapi_error": openapi.get("error")}
        ctx.changes.write("reports/validation.json", json.dumps(report, indent=2) + "\n")
        ctx.changes.write("reports/test_output.txt", tests["tail"])
        h = hashlib.sha256()
        for p in _py_files(repo):
            h.update(p.relative_to(repo).as_posix().encode())
            h.update(p.read_bytes())
        report["build_digest"] = h.hexdigest()[:16]  # downstream verification is keyed on the build
        ctx.decide(f"Validation: {tests['passed']} passed / {tests['failed']} failed, coverage {tests['coverage']}%",
                   f"contract missing={missing}; policy findings={len(findings)}")
        return {"summary": f"{tests['passed']} passed, {tests['failed']} failed, cov {tests['coverage']}%, "
                           f"contract gaps {len(missing)}, policy findings {len(findings)}",
                **report}


class SecurityReviewAgent:
    name = "security_review"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        prm, spec = ctx.params, ctx.spec
        kind = spec.get("kind")
        if kind == "brownfield":
            probe = _factory_snippet(prm["factory"]) + textwrap.dedent("""
                import json
                from fastapi.testclient import TestClient
                c = TestClient(app, follow_redirects=False)
                r = {}
                r["private_target_rejected"] = c.post("/api/links", json={"url": "http://127.0.0.1/admin"}).status_code >= 400
                r["bad_scheme_rejected"] = c.post("/api/links", json={"url": "javascript:alert(1)"}).status_code >= 400
                schema = " ".join(x[0] or "" for x in app.state.store.conn.execute("select sql from sqlite_master").fetchall()).lower()
                r["no_ip_persisted"] = "ip_address" not in schema and " ip " not in schema
                print(json.dumps(r))
            """)
        else:
            kw = "make_settings()"
            probe = textwrap.dedent("""
                import json, importlib
                from app.config import Settings
                def make_settings(**o):
                    base = dict(database_url=":memory:", base_url="http://sho.rt", rate_limit_per_minute=5)
                    if "api_keys" in Settings.__dataclass_fields__:
                        base["api_keys"] = frozenset({"probe-k"})
                    base.update(o); return Settings(**base)
            """) + _factory_snippet(prm["factory"], kw) + textwrap.dedent("""
                from fastapi.testclient import TestClient
                c = TestClient(app, follow_redirects=False)
                h = {"X-API-Key": "probe-k"}
                r = {}
                r["private_target_rejected"] = c.post("/api/v1/links", json={"url": "http://169.254.169.254/latest"}, headers=h).status_code == 422
                r["bad_scheme_rejected"] = c.post("/api/v1/links", json={"url": "javascript:alert(1)"}, headers=h).status_code == 422
                r["nosniff_header"] = c.get("/healthz").headers.get("x-content-type-options") == "nosniff"
                if "api_keys" in app.state.settings.__dataclass_fields__:
                    r["write_requires_auth"] = c.post("/api/v1/links", json={"url": "https://e.com"}).status_code == 401
                codes = [c.post("/api/v1/links", json={"url": "https://e.com"}, headers=h).status_code for _ in range(8)]
                r["rate_limited"] = 429 in codes
                print(json.dumps(r))
            """)
        res = _probe(ctx.repo, probe)
        if "error" in res:
            raise TransientError(f"security probe failed: {res['error'][:300]}")
        findings = []
        severity = {"private_target_rejected": "HIGH", "bad_scheme_rejected": "HIGH", "write_requires_auth": "HIGH",
                    "no_ip_persisted": "HIGH", "rate_limited": "MEDIUM", "nosniff_header": "LOW"}
        for check, ok in res.items():
            if not ok:
                sev = severity.get(check, "MEDIUM")
                pre_existing = kind == "brownfield" and check == "private_target_rejected"
                findings.append({"check": check, "severity": sev, "pre_existing": pre_existing,
                                 "action": "tech-debt ticket (outside change scope)" if pre_existing else "must fix"})
        blocking = [f for f in findings if f["severity"] == "HIGH" and not f["pre_existing"]]
        lines = ["# Security review", "", "| check | result |", "|---|---|",
                 *[f"| {k} | {'PASS' if v else 'FAIL'} |" for k, v in res.items()], "",
                 "## Findings", *([f"- **{f['severity']}** {f['check']}: {f['action']}" for f in findings] or ["- none"]), ""]
        ctx.changes.write("reports/security_review.md", "\n".join(lines))
        ctx.decide(f"Security review: {len(findings)} findings, {len(blocking)} blocking",
                   "Pre-existing findings are recorded as tech debt, not silently fixed (scope control)")
        return {"summary": f"{sum(res.values())}/{len(res)} checks pass; {len(blocking)} blocking",
                "checks": res, "findings": findings, "blocking": blocking}


class PerfCheckAgent:
    name = "perf_check"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        target = ctx.spec.get("params", {}).get("p95_redirect_ms", 50)
        n = int(ctx.params.get("requests", 400))
        probe = textwrap.dedent(f"""
            import json, time, statistics
            from app.config import Settings
            from app.main import create_app
            from fastapi.testclient import TestClient
            kw = dict(database_url=":memory:", rate_limit_per_minute=100000)
            if "api_keys" in Settings.__dataclass_fields__: kw["api_keys"] = frozenset({{"k"}})
            app = create_app(Settings(**kw))
            c = TestClient(app, follow_redirects=False)
            code = c.post("/api/v1/links", json={{"url": "https://example.com"}}, headers={{"X-API-Key": "k"}}).json()["code"]
            for _ in range(30): c.get("/" + code)
            lat = []
            for _ in range({n}):
                t = time.perf_counter(); c.get("/" + code); lat.append((time.perf_counter() - t) * 1000)
            lat.sort()
            print(json.dumps({{"p50_ms": round(lat[len(lat)//2], 2), "p95_ms": round(lat[int(len(lat)*0.95)], 2),
                              "p99_ms": round(lat[int(len(lat)*0.99)], 2), "n": {n}}}))
        """)
        res = _probe(ctx.repo, probe)
        if "error" in res:
            raise TransientError(f"perf probe failed: {res['error'][:300]}")
        res["target_p95_ms"] = target
        res["within_budget"] = res["p95_ms"] < target
        ctx.changes.write("reports/perf.json", json.dumps(res, indent=2) + "\n")
        ctx.decide(f"p95 redirect {res['p95_ms']} ms vs budget {target} ms",
                   "In-process micro-benchmark (TestClient); not a substitute for a load test")
        return {"summary": f"p50 {res['p50_ms']} ms, p95 {res['p95_ms']} ms (budget {target} ms)", **res}


class ReleaseReadinessAgent:
    name = "release_readiness"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        v = ctx.output_of("validation")
        sec = ctx.output_of("security_review")
        perf = ctx.output_of("perf_check")
        repo = ctx.repo
        min_cov = ctx.params.get("min_coverage", 85)
        ok_chain, chain_msg = AuditLog.verify(ctx.audit.path)
        checks = [
            ("tests green", v.get("tests", {}).get("failed", 1) == 0 and v.get("tests", {}).get("passed", 0) > 0, True),
            (f"coverage >= {min_cov}%", (v.get("tests", {}).get("coverage") or 0) >= min_cov, True),
            ("API conforms to design contract", not v.get("contract_missing"), True),
            ("no policy findings in repo", not v.get("policy_findings"), True),
            ("no blocking security findings", not sec.get("blocking") if sec else True, True),
            ("performance budget met", perf.get("within_budget", False) if perf else None, bool(perf)),
            ("no unresolved blocking ambiguity", not ctx.output_of("requirements").get("unresolved"), True),
            ("CHANGELOG present", (repo / "CHANGELOG.md").exists(), True),
            ("README present", (repo / "README.md").exists(), True),
            ("design + risk register present", (repo / "spec/design.md").exists(), True),
            ("audit chain intact", ok_chain, True),
        ]
        applicable = [c for c in checks if c[1] is not None]
        passed = [c for c in applicable if c[1]]
        mandatory_failed = [c[0] for c in applicable if c[2] and not c[1]]
        risks = ctx.output_of("design").get("risks", [])
        lines = ["# Release readiness", "", "| check | status | mandatory |", "|---|---|---|",
                 *[f"| {n} | {'N/A' if ok is None else 'PASS' if ok else 'FAIL'} | {'yes' if m else 'no'} |"
                   for n, ok, m in checks], "",
                 f"Score: **{len(passed)}/{len(applicable)}** applicable checks", "", "## Residual risks",
                 *[f"- {r['id']} {r['risk']} -> {r['mitigation']}" for r in risks], "",
                 f"Audit: {chain_msg}", ""]
        ctx.changes.write("reports/release_readiness.md", "\n".join(lines))
        ctx.decide(f"Release readiness {len(passed)}/{len(applicable)}; mandatory failures: {mandatory_failed or 'none'}")
        return {"summary": f"{len(passed)}/{len(applicable)} checks; mandatory failures: {len(mandatory_failed)}",
                "checks": [{"name": n, "ok": ok, "mandatory": m} for n, ok, m in checks],
                "mandatory_failed": mandatory_failed, "audit": chain_msg}


class ReleaseAgent:
    """Produces an immutable release manifest (file digests + approvals + audit head)."""

    name = "release"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        repo = ctx.repo
        digests = {}
        for p in sorted(repo.rglob("*")):
            rel = p.relative_to(repo).as_posix()
            if p.is_file() and not rel.startswith(IGNORED):
                digests[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        approvals = [{"stage": e["stage"], "kind": e["data"].get("kind"), "by": e["actor"],
                      "comment": e["data"].get("comment")}
                     for e in ctx.audit.events if e["event"] == "approval_granted"]
        manifest = {"version": ctx.params.get("version", "1.0.0"), "run_id": ctx.run_id,
                    "files": digests, "approvals": approvals,
                    "audit_head": ctx.audit.events[-1]["hash"] if ctx.audit.events else None,
                    "validation": ctx.output_of("validation").get("tests")}
        ctx.changes.write("dist/release-manifest.json", json.dumps(manifest, indent=2) + "\n")
        ctx.decide(f"Release {manifest['version']} manifest sealed ({len(digests)} files)",
                   f"{len(approvals)} approvals recorded")
        return {"summary": f"release {manifest['version']}: {len(digests)} files, {len(approvals)} approvals",
                "version": manifest["version"], "files": len(digests)}
