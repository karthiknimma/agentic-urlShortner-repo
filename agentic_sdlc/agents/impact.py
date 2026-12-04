"""Brownfield codebase reasoning: static (AST) analysis of the existing repo.

Builds a map of modules, functions, HTTP routes, SQL tables and call sites, then maps
each change request onto the code it touches. No LLM required; an LLM can only add
narrative on top of this factual inventory.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from ..orchestrator.context import StageContext


def _route(dec: ast.expr) -> tuple[str, str] | None:
    if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and \
            dec.func.attr in {"get", "post", "put", "delete", "patch"} and dec.args and \
            isinstance(dec.args[0], ast.Constant):
        return dec.func.attr.upper(), dec.args[0].value
    return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel: str):
        self.rel = rel
        self.functions: list[dict] = []
        self.routes: list[dict] = []
        self.calls: list[dict] = []
        self.tables: list[str] = []
        self._fn: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        qual = ".".join(self._fn + [node.name])
        self.functions.append({"name": qual, "line": node.lineno})
        for dec in node.decorator_list:
            r = _route(dec)
            if r:
                self.routes.append({"method": r[0], "path": r[1], "handler": qual, "file": self.rel,
                                    "line": node.lineno})
        self._fn.append(node.name)
        self.generic_visit(node)
        self._fn.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute):
            self.calls.append({"callee": node.func.attr, "in": ".".join(self._fn) or "<module>",
                               "line": node.lineno, "file": self.rel})
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            for a, b in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)|CREATE TABLE (\w+)", node.value):
                self.tables.append(a or b)


class ImpactAnalysisAgent:
    name = "impact_analysis"

    def run(self, ctx: StageContext) -> dict[str, Any]:
        repo: Path = ctx.repo
        modules, routes, calls, tables, tests = [], [], [], {}, []
        for py in sorted(repo.rglob("*.py")):
            rel = py.relative_to(repo).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            v = _Visitor(rel)
            v.visit(tree)
            if rel.startswith("tests/"):
                tests.append({"file": rel, "tests": [f["name"] for f in v.functions if f["name"].startswith("test_")]})
                continue
            modules.append({"file": rel, "functions": [f["name"] for f in v.functions],
                            "loc": len(py.read_text().splitlines())})
            routes += v.routes
            calls += v.calls
            for t in v.tables:
                tables[t] = rel

        impacted: list[dict] = []
        crs = {c["id"]: c for c in ctx.spec.get("change_requests", [])}
        # BUG-142: redirect ignores expiry -> find route handlers using the non-expiry-aware lookup
        expiry_aware = {c["in"] for c in calls if c["callee"] == "get_active"}
        for r in routes:
            uses_get = any(c["callee"] == "get" and c["in"] == r["handler"] and c["file"] == r["file"] for c in calls)
            if uses_get and r["handler"] not in expiry_aware:
                impacted.append({"cr": "BUG-142" if "BUG-142" in crs else "bug", "file": r["file"],
                                 "symbol": r["handler"], "line": r["line"], "change": "modify",
                                 "reason": f"{r['method']} {r['path']} calls store.get() without expiry check "
                                           f"(other handlers use get_active)"})
        # FEAT-77: analytics -> schema owner + redirect handler (event capture) + new route
        if any(c["type"] == "feature" for c in crs.values()):
            for t, f in tables.items():
                impacted.append({"cr": "FEAT-77", "file": f, "symbol": f"SCHEMA[{t}]", "change": "additive-migration",
                                 "reason": f"table '{t}' owner; click events need a new table", "line": None})
            redirect = [r for r in routes if r["path"] == "/{code}"]
            for r in redirect:
                impacted.append({"cr": "FEAT-77", "file": r["file"], "symbol": r["handler"], "line": r["line"],
                                 "change": "modify", "reason": "redirect must emit click events (referrer)"})
            impacted.append({"cr": "FEAT-77", "file": routes[0]["file"] if routes else "?", "symbol": "<new route>",
                             "change": "add", "reason": "GET /api/links/{code}/analytics", "line": None})
        names = [t for f in tests for t in f["tests"]]
        covered = " ".join(names)
        gaps = []
        if not any("expired" in t and ("redirect" in t or "follow" in t) for t in names):
            gaps.append("No test asserts that an expired link does NOT redirect (BUG-142 escaped)")
        if "analytics" not in covered:
            gaps.append("No analytics tests (new feature)")
        risk = "HIGH" if any(i["change"] == "additive-migration" for i in impacted) else "MEDIUM"
        md = ["# Impact analysis", "", f"Scanned {len(modules)} modules, {len(routes)} routes, "
              f"{len(tables)} tables, {sum(len(t['tests']) for t in tests)} tests.", "",
              "## Routes", *[f"- `{r['method']} {r['path']}` -> `{r['file']}:{r['handler']}` (L{r['line']})" for r in routes],
              "", "## Data", *[f"- table `{t}` owned by `{f}`" for t, f in tables.items()],
              "", "## Impacted", "| CR | file | symbol | change | reason |", "|---|---|---|---|---|",
              *[f"| {i['cr']} | {i['file']} | {i['symbol']} | {i['change']} | {i['reason']} |" for i in impacted],
              "", "## Test gaps", *[f"- {g}" for g in gaps], "", f"Overall change risk: **{risk}**", ""]
        ctx.changes.write("spec/impact_analysis.md", "\n".join(md))
        ctx.decide(f"{len(impacted)} impacted symbols; risk {risk}",
                   "; ".join(i["reason"] for i in impacted[:3]))
        return {"summary": f"{len(impacted)} impacted symbols in {len({i['file'] for i in impacted})} files; "
                           f"{len(gaps)} test gaps; risk={risk}",
                "modules": modules, "routes": routes, "tables": tables, "tests": tests,
                "impacted": impacted, "test_gaps": gaps, "risk": risk}
