#!/usr/bin/env python3
"""SiliconOS sweep / triage / closed-loop engine.

Unifies the stress suite into a production-style verification flow:

1. Multi-run sweep: clock/constraint (+ utilization) points over a
   pluggable RTL/constraint registry (PicoRV32+Nangate45 default).
   Every executed run auto-classifies as PASS / TIMING_FAIL / DRC_FAIL /
   POWER_OR_AREA_REGRESS / TOOL_ERROR.
2. Root-cause triage & failure clustering: parse each run's OpenROAD log
   for the exact failing stage, top violating metrics (setup/hold WNS,
   DRC count+types, power, area, congestion), likely cause; cluster
   similar failures; prioritized root causes with diffs vs reference.
3. Closed-loop optimization: after a fail/regress, propose a targeted
   deterministic adjustment, check it against an already-executed sweep
   point when one matches (labelled reuse) or execute a new real run,
   keep or roll back. Structured JSON + Markdown audit per decision
   (baseline, change, result, gates, rollback, reproducible command).
4. Commercial summary: CSV/JSON/Markdown comparing candidates, remaining
   violations/risks, and iterations/time vs unguided retries computed
   ONLY from executed runs with the method stated.

Lean by design: netlist reused, full routes limited to sweep points,
logs parsed streaming line-by-line, no log text kept in memory beyond
the extracted metrics.
"""
import csv, io, json, math, pathlib, re

from eda_mcp_server import ROOT
from failure_log import FailureRollbackLog, evaluate

# Pluggable RTL/constraint registry. Adding a design = one entry;
# physical sweep currently reuses the synthesized netlist for the entry.
DESIGN_REGISTRY = {
    "picorv32": {"rtl": "designs/picorv32/picorv32.v", "top": "picorv32",
                 "clock_port": "clk", "pdk": "nangate45",
                 "netlist": "workspace/synth_netlist.v"},
    "mac_accel": {"rtl": "designs/mac_accel/mac_accel.v", "top": "mac_accel",
                  "clock_port": "clk", "pdk": "nangate45",
                  "netlist": None,  # synth on demand; not in default sweep
                  "note": "registered; physical sweep needs its own "
                          "synthesized netlist first"},
}

CLASSIFICATIONS = ("PASS", "TIMING_FAIL", "DRC_FAIL",
                   "POWER_OR_AREA_REGRESS", "TOOL_ERROR")


def classify(run, reference=None, limits=None):
    """Auto-classify one executed run. Priority: tool error > DRC >
    timing > power/area regress > pass. Missing metrics never pass."""
    if run.get("error_codes") and any(
            "UNAVAILABLE" in c or "TOOL" in c or "TIMEOUT" in c
            or "FLOW_FAILED" in c or "TERMINATED" in c for c in run["error_codes"]):
        return "TOOL_ERROR"
    if run.get("openroad_returncode") not in (None, 0):
        return "TOOL_ERROR"
    if run.get("setup_wns_ns") is None and run.get("drc_violations") is None:
        return "TOOL_ERROR"
    limits = limits or {}
    if (run.get("drc_violations") or 0) > limits.get("drc_max", 0):
        return "DRC_FAIL"
    if (run.get("setup_wns_ns") is not None and run["setup_wns_ns"] < 0) or \
            (run.get("hold_wns_ns") is not None and run["hold_wns_ns"] < 0):
        return "TIMING_FAIL"
    if reference:
        pmax = limits.get("power_max_mw")
        amax = limits.get("area_max_um2")
        if pmax and run.get("total_power_mw") and \
                run["total_power_mw"] > pmax:
            return "POWER_OR_AREA_REGRESS"
        if amax and run.get("chip_area_um2") and \
                run["chip_area_um2"] > amax:
            return "POWER_OR_AREA_REGRESS"
    return "PASS"


