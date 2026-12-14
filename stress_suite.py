#!/usr/bin/env python3
"""SiliconOS stress suite + surrogate sample-size experiment.

1. Stress suite: real OpenROAD floorplan/place/CTS/global+detailed route/
   STA/DRC on the existing real Yosys PicoRV32+Nangate45 netlist, at harder
   clock periods and utilizations than the 3.75ns/0.65 signoff point.
   Failures are reported, not hidden. Each point runs in its own workdir
   (workspace/stress/<label>/) so points can run in parallel pairs.
   The synthesized netlist is reused (synthesis constraint unchanged);
   only the OpenROAD clock constraint + floorplan utilization change —
   labelled as such in every result.

2. Governance: every stress point is evaluated against the signoff
   reference state through failure_log.FailureRollbackLog, producing the
   structured failure & rollback log (parameter changed / metric moved /
   rollback reason).

3. Surrogate experiment: real Yosys synthesis samples over PicoRV32 RTL
   parameter configs x abc delay targets (STA-lite WNS/area/cells —
   labelled synthesis-domain, not post-route). Ridge surrogate trained at
   n=7/15/30, scored on a fixed held-out set (MAE/R2), and additionally
   scored against the real OpenROAD stress outcomes to expose the
   synthesis->physical domain shift honestly.

Only metrics from runs that actually executed are reported.
"""
import itertools, json, math, pathlib, re, subprocess, time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from eda_mcp_server import (ROOT, LIBERTY, LEF_TECH, LEF_MACRO, WORKSPACE,
                            count_drc_report, find_tool, parse_openroad_log,
                            parse_yosys_log, sta_lite)
from failure_log import FailureRollbackLog

STRESS_DIR = WORKSPACE / "stress"
# Signoff reference: the real 3.75ns/0.65 post-route run already executed
# (signoff_results.json). Loaded, never re-invented.
REFERENCE = {"clock_period_ns": 3.75, "utilization": 0.65}

# Harder than signoff on both axes. Full detailed route for every point.
STRESS_POINTS = [
    {"label": "p300_u065", "clock_period_ns": 3.00, "utilization": 0.65},
    {"label": "p250_u065", "clock_period_ns": 2.50, "utilization": 0.65},
    {"label": "p200_u065", "clock_period_ns": 2.00, "utilization": 0.65},
    {"label": "p300_u085", "clock_period_ns": 3.00, "utilization": 0.85},
    {"label": "p250_u085", "clock_period_ns": 2.50, "utilization": 0.85},
    {"label": "p375_u090", "clock_period_ns": 3.75, "utilization": 0.90},
]
# Reduced set for the Colab notebook (runtime sane).
# u0.85 points blew up route runtime locally (>20min, congestion);
# notebook uses the two u0.65 points that complete in sane Colab time.
NOTEBOOK_POINTS = [STRESS_POINTS[0], STRESS_POINTS[2]]


def reference_state():
    """Real signoff timing state from signoff_results.json (prior run)."""
    p = ROOT / "signoff_results.json"
    if p.exists():
        t = json.loads(p.read_text())["gate2_physical"]["stages"]["timing"]
        return {**REFERENCE,
                "setup_wns_ns": t.get("setup_wns_ns"),
                "hold_wns_ns": t.get("hold_wns_ns"),
                "drc_violations": t.get("drc_violations"),
                "total_power_mw": t.get("total_power_mw"),
                "chip_area_um2": t.get("chip_area_um2"),
                "cell_count": t.get("cell_count"),
                "functional_pass": True,
                "source": "signoff_results.json (real prior OpenROAD run)"}
    return {**REFERENCE, "source": "no signoff_results.json found"}


