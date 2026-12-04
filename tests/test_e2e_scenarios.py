"""End-to-end: run each scenario through the real agents (offline LLM, scripted approvals)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_sdlc.cli import main
from agentic_sdlc.orchestrator.audit import AuditLog

pytestmark = pytest.mark.e2e


def _run(name: str, tmp_path: Path) -> tuple[int, Path, list[dict]]:
    code = main(["run", name, "--llm", "offline", "--runs-dir", str(tmp_path), "--quiet"])
    run_dir = next(tmp_path.iterdir())
    events = [json.loads(line) for line in (run_dir / "audit.jsonl").read_text().splitlines()]
    return code, run_dir, events


def kinds(events, name):
    return [e for e in events if e["event"] == name]


def test_greenfield(tmp_path):
    code, run_dir, ev = _run("greenfield", tmp_path)
    assert code == 0
    assert kinds(ev, "fallback") and kinds(ev, "retry_scheduled")
    assert (run_dir / "repo/app/main.py").exists() and (run_dir / "repo/dist/release-manifest.json").exists()
    assert AuditLog.verify(run_dir / "audit.jsonl")[0]


def test_brownfield(tmp_path):
    code, run_dir, ev = _run("brownfield", tmp_path)
    assert code == 0
    rules = {e["data"]["rule"] for e in kinds(ev, "policy_violation")}
    assert {"CHG-001-destructive-ddl", "CMP-001-raw-ip-persisted"} <= rules
    assert any(e["data"]["kind"] == "changeset" for e in kinds(ev, "approval_granted"))
    store = (run_dir / "repo/shortener/store.py").read_text()
    assert "CREATE TABLE IF NOT EXISTS clicks" in store and "DROP" not in store


def test_ambiguous(tmp_path):
    code, run_dir, ev = _run("ambiguous", tmp_path)
    assert code == 0
    assert any(e["data"]["kind"] == "clarification" for e in kinds(ev, "approval_granted"))
    assert kinds(ev, "repair_loop") and kinds(ev, "requirement_changed") and kinds(ev, "replanned")
    cfg = (run_dir / "repo/app/config.py").read_text()
    assert "default_ttl_days: int = 30" in cfg and "max_ttl_days: int = 180" in cfg
