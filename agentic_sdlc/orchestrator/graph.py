"""Explicit dependency graph (DAG) for SDLC stages."""
from __future__ import annotations

from collections import deque

from .models import StageSpec


class GraphError(ValueError):
    pass


class DependencyGraph:
    def __init__(self, stages: list[StageSpec]):
        self.stages: dict[str, StageSpec] = {}
        for s in stages:
            if s.id in self.stages:
                raise GraphError(f"duplicate stage id: {s.id}")
            self.stages[s.id] = s
        self._validate()

    # ------------------------------------------------------------------ checks
    def _validate(self) -> None:
        for s in self.stages.values():
            for d in s.deps:
                if d not in self.stages:
                    raise GraphError(f"stage '{s.id}' depends on unknown stage '{d}'")
            for r in s.reopen_on_failure:
                if r not in self.stages:
                    raise GraphError(f"stage '{s.id}' reopens unknown stage '{r}'")
                if r not in self.ancestors(s.id):
                    raise GraphError(f"stage '{s.id}' may only reopen its ancestors (got '{r}')")
        self.topological_order()  # raises on cycles

    def topological_order(self) -> list[str]:
        indeg = {sid: len(s.deps) for sid, s in self.stages.items()}
        q = deque(sorted(sid for sid, d in indeg.items() if d == 0))
        order: list[str] = []
        while q:
            n = q.popleft()
            order.append(n)
            for child in sorted(self.children(n)):
                indeg[child] -= 1
                if indeg[child] == 0:
                    q.append(child)
        if len(order) != len(self.stages):
            cyclic = sorted(set(self.stages) - set(order))
            raise GraphError(f"dependency cycle among: {cyclic}")
        return order

    # ------------------------------------------------------------------ queries
    def children(self, sid: str) -> list[str]:
        return [s.id for s in self.stages.values() if sid in s.deps]

    def descendants(self, sid: str) -> set[str]:
        seen: set[str] = set()
        stack = list(self.children(sid))
        while stack:
            n = stack.pop()
            if n not in seen:
                seen.add(n)
                stack.extend(self.children(n))
        return seen

    def ancestors(self, sid: str) -> set[str]:
        seen: set[str] = set()
        stack = list(self.stages[sid].deps)
        while stack:
            n = stack.pop()
            if n not in seen:
                seen.add(n)
                stack.extend(self.stages[n].deps)
        return seen

    def levels(self) -> list[list[str]]:
        """Group stages into parallelisable waves (for display / planning)."""
        depth: dict[str, int] = {}
        for sid in self.topological_order():
            deps = self.stages[sid].deps
            depth[sid] = 0 if not deps else 1 + max(depth[d] for d in deps)
        out: list[list[str]] = [[] for _ in range(max(depth.values(), default=-1) + 1)]
        for sid, d in depth.items():
            out[d].append(sid)
        return [sorted(x) for x in out]

    def to_mermaid(self, statuses: dict[str, str] | None = None) -> str:
        lines = ["graph LR"]
        for sid in self.topological_order():
            s = self.stages[sid]
            label = sid + (" 🔒" if s.requires_approval else "")
            lines.append(f'  {sid}["{label}"]')
            for d in s.deps:
                lines.append(f"  {d} --> {sid}")
            for r in s.reopen_on_failure:
                lines.append(f"  {sid} -. repair .-> {r}")
        if statuses:
            colors = {"SUCCEEDED": "#d1fadf", "FAILED": "#fee4e2", "BLOCKED": "#fef0c7",
                      "STALE": "#e0eaff", "REMOVED": "#f2f4f7", "PENDING": "#ffffff"}
            for sid, st in statuses.items():
                if sid in self.stages and st in colors:
                    lines.append(f"  style {sid} fill:{colors[st]}")
        return "\n".join(lines)