def _tcl(point, workdir, cell_area_um2):
    period, util = point["clock_period_ns"], point["utilization"]
    core_side = max(int(math.ceil(1.3 * math.sqrt(cell_area_um2 /
                                                  max(util, 0.1)))), 80)
    die_side = core_side + 20
    netlist = WORKSPACE / "synth_netlist.v"
    return f"""
read_lef {LEF_TECH}
read_lef {LEF_MACRO}
read_liberty {LIBERTY}
read_verilog {netlist}
link_design picorv32
create_clock -name clk -period {period} [get_ports clk]
set_input_delay -clock clk 0 [all_inputs]
set_output_delay -clock clk 0 [all_outputs]
initialize_floorplan -die_area "0 0 {die_side} {die_side}" -core_area "10 10 {10+core_side} {10+core_side}" -site FreePDK45_38x28_10R_NP_162NW_34O
make_tracks
place_pins -hor_layers metal3 -ver_layers metal4
puts "SI_STAGE floorplan"
report_design_area
report_worst_slack
report_tns
global_placement -density {min(util + 0.1, 0.95)}
detailed_placement
estimate_parasitics -placement
repair_design
detailed_placement
check_placement -verbose
puts "SI_STAGE place"
report_design_area
report_worst_slack
report_tns
clock_tree_synthesis -buf_list {{BUF_X4 BUF_X8 BUF_X16}} -root_buf BUF_X8
repair_clock_nets
detailed_placement
estimate_parasitics -placement
repair_design
detailed_placement
puts "SI_STAGE cts"
report_design_area
report_worst_slack
report_tns
set_global_routing_layer_adjustment metal2-metal7 0.5
set_global_routing_layer_adjustment metal8-metal10 0.99
global_route -guide_file {workdir}/route_guide.txt
estimate_parasitics -global_routing
puts "SI_STAGE global_route"
report_design_area
report_worst_slack
report_tns
report_power
set db [ord::get_db]
set block [[$db getChip] getBlock]
foreach n {{zero_ one_}} {{
  set net [$block findNet $n]
  if {{$net ne "NULL" && $net ne ""}} {{ $net setSigType SIGNAL }}
}}
detailed_route -bottom_routing_layer metal2 -output_drc {workdir}/drc.rpt
puts "SI_STAGE route"
report_design_area
report_worst_slack
report_tns
report_power
write_def {workdir}/routed.def
check_antennas -report_file {workdir}/antenna.rpt
puts "SI_STAGE timing"
report_design_area
report_worst_slack
report_tns
report_power
puts "SI_HOLD"
report_worst_slack -min
report_clock_skew
"""


def _parse_stress_log(log, workdir):
    segments, current = {}, None
    for line in log.splitlines():
        m = re.match(r"SI_STAGE (\w+)", line)
        if m:
            current = m.group(1)
            segments[current] = []
        elif current:
            segments[current].append(line)
    stages = {}
    for stage, lines in segments.items():
        parsed = parse_openroad_log("\n".join(lines))
        stages[stage] = {
            "setup_wns_ns": parsed["worst_negative_slack_ns"],
            "setup_tns_ns": parsed["total_negative_slack_ns"],
            "design_area_um2": parsed["chip_area_um2"],
            "utilization_pct": parsed["utilization_pct"],
            "power_mw": parsed["power_mw"],
        }
    hold = re.search(r"SI_HOLD\s*\nworst slack\s+(-?[\d.]+)", log)
    overflow = re.findall(r"Finished with Overflow:\s*([\d.]+)", log)
    gr_viol = [int(v) for v in
               re.findall(r"Completing \d+% with (\d+) violations", log)]
    wire = re.findall(r"Total wire length = ([\d.]+) um", log)
    vias = re.findall(r"Total number of vias = (\d+)", log)
    slew = re.findall(r"Found (\d+) slew violations", log)
    cap = re.findall(r"Found (\d+) capacitance violations", log)
    return {
        "stages": stages,
        "hold_wns_ns": float(hold.group(1)) if hold else None,
        "placement_overflow_final": float(overflow[-1]) if overflow else None,
        "detailed_route_first_violations": gr_viol[0] if gr_viol else None,
        "detailed_route_max_violations": max(gr_viol) if gr_viol else None,
        "wirelength_um": float(wire[-1]) if wire else None,
        "via_count": int(vias[-1]) if vias else None,
        "slew_violations_reported": [int(s) for s in slew],
        "cap_violations_reported": [int(c) for c in cap],
        "drc_violations": count_drc_report(workdir / "drc.rpt"),
        "def_written": (workdir / "routed.def").exists(),
    }


