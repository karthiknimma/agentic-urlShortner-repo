"""Self-contained HTML run report: DAG, stage timeline, approvals, decisions, policy, metrics."""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .orchestrator.audit import AuditLog

STATUS_COLOR = {"SUCCEEDED": "#12b76a", "FAILED": "#f04438", "BLOCKED": "#f79009", "STALE": "#6172f3",
                "PENDING": "#98a2b3", "RUNNING": "#2e90fa", "REMOVED": "#d0d5dd", "HALTED": "#f79009"}

EVENT_ICON = {"stage_started": "▶", "stage_succeeded": "✔", "stage_attempt_failed": "✖", "retry_scheduled": "↻",
              "fallback": "⤵", "rollback": "⟲", "approval_requested": "✋", "approval_granted": "✅",
              "approval_denied": "⛔", "replanned": "🗺", "plan_created": "🗺", "policy_violation": "🛡",
              "gate_checked": "⛩", "stage_invalidated": "♻", "repair_loop": "🔧", "requirement_changed": "📝",
              "safe_stop": "🛑", "run_completed": "🏁", "run_started": "🚀", "decision": "◆"}


def _e(x: Any) -> str:
    return html.escape(str(x))


def _dag_svg(stages: dict[str, Any]) -> str:
    """Layered left-to-right DAG as inline SVG (no external JS, works offline)."""
    live = {sid: st for sid, st in stages.items() if st["status"] != "REMOVED"}
    depth: dict[str, int] = {}

    def d(sid: str) -> int:
        if sid not in depth:
            deps = [x for x in live[sid]["spec"]["deps"] if x in live]
            depth[sid] = 0 if not deps else 1 + max(d(x) for x in deps)
        return depth[sid]
    for sid in live:
        d(sid)
    cols: dict[int, list[str]] = {}
    for sid in live:
        cols.setdefault(depth[sid], []).append(sid)
    W, H, GX, GY = 150, 40, 40, 18
    rows = max(len(v) for v in cols.values())
    width = len(cols) * (W + GX) + 20
    height = rows * (H + GY) + 20
    pos = {}
    for c, ids in cols.items():
        off = (rows - len(ids)) * (H + GY) / 2
        for r, sid in enumerate(sorted(ids)):
            pos[sid] = (10 + c * (W + GX), 10 + off + r * (H + GY))
    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" style="max-width:{width}px" '
             f'xmlns="http://www.w3.org/2000/svg" font-family="ui-monospace,Menlo,monospace" font-size="11">',
             '<defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" '
             'orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#98a2b3"/></marker></defs>']
    for sid, st in live.items():
        x2, y2 = pos[sid]
        for dep in st["spec"]["deps"]:
            if dep in pos:
                x1, y1 = pos[dep]
                parts.append(f'<path d="M{x1 + W},{y1 + H / 2} C{x1 + W + GX / 2},{y1 + H / 2} {x2 - GX / 2},'
                             f'{y2 + H / 2} {x2},{y2 + H / 2}" stroke="#98a2b3" fill="none" marker-end="url(#ar)"/>')
        for tgt in st["spec"]["reopen_on_failure"]:
            if tgt in pos:
                x1, y1 = pos[tgt]
                parts.append(f'<path d="M{x2 + W / 2},{y2} C{x2 + W / 2},{y2 - 30} {x1 + W / 2},{y1 - 30} '
                             f'{x1 + W / 2},{y1}" stroke="#f79009" stroke-dasharray="4 3" fill="none" '
                             f'marker-end="url(#ar)"><title>repair loop</title></path>')
    for sid, (x, y) in pos.items():
        st = live[sid]
        col = STATUS_COLOR.get(st["status"], "#999")
        lock = " 🔒" if st["spec"]["requires_approval"] else ""
        parts.append(f'<g><title>{_e(st["spec"].get("description", ""))}</title>'
                     f'<rect x="{x}" y="{y}" width="{W}" height="{H}" rx="8" fill="#fff" stroke="{col}" stroke-width="2"/>'
                     f'<rect x="{x}" y="{y}" width="6" height="{H}" rx="3" fill="{col}"/>'
                     f'<text x="{x + 14}" y="{y + 17}" fill="#101828" font-weight="600">{_e(sid)}{lock}</text>'
                     f'<text x="{x + 14}" y="{y + 31}" fill="#667085">{_e(st["status"].lower())} · {len(st["attempts"])} att</text></g>')
    parts.append("</svg>")
    return "".join(parts)


