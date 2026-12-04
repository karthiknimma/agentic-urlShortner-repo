"""Command-line entry point.

    python -m agentic_sdlc run greenfield|brownfield|ambiguous [--approver scripted|interactive|deny]
    python -m agentic_sdlc demo                      # all three scenarios, scripted approvals
    python -m agentic_sdlc plan <scenario>           # print the initial DAG (Mermaid) without running
    python -m agentic_sdlc resume <run_dir>          # continue a safe-stopped run
    python -m agentic_sdlc verify-audit <run_dir>    # tamper-evidence check of the audit chain
    python -m agentic_sdlc metrics                   # fleet reliability metrics across runs
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import uuid
from pathlib import Path

import yaml

from .agents.registry import build_agents
from .gates import build_registry
from .llm import llm_from_env
from .orchestrator.approvals import DenyAllApprover, InteractiveApprover, ScriptedApprover
from .orchestrator.audit import AuditLog
from .orchestrator.engine import Budget, Orchestrator
from .orchestrator.graph import DependencyGraph
from .orchestrator.metrics import aggregate_runs
from .orchestrator.policy import PolicyEngine
from .planner import plan
from .report import build_report

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ROOT / "scenarios"

C = {"g": "\033[32m", "r": "\033[31m", "y": "\033[33m", "b": "\033[34m", "m": "\033[35m", "c": "\033[36m",
     "d": "\033[2m", "x": "\033[0m"}


def _console(quiet: bool):
    def echo(ev: dict) -> None:
        e, d, s = ev["event"], ev["data"], ev["stage"] or ""
        line = None
        if e == "stage_started":
            line = f"{C['b']}▶ {s:<18}{C['x']} agent={d['agent']} attempt={d['attempt']}" + \
                   (f" {C['y']}faults={d['injected_faults']}{C['x']}" if d.get("injected_faults") else "")
        elif e == "stage_succeeded":
            line = f"{C['g']}✔ {s:<18}{C['x']} {d.get('summary') or ''}" + (f" {C['m']}[risk {d['risk']}]{C['x']}" if d.get("risk") not in (None, "LOW") else "")
        elif e == "stage_attempt_failed":
            line = f"{C['r']}✖ {s:<18} {d['error_type']}: {d['error'][:150]}{C['x']}"
        elif e == "retry_scheduled":
            line = f"{C['y']}↻ {s:<18} retry -> attempt {d['next_attempt']} in {d['backoff_s']}s{C['x']}"
        elif e == "fallback":
            line = f"{C['y']}⤵ {s:<18} fallback {d['from_agent']} -> {d['to_agent']}{C['x']}"
        elif e == "rollback":
            line = f"{C['m']}⟲ {s:<18} rollback {d.get('changeset') or d.get('changesets')} ({d['reason']}){C['x']}"
        elif e == "policy_violation":
            line = f"{C['r']}🛡 {s:<18} {d['rule']} {d['path']}:{d['line']} {d['message']}{C['x']}"
        elif e in ("approval_requested",):
            line = f"{C['c']}✋ {s:<18} approval [{d['kind']}] {d['summary'][:110]}{C['x']}"
        elif e in ("approval_granted", "approval_denied"):
            col = C["g"] if e == "approval_granted" else C["r"]
            line = f"{col}{'✅' if e == 'approval_granted' else '⛔'} {s:<18} {e.split('_')[1]} by {ev['actor']}{C['x']}"
        elif e in ("plan_created", "replanned"):
            line = f"{C['c']}🗺  plan v{d['version']}: {d['reason']} | +{d['added']} ~{d['changed']} -{d['removed']}{C['x']}"
        elif e == "stage_invalidated":
            line = f"{C['m']}♻ {s:<18} invalidated: {d['reason']}{C['x']}"
        elif e == "repair_loop":
            line = f"{C['y']}🔧 {s:<18} repair loop -> reopen {d['reopened']} (cycle {d['cycle']}/{d['max']}){C['x']}"
        elif e == "requirement_changed":
            line = f"{C['y']}📝 requirement amended by {ev['actor']}: {d['text']}{C['x']}"
        elif e == "gate_checked" and not d["passed"]:
            line = f"{C['r']}⛩ {s:<18} {d['phase']} gate {d['gate']} FAILED: {d['message'][:150]}{C['x']}"
        elif e == "safe_stop":
            line = f"{C['r']}🛑 safe-stop: {d['reason']}{C['x']}"
        elif e == "run_completed":
            line = f"\n🏁 run {d['status']}" + (f" ({d['reason']})" if d.get("reason") else "")
        if line and not quiet:
            print(line, flush=True)
    return echo


def load_scenario(name: str) -> dict:
    path = Path(name) if Path(name).exists() else SCENARIOS / f"{name}.yaml"
    data = yaml.safe_load(path.read_text())
    data["_path"] = str(path)
    return data


def make_approver(kind: str, scenario: dict):
    if kind == "interactive":
        return InteractiveApprover()
    if kind == "deny":
        return DenyAllApprover()
    return ScriptedApprover(scenario.get("approvals", {}))


def build(scenario: dict, run_dir: Path, args, run_id: str) -> Orchestrator:
    repo = run_dir / "repo"
    return Orchestrator(run_id=run_id, run_dir=run_dir, repo_dir=repo, scenario=scenario, planner=plan,
                        agents=build_agents(), gates=build_registry(),
                        approver=make_approver(args.approver, scenario), policy=PolicyEngine(),
                        llm=llm_from_env(args.llm), budget=Budget(max_wall_seconds=args.max_seconds),
                        max_parallel=args.parallel, echo=_console(args.quiet),
                        stop_after=getattr(args, "stop_after", None))


def cmd_run(args) -> int:
    scenario = load_scenario(args.scenario)
    run_id = f"{scenario['name']}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    run_dir = Path(args.runs_dir) / run_id
    repo = run_dir / "repo"
    repo.mkdir(parents=True)
    if scenario.get("baseline"):
        shutil.copytree(ROOT / scenario["baseline"], repo, dirs_exist_ok=True)
    (run_dir / "scenario.json").write_text(json.dumps(scenario, indent=2))
    orch = build(scenario, run_dir, args, run_id)
    print(f"{C['d']}run {run_id}  llm={orch.llm.name}  approver={args.approver}  dir={run_dir}{C['x']}")
    status = orch.run()
    return _finish(orch, run_dir, status)


def _finish(orch: Orchestrator, run_dir: Path, status) -> int:
    report = build_report(run_dir)
    m = orch.metrics_snapshot()
    c = m["counters"]
    print(f"   success-rate={m['attempt_success_rate']:.0%} first-pass={m.get('first_pass_yield')} "
          f"retries={c['retries']} fallbacks={c['fallbacks']} rollbacks={c['rollbacks']} replans={c['replans']} "
          f"repairs={c['repair_cycles']} approvals={c['approvals_requested']} "
          f"mttr={'n/a' if m['mttr_seconds'] is None else str(m['mttr_seconds']) + 's'} "
          f"e2e={m['e2e_latency_seconds']}s")
    print(f"   report: {report}\n   code:   {run_dir / 'repo'}")
    return 0 if status.value == "SUCCEEDED" else 2


def cmd_resume(args) -> int:
    run_dir = Path(args.run_dir)
    scenario = json.loads((run_dir / "scenario.json").read_text())
    state = json.loads((run_dir / "state.json").read_text())
    orch = build(scenario, run_dir, args, state["run_id"])
    orch.load_state()
    return _finish(orch, run_dir, orch.run())


def cmd_plan(args) -> int:
    scenario = load_scenario(args.scenario)
    g = DependencyGraph(plan(scenario, None))
    print(g.to_mermaid())
    print("\nparallel waves:", " -> ".join("[" + ", ".join(wave) + "]" for wave in g.levels()))
    return 0


def cmd_verify(args) -> int:
    ok, msg = AuditLog.verify(Path(args.run_dir) / "audit.jsonl")
    print(("OK  " if ok else "TAMPERED  ") + msg)
    return 0 if ok else 1


def cmd_metrics(args) -> int:
    print(json.dumps(aggregate_runs(Path(args.runs_dir)), indent=2))
    return 0


def cmd_demo(args) -> int:
    codes = []
    for name in ("greenfield", "brownfield", "ambiguous"):
        print(f"\n{'=' * 30} {name.upper()} {'=' * 30}")
        args.scenario = name
        codes.append(cmd_run(args))
    print(f"\n{'=' * 30} FLEET METRICS {'=' * 30}")
    cmd_metrics(args)
    return max(codes)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agentic_sdlc", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--approver", choices=["scripted", "interactive", "deny"], default="scripted")
        p.add_argument("--llm", choices=["auto", "offline", "anthropic", "openai"], default="auto")
        p.add_argument("--runs-dir", default=str(ROOT / "runs"))
        p.add_argument("--parallel", type=int, default=3)
        p.add_argument("--max-seconds", type=float, default=900)
        p.add_argument("--quiet", action="store_true")

    p = sub.add_parser("run")
    p.add_argument("scenario")
    p.add_argument("--stop-after", help="safe-stop after this stage completes (demo of stop/resume)")
    common(p)
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("demo")
    common(p)
    p.set_defaults(fn=cmd_demo)
    p = sub.add_parser("resume")
    p.add_argument("run_dir")
    common(p)
    p.set_defaults(fn=cmd_resume)
    p = sub.add_parser("plan")
    p.add_argument("scenario")
    p.set_defaults(fn=cmd_plan)
    p = sub.add_parser("verify-audit")
    p.add_argument("run_dir")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("metrics")
    p.add_argument("--runs-dir", default=str(ROOT / "runs"))
    p.set_defaults(fn=cmd_metrics)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