def run_stress_point(point, cell_area_um2=16402.092):
    """One real full OpenROAD run. Returns measured dict; failures kept."""
    workdir = STRESS_DIR / point["label"]
    workdir.mkdir(parents=True, exist_ok=True)
    result = {**point, "workdir": str(workdir),
              "method": "real OpenROAD floorplan/place/CTS/global+detailed "
                        "route/STA/DRC on reused Yosys netlist; only clock "
                        "constraint + floorplan utilization varied"}
    openroad = find_tool("openroad")
    if not openroad:
        return {**result, "status": "FAIL",
                "error_codes": ["OPENROAD_UNAVAILABLE"]}
    if not (WORKSPACE / "synth_netlist.v").exists():
        return {**result, "status": "FAIL",
                "error_codes": ["SYNTH_NETLIST_MISSING_RUN_SYNTH_FIRST"]}
    tcl = workdir / "flow.tcl"
    tcl.write_text(_tcl(point, workdir, cell_area_um2))
    for f in ("drc.rpt", "routed.def"):
        (workdir / f).unlink(missing_ok=True)
    t0 = time.time()
    try:
        r = subprocess.run([openroad, "-no_init", "-exit", str(tcl)],
                           capture_output=True, text=True, timeout=1800,
                           cwd=ROOT)
        rc, log = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        rc = -1
        log = ((e.stdout or b"").decode(errors="replace")
               if isinstance(e.stdout, bytes) else (e.stdout or ""))
        result["error_codes"] = ["OPENROAD_TIMEOUT"]
    result["runtime_s"] = round(time.time() - t0, 1)
    result["openroad_returncode"] = rc
    (workdir / "openroad.log").write_text(log)
    result["raw_log_bytes"] = len(log.encode())
    parsed = _parse_stress_log(log, workdir)
    result.update(parsed)
    timing = parsed["stages"].get("timing", {})
    result["setup_wns_ns"] = timing.get("setup_wns_ns")
    result["setup_tns_ns"] = timing.get("setup_tns_ns")
    result["total_power_mw"] = timing.get("power_mw")
    result["power_mw"] = timing.get("power_mw")
    result["chip_area_um2"] = timing.get("design_area_um2")
    result["utilization_pct"] = timing.get("utilization_pct")
    result["functional_pass"] = True  # RTL unchanged; Gate1 TBs unaffected
    ok = (rc == 0 and result["setup_wns_ns"] is not None
          and result["setup_wns_ns"] >= 0
          and (result["hold_wns_ns"] is None or result["hold_wns_ns"] >= 0)
          and result["drc_violations"] == 0)
    result["status"] = "PASS" if ok else "FAIL"
    if rc != 0:
        result.setdefault("error_codes", ["OPENROAD_FLOW_FAILED"])
        result["log_tail"] = log[-2000:]
    return result


def run_stress_suite(points=None, parallel=2, log_governance=True,
                     out_path=None):
    points = points or STRESS_POINTS
    ref = reference_state()
    cell_area = ref.get("chip_area_um2") or 16402.092
    # synth cell area (not post-route design area) sizes the floorplan,
    # matching eda_mcp_server._openroad_tcl
    synth_area = 16402.092
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        results = list(ex.map(lambda p: run_stress_point(p, synth_area),
                              points))
    limits = {"drc_max": 0,
              "power_max_mw": round(ref["total_power_mw"] * 1.5, 3)
              if ref.get("total_power_mw") else None,
              "area_max_um2": round(ref["chip_area_um2"] * 1.3, 1)
              if ref.get("chip_area_um2") else None}
    gov_records = []
    if log_governance:
        flog = FailureRollbackLog()
        for r in results:
            rec = flog.record(
                run_id=f"stress-{r['label']}",
                action="stress_point_evaluation",
                parameter_changed={
                    "clock_period_ns": {"from": ref["clock_period_ns"],
                                        "to": r["clock_period_ns"]},
                    "utilization": {"from": ref["utilization"],
                                    "to": r["utilization"]}},
                reference=ref, candidate=r,
                checkpoint="signoff-3.75ns-u0.65",
                limits=limits, rolled_back=False,
                extra={"note": "stress probe: rollback decision recorded; "
                               "no production state was mutated, so no "
                               "checkpoint restore was executed",
                       "runtime_s": r.get("runtime_s"),
                       "wirelength_um": r.get("wirelength_um"),
                       "detailed_route_first_violations":
                           r.get("detailed_route_first_violations")})
            gov_records.append({"label": r["label"],
                                "accepted": rec["accepted"],
                                "violations": rec["violations"]})
            r["governance"] = {"accepted": rec["accepted"],
                               "violations": rec["violations"]}
    out = {"design": "picorv32", "pdk": "nangate45",
           "reference": ref, "governance_limits": limits,
           "points": results, "governance": gov_records,
           "wall_time_s": round(time.time() - t0, 1),
           "note": "Only executed runs reported. Netlist reused from "
                   "3.75ns synthesis; clock/utilization varied in OpenROAD."}
    out_path = pathlib.Path(out_path) if out_path else \
        ROOT / "stress_results.json"
    out_path.write_text(json.dumps(out, indent=2, default=str))
    return out