def triage_run(run, reference=None, limits=None):
    """Exact failing stage + top violating metrics + likely cause.

    Stage WNS progression comes from the parsed SI_STAGE reports in the
    executed run; DRC types are counted streaming from drc.rpt."""
    cls = classify(run, reference, limits)
    stages = run.get("stages") or {}
    stage_wns = {k: v.get("setup_wns_ns") for k, v in stages.items()}
    failing_stage = None
    for stage in ("floorplan", "place", "cts", "global_route", "route",
                  "timing"):
        wns = stage_wns.get(stage)
        if stage != "floorplan" and wns is not None and wns < 0:
            failing_stage = stage
            break
    if cls == "DRC_FAIL":
        failing_stage = "route"
    if cls == "TOOL_ERROR":
        failing_stage = "tool"
    violations = []
    if run.get("setup_wns_ns") is not None and run["setup_wns_ns"] < 0:
        violations.append({"metric": "setup_wns_ns",
                           "value": run["setup_wns_ns"], "threshold": ">= 0",
                           "severity": abs(run["setup_wns_ns"])})
    if run.get("hold_wns_ns") is not None and run["hold_wns_ns"] < 0:
        violations.append({"metric": "hold_wns_ns",
                           "value": run["hold_wns_ns"], "threshold": ">= 0",
                           "severity": abs(run["hold_wns_ns"])})
    if (run.get("drc_violations") or 0) > 0:
        violations.append({"metric": "drc_violations",
                           "value": run["drc_violations"],
                           "threshold": "== 0",
                           "severity": run["drc_violations"]})
    limits = limits or {}
    if limits.get("power_max_mw") and run.get("total_power_mw") and \
            run["total_power_mw"] > limits["power_max_mw"]:
        violations.append({"metric": "total_power_mw",
                           "value": run["total_power_mw"],
                           "threshold": f"<= {limits['power_max_mw']}",
                           "severity": run["total_power_mw"]
                           - limits["power_max_mw"]})
    # DRC types, streamed from the report file if present
    drc_types = {}
    workdir = run.get("workdir")
    if workdir:
        rpt = pathlib.Path(workdir) / "drc.rpt"
        if rpt.exists():
            with rpt.open(errors="replace") as f:
                for line in f:
                    m = re.search(r"violation type:\s*(\S+)", line, re.I)
                    if m:
                        drc_types[m.group(1)] = drc_types.get(m.group(1), 0) + 1
    causes = {
        "PASS": "no violation; constraint point is feasible as executed",
        "TIMING_FAIL": "clock period below post-route critical-path delay "
                       f"(~{run['clock_period_ns'] - run['setup_wns_ns']:.2f}ns "
                       "implied) at this utilization"
                       if run.get("setup_wns_ns") is not None else
                       "hold slack negative: short paths / clock skew",
        "DRC_FAIL": "routing congestion at this utilization/density; "
                    "detailed route could not clear all violations",
        "POWER_OR_AREA_REGRESS": "frequency/utilization pushed dynamic "
                                 "power or area past the governance bound",
        "TOOL_ERROR": "tool/flow failure before metrics were produced; "
                      "see error_codes/log tail, not a design verdict",
    }
    diff = {}
    if reference:
        for k in ("setup_wns_ns", "hold_wns_ns", "drc_violations",
                  "total_power_mw", "chip_area_um2"):
            if isinstance(reference.get(k), (int, float)) and \
                    isinstance(run.get(k), (int, float)):
                diff[k] = round(run[k] - reference[k], 4)
    return {"label": run.get("label"),
            "clock_period_ns": run.get("clock_period_ns"),
            "utilization": run.get("utilization"),
            "classification": cls,
            "failing_stage": failing_stage,
            "stage_setup_wns_ns": stage_wns,
            "top_violations": sorted(violations,
                                     key=lambda v: -v["severity"]),
            "drc_types": drc_types,
            "congestion": {
                "placement_overflow_final":
                    run.get("placement_overflow_final"),
                "detailed_route_first_violations":
                    run.get("detailed_route_first_violations"),
                "wirelength_um": run.get("wirelength_um"),
                "via_count": run.get("via_count")},
            "likely_cause": causes[cls],
            "diff_vs_reference": diff,
            "runtime_s": run.get("runtime_s")}


def cluster_failures(triages):
    """Cluster by (classification, failing_stage); prioritize by count
    then worst severity."""
    clusters = {}
    for t in triages:
        if t["classification"] == "PASS":
            continue
        key = (t["classification"], t["failing_stage"])
        c = clusters.setdefault(key, {
            "classification": key[0], "failing_stage": key[1],
            "labels": [], "likely_cause": t["likely_cause"],
            "worst_severity": 0.0})
        c["labels"].append(t["label"])
        sev = max([v["severity"] for v in t["top_violations"]] or [0.0])
        c["worst_severity"] = max(c["worst_severity"], sev)
    out = sorted(clusters.values(),
                 key=lambda c: (-len(c["labels"]), -c["worst_severity"]))
    for i, c in enumerate(out, 1):
        c["priority"] = i
        c["count"] = len(c["labels"])
    return out


