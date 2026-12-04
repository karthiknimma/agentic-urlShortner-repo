"""Append-only, hash-chained audit trail (tamper-evident JSONL).

Every event carries ``prev_hash`` and ``hash = sha256(prev_hash + canonical_json(event))``.
``verify()`` recomputes the chain so any edited / deleted / reordered line is detected.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .models import to_jsonable

GENESIS = "0" * 64


def _canonical(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


class AuditLog:
    def __init__(self, path: Path, run_id: str, echo: Callable[[dict], None] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._echo = echo
        self.events: list[dict[str, Any]] = []
        if self.path.exists():  # resume: continue the existing chain
            for line in self.path.read_text().splitlines():
                if line.strip():
                    ev = json.loads(line)
                    self.events.append(ev)
                    self._seq = ev["seq"]
                    self._prev = ev["hash"]

    def emit(self, event: str, *, stage: str | None = None, actor: str = "orchestrator",
             **data: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            body = {
                "seq": self._seq,
                "ts": round(time.time(), 6),
                "run_id": self.run_id,
                "event": event,
                "stage": stage,
                "actor": actor,
                "data": to_jsonable(data),
                "prev_hash": self._prev,
            }
            body["hash"] = hashlib.sha256((self._prev + _canonical(body)).encode()).hexdigest()
            self._prev = body["hash"]
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(_canonical(body) + "\n")
            self.events.append(body)
        if self._echo:
            self._echo(body)
        return body

    @staticmethod
    def verify(path: Path) -> tuple[bool, str]:
        prev = GENESIS
        expected_seq = 0
        for i, line in enumerate(Path(path).read_text().splitlines(), start=1):
            if not line.strip():
                continue
            ev = json.loads(line)
            expected_seq += 1
            claimed = ev.pop("hash")
            if ev["seq"] != expected_seq:
                return False, f"line {i}: sequence gap (expected {expected_seq}, got {ev['seq']})"
            if ev["prev_hash"] != prev:
                return False, f"line {i}: prev_hash mismatch (chain broken)"
            actual = hashlib.sha256((prev + _canonical(ev)).encode()).hexdigest()
            if actual != claimed:
                return False, f"line {i}: content hash mismatch (event tampered)"
            prev = claimed
        return True, f"{expected_seq} events verified; head={prev[:12]}"