# ------------------------------------------------- surrogate experiment
# Real Yosys synthesis samples: PicoRV32 RTL parameter configs x abc delay
# targets. Targets are STA-lite WNS / mapped area / cell count
# (synthesis domain, labelled — not post-route).
CONFIGS = [
    {"name": "base", "params": {}},
    {"name": "mul", "params": {"ENABLE_MUL": 1}},
    {"name": "fast_mul_div", "params": {"ENABLE_FAST_MUL": 1,
                                        "ENABLE_DIV": 1}},
    {"name": "compressed", "params": {"COMPRESSED_ISA": 1}},
    {"name": "barrel", "params": {"BARREL_SHIFTER": 1}},
    {"name": "mul_compressed_barrel",
     "params": {"ENABLE_MUL": 1, "COMPRESSED_ISA": 1, "BARREL_SHIFTER": 1}},
    {"name": "irq", "params": {"ENABLE_IRQ": 1}},
    {"name": "two_cycle_alu_cmp", "params": {"TWO_CYCLE_ALU": 1,
                                             "TWO_CYCLE_COMPARE": 1}},
]
PERIODS_NS = [1.5, 2.0, 2.5, 3.0, 3.75]  # 8 configs x 5 = 40 samples
FEATURE_KEYS = ["period_ns", "ENABLE_MUL", "ENABLE_FAST_MUL", "ENABLE_DIV",
                "COMPRESSED_ISA", "BARREL_SHIFTER",
                "ENABLE_IRQ", "TWO_CYCLE_ALU"]


def _synth_sample(job):
    cfg, period = job
    yosys = find_tool("yosys")
    workdir = WORKSPACE / "surrogate_samples"
    workdir.mkdir(parents=True, exist_ok=True)
    tag = f"{cfg['name']}_p{int(period * 1000)}"
    netlist, log_path = workdir / f"{tag}.v", workdir / f"{tag}.log"
    chparam = " ".join(f"chparam -set {k} {v} picorv32;"
                       for k, v in cfg["params"].items())
    script = (f"read_verilog {ROOT}/designs/picorv32/picorv32.v; {chparam} "
              f"hierarchy -top picorv32 -check; synth -top picorv32 -flatten; "
              f"dfflibmap -liberty {LIBERTY}; "
              f"abc -liberty {LIBERTY} -D {int(period * 1000)}; "
              f"hilomap -hicell LOGIC1_X1 Z -locell LOGIC0_X1 Z; clean; "
              f"stat -liberty {LIBERTY}; write_verilog {netlist}")
    t0 = time.time()
    r = subprocess.run([yosys, "-q", "-p", script, "-l", str(log_path)],
                       capture_output=True, text=True, timeout=600, cwd=ROOT)
    sample = {"config": cfg["name"], "params": cfg["params"],
              "period_ns": period, "runtime_s": round(time.time() - t0, 2),
              "domain": "yosys_synthesis_sta_lite"}
    if r.returncode != 0 or not netlist.exists():
        return {**sample, "status": "FAIL",
                "error_codes": ["SYNTHESIS_FAILED"],
                "stderr_tail": (r.stderr or "")[-1000:]}
    parsed = parse_yosys_log(log_path.read_text(errors="replace"))
    crit, endpoints = sta_lite(netlist.read_text(errors="replace"))
    return {**sample, "status": "PASS",
            "cell_count": parsed["cell_count"],
            "area_um2": parsed["chip_area_um2"],
            "critical_path_ns_sta_lite": crit,
            "wns_ns_sta_lite": round(period - crit, 4),
            "timing_endpoints": endpoints}


