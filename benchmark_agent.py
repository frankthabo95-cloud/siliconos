#!/usr/bin/env python3
"""Autonomous closed-loop EDA optimization benchmark — real runs only.

Design: PicoRV32 (designs/picorv32/picorv32.v) + Nangate45 PDK.
Loop: synthesize (real Yosys, liberty-mapped) -> read structured state ->
if WNS < 0, relax clock period / adjust utilization -> repeat until
WNS >= 0 or max iterations. Then attempt OpenROAD P&R stages; if OpenROAD
is unavailable they are reported FAIL/OPENROAD_UNAVAILABLE (DRC unknown,
never claimed 0).

Token comparison (same physical runs, two agent interfaces):
  Baseline raw-log mode : agent reads full Yosys log bytes each iteration.
  Structured MCP mode   : agent reads only the JSON state bytes.
Output: benchmark_results.json + terminal table. Real measured numbers only.

  python3 benchmark_agent.py [--max-iters 6] [--start-period 3.0]
"""
import argparse, json, pathlib, time

from eda_mcp_server import EDASession, ROOT


def run_benchmark(max_iters=6, start_period_ns=3.0, utilization=0.7):
    session = EDASession()
    period, util = start_period_ns, utilization
    iterations, baseline_bytes, structured_bytes = [], 0, 0
    t0 = time.time()
    for i in range(1, max_iters + 1):
        state = session.synthesize(clock_period_ns=period, utilization=util)
        d = state.model_dump()
        state_bytes = len(json.dumps(d).encode())
        baseline_bytes += state.raw_log_bytes
        structured_bytes += state_bytes
        iterations.append({
            "iteration": i, "clock_period_ns": period, "utilization": util,
            "cell_count": state.cell_count, "chip_area_um2": state.chip_area_um2,
            "worst_negative_slack_ns": state.worst_negative_slack_ns,
            "total_negative_slack_ns": state.total_negative_slack_ns,
            "critical_path_ns": state.detail.get("critical_path_ns_sta_lite"),
            "stage": "synthesize", "power_mw": state.power_mw,
            "wns_ns": state.worst_negative_slack_ns,
            "tns_ns": state.total_negative_slack_ns,
            "drc_violations": state.drc_violations,
            "status": state.status, "error_codes": state.error_codes,
            "raw_log_bytes": state.raw_log_bytes, "state_bytes": state_bytes,
            "token_count_raw": state.raw_log_bytes // 4,
            "token_count_structured": state_bytes // 4,
            "runtime_s": state.runtime_s,
            "wall_clock_runtime_s": state.runtime_s})
        print(f"iter {i}: period={period:.2f}ns util={util:.2f} "
              f"cells={state.cell_count} area={state.chip_area_um2}um2 "
              f"WNS={state.worst_negative_slack_ns}ns status={state.status}")
        if state.status == "PASS":
            session.save_checkpoint("timing-closed")
            break
        # closed-loop policy: relax clock toward critical path, ease utilization
        crit = state.detail.get("critical_path_ns_sta_lite") or period * 1.25
        period = round(max(period * 1.25, crit * 1.02), 3)
        util = round(max(util - 0.05, 0.4), 2)

    # Real OpenROAD physical loop: floorplan/place/CTS/route/timing.
    # If post-route WNS < 0, relax clock by the violation and rerun the
    # full physical flow until timing closes (or max physical iterations).
    final_period = iterations[-1]["clock_period_ns"] if iterations else start_period_ns
    openroad, physical_iterations = {}, []
    for p_i in range(1, 5):
        stages = {}
        for stage in ("floorplan", "place", "route", "timing"):
            st = getattr(session, stage)(clock_period_ns=final_period,
                                         utilization=util)
            stages[stage] = st
            openroad[stage] = {
                "status": st.status, "error_codes": st.error_codes,
                "drc_violations": st.drc_violations,
                "worst_negative_slack_ns": st.worst_negative_slack_ns,
                "total_negative_slack_ns": st.total_negative_slack_ns,
                "chip_area_um2": st.chip_area_um2,
                "power_mw": st.power_mw,
                "wns_ns": st.worst_negative_slack_ns,
                "tns_ns": st.total_negative_slack_ns,
                "cell_count": st.cell_count,
                "stderr_tail": st.detail.get("stderr_tail", ""),
                "runtime_s": st.runtime_s}
            print(f"openroad {stage}: {st.status} {st.error_codes} "
                  f"WNS={st.worst_negative_slack_ns} "
                  f"TNS={st.total_negative_slack_ns} drc={st.drc_violations}")
        t_st = stages["timing"]
        # token accounting: baseline reads full OpenROAD log once per
        # physical iteration; structured agent reads 4 JSON states
        baseline_bytes += t_st.raw_log_bytes
        structured_bytes += sum(len(json.dumps(stages[s].model_dump()).encode())
                                for s in stages)
        # PPA+DRC governance: bounds relative to synthesized area;
        # reject + rollback if DRC/area/power regress unchecked
        synth_area = iterations[-1]["chip_area_um2"] if iterations else None
        gov = session.evaluate_candidate(
            t_st, "timing-closed",
            area_max_um2=(synth_area * 1.6 if synth_area else None),
            power_max_mw=1000.0, drc_max=0) \
            if t_st.drc_violations is not None else \
            {"accepted": t_st.status == "PASS", "violations": []}
        physical_iterations.append({
            "iteration": p_i, "stage": "timing",
            "clock_period_ns": final_period,
            "utilization": util, "status": t_st.status,
            "cell_count": t_st.cell_count, "power_mw": t_st.power_mw,
            "wns_ns": t_st.worst_negative_slack_ns,
            "tns_ns": t_st.total_negative_slack_ns,
            "governance": {"accepted": gov["accepted"],
                           "violations": gov["violations"]},
            "token_count_raw": t_st.raw_log_bytes // 4,
            "token_count_structured": sum(
                len(json.dumps(stages[s].model_dump()).encode())
                for s in stages) // 4,
            "wall_clock_runtime_s": t_st.runtime_s,
            "worst_negative_slack_ns": t_st.worst_negative_slack_ns,
            "total_negative_slack_ns": t_st.total_negative_slack_ns,
            "drc_violations": t_st.drc_violations,
            "chip_area_um2": t_st.chip_area_um2,
            "error_codes": t_st.error_codes, "runtime_s": t_st.runtime_s})
        if t_st.status == "PASS":
            session.save_checkpoint("physical-timing-closed")
            break
        if "OPENROAD_UNAVAILABLE" in t_st.error_codes or \
                t_st.worst_negative_slack_ns is None:
            break
        # relax clock past the violation, re-synthesize at new target
        final_period = round(final_period - t_st.worst_negative_slack_ns + 0.25, 3)
        print(f"physical timing violated; relaxing clock to {final_period}ns")
        session.synthesize(clock_period_ns=final_period, utilization=util)

    timing_closed = bool(iterations and iterations[-1]["status"] == "PASS")
    reduction = round(100 * (1 - structured_bytes / baseline_bytes), 2) \
        if baseline_bytes else None
    results = {
        "design": "picorv32", "pdk": "nangate45 (real liberty/LEF)",
        "timing_method": "synthesis loop: liberty STA-lite; physical loop: real OpenROAD post-route STA (WNS/TNS) + TritonRoute DRC",
        "iterations": iterations,
        "iteration_count": len(iterations),
        "timing_closed_wns_ge_0": timing_closed,
        "final_clock_period_ns": final_period,
        "openroad": openroad,
        "physical_iterations": physical_iterations,
        "physical_timing_closed": bool(physical_iterations and physical_iterations[-1]["status"] == "PASS"),
        "openroad_available": any(v["error_codes"] != ["OPENROAD_UNAVAILABLE"]
                                  for v in openroad.values()),
        "drc_violations": openroad.get("route", {}).get("drc_violations"),
        "modes_side_by_side": {
            "raw_log_loop": {
                "iterations": len(iterations) + len(physical_iterations),
                "token_count": baseline_bytes // 4,
                "timing_closed": timing_closed},
            "structured_mcp_loop": {
                "iterations": len(iterations) + len(physical_iterations),
                "token_count": structured_bytes // 4,
                "timing_closed": timing_closed},
            "note": "same physical runs, two agent interfaces; per-iteration "
                    "token counts in iterations[]/physical_iterations[]"},
        "tokens": {
            "baseline_raw_log_bytes": baseline_bytes,
            "baseline_tokens_est": baseline_bytes // 4,
            "structured_mcp_bytes": structured_bytes,
            "structured_tokens_est": structured_bytes // 4,
            "token_reduction_pct": reduction,
            "reduction_x": round(baseline_bytes / structured_bytes, 1)
                           if structured_bytes else None,
            "methodology": "same runs; baseline agent reads full Yosys+OpenROAD logs, structured agent reads JSON state only"},
        "wall_time_s": round(time.time() - t0, 1),
    }
    out = ROOT / "benchmark_results.json"
    out.write_text(json.dumps(results, indent=2))
    print("\n=== BENCHMARK ===")
    print(f"{'mode':<22}{'tokens(est)':>14}{'iterations':>12}{'timing':>10}")
    print(f"{'baseline raw-log':<22}{results['tokens']['baseline_tokens_est']:>14}"
          f"{len(iterations):>12}{'PASS' if timing_closed else 'FAIL':>10}")
    print(f"{'structured MCP':<22}{results['tokens']['structured_tokens_est']:>14}"
          f"{len(iterations):>12}{'PASS' if timing_closed else 'FAIL':>10}")
    print(f"token reduction: {reduction}% ({results['tokens']['reduction_x']}x) | "
          f"final period {final_period}ns | OpenROAD available: "
          f"{results['openroad_available']} | DRC: {results['drc_violations']}")
    print("Wrote", out)
    return results


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-iters", type=int, default=6)
    ap.add_argument("--start-period", type=float, default=3.0)
    ap.add_argument("--utilization", type=float, default=0.7)
    a = ap.parse_args()
    run_benchmark(a.max_iters, a.start_period, a.utilization)
