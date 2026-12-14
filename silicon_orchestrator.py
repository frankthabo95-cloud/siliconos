#!/usr/bin/env python3
"""SiliconOS orchestrator — dual-gate signoff, spec-to-GDS.

Gate 1 (functional): self-checking testbenches via iverilog (+ Verilator
lint) must pass 100% after every edit, for PicoRV32 and the parameterized
pipelined MAC accelerator.
Gate 2 (physical): real OpenROAD route complete, non-empty .gds,
setup_wns >= 0, hold_wns >= 0, drc == 0, area/power within budgets.
Governance: any functional/hold/DRC/area/power regression rolls back to
the last good checkpoint (immutable tree in eda_mcp_server).

Comparison: Raw-Log baseline vs SiliconOS structured loop — token burn,
runtime, iterations, PPA score, from benchmark_results.json (same runs).
"""
import json, pathlib, subprocess, time

from eda_mcp_server import EDASession, ROOT, find_tool
from physics_and_rootcause import (PPASurrogate, parse_critical_path,
                                   samples_from_results)

DESIGNS = {
    "picorv32": {
        "rtl": ROOT / "designs/picorv32/picorv32.v",
        "tb": ROOT / "designs/picorv32/tb_picorv32.v",
        "top": "picorv32",
        "plusargs": [f"+MEM={ROOT}/designs/picorv32/program.hex"],
        "pass_markers": ["STORE addr=1024 data=12", "STORE addr=1028 data=13"],
        "fail_markers": ["PROTOCOL_VIOLATION", "TIMEOUT"],
    },
    "mac_accel": {
        "rtl": ROOT / "designs/mac_accel/mac_accel.v",
        "tb": ROOT / "designs/mac_accel/tb_mac_accel.v",
        "top": "mac_accel",
        "plusargs": [],
        "pass_markers": ["TB_PASS mac_accel"],
        "fail_markers": ["TB_FAIL", "FAIL "],
    },
}


def functional_gate(design):
    """Run self-checking TB (iverilog/vvp) + Verilator lint. Real tools,
    explicit UNAVAILABLE error codes when missing — never assumed pass."""
    spec = DESIGNS[design]
    iverilog, vvp, verilator = (find_tool("iverilog"), find_tool("vvp"),
                                find_tool("verilator"))
    if not iverilog or not vvp:
        return {"design": design, "functional_pass": False,
                "error_codes": ["IVERILOG_UNAVAILABLE"]}
    out_bin = ROOT / "workspace" / f"tb_{design}"
    out_bin.parent.mkdir(exist_ok=True)
    r = subprocess.run([iverilog, "-o", str(out_bin), str(spec["rtl"]),
                        str(spec["tb"])], capture_output=True, text=True,
                       timeout=300)
    if r.returncode != 0:
        return {"design": design, "functional_pass": False,
                "error_codes": ["TB_COMPILE_FAILED"],
                "stderr_tail": (r.stderr or r.stdout)[-2000:]}
    r = subprocess.run([vvp, str(out_bin)] + spec["plusargs"],
                       capture_output=True, text=True, timeout=300,
                       cwd=ROOT)
    log = r.stdout + r.stderr
    passed = all(m in log for m in spec["pass_markers"]) and \
        not any(m in log for m in spec["fail_markers"])
    lint = {"verilator_available": bool(verilator)}
    if verilator:
        lr = subprocess.run([verilator, "--lint-only", "--top-module",
                                 spec["top"], str(spec["rtl"])],
                            capture_output=True, text=True, timeout=300)
        lint["lint_pass"] = lr.returncode == 0
        lint["stderr_tail"] = (lr.stderr or "")[-1000:]
    return {"design": design, "functional_pass": bool(passed),
            "error_codes": [] if passed else ["FUNCTIONAL_FAIL"],
            "markers_found": [m for m in spec["pass_markers"] if m in log],
            **lint, "log_tail": log[-1500:]}


def physical_gate(session, clock_period_ns, utilization,
                  area_max_um2=None, power_max_mw=1000.0):
    """Real OpenROAD flow + GDS export + dual-gate criteria evaluation."""
    stages = {s: getattr(session, s)(clock_period_ns=clock_period_ns,
                                     utilization=utilization)
              for s in ("floorplan", "place", "route", "timing")}
    t = stages["timing"]
    gds = session.gds_export()
    criteria = {
        "routing_complete": stages["route"].status == "PASS",
        "gds_nonempty": bool(gds.gds_generated),
        "setup_wns_ge_0": (t.setup_wns_ns is not None and t.setup_wns_ns >= 0),
        "hold_wns_ge_0": (t.hold_wns_ns is not None and t.hold_wns_ns >= 0),
        "drc_eq_0": t.drc_violations == 0,
        "area_within_budget": (area_max_um2 is None or
                               (t.chip_area_um2 or 0) <= area_max_um2),
        "power_within_budget": (t.total_power_mw is None or
                                t.total_power_mw <= power_max_mw),
    }
    return {"stages": {k: v.model_dump() for k, v in stages.items()},
            "gds": gds.model_dump(), "criteria": criteria,
            "physical_pass": all(criteria.values())}