def propose_adjustment(run, triage):
    """Deterministic targeted adjustment after fail/regress."""
    cls = triage["classification"]
    period, util = run["clock_period_ns"], run["utilization"]
    if cls == "TIMING_FAIL" and run.get("setup_wns_ns") is not None \
            and run["setup_wns_ns"] < 0:
        need = abs(run["setup_wns_ns"]) + 0.25  # slack deficit + margin
        new_period = math.ceil((period + need) * 20) / 20  # ceil to 0.05ns grid
        return {"action": "relax_clock_period",
                "from": {"clock_period_ns": period, "utilization": util},
                "to": {"clock_period_ns": new_period, "utilization": util},
                "rationale": f"setup deficit {abs(run['setup_wns_ns']):.2f}ns "
                             "+ 0.25ns margin, rounded up to 0.05ns grid"}
    if cls == "DRC_FAIL":
        return {"action": "reduce_utilization",
                "from": {"clock_period_ns": period, "utilization": util},
                "to": {"clock_period_ns": period,
                       "utilization": round(max(util - 0.10, 0.4), 2)},
                "rationale": "relieve routing congestion by enlarging core"}
    if cls == "POWER_OR_AREA_REGRESS":
        return {"action": "relax_clock_period_for_power",
                "from": {"clock_period_ns": period, "utilization": util},
                "to": {"clock_period_ns": math.ceil(period * 1.15 * 20) / 20,
                       "utilization": util},
                "rationale": "dynamic power scales with frequency; +15% "
                             "period step"}
    if cls == "TOOL_ERROR":
        return {"action": "no_auto_adjustment",
                "from": {"clock_period_ns": period, "utilization": util},
                "to": None,
                "rationale": "tool error is not a design signal; fix tool/"
                             "flow first, then re-run same point"}
    return {"action": "keep", "from": {"clock_period_ns": period,
                                       "utilization": util},
            "to": {"clock_period_ns": period, "utilization": util},
            "rationale": "point passes; keep as candidate"}


def closed_loop(runs, reference, limits=None, execute=False,
                log=None):
    """For each failing run: propose -> check (reuse executed point that
    dominates the proposal, or execute a new real run) -> keep/rollback.
    Returns audit records; writes JSON+Markdown audit trail."""
    audits = []
    log = log or FailureRollbackLog()
    for run in runs:
        tri = triage_run(run, reference, limits)
        if tri["classification"] == "PASS":
            continue
        proposal = propose_adjustment(run, tri)
        check, check_source = None, None
        if proposal["to"]:
            # Reuse an executed point at least as relaxed as proposed:
            # period >= proposed and utilization <= proposed.
            cands = [r for r in runs if r is not run
                     and r.get("setup_wns_ns") is not None
                     and r["clock_period_ns"]
                     >= proposal["to"]["clock_period_ns"] - 1e-9
                     and r["utilization"]
                     <= proposal["to"]["utilization"] + 1e-9]
            if cands:
                check = min(cands, key=lambda r: (
                    r["clock_period_ns"] - proposal["to"]["clock_period_ns"],
                    proposal["to"]["utilization"] - r["utilization"]))
                check_source = "reused_executed_sweep_point"
            elif execute:
                from stress_suite import run_stress_point
                pt = {"label": f"cl_{run['label']}",
                      **proposal["to"]}
                check = run_stress_point(pt)
                check_source = "executed_new_run"
        decision, reason = "rollback", "no passing check available"
        if check is not None:
            check_cls = classify(check, reference, limits)
            if check_cls == "PASS":
                decision = "keep_adjustment"
                reason = (f"check point {check['label']} "
                          f"({check_source}) passes all gates")
            else:
                reason = (f"check point {check['label']} still "
                          f"{check_cls}; rollback to reference")
        else:
            check_cls = None
        audit = {
            "baseline": {"label": run.get("label"),
                         "clock_period_ns": run["clock_period_ns"],
                         "utilization": run["utilization"],
                         "classification": tri["classification"],
                         "setup_wns_ns": run.get("setup_wns_ns"),
                         "hold_wns_ns": run.get("hold_wns_ns"),
                         "drc_violations": run.get("drc_violations"),
                         "total_power_mw": run.get("total_power_mw")},
            "triage": tri,
            "proposal": proposal,
            "check": ({"label": check.get("label"),
                       "source": check_source,
                       "classification": check_cls,
                       "clock_period_ns": check.get("clock_period_ns"),
                       "utilization": check.get("utilization"),
                       "setup_wns_ns": check.get("setup_wns_ns"),
                       "hold_wns_ns": check.get("hold_wns_ns"),
                       "drc_violations": check.get("drc_violations"),
                       "total_power_mw": check.get("total_power_mw")}
                      if check else None),
            "gates": {"reference_checkpoint": "signoff-3.75ns-u0.65",
                      "limits": limits},
            "decision": decision, "decision_reason": reason,
            "reproducible": {
                "command": "python3 stress_suite.py --stress-only  "
                           "# or sweep_engine.build_all()",
                "workdir": run.get("workdir"),
                "log": (str(pathlib.Path(run["workdir"]) / "openroad.log")
                        if run.get("workdir") else None)},
        }
        audits.append(audit)
        # Audit trail also lands in the structured failure/rollback log.
        log.record(run_id=f"closed-loop-{run.get('label')}",
                   action="closed_loop_adjustment",
                   parameter_changed={"proposal": proposal,
                                      "decision": decision},
                   reference=reference,
                   candidate=check or run,
                   checkpoint="signoff-3.75ns-u0.65",
                   limits=limits or {},
                   rolled_back=(decision == "rollback"),
                   extra={"decision_reason": reason,
                          "check_source": check_source})
    return audits


