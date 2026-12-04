"""Transactional, scope-restricted file access for agents.

Agents never touch the filesystem directly. They write through a ``ChangeSet`` that
  * enforces the stage's ``write_scope`` (path allow-list -> safe parallel stages),
  * journals the prior content of every file so the change can be rolled back,
  * can be sealed (e.g. after a timeout) so a runaway agent thread cannot keep writing.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path


class ScopeViolation(PermissionError):
    pass


@dataclass
class FileChange:
    path: str
    before: str | None  # None => file did not exist
    after: str | None   # None => file deleted

    @property
    def kind(self) -> str:
        if self.before is None:
            return "add"
        if self.after is None:
            return "delete"
        return "modify"

    def diff(self) -> str:
        a = (self.before or "").splitlines(keepends=True)
        b = (self.after or "").splitlines(keepends=True)
        return "".join(difflib.unified_diff(a, b, f"a/{self.path}", f"b/{self.path}"))

    def lines_changed(self) -> int:
        return sum(1 for ln in self.diff().splitlines()
                   if ln[:1] in "+-" and not ln.startswith(("+++", "---")))


@dataclass
class ChangeSet:
    root: Path
    stage: str
    scope: list[str]
    id: str = field(default_factory=lambda: "CS-" + uuid.uuid4().hex[:8])
    changes: dict[str, FileChange] = field(default_factory=dict)
    sealed: bool = False
    committed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # --------------------------------------------------------------- helpers
    def _check(self, rel: str) -> Path:
        rel = rel.replace("\\", "/").lstrip("/")
        p = (self.root / rel).resolve()
        if not str(p).startswith(str(self.root.resolve())):
            raise ScopeViolation(f"path escapes workspace: {rel}")
        if self.scope and not any(rel == s.rstrip("/") or rel.startswith(s.rstrip("/") + "/")
                                  or (not s.endswith("/") and rel == s) for s in self.scope):
            raise ScopeViolation(f"stage '{self.stage}' may not write '{rel}' (scope={self.scope})")
        return p

    def read(self, rel: str) -> str | None:
        p = (self.root / rel)
        return p.read_text(encoding="utf-8") if p.exists() else None

    # --------------------------------------------------------------- mutations
    def write(self, rel: str, content: str) -> None:
        with self._lock:
            if self.sealed:
                raise ScopeViolation(f"changeset {self.id} is sealed; write to {rel} rejected")
            p = self._check(rel)
            before = p.read_text(encoding="utf-8") if p.exists() else None
            if rel not in self.changes:
                self.changes[rel] = FileChange(rel, before, content)
            else:
                self.changes[rel].after = content
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

    def edit(self, rel: str, old: str, new: str, *, count: int = 1) -> None:
        """Anchor-based edit; fails loudly if the anchor is missing or ambiguous."""
        current = self.read(rel)
        if current is None:
            raise FileNotFoundError(rel)
        n = current.count(old)
        if n != count:
            raise ValueError(f"edit anchor in {rel} matched {n} times (expected {count})")
        self.write(rel, current.replace(old, new))

    def delete(self, rel: str) -> None:
        with self._lock:
            p = self._check(rel)
            if not p.exists():
                return
            before = p.read_text(encoding="utf-8")
            if rel in self.changes:
                self.changes[rel].after = None
            else:
                self.changes[rel] = FileChange(rel, before, None)
            p.unlink()

    # --------------------------------------------------------------- lifecycle
    def seal(self) -> None:
        with self._lock:
            self.sealed = True

    def rollback(self) -> int:
        """Restore every touched file to its pre-stage content."""
        with self._lock:
            self.sealed = True
            for rel, ch in reversed(list(self.changes.items())):
                p = self.root / rel
                if ch.before is None:
                    if p.exists():
                        p.unlink()
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(ch.before, encoding="utf-8")
            return len(self.changes)

    def summary(self) -> dict:
        return {
            "id": self.id,
            "stage": self.stage,
            "files": {r: c.kind for r, c in self.changes.items()},
            "lines_changed": sum(c.lines_changed() for c in self.changes.values()),
            "digest": self.digest(),
        }

    def digest(self) -> str:
        h = hashlib.sha256()
        for rel in sorted(self.changes):
            h.update(rel.encode())
            h.update((self.changes[rel].after or "<deleted>").encode())
        return h.hexdigest()[:16]

    def full_diff(self) -> str:
        return "\n".join(c.diff() for c in self.changes.values())

    def save_journal(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.id}.json"
        path.write_text(json.dumps({
            "id": self.id, "stage": self.stage, "scope": self.scope,
            "changes": [{"path": c.path, "before": c.before, "after": c.after}
                        for c in self.changes.values()],
        }, indent=1))
        (directory / f"{self.id}.diff").write_text(self.full_diff())
        return path

    @classmethod
    def load_journal(cls, root: Path, path: Path) -> "ChangeSet":
        data = json.loads(Path(path).read_text())
        cs = cls(root=root, stage=data["stage"], scope=data["scope"], id=data["id"])
        for c in data["changes"]:
            cs.changes[c["path"]] = FileChange(c["path"], c["before"], c["after"])
        cs.committed = True
        return cs
