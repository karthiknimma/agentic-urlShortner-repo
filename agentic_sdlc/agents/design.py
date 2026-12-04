"""Design agent: architecture, API contract, data model, ADRs, risk register, traceability."""
from __future__ import annotations

import json
from typing import Any

from ..orchestrator.context import StageContext

RISKS = [
    {"id": "R-1", "risk": "Open redirect / SSRF via user-supplied targets", "likelihood": "M", "impact": "H",
     "mitigation": "Scheme allow-list, private/loopback host block, self-loop block, credential stripping",
     "validated_by": "tests: unsafe URL matrix"},
    {"id": "R-2", "risk": "Short-code enumeration / collision", "likelihood": "L", "impact": "M",
     "mitigation": "7-char CSPRNG base62 (3.5e12 space); bounded collision retry; PK constraint",
     "validated_by": "uniqueness test, DuplicateCodeError path"},
    {"id": "R-3", "risk": "Abuse / spam link creation", "likelihood": "M", "impact": "M",
     "mitigation": "Per-client token bucket (429 + Retry-After); memory-bounded buckets",
     "validated_by": "429 integration test"},
    {"id": "R-4", "risk": "SQLite single-writer limits throughput", "likelihood": "M", "impact": "M",
     "mitigation": "WAL mode; repository interface isolates storage so Postgres can be swapped in",
     "validated_by": "documented trade-off (not load-tested beyond micro-benchmark)"},
    {"id": "R-5", "risk": "Click counts lost on crash mid-request", "likelihood": "L", "impact": "L",
     "mitigation": "Count + event written in one transaction", "validated_by": "repository transaction"},
]

ENDPOINTS_CORE = [
    {"method": "POST", "path": "/api/v1/links", "fr": "create", "auth": "write"},
    {"method": "GET", "path": "/api/v1/links/{code}", "fr": "metadata"},
    {"method": "GET", "path": "/api/v1/links/{code}/stats", "fr": "metadata"},
    {"method": "DELETE", "path": "/api/v1/links/{code}", "fr": "delete", "auth": "write"},
    {"method": "GET", "path": "/{code}", "fr": "redirect"},
    {"method": "GET", "path": "/healthz", "fr": "ops"},
]

FEATURE_COMPONENTS = {
    "core": ["app.main (HTTP)", "app.service (domain)", "app.repository (SQLite)", "app.validation", "app.codegen"],
    "rate_limit": ["app.ratelimit (token bucket)"],
    "analytics": ["clicks table + aggregation queries", "StatsResponse.clicks_by_day/top_referrers"],
    "api_key_auth": ["app.auth (X-API-Key, constant-time compare, fail-closed)"],
    "redirect_cache": ["app.cache (bounded LRU, invalidated on delete)"],
    "default_expiry": ["Settings.default_ttl_days / max_ttl_days", "CreateLinkRequest.ttl_days"],
    "bugfix": ["route handler expiry check"],
}