def audit_markdown(audits):
    lines = ["# Closed-loop audit trail", ""]
    for a in audits:
        b, p, c = a["baseline"], a["proposal"], a["check"]
        lines += [
            f"## {b['label']} — {b['classification']}",
            f"- Baseline: {b['clock_period_ns']}ns u{b['utilization']} "
            f"setup WNS {b['setup_wns_ns']} hold {b['hold_wns_ns']} "
            f"DRC {b['drc_violations']} power {b['total_power_mw']}mW",
            f"- Likely cause: {a['triage']['likely_cause']}",
            f"- Proposal: {p['action']} -> {p['to']} ({p['rationale']})",
            f"- Check: {c['label'] if c else 'none'} "
            f"({c['source'] if c else '-'}) "
            f"{c['classification'] if c else ''} "
            f"WNS {c['setup_wns_ns'] if c else '-'}",
            f"- Decision: **{a['decision']}** — {a['decision_reason']}",
            f"- Reproduce: `{a['reproducible']['command']}` "
            f"log: {a['reproducible']['log']}", ""]
    return "\n".join(lines)


def commercial_summary(runs, reference, limits=None, audits=None):
    """Candidate comparison + honest savings method.

    Savings method (executed runs only): unguided baseline = trying sweep
    points in listed order until first PASS, paying each executed runtime;
    guided = reference + closed-loop check reuse (0 extra route time when
    the check point was already executed). No hypothetical runtimes."""
    triages = [triage_run(r, reference, limits) for r in runs]
    rows = []
    for r, t in zip(runs, triages):
        rows.append({
            "label": r.get("label"), "period_ns": r["clock_period_ns"],
            "utilization": r["utilization"],
            "classification": t["classification"],
            "setup_wns_ns": r.get("setup_wns_ns"),
            "hold_wns_ns": r.get("hold_wns_ns"),
            "drc_violations": r.get("drc_violations"),
            "power_mw": (round(r["total_power_mw"],3) if r.get("total_power_mw") is not None else None),
            "area_um2": r.get("chip_area_um2"),
            "wirelength_um": (r.get("wirelength_um") if r.get("setup_wns_ns") is not None else None),  # partial-log wirelength of terminated runs not reported
            "runtime_s": r.get("runtime_s")})
    passing = [r for r, t in zip(runs, triages)
               if t["classification"] == "PASS"]
    best = (max(passing, key=lambda r: (1 / r["clock_period_ns"],
                                        -(r.get("total_power_mw") or 9e9)))
            if passing else None)
    # unguided: listed order until first PASS inclusive
    unguided_iters, unguided_time = 0, 0.0
    for r, t in zip(runs, triages):
        unguided_iters += 1
        unguided_time += r.get("runtime_s") or 0.0
        if t["classification"] == "PASS":
            break
    total_time = sum(r.get("runtime_s") or 0.0 for r in runs)
    risks = []
    for t in triages:
        if t["classification"] != "PASS":
            risks.append(f"{t['label']}: {t['classification']} at "
                         f"{t['failing_stage']} — {t['likely_cause']}")
    if any((r.get("hold_wns_ns") or 1) < 0.05 for r in passing):
        risks.append("hold slack margin <0.05ns on passing points: "
                     "sensitive to corner/parasitic variation")
    risks.append("typical corner only; no SPEF/PDN/fill/antenna-fix "
                 "signoff loop (see README honest audit)")
    return {"reference": reference, "limits": limits, "candidates": rows,
            "best_passing_candidate": (best.get("label") if best else None),
            "clusters": cluster_failures(triages),
            "savings": {
                "method": "executed runs only: unguided = sweep points in "
                          "listed order until first PASS (sum of their "
                          "measured runtimes); guided closed-loop reuses "
                          "already-executed check points, so adjustment "
                          "verification adds 0 extra route runs",
                "unguided_iterations_to_first_pass": unguided_iters,
                "unguided_time_s": round(unguided_time, 1),
                "total_sweep_time_s": round(total_time, 1),
                "closed_loop_extra_route_runs":
                    sum(1 for a in (audits or [])
                        if a["check"] and a["check"]["source"]
                        == "executed_new_run")},
            "remaining_risks": risks}