def build_report(run_dir: Path) -> Path:
    run_dir = Path(run_dir)
    state = json.loads((run_dir / "state.json").read_text())
    metrics = json.loads((run_dir / "metrics.json").read_text())
    events = [json.loads(line) for line in (run_dir / "audit.jsonl").read_text().splitlines() if line.strip()]
    ok, verify_msg = AuditLog.verify(run_dir / "audit.jsonl")
    t0 = events[0]["ts"] if events else 0
    t_end = max((e["ts"] for e in events), default=t0) or t0 + 1
    span = max(t_end - t0, 0.001)

    # ---------------------------------------------------------------- timeline bars
    bars = []
    for sid, st in state["stages"].items():
        segs = []
        for a in st["attempts"]:
            left = (a["started"] - t0) / span * 100
            width = max((a["ended"] - a["started"]) / span * 100, 0.4)
            color = "#12b76a" if a["ok"] else "#f04438"
            segs.append(f'<div class="seg" style="left:{left:.2f}%;width:{width:.2f}%;background:{color}" '
                        f'title="{_e(a["agent"])} #{a["attempt"]} {a["ended"] - a["started"]:.2f}s '
                        f'{_e(a["error"] or "ok")}"></div>')
        bars.append(f'<tr><td class="mono">{_e(sid)}</td><td><div class="lane">{"".join(segs)}</div></td></tr>')

    rows = []
    for sid, st in state["stages"].items():
        spec = st["spec"]
        out = st.get("output") or {}
        agents = sorted({a["agent"] for a in st["attempts"]})
        rows.append(
            f'<tr><td class="mono">{_e(sid)}</td>'
            f'<td><span class="pill" style="background:{STATUS_COLOR.get(st["status"], "#999")}">{_e(st["status"])}</span></td>'
            f'<td>{len(st["attempts"])}</td><td class="mono">{_e(", ".join(agents))}</td>'
            f'<td class="mono small">{_e(", ".join(spec["entry_gates"] + spec["exit_gates"]))}</td>'
            f'<td>{"🔒" if spec["requires_approval"] else ""}</td><td class="small">{_e(out.get("summary", ""))}</td></tr>')

    def ev_rows(kinds: set[str]) -> str:
        out = []
        for e in events:
            if e["event"] in kinds:
                d = {k: v for k, v in e["data"].items() if k not in ("details", "questions", "metrics")}
                out.append(f'<tr><td class="mono">{e["seq"]}</td><td class="mono">{e["ts"] - t0:7.2f}s</td>'
                           f'<td>{EVENT_ICON.get(e["event"], "")} {_e(e["event"])}</td><td class="mono">{_e(e["stage"] or "")}</td>'
                           f'<td class="mono">{_e(e["actor"])}</td><td class="small mono">{_e(json.dumps(d, default=str)[:400])}</td></tr>')
        return "".join(out) or '<tr><td colspan="6">none</td></tr>'

    control_events = {"retry_scheduled", "fallback", "rollback", "approval_requested", "approval_granted",
                      "approval_denied", "replanned", "plan_created", "policy_violation", "stage_invalidated",
                      "repair_loop", "requirement_changed", "safe_stop", "stage_attempt_failed"}
    decisions = "".join(
        f'<tr><td class="mono">{_e(d["id"])}</td><td class="mono">{_e(d["stage"])}</td><td class="mono">{_e(d["actor"])}</td>'
        f'<td>{_e(d["summary"])}</td><td class="small">{_e(d["rationale"])}</td>'
        f'<td class="mono small">{_e(", ".join(d["inputs"]))}</td></tr>' for d in state["decisions"])
    plans = "".join(
        f'<tr><td>v{p["version"]}</td><td class="small">{_e(p["reason"])}</td><td class="mono small">+{_e(p["added"])} '
        f'~{_e(p["changed"])} -{_e(p["removed"])}</td><td class="mono small">{_e(" → ".join("[" + ", ".join(wave) + "]" for wave in p["levels"]))}</td></tr>'
        for p in state["plan_history"])
    c = metrics["counters"]
    cards = [("Run status", state["status"]), ("E2E latency", f'{metrics["e2e_latency_seconds"]}s'),
             ("Attempt success rate", f'{metrics["attempt_success_rate"]:.0%}'),
             ("First-pass yield", f'{(metrics.get("first_pass_yield") or 0):.0%}'),
             ("Retries / Fallbacks", f'{c["retries"]} / {c["fallbacks"]}'), ("Rollbacks", c["rollbacks"]),
             ("MTTR", f'{metrics["mttr_seconds"]}s' if metrics["mttr_seconds"] is not None else "n/a"),
             ("Re-plans / Invalidations", f'{c["replans"]} / {c["stale_invalidations"]}'),
             ("Repair cycles", c["repair_cycles"]), ("Policy violations", c["policy_violations"]),
             ("Approvals (denied)", f'{c["approvals_requested"]} ({c["approvals_denied"]})'),
             ("Approval wait", f'{metrics["approval_wait_seconds"]}s')]
    card_html = "".join(f'<div class="card"><div class="k">{_e(k)}</div><div class="v">{_e(v)}</div></div>' for k, v in cards)
    halt = f'<p class="warn">Halt reason: {_e(state["halt_reason"])}</p>' if state.get("halt_reason") else ""
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Run {_e(state['run_id'])}</title>
<style>
body{{font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f8fafc;color:#101828}}
main{{max-width:1200px;margin:0 auto;padding:24px}} h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:16px;margin:28px 0 8px}}
.sub{{color:#475467}} .cards{{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-top:16px}}
.card{{background:#fff;border:1px solid #eaecf0;border-radius:10px;padding:10px 12px}} .k{{font-size:11px;color:#667085;text-transform:uppercase;letter-spacing:.04em}}
.v{{font-size:18px;font-weight:600;margin-top:2px}} table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #eaecf0;border-radius:10px;overflow:hidden}}
th,td{{text-align:left;padding:6px 10px;border-bottom:1px solid #f2f4f7;vertical-align:top}} th{{background:#f9fafb;font-size:12px;color:#475467}}
.mono{{font-family:ui-monospace,Menlo,monospace;font-size:12px}} .small{{font-size:12px;color:#344054}}
.pill{{color:#fff;border-radius:999px;padding:2px 8px;font-size:11px;font-weight:600}}
.lane{{position:relative;height:16px;background:#f2f4f7;border-radius:4px}} .seg{{position:absolute;top:2px;height:12px;border-radius:3px}}
.warn{{background:#fffaeb;border:1px solid #fedf89;padding:8px 12px;border-radius:8px}}
.ok{{color:#027a48}} .bad{{color:#b42318}} pre.mermaid{{background:#fff;border:1px solid #eaecf0;border-radius:10px;padding:12px}}
</style></head><body><main>
<h1>Agentic SDLC run · {_e(state['scenario'])}</h1>
<div class="sub mono">{_e(state['run_id'])} · audit: <span class="{'ok' if ok else 'bad'}">{_e(verify_msg)}</span></div>
{halt}
<div class="cards">{card_html}</div>
<h2>Dependency graph (final plan)</h2>
<div class="card" style="overflow-x:auto">{_dag_svg(state['stages'])}
<div class="small" style="margin-top:6px">Dashed orange = repair loop · 🔒 = human approval checkpoint · hover a node for its purpose</div></div>
<details><summary class="small">Mermaid source</summary><pre class="mono small">{_e(state['graph_mermaid'])}</pre></details>
<h2>Stages</h2><table><tr><th>stage</th><th>status</th><th>attempts</th><th>agents</th><th>gates</th><th>approval</th><th>output</th></tr>{''.join(rows)}</table>
<h2>Execution timeline (green = success, red = failed attempt)</h2><table class="tl" style="table-layout:fixed"><colgroup><col style="width:170px"><col></colgroup>{''.join(bars)}</table>
<h2>Plan history (dynamic re-planning)</h2><table><tr><th>ver</th><th>reason</th><th>diff</th><th>parallel waves</th></tr>{plans}</table>
<h2>Governance & reliability events</h2><table><tr><th>#</th><th>t</th><th>event</th><th>stage</th><th>actor</th><th>data</th></tr>{ev_rows(control_events)}</table>
<h2>Decision lineage</h2><table><tr><th>id</th><th>stage</th><th>actor</th><th>decision</th><th>rationale</th><th>inputs (lineage)</th></tr>{decisions}</table>
<h2>Requirement context</h2><table><tr><th>requirement</th><td class="small">{_e(state['shared']['requirement'])}</td></tr>
<tr><th>clarifications</th><td class="small mono">{_e(json.dumps(state['shared']['clarifications'], indent=1))}</td></tr>
<tr><th>amendments</th><td class="small mono">{_e(json.dumps(state['shared']['amendments'], indent=1))}</td></tr></table>
</main>
</body></html>"""
    out = run_dir / "report.html"
    out.write_text(page, encoding="utf-8")
    return out
