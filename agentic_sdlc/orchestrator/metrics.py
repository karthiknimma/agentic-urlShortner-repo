"""Reliability metrics derived from run state (per run) and across runs."""
from __future__ import annotations

import json
from pathlib import Path
from statistics import mean
from typing import Any


class MetricsCollector:
    def __init__(self) -> None:
        self.counters: dict[str, int] = {
            "stage_attempts": 0, "stage_successes": 0, "stage_failures": 0,
            "retries": 0, "fallbacks": 0, "rollbacks": 0, "replans": 0,
            "stale_invalidations": 0, "repair_cycles": 0, "policy_violations": 0,
            "approvals_requested": 0, "approvals_denied": 0, "llm_calls": 0,
            "safe_stops": 0,
        }
        self.recovery_times: list[float] = []      # seconds from first failure -> success
        self.stage_latency: dict[str, list[float]] = {}
        self.approval_wait: list[float] = []
        self.started: float | None = None
        self.ended: float | None = None

    def inc(self, key: str, n: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + n

    def observe_stage(self, stage: str, seconds: float) -> None:
        self.stage_latency.setdefault(stage, []).append(seconds)

    def snapshot(self) -> dict[str, Any]:
        c = self.counters
        attempts = max(1, c["stage_attempts"])
        e2e = (self.ended or 0) - (self.started or 0) if self.started else 0.0
        return {
            "counters": dict(c),
            "attempt_success_rate": round(c["stage_successes"] / attempts, 3),
            "first_pass_yield": None,  # filled by the engine (stages that succeeded on attempt 1)
            "retry_rate": round(c["retries"] / attempts, 3),
            "rollback_rate": round(c["rollbacks"] / attempts, 3),
            "mttr_seconds": round(mean(self.recovery_times), 3) if self.recovery_times else None,
            "e2e_latency_seconds": round(e2e, 3),
            "approval_wait_seconds": round(sum(self.approval_wait), 3),
            "stage_latency_seconds": {k: round(sum(v), 3) for k, v in self.stage_latency.items()},
        }


def aggregate_runs(runs_dir: Path) -> dict[str, Any]:
    """Fleet view across every run directory (success rate, MTTR, latency percentiles)."""
    rows = []
    for m in sorted(Path(runs_dir).glob("*/metrics.json")):
        data = json.loads(m.read_text())
        rows.append(data)
    if not rows:
        return {"runs": 0}
    lat = sorted(r["e2e_latency_seconds"] for r in rows)
    mttrs = [r["mttr_seconds"] for r in rows if r.get("mttr_seconds") is not None]

    def pct(p: float) -> float:
        return lat[min(len(lat) - 1, int(round(p * (len(lat) - 1))))]

    return {
        "runs": len(rows),
        "run_success_rate": round(sum(r.get("run_status") == "SUCCEEDED" for r in rows) / len(rows), 3),
        "mean_attempt_success_rate": round(mean(r["attempt_success_rate"] for r in rows), 3),
        "total_retries": sum(r["counters"]["retries"] for r in rows),
        "total_rollbacks": sum(r["counters"]["rollbacks"] for r in rows),
        "total_fallbacks": sum(r["counters"]["fallbacks"] for r in rows),
        "mttr_seconds_mean": round(mean(mttrs), 3) if mttrs else None,
        "e2e_latency_p50": round(pct(0.5), 3),
        "e2e_latency_p95": round(pct(0.95), 3),
    }