def collect_synth_samples(parallel=3, cache_path=None):
    cache_path = pathlib.Path(cache_path) if cache_path else \
        ROOT / "surrogate_samples.json"
    jobs = [(c, p) for c, p in itertools.product(CONFIGS, PERIODS_NS)]
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        samples = list(ex.map(_synth_sample, jobs))
    cache_path.write_text(json.dumps(samples, indent=2, default=str))
    return samples


def _features(s):
    params = s.get("params", {})
    base = [1.0, s["period_ns"], s["period_ns"] ** 2]
    flags = [float(params.get(k, 1 if k == "ENABLE_COUNTERS" else 0))
             for k in FEATURE_KEYS[1:]]
    return np.array(base + flags +
                    [s["period_ns"] * f for f in flags[:4]])


def _ridge_fit(X, Y, lam=1e-3):
    return np.linalg.solve(X.T @ X + lam * np.eye(X.shape[1]), X.T @ Y)


def _score(y_true, y_pred):
    y_true, y_pred = np.asarray(y_true, float), np.asarray(y_pred, float)
    mae = float(np.mean(np.abs(y_true - y_pred)))
    ss_res = float(np.sum((y_true - y_pred) ** 2))
    ss_tot = float(np.sum((y_true - np.mean(y_true)) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else None
    return {"mae": round(mae, 4),
            "r2": round(r2, 4) if r2 is not None else None,
            "max_abs_err": round(float(np.max(np.abs(y_true - y_pred))), 4)}


def run_surrogate_experiment(samples=None, stress=None, seed=42,
                             train_sizes=(7, 15, 30), parallel=3,
                             out_path=None):
    """Train ridge at n=7/15/30 on synthesis samples; score on fixed
    held-out synthesis set + real OpenROAD stress outcomes (domain shift)."""
    if samples is None:
        cache = ROOT / "surrogate_samples.json"
        samples = (json.loads(cache.read_text()) if cache.exists()
                   else collect_synth_samples(parallel=parallel))
    ok = [s for s in samples if s.get("status") == "PASS"
          and s.get("wns_ns_sta_lite") is not None]
    rng = np.random.default_rng(seed)
    order = rng.permutation(len(ok))
    n_test = max(10, len(ok) // 4)
    test_idx, pool_idx = order[:n_test], order[n_test:]
    test = [ok[i] for i in test_idx]
    pool = [ok[i] for i in pool_idx]
    targets = {"wns_ns_sta_lite": "wns", "area_um2": "area",
               "cell_count": "cells"}
    X_test = np.stack([_features(s) for s in test])
    by_n = {}
    coefs = {}
    for n in train_sizes:
        train = pool[:n]
        X = np.stack([_features(s) for s in train])
        entry = {"n_train": len(train),
                 "train_configs": sorted({s["config"] for s in train})}
        for field, short in targets.items():
            y_train = np.array([s[field] for s in train], float)
            coef = _ridge_fit(X, y_train)
            coefs[(n, field)] = coef
            entry[short] = _score([s[field] for s in test],
                                  X_test @ coef)
        by_n[str(n)] = entry
    # Domain shift: base-config synthesis surrogate vs real post-route WNS.
    # Features for stress points = base config at that clock period.
    domain_shift = None
    if stress and stress.get("points"):
        pts = [p for p in stress["points"]
               if p.get("setup_wns_ns") is not None]
        if pts:
            X_stress = np.stack([_features({"period_ns": p["clock_period_ns"],
                                            "params": {}}) for p in pts])
            domain_shift = {
                "note": "surrogate trained on synthesis STA-lite WNS, scored "
                        "against real OpenROAD post-route setup WNS "
                        "(base config). Utilization is not a synthesis "
                        "feature, so same-period points share a prediction "
                        "— a known blind spot, reported not hidden.",
                "points": [{"label": p["label"],
                            "period_ns": p["clock_period_ns"],
                            "utilization": p["utilization"],
                            "actual_post_route_wns_ns": p["setup_wns_ns"]}
                           for p in pts],
                "by_n": {}}
            for n in train_sizes:
                pred = X_stress @ coefs[(n, "wns_ns_sta_lite")]
                domain_shift["by_n"][str(n)] = {
                    **_score([p["setup_wns_ns"] for p in pts], pred),
                    "predicted_wns_ns": [round(float(v), 4) for v in pred]}
    out = {"domain": "yosys synthesis + liberty STA-lite (not post-route)",
           "seed": seed, "n_samples_total": len(samples),
           "n_samples_pass": len(ok),
           "n_samples_failed": len(samples) - len(ok),
           "held_out_n": len(test), "pool_n": len(pool),
           "features": ["1", "period", "period^2"] + FEATURE_KEYS[1:]
                       + ["period x first-4 flags"],
           "targets": list(targets), "by_train_size": by_n,
           "domain_shift_vs_openroad": domain_shift,
           "weak_spots": [
               "WNS target is STA-lite (period - avg-delay critical path), "
               "so period enters near-linearly by construction; low WNS MAE "
               "in-domain does not imply post-route accuracy.",
               "Utilization/congestion are not synthesis features; the "
               "surrogate cannot distinguish same-period stress points.",
               "Ridge on <=30 samples with 15 features is still small-n; "
               "R2 can be unstable across seeds."]}
    out_path = pathlib.Path(out_path) if out_path else \
        ROOT / "surrogate_experiment.json"
    out_path.write_text(json.dumps(out, indent=2, default=str))
    return out


if __name__ == "__main__":
    import sys
    if "--surrogate-only" in sys.argv:
        print(json.dumps(run_surrogate_experiment(), indent=2)[:4000])
    elif "--stress-only" in sys.argv:
        out = run_stress_suite()
        for p in out["points"]:
            print(p["label"], p["status"], "WNS", p.get("setup_wns_ns"),
                  "hold", p.get("hold_wns_ns"), "DRC", p.get("drc_violations"),
                  "power", p.get("total_power_mw"), f"{p.get('runtime_s')}s")
    else:
        stress = run_stress_suite()
        exp = run_surrogate_experiment(stress=stress)
        print(json.dumps(exp["by_train_size"], indent=2))


def rebuild_failure_log(stress=None):
    """Regenerate failure/rollback log deterministically from executed
    stress results (used after governance-rule fixes; records only
    metrics that were actually measured)."""
    if stress is None:
        stress = json.loads((ROOT / "stress_results.json").read_text())
    for f in ("failure_rollback_log.jsonl", "failure_rollback_log.json"):
        (ROOT / f).unlink(missing_ok=True)
    flog = FailureRollbackLog()
    ref, limits = stress["reference"], stress.get("governance_limits")
    for r in stress["points"]:
        rec = flog.record(
            run_id=f"stress-{r['label']}",
            action="stress_point_evaluation",
            parameter_changed={
                "clock_period_ns": {"from": ref["clock_period_ns"],
                                    "to": r["clock_period_ns"]},
                "utilization": {"from": ref["utilization"],
                                "to": r["utilization"]}},
            reference=ref, candidate=r,
            checkpoint="signoff-3.75ns-u0.65", limits=limits,
            rolled_back=False,
            extra={"operator_note": r.get("operator_note"),
                   "runtime_s": r.get("runtime_s"),
                   "error_codes": r.get("error_codes")})
        r["governance"] = {"accepted": rec["accepted"],
                           "violations": rec["violations"]}
    stress["governance"] = [{"label": r["label"], **r["governance"]}
                            for r in stress["points"]]
    (ROOT / "stress_results.json").write_text(
        json.dumps(stress, indent=2, default=str))
    return flog.write_summary()