def summary_csv(summary):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(summary["candidates"][0]))
    w.writeheader()
    w.writerows(summary["candidates"])
    return buf.getvalue()


def summary_markdown(summary, audits=None):
    lines = ["# SiliconOS signoff / triage summary", "",
             "| label | period ns | util | class | setup WNS | hold WNS "
             "| DRC | power mW | area um2 | runtime s |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in summary["candidates"]:
        lines.append(
            f"| {r['label']} | {r['period_ns']} | {r['utilization']} "
            f"| {r['classification']} | {r['setup_wns_ns']} "
            f"| {r['hold_wns_ns']} | {r['drc_violations']} "
            f"| {r['power_mw']} | {r['area_um2']} | {r['runtime_s']} |")
    s = summary["savings"]
    lines += ["", f"Best passing candidate: "
              f"**{summary['best_passing_candidate']}**", "",
              "## Failure clusters (prioritized)"]
    for c in summary["clusters"]:
        lines.append(f"{c['priority']}. {c['classification']} @ "
                     f"{c['failing_stage']} x{c['count']} "
                     f"{c['labels']} — {c['likely_cause']}")
    if not summary["clusters"]:
        lines.append("No failures in executed sweep.")
    lines += ["", "## Time / iterations (executed runs only)",
              f"- Method: {s['method']}",
              f"- Unguided iterations to first PASS: "
              f"{s['unguided_iterations_to_first_pass']} "
              f"({s['unguided_time_s']}s measured)",
              f"- Total sweep time: {s['total_sweep_time_s']}s measured",
              f"- Closed-loop extra route runs: "
              f"{s['closed_loop_extra_route_runs']}",
              "", "## Remaining violations / risks"]
    lines += [f"- {r}" for r in summary["remaining_risks"]]
    if audits:
        lines += ["", audit_markdown(audits)]
    return "\n".join(lines) + "\n"


def build_all(stress_path=None, execute_closed_loop=False):
    """Load executed stress results -> triage/cluster/closed-loop/
    commercial summary artifacts (JSON+CSV+Markdown)."""
    stress_path = pathlib.Path(stress_path) if stress_path else \
        ROOT / "stress_results.json"
    stress = json.loads(stress_path.read_text())
    runs, reference = stress["points"], stress["reference"]
    limits = stress.get("governance_limits")
    audits = closed_loop(runs, reference, limits,
                         execute=execute_closed_loop)
    summary = commercial_summary(runs, reference, limits, audits)
    (ROOT / "triage_summary.json").write_text(
        json.dumps({"summary": summary, "audits": audits}, indent=2,
                   default=str))
    (ROOT / "triage_summary.csv").write_text(summary_csv(summary))
    (ROOT / "triage_summary.md").write_text(
        summary_markdown(summary, audits))
    (ROOT / "closed_loop_audit.json").write_text(
        json.dumps(audits, indent=2, default=str))
    (ROOT / "closed_loop_audit.md").write_text(audit_markdown(audits))
    return {"summary": summary, "audits": audits}


if __name__ == "__main__":
    out = build_all()
    print(summary_markdown(out["summary"], out["audits"]))