class DesignAgent:
    name = "design"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        spec = ctx.spec
        if spec.get("kind") == "brownfield":
            return self._brownfield(ctx, spec)
        features = set(spec["features"])
        components = [c for f in sorted(features) for c in FEATURE_COMPONENTS.get(f, [])]
        trace = {fr["id"]: FEATURE_COMPONENTS.get(fr["feature"], [])[:2] for fr in spec["functional"]}
        adrs = [
            {"id": "ADR-1", "title": "Layered service: HTTP -> service -> repository",
             "decision": "FastAPI routes stay thin; business rules live in a framework-free service",
             "consequence": "Domain logic unit-testable without HTTP; storage swappable"},
            {"id": "ADR-2", "title": "SQLite (WAL) for the prototype",
             "decision": "Zero-ops embedded DB behind a repository interface",
             "consequence": "Single-node only; Postgres + read replicas for production scale"},
            {"id": "ADR-3", "title": "307 redirect with Cache-Control: no-store",
             "decision": "Preserve method; force every click through the service so counts are accurate",
             "consequence": "No CDN caching of redirects (trade latency for analytics accuracy)"},
            {"id": "ADR-4", "title": "Soft delete", "decision": "Deleted codes are never reissued",
             "consequence": "Prevents link hijacking of previously shared short URLs"},
        ]
        if "redirect_cache" in features:
            adrs.append({"id": "ADR-5", "title": "In-process LRU for redirects",
                         "decision": "Cache link records; still evaluate expiry per request",
                         "consequence": "Per-instance cache; cross-instance invalidation needed when scaled out"})
        if "api_key_auth" in features:
            adrs.append({"id": "ADR-6", "title": "API keys from secret store",
                         "decision": "Keys injected via SHORTENER_API_KEYS; fail closed when unset",
                         "consequence": "Key rotation = config change; no per-user identity"})
        contract = {"endpoints": ENDPOINTS_CORE if "core" in features else [],
                    "interfaces": {"factory": "app.main:create_app(settings: Settings) -> FastAPI",
                                   "settings": "app.config.Settings (frozen dataclass, from_env())",
                                   "service": "app.state.service: ShortenerService(clock injectable)"},
                    "error_model": {"404": "unknown code", "409": "alias taken", "410": "expired",
                                    "422": "validation", "401": "auth", "429": "rate limited"}}
        risks = list(RISKS)
        if "analytics" in features:
            risks.append({"id": "R-6", "risk": "PII retention in click events", "likelihood": "M", "impact": "H",
                          "mitigation": "Store referrer host + UTC day only; no IP / UA", "validated_by": "CMP-001 policy + schema test"})
        ctx.changes.write("spec/api_contract.json", json.dumps(contract, indent=2) + "\n")
        ctx.changes.write("spec/design.md", self._markdown(spec, components, contract, adrs, risks, trace))
        ctx.decide("Layered FastAPI + SQLite design; " + ", ".join(a["id"] for a in adrs),
                   "Optimise for testability and safe change; storage isolated for later scale-out")
        return {"summary": f"{len(contract['endpoints'])} endpoints, {len(components)} components, "
                           f"{len(adrs)} ADRs, {len(risks)} risks",
                "endpoints": contract["endpoints"], "components": components, "adrs": adrs,
                "risks": risks, "traceability": trace, "features": sorted(features),
                "params": spec.get("params", {})}

    # ------------------------------------------------------------------ brownfield
    def _brownfield(self, ctx: StageContext, spec: dict) -> dict[str, Any]:
        impact = ctx.output_of("impact_analysis")
        plan = [
            {"cr": "BUG-142", "change": "Route GET /{code} must use the expiry-aware lookup (store.get_active) "
                                         "instead of store.get; expired links return 410 Gone",
             "files": ["shortener/app.py"], "compat": "Behaviour change only for expired links (was a defect)"},
            {"cr": "FEAT-77", "change": "Additive migration: new `clicks` table (code, clicked_at, day, referrer_host) "
                                         "+ index; record a click event on every redirect",
             "files": ["shortener/store.py"], "compat": "Existing `links.hits` column kept and still incremented"},
            {"cr": "FEAT-77", "change": "New endpoint GET /api/links/{code}/analytics -> total, clicks_by_day, top_referrers",
             "files": ["shortener/app.py"], "compat": "Purely additive API"},
        ]
        endpoints = [{"method": "GET", "path": "/api/links/{code}/analytics", "fr": "analytics"},
                     {"method": "GET", "path": "/{code}", "fr": "redirect"},
                     {"method": "POST", "path": "/api/links", "fr": "create"},
                     {"method": "GET", "path": "/api/links/{code}", "fr": "metadata"}]
        risks = [
            {"id": "R-B1", "risk": "Schema migration on a live table", "likelihood": "M", "impact": "H",
             "mitigation": "Additive-only DDL (CREATE TABLE IF NOT EXISTS); destructive DDL blocked by CHG-001",
             "validated_by": "policy engine + human changeset approval"},
            {"id": "R-B2", "risk": "Changing redirect status for expired links breaks clients", "likelihood": "L",
             "impact": "M", "mitigation": "410 only for already-expired links; documented in CHANGELOG",
             "validated_by": "regression test + existing suite"},
            {"id": "R-B3", "risk": "PII in click events", "likelihood": "M", "impact": "H",
             "mitigation": "Persist referrer host + day only", "validated_by": "CMP-001"},
        ]
        trace = {fr["id"]: [f for p in plan for f in p["files"]] for fr in spec["functional"]}
        contract = {"endpoints": endpoints, "change_plan": plan, "impacted": impact.get("impacted", [])}
        ctx.changes.write("spec/api_contract.json", json.dumps(contract, indent=2) + "\n")
        md = ["# Change design (brownfield)", "", "## Change plan",
              *[f"- **{p['cr']}** {p['change']}  \n  files: `{', '.join(p['files'])}`; compatibility: {p['compat']}"
                for p in plan],
              "", "## Risks", "| id | risk | L | I | mitigation |", "|---|---|---|---|---|",
              *[f"| {r['id']} | {r['risk']} | {r['likelihood']} | {r['impact']} | {r['mitigation']} |" for r in risks],
              "", "## Rollback plan", "- Code: revert the release changeset (journaled by the orchestrator).",
              "- Data: the `clicks` table is additive and can be left in place or dropped manually after review.", ""]
        ctx.changes.write("spec/design.md", "\n".join(md))
        ctx.decide("Minimal, additive change: reuse get_active for BUG-142; new clicks table for FEAT-77",
                   "Smallest blast radius; backward-compatible schema and API",
                   inputs=ctx.lineage_parents)
        return {"summary": f"{len(plan)} changes across {len({f for p in plan for f in p['files']})} files; "
                           f"{len(risks)} risks", "endpoints": endpoints, "change_plan": plan, "risks": risks,
                "traceability": trace, "features": spec["features"], "params": spec.get("params", {})}

    @staticmethod
    def _markdown(spec, components, contract, adrs, risks, trace) -> str:
        L = [f"# Design: {spec['title']}", "", "## Components", *[f"- {c}" for c in components], "",
             "## API contract", "| method | path | auth |", "|---|---|---|",
             *[f"| {e['method']} | `{e['path']}` | {e.get('auth', 'public')} |" for e in contract["endpoints"]], "",
             "## Error model", *[f"- `{k}` {v}" for k, v in contract["error_model"].items()], "",
             "## Architecture decisions", *[f"- **{a['id']} {a['title']}**: {a['decision']}. _Consequence:_ {a['consequence']}"
                                            for a in adrs], "",
             "## Risk register", "| id | risk | L | I | mitigation | validated by |", "|---|---|---|---|---|---|",
             *[f"| {r['id']} | {r['risk']} | {r['likelihood']} | {r['impact']} | {r['mitigation']} | {r['validated_by']} |"
               for r in risks], "",
             "## Traceability (FR -> components)", *[f"- {k}: {', '.join(v) or '-'}" for k, v in trace.items()], ""]
        return "\n".join(L)