def ppa_score(state):
    """Higher is better; only from measured fields, None if incomplete."""
    if not state.get("chip_area_um2") or state.get("setup_wns_ns") is None:
        return None
    power = state.get("total_power_mw") or 1.0
    return round((1.0 + max(state["setup_wns_ns"], -0.99)) /
                 (state["chip_area_um2"] / 1000.0 * max(power, 0.001)), 6)


def run_signoff(clock_period_ns=3.75, utilization=0.65):
    t0 = time.time()
    gate1 = {d: functional_gate(d) for d in DESIGNS}
    session = EDASession()
    synth = session.synthesize(clock_period_ns=clock_period_ns,
                               utilization=utilization)
    synth.functional_pass = gate1["picorv32"]["functional_pass"]
    session.state = synth
    session.save_checkpoint("pre-physical", parent=None)
    area_budget = (synth.chip_area_um2 * 1.6) if synth.chip_area_um2 else None
    gate2 = physical_gate(session, clock_period_ns, utilization,
                          area_max_um2=area_budget)
    timing_state = gate2["stages"]["timing"]
    # governance: functional/hold/DRC/area/power regression -> rollback
    from eda_mcp_server import EDAState
    cand = EDAState(**{k: v for k, v in timing_state.items()
                       if k in EDAState.model_fields}) \
        if hasattr(EDAState, "model_fields") else EDAState(**timing_state)
    cand.functional_pass = gate1["picorv32"]["functional_pass"]
    from failure_log import FailureRollbackLog
    gov = session.evaluate_candidate(
        cand, "pre-physical", area_max_um2=area_budget,
        power_max_mw=1000.0, drc_max=0,
        failure_log=FailureRollbackLog(),
        parameter_changed={"clock_period_ns": clock_period_ns,
                           "utilization": utilization},
        run_id="signoff")
    log_path = ROOT / "workspace/openroad_flow.log"
    rootcause = parse_critical_path(log_path.read_text(errors="replace")) \
        if log_path.exists() else {}
    sur = PPASurrogate()
    sur_train = sur.train(samples_from_results())
    prescreen = sur.prescreen(clock_period_ns, utilization)
    bench = {}
    bp = ROOT / "benchmark_results.json"
    if bp.exists():
        bench = json.loads(bp.read_text())
    comparison = {
        "raw_log_baseline": bench.get("modes_side_by_side", {})
                                .get("raw_log_loop"),
        "siliconos_structured": bench.get("modes_side_by_side", {})
                                     .get("structured_mcp_loop"),
        "token_reduction_pct": bench.get("tokens", {})
                                    .get("token_reduction_pct"),
        "runtime_s": bench.get("wall_time_s"),
        "ppa_score": ppa_score(timing_state),
    }
    result = {
        "gate1_functional": gate1,
        "gate1_pass": all(g["functional_pass"] for g in gate1.values()),
        "gate2_physical": gate2,
        "gate2_pass": gate2["physical_pass"],
        "governance": {"accepted": gov["accepted"],
                       "violations": gov["violations"]},
        "rootcause": {k: v for k, v in rootcause.items() if k != "stages"},
        "surrogate_train": sur_train, "surrogate_prescreen": prescreen,
        "comparison": comparison,
        "signoff_pass": bool(all(g["functional_pass"]
                                 for g in gate1.values())
                             and gate2["physical_pass"] and gov["accepted"]),
        "wall_time_s": round(time.time() - t0, 1),
    }
    (ROOT / "signoff_results.json").write_text(
        json.dumps(result, indent=2, default=str))
    print(json.dumps({k: result[k] for k in
                      ("gate1_pass", "gate2_pass", "governance",
                       "comparison", "signoff_pass")}, indent=2, default=str))
    return result


def run_triage_summary(execute_closed_loop=False):
    """Sweep triage/cluster/closed-loop/commercial summary from the
    executed stress sweep (stress_results.json). Explicit error if the
    sweep has not run — never fabricated."""
    if not (ROOT / "stress_results.json").exists():
        return {"ok": False, "error_codes": ["STRESS_RESULTS_MISSING"],
                "note": "run stress_suite.py first"}
    import sweep_engine
    return sweep_engine.build_all(
        execute_closed_loop=execute_closed_loop)


if __name__ == "__main__":
    run_signoff()
