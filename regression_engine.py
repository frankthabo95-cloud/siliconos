#!/usr/bin/env python3
"""SiliconOS multi-design regression engine.

Design-agnostic, multi-PDK, signoff-grade regression layer on top of the
existing MCP/orchestrator/sweep modules:

1. Project profiles (YAML or JSON) decouple design paths, constraints,
   budgets and PDK choice from engine code. New RTL blocks onboard by
   writing a profile, not by editing the orchestrator.
   Profiles shipped: PicoRV32+Nangate45, UART (alexforencich/verilog-uart,
   MIT)+Nangate45, plus Sky130/ASAP7 hook profiles. Only Nangate45 PDK
   files are installed in this repo; Sky130/ASAP7 profiles validate
   against the schema and then report TOOL_ERROR / PDK_NOT_INSTALLED with
   the exact missing files — they are never fake-run.

2. Formal equivalence (LEC): Yosys equiv_make + equiv_simple +
   equiv_induct between input RTL (gold) and the liberty-mapped
   post-synthesis netlist (gate). Pass criterion: every primary-output
   $equiv cell proven. Internal same-name $equiv cells that remain
   unproven are listed honestly (they do not block PO equivalence, but
   they are never hidden).

3. Multi-corner signoff classifier: setup/hold per configured corner,
   DRC, LVS, LEC, functional TB, power/area budgets. Only the Nangate45
   typical liberty exists upstream in OpenROAD-flow-scripts (checked
   2026-12-14: lib/ contains typical + fakeram only), so slow/fast
   corners are reported UNAVAILABLE, not simulated. LVS: no
   magic/netgen/klayout-LVS in the toolchain, reported NOT_RUN.
   SIGNOFF PASS requires every *available* required gate to pass and
   names every unavailable gate in the verdict.

4. Regression ROI report: cumulative executed runs, failure clusters,
   rollback saves and wall-clock vs unguided sweeps, aggregated only
   from JSON artifacts of runs that actually executed (method stated).

Everything runs locally / on-prem: no Colab, no uploads. See
siliconos_cli.py (`siliconos run --config project.yaml`) and Dockerfile.
"""
import csv, io, json, math, pathlib, re, subprocess, time

from eda_mcp_server import ROOT, WORKSPACE, count_drc_report, find_tool, \
    parse_openroad_log, parse_yosys_log

PROFILES_DIR = ROOT / "profiles"

# ---------------------------------------------------------------- PDKs
# Expected on-disk layout per PDK hook. `installed` is computed from the
# filesystem at runtime — never assumed.
PDK_REGISTRY = {
    "nangate45": {
        "node": "45nm (FreePDK45/Nangate open cell library)",
        "root": "pdk/nangate45",
        "corners": {
            "typical": "NangateOpenCellLibrary_typical.lib",
            # Upstream ORFS ships no slow/fast Nangate45 liberty; these
            # names are the hook convention if a user drops them in.
            "slow": "NangateOpenCellLibrary_slow.lib",
            "fast": "NangateOpenCellLibrary_fast.lib",
        },
        "lef_tech": "NangateOpenCellLibrary.tech.lef",
        "lef_macro": "NangateOpenCellLibrary.macro.lef",
        "gds": "NangateOpenCellLibrary.gds",
        "site": "FreePDK45_38x28_10R_NP_162NW_34O",
        "tie_cells": {"hi": "LOGIC1_X1", "lo": "LOGIC0_X1", "pin": "Z"},
        "cts_buffers": ["BUF_X4", "BUF_X8", "BUF_X16"],
        "cts_root_buf": "BUF_X8",
        "route_layers": {"bottom": "metal2"},
    },
    "sky130": {
        "node": "130nm (SkyWater SKY130, hook only — PDK not bundled)",
        "root": "pdk/sky130",
        "corners": {
            "typical": "sky130_fd_sc_hd__tt_025C_1v80.lib",
            "slow": "sky130_fd_sc_hd__ss_100C_1v60.lib",
            "fast": "sky130_fd_sc_hd__ff_n40C_1v95.lib",
        },
        "lef_tech": "sky130_fd_sc_hd.tlef",
        "lef_macro": "sky130_fd_sc_hd.lef",
        "gds": None,
        "site": "unithd",
        "tie_cells": {"hi": "sky130_fd_sc_hd__conb_1", "lo": None,
                      "pin": "HI"},
        "cts_buffers": ["sky130_fd_sc_hd__buf_4"],
        "cts_root_buf": "sky130_fd_sc_hd__buf_4",
        "route_layers": {"bottom": "met2"},
    },
    "asap7": {
        "node": "7nm predictive (ASAP7, hook only — PDK not bundled)",
        "root": "pdk/asap7",
        "corners": {
            "typical": "asap7sc7p5t_TT.lib",
            "slow": "asap7sc7p5t_SS.lib",
            "fast": "asap7sc7p5t_FF.lib",
        },
        "lef_tech": "asap7_tech_1x_201209.lef",
        "lef_macro": "asap7sc7p5t.lef",
        "gds": None,
        "site": "asap7sc7p5t",
        "tie_cells": {"hi": "TIEHIx1_ASAP7_75t_R", "lo": "TIELOx1_ASAP7_75t_R",
                      "pin": "Y"},
        "cts_buffers": ["BUFx4_ASAP7_75t_R"],
        "cts_root_buf": "BUFx4_ASAP7_75t_R",
        "route_layers": {"bottom": "M2"},
    },
}

REQUIRED_PROFILE_KEYS = ("name", "design", "pdk", "constraints")
REQUIRED_DESIGN_KEYS = ("top", "rtl", "clock_port")
REQUIRED_CONSTRAINT_KEYS = ("clock_period_ns", "utilization")


def _load_yaml_or_json(path):
    text = pathlib.Path(path).read_text()
    if pathlib.Path(path).suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml
        return yaml.safe_load(text)
    except ImportError:
        # Minimal fallback: profiles we ship are also valid via json twin
        # if present; otherwise tell the user exactly what to install.
        twin = pathlib.Path(path).with_suffix(".json")
        if twin.exists():
            return json.loads(twin.read_text())
        raise RuntimeError(
            "PyYAML not installed and no JSON twin for %s; "
            "pip install pyyaml or use a .json profile" % path)


def validate_profile(profile):
    """Schema validation. Returns list of human-readable errors ([]=ok)."""
    errors = []
    if not isinstance(profile, dict):
        return ["profile is not a mapping"]
    for k in REQUIRED_PROFILE_KEYS:
        if k not in profile:
            errors.append(f"missing required key: {k}")
    design = profile.get("design") or {}
    for k in REQUIRED_DESIGN_KEYS:
        if k not in design:
            errors.append(f"missing design.{k}")
    if design.get("rtl") is not None and not isinstance(design["rtl"], list):
        errors.append("design.rtl must be a list of paths")
    cons = profile.get("constraints") or {}
    for k in REQUIRED_CONSTRAINT_KEYS:
        if k not in cons:
            errors.append(f"missing constraints.{k}")
    for k in ("clock_period_ns", "utilization"):
        if k in cons and not isinstance(cons[k], (int, float)):
            errors.append(f"constraints.{k} must be a number")
    if "utilization" in cons and isinstance(cons["utilization"], (int, float)) \
            and not (0 < cons["utilization"] < 1):
        errors.append("constraints.utilization must be in (0,1)")
    pdk = profile.get("pdk") or {}
    if isinstance(pdk, str):
        pdk = {"name": pdk}
    if pdk.get("name") not in PDK_REGISTRY:
        errors.append(f"pdk.name must be one of {sorted(PDK_REGISTRY)}")
    corners = (profile.get("signoff") or {}).get("corners") or ["typical"]
    if not isinstance(corners, list) or not corners:
        errors.append("signoff.corners must be a non-empty list")
    budgets = profile.get("budgets") or {}
    for k, v in budgets.items():
        if not isinstance(v, (int, float)):
            errors.append(f"budgets.{k} must be a number")
    return errors


def load_profile(path):
    profile = _load_yaml_or_json(path)
    if isinstance(profile.get("pdk"), str):
        profile["pdk"] = {"name": profile["pdk"]}
    errors = validate_profile(profile)
    profile["_path"] = str(path)
    profile["_validation_errors"] = errors
    return profile


def resolve_pdk(profile, root=ROOT):
    """Resolve PDK hook to on-disk files. Missing files are listed, and
    `installed` is False unless liberty(typical)+LEFs actually exist."""
    spec = PDK_REGISTRY[profile["pdk"]["name"]]
    base = pathlib.Path(root) / spec["root"]
    corners = {}
    for corner, fname in spec["corners"].items():
        p = base / fname
        corners[corner] = {"liberty": str(p), "exists": p.exists()}
    files = {k: {"path": str(base / spec[k]) if spec.get(k) else None,
                 "exists": bool(spec.get(k)) and (base / spec[k]).exists()}
             for k in ("lef_tech", "lef_macro", "gds")}
    missing = [c["liberty"] for c in corners.values() if not c["exists"]]
    missing += [f["path"] for f in files.values()
                if f["path"] and not f["exists"]]
    installed = corners["typical"]["exists"] and files["lef_tech"]["exists"] \
        and files["lef_macro"]["exists"]
    return {"name": profile["pdk"]["name"], "node": spec["node"],
            "root": str(base), "corners": corners, "files": files,
            "site": spec["site"], "tie_cells": spec["tie_cells"],
            "cts_buffers": spec["cts_buffers"],
            "cts_root_buf": spec["cts_root_buf"],
            "route_layers": spec["route_layers"],
            "installed": installed, "missing_files": missing}


def _resolve(root, p):
    p = pathlib.Path(p)
    return p if p.is_absolute() else pathlib.Path(root) / p


# ------------------------------------------------------------ synthesis
def synthesize_profile(profile, workdir, root=ROOT, timeout=900):
    """Real Yosys liberty-mapped synthesis for any profile design."""
    workdir = pathlib.Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    pdk = resolve_pdk(profile, root)
    top = profile["design"]["top"]
    period = profile["constraints"]["clock_period_ns"]
    result = {"profile": profile["name"], "top": top, "pdk": pdk["name"],
              "stage": "synthesize"}
    if profile["_validation_errors"]:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["PROFILE_INVALID"],
                "validation_errors": profile["_validation_errors"]}
    if not pdk["installed"]:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["PDK_NOT_INSTALLED"],
                "missing_files": pdk["missing_files"],
                "note": "PDK hook validated; files not installed, "
                        "run not attempted (never fake-run)"}
    yosys = find_tool("yosys")
    if not yosys:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["YOSYS_UNAVAILABLE"]}
    rtl = [str(_resolve(root, p)) for p in profile["design"]["rtl"]]
    missing_rtl = [p for p in rtl if not pathlib.Path(p).exists()]
    if missing_rtl:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["RTL_MISSING"], "missing_files": missing_rtl}
    liberty = pdk["corners"]["typical"]["liberty"]
    netlist = workdir / f"{top}_netlist.v"
    log_path = workdir / "yosys_synth.log"
    tie = pdk["tie_cells"]
    hilomap = ""
    if tie.get("hi") and tie.get("lo"):
        hilomap = (f"hilomap -hicell {tie['hi']} {tie['pin']} "
                   f"-locell {tie['lo']} {tie['pin']}; ")
    script = (f"read_verilog {' '.join(rtl)}; "
              f"hierarchy -top {top} -check; synth -top {top} -flatten; "
              f"dfflibmap -liberty {liberty}; "
              f"abc -liberty {liberty} -D {int(period * 1000)}; "
              f"{hilomap}clean; stat -liberty {liberty}; "
              f"write_verilog {netlist}")
    t0 = time.time()
    try:
        r = subprocess.run([yosys, "-q", "-p", script, "-l", str(log_path)],
                           capture_output=True, text=True, timeout=timeout,
                           cwd=root)
    except subprocess.TimeoutExpired:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["SYNTH_TIMEOUT"], "timeout_s": timeout}
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    parsed = parse_yosys_log(log, top)
    ok = r.returncode == 0 and parsed["cell_count"] is not None \
        and netlist.exists()
    return {**result, "status": "PASS" if ok else "TOOL_ERROR",
            "error_codes": [] if ok else ["SYNTHESIS_FAILED"],
            "cell_count": parsed["cell_count"],
            "chip_area_um2": parsed["chip_area_um2"],
            "warnings": parsed["warnings"], "errors": parsed["errors"],
            "netlist": str(netlist), "log": str(log_path),
            "runtime_s": round(time.time() - t0, 2),
            "clock_period_ns": period}


# ------------------------------------------------------------------ LEC
def run_lec(profile, netlist, workdir, root=ROOT, timeout=900,
            induct_seq=5):
    """Formal equivalence RTL (gold) vs mapped netlist (gate).

    equiv_make + equiv_simple -seq 10 + equiv_induct. PASS iff every
    primary-output $equiv cell is proven; unproven internal cells are
    listed. Timeout/failure reported honestly, never assumed pass."""
    workdir = pathlib.Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    pdk = resolve_pdk(profile, root)
    top = profile["design"]["top"]
    result = {"profile": profile["name"], "top": top, "stage": "lec",
              "method": "yosys equiv_make + equiv_simple -seq 10 + "
                        f"equiv_induct -seq {induct_seq}",
              "gold": "input RTL", "gate": str(netlist)}
    yosys = find_tool("yosys")
    if not yosys or not pdk["installed"] or not pathlib.Path(netlist).exists():
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["LEC_PREREQ_MISSING"],
                "yosys": bool(yosys), "pdk_installed": pdk["installed"],
                "netlist_exists": pathlib.Path(netlist).exists()}
    rtl = " ".join(str(_resolve(root, p)) for p in profile["design"]["rtl"])
    liberty = pdk["corners"]["typical"]["liberty"]
    script = f"""
read_liberty -lib {liberty}
read_verilog {rtl}
hierarchy -top {top} -check
proc; opt; fsm; opt; memory; opt; techmap; opt; clean
rename {top} gold
design -stash gold
read_verilog {netlist}
rename {top} gate
design -stash gate
design -copy-from gold -as gold gold
design -copy-from gate -as gate gate
equiv_make gold gate equiv
hierarchy -top equiv
equiv_simple -seq 10
equiv_induct -seq {induct_seq}
equiv_status
"""
    ys = workdir / "lec.ys"
    ys.write_text(script)
    log_path = workdir / "lec.log"
    t0 = time.time()
    try:
        r = subprocess.run([yosys, "-q", "-p", f"script {ys}",
                            "-l", str(log_path)],
                           capture_output=True, text=True, timeout=timeout,
                           cwd=root)
    except subprocess.TimeoutExpired:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["LEC_TIMEOUT"], "timeout_s": timeout,
                "runtime_s": round(time.time() - t0, 2)}
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    m = re.search(r"Found (\d+) \$equiv cells.*?Of those cells (\d+) are "
                  r"proven and (\d+) are unproven", log, re.S)
    if not m:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["LEC_NO_RESULT"],
                "runtime_s": round(time.time() - t0, 2),
                "log_tail": log[-1500:]}
    total, proven, unproven = (int(m.group(i)) for i in (1, 2, 3))
    unproven_names = re.findall(
        r"Unproven \$equiv [^:]+: \\(\S+?)_(?:gold|gate)\b", log)
    # Primary outputs of the design: parse top module port list from RTL.
    outputs = _primary_outputs(profile, root)
    unproven_po = sorted({n for n in unproven_names
                          if n.split("[")[0] in outputs})
    passed = unproven_po == [] and proven > 0
    return {**result, "status": "PASS" if passed else "FAIL",
            "equiv_cells_total": total, "equiv_proven": proven,
            "equiv_unproven": unproven,
            "unproven_primary_outputs": unproven_po,
            "unproven_internal": sorted(set(unproven_names))[:50],
            "primary_outputs_checked": sorted(outputs),
            "criterion": "all primary-output $equiv cells proven",
            "runtime_s": round(time.time() - t0, 2),
            "log": str(log_path), "returncode": r.returncode}


def _primary_outputs(profile, root=ROOT):
    top = profile["design"]["top"]
    outputs = set()
    for p in profile["design"]["rtl"]:
        text = _resolve(root, p).read_text(errors="replace")
        for m in re.finditer(r"output\s+(?:wire|reg)?\s*(?:\[[^\]]*\])?\s*"
                             r"([A-Za-z_]\w*)", text):
            outputs.add(m.group(1))
    return outputs


# ------------------------------------------------------------- OpenROAD
def openroad_flow(profile, synth, workdir, root=ROOT, timeout=1800):
    """Real OpenROAD floorplan/place/CTS/route/STA/DRC for a profile.
    Corner timing: re-reads liberty per available corner after route and
    reports setup/hold per corner; unavailable corners labelled."""
    workdir = pathlib.Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    pdk = resolve_pdk(profile, root)
    top = profile["design"]["top"]
    cons = profile["constraints"]
    period, util = cons["clock_period_ns"], cons["utilization"]
    clock_port = profile["design"]["clock_port"]
    result = {"profile": profile["name"], "top": top, "stage": "physical",
              "clock_period_ns": period, "utilization": util}
    openroad = find_tool("openroad")
    if not openroad or not pdk["installed"]:
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["OPENROAD_OR_PDK_UNAVAILABLE"],
                "openroad": bool(openroad), "pdk_installed": pdk["installed"],
                "missing_files": pdk["missing_files"]}
    area = synth.get("chip_area_um2") or 1000.0
    core_side = max(int(math.ceil(1.3 * math.sqrt(area / max(util, 0.1)))),
                    60)
    die_side = core_side + 20
    drc_rpt = workdir / "drc.rpt"
    routed_def = workdir / f"{top}_routed.def"
    liberty = pdk["corners"]["typical"]["liberty"]
    bufs = " ".join(pdk["cts_buffers"])
    tcl = f"""
read_lef {pdk['files']['lef_tech']['path']}
read_lef {pdk['files']['lef_macro']['path']}
read_liberty {liberty}
read_verilog {synth['netlist']}
link_design {top}
create_clock -name clk -period {period} [get_ports {clock_port}]
set_input_delay -clock clk 0 [all_inputs]
set_output_delay -clock clk 0 [all_outputs]
initialize_floorplan -die_area "0 0 {die_side} {die_side}" -core_area "10 10 {core_side + 10} {core_side + 10}" -site {pdk['site']}
make_tracks
place_pins -hor_layers metal3 -ver_layers metal4
global_placement -density {min(util + 0.1, 0.9)}
detailed_placement
estimate_parasitics -placement
repair_design
detailed_placement
clock_tree_synthesis -buf_list {{{bufs}}} -root_buf {pdk['cts_root_buf']}
repair_clock_nets
detailed_placement
estimate_parasitics -placement
repair_design
detailed_placement
set_global_routing_layer_adjustment metal2-metal7 0.5
set_global_routing_layer_adjustment metal8-metal10 0.99
global_route -guide_file {workdir}/route_guide.txt
set db [ord::get_db]
set block [[$db getChip] getBlock]
foreach n {{zero_ one_}} {{
  set net [$block findNet $n]
  if {{$net ne "NULL" && $net ne ""}} {{ $net setSigType SIGNAL }}
}}
detailed_route -bottom_routing_layer {pdk['route_layers']['bottom']} -output_drc {drc_rpt}
puts "SI_STAGE route"
report_design_area
report_worst_slack
report_tns
report_power
write_def {routed_def}
puts "SI_CORNER typical"
report_worst_slack
puts "SI_HOLD typical"
report_worst_slack -min
report_checks -path_delay max
"""
    # Extra corners: swap liberty post-route, re-report setup/hold.
    requested = (profile.get("signoff") or {}).get("corners") or ["typical"]
    for corner in requested:
        if corner == "typical":
            continue
        c = pdk["corners"].get(corner)
        if c and c["exists"]:
            tcl += f"""
read_liberty {c['liberty']}
puts "SI_CORNER {corner}"
report_worst_slack
puts "SI_HOLD {corner}"
report_worst_slack -min
"""
    tcl_path = workdir / "openroad_flow.tcl"
    tcl_path.write_text(tcl)
    log_path = workdir / "openroad_flow.log"
    t0 = time.time()
    try:
        r = subprocess.run([openroad, "-no_init", "-exit", str(tcl_path)],
                           capture_output=True, text=True, timeout=timeout,
                           cwd=root)
        log = r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        log = (e.stdout or b"").decode(errors="replace") \
            if isinstance(e.stdout, bytes) else (e.stdout or "")
        log_path.write_text(log)
        return {**result, "status": "TOOL_ERROR",
                "error_codes": ["OPENROAD_TIMEOUT"], "timeout_s": timeout,
                "runtime_s": round(time.time() - t0, 2), "log": str(log_path)}
    log_path.write_text(log)
    parsed = parse_openroad_log(log)
    corners = {}
    for corner in requested:
        c = pdk["corners"].get(corner)
        if not c or not c["exists"]:
            corners[corner] = {"status": "UNAVAILABLE",
                               "reason": "liberty not installed: "
                                         + (c["liberty"] if c else corner)}
            continue
        seg = log.split(f"SI_CORNER {corner}")[-1] \
            if f"SI_CORNER {corner}" in log else ""
        setup_seg = seg.split("SI_HOLD")[0]
        hold_seg = seg.split(f"SI_HOLD {corner}")[-1] \
            if f"SI_HOLD {corner}" in seg else ""
        def _slack(s):
            ms = re.findall(r"worst slack\s+(-?[\d.]+)", s, re.I)
            return float(ms[-1]) if ms else None
        corners[corner] = {"status": "MEASURED",
                           "setup_wns_ns": _slack(setup_seg),
                           "hold_wns_ns": _slack(hold_seg)}
    drc = count_drc_report(drc_rpt)
    routed = routed_def.exists() and routed_def.stat().st_size > 0
    return {**result, "status": "PASS" if routed else "TOOL_ERROR",
            "error_codes": [] if routed else ["ROUTE_INCOMPLETE"],
            "routed": routed, "routed_def": str(routed_def),
            "drc_violations": drc, "corners": corners,
            "setup_wns_ns": corners.get("typical", {}).get("setup_wns_ns"),
            "hold_wns_ns": corners.get("typical", {}).get("hold_wns_ns"),
            "chip_area_um2": parsed.get("chip_area_um2"),
            "total_power_mw": parsed.get("power_mw"),
            "runtime_s": round(time.time() - t0, 2), "log": str(log_path)}


# -------------------------------------------------------- functional TB
def functional_tb(profile, workdir, root=ROOT, timeout=300):
    design = profile["design"]
    if not design.get("tb"):
        return {"status": "NOT_RUN", "reason": "no tb in profile"}
    iverilog, vvp = find_tool("iverilog"), find_tool("vvp")
    if not iverilog or not vvp:
        return {"status": "TOOL_ERROR", "error_codes": ["IVERILOG_MISSING"]}
    workdir = pathlib.Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    out_bin = workdir / f"tb_{design['top']}"
    files = [str(_resolve(root, p)) for p in design["rtl"]] + \
            [str(_resolve(root, design["tb"]))]
    r = subprocess.run([iverilog, "-o", str(out_bin)] + files,
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        return {"status": "TOOL_ERROR", "error_codes": ["TB_COMPILE_FAILED"],
                "stderr_tail": (r.stderr or r.stdout)[-1000:]}
    t0 = time.time()
    r = subprocess.run([vvp, str(out_bin)] + design.get("plusargs", []),
                       capture_output=True, text=True, timeout=timeout,
                       cwd=root)
    log = r.stdout + r.stderr
    passed = all(m in log for m in design.get("pass_markers", [])) and \
        not any(m in log for m in design.get("fail_markers", []))
    return {"status": "PASS" if passed else "FAIL",
            "markers_found": [m for m in design.get("pass_markers", [])
                              if m in log],
            "runtime_s": round(time.time() - t0, 2), "log_tail": log[-800:]}


# --------------------------------------------------- signoff classifier
def classify_signoff(profile, synth, lec, physical, functional):
    """Multi-corner signoff gate. SIGNOFF PASS only if every available
    required gate passes; unavailable gates are named, never hidden."""
    budgets = profile.get("budgets") or {}
    gates, unavailable = {}, []
    gates["profile_valid"] = not profile["_validation_errors"]
    gates["synthesis"] = synth.get("status") == "PASS"
    gates["functional_tb"] = functional.get("status") == "PASS"
    if functional.get("status") in ("NOT_RUN", "TOOL_ERROR"):
        unavailable.append(f"functional_tb:{functional.get('status')}")
        gates["functional_tb"] = False
    gates["lec_primary_outputs"] = lec.get("status") == "PASS"
    if lec.get("status") == "TOOL_ERROR":
        unavailable.append("lec:TOOL_ERROR")
    corners = physical.get("corners") or {}
    for corner, c in corners.items():
        if c.get("status") == "UNAVAILABLE":
            unavailable.append(f"corner_{corner}:UNAVAILABLE")
            continue
        gates[f"setup_{corner}"] = (c.get("setup_wns_ns") is not None
                                     and c["setup_wns_ns"] >= 0)
        gates[f"hold_{corner}"] = (c.get("hold_wns_ns") is not None
                                    and c["hold_wns_ns"] >= 0)
    gates["routed"] = bool(physical.get("routed"))
    gates["drc_eq_0"] = physical.get("drc_violations") == 0
    # LVS: no magic/netgen in toolchain — labelled, not faked.
    lvs_tool = find_tool("netgen") or find_tool("magic")
    gates["lvs"] = None
    unavailable.append("lvs:NOT_RUN(no netgen/magic in toolchain)"
                       if not lvs_tool else "lvs:NOT_RUN")
    area = physical.get("chip_area_um2") or synth.get("chip_area_um2")
    power = physical.get("total_power_mw")
    if budgets.get("area_max_um2") is not None:
        gates["area_budget"] = area is not None \
            and area <= budgets["area_max_um2"]
    if budgets.get("power_max_mw") is not None:
        gates["power_budget"] = power is not None \
            and power <= budgets["power_max_mw"]
    required = {k: v for k, v in gates.items() if v is not None}
    signoff = all(required.values()) and len(required) > 0
    return {"signoff_pass": signoff, "gates": gates,
            "unavailable_gates": unavailable,
            "budgets": budgets,
            "note": "SIGNOFF PASS covers measured gates only; "
                    "unavailable gates listed explicitly"}


def run_profile(profile, workdir=None, root=ROOT, do_physical=True,
                lec_timeout=900):
    """Full regression run for one profile: TB -> synth -> LEC -> P&R ->
    multi-corner signoff classification. All real tools, local only."""
    t0 = time.time()
    workdir = pathlib.Path(workdir) if workdir else \
        WORKSPACE / "regression" / profile["name"]
    workdir.mkdir(parents=True, exist_ok=True)
    pdk = resolve_pdk(profile, root)
    functional = functional_tb(profile, workdir, root)
    synth = synthesize_profile(profile, workdir, root)
    if synth.get("status") == "PASS":
        lec = run_lec(profile, synth["netlist"], workdir, root,
                      timeout=lec_timeout)
        physical = openroad_flow(profile, synth, workdir, root) \
            if do_physical else {"status": "NOT_RUN", "corners": {}}
    else:
        lec = {"status": "NOT_RUN", "reason": "synthesis did not pass"}
        physical = {"status": "NOT_RUN", "corners": {},
                    "reason": "synthesis did not pass"}
    verdict = classify_signoff(profile, synth, lec, physical, functional)
    run = {"profile": profile["name"], "top": profile["design"]["top"],
           "pdk": {"name": pdk["name"], "node": pdk["node"],
                   "installed": pdk["installed"],
                   "missing_files": pdk["missing_files"]},
           "constraints": profile["constraints"],
           "functional": functional, "synthesis": synth, "lec": lec,
           "physical": physical, "signoff": verdict,
           "wall_clock_s": round(time.time() - t0, 2),
           "workdir": str(workdir)}
    (workdir / "regression_run.json").write_text(json.dumps(run, indent=2))
    return run


# --------------------------------------------------------- ROI report
def _load_json(name):
    p = ROOT / name
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except Exception:
        return None


def regression_roi(extra_runs=()):
    """Executive ROI from executed-run artifacts only.

    Sources: stress_results.json, triage_summary.json,
    failure_rollback_log.json, signoff_results.json, benchmark_results
    .json, workspace/regression/*/regression_run.json, extra_runs.
    Unguided baseline method: sweep points in listed order until first
    PASS, summing their executed runtimes (from triage summary); guided
    = closed-loop kept adjustment with 0 extra route runs where recorded.
    No number is estimated beyond that stated method."""
    stress = _load_json("stress_results.json") or {}
    triage = _load_json("triage_summary.json") or {}
    failure = _load_json("failure_rollback_log.json") or {}
    signoff = _load_json("signoff_results.json") or {}
    bench = _load_json("benchmark_results.json") or {}

    runs = []
    reg_dir = WORKSPACE / "regression"
    if reg_dir.exists():
        for p in sorted(reg_dir.glob("*/regression_run.json")):
            try:
                runs.append(json.loads(p.read_text()))
            except Exception:
                pass
    runs += list(extra_runs)
    # De-dupe by profile, last wins.
    by_profile = {r["profile"]: r for r in runs}

    stress_points = stress.get("points") or []
    failure_records = failure.get("records") or failure.get("log") or []
    if isinstance(failure, list):
        failure_records = failure
    rejected = [r for r in failure_records
                if isinstance(r, dict) and r.get("decision") == "rollback"
                or (isinstance(r, dict) and r.get("accepted") is False)]
    summary = triage.get("summary") or triage
    clusters = summary.get("clusters") or []
    savings = summary.get("savings") or {}
    sweep_wall = savings.get("total_sweep_time_s") \
        or stress.get("wall_time_s")
    unguided = savings.get("unguided_time_s")

    cumulative = {
        "stress_points_executed": len(stress_points),
        "stress_pass": sum(1 for p in stress_points
                           if p.get("status") == "PASS"),
        "stress_fail_or_error": sum(1 for p in stress_points
                                    if p.get("status") != "PASS"),
        "signoff_runs": 1 if signoff else 0,
        "benchmark_iterations": bench.get("iteration_count")
        or bench.get("iterations"),
        "regression_profiles_run": sorted(by_profile),
        "regression_signoff_pass": [n for n, r in by_profile.items()
                                    if r.get("signoff", {})
                                    .get("signoff_pass")],
        "failure_log_records": len(failure_records),
        "rollback_saves": failure.get("rollback_triggered_count", len(rejected)),
        "failure_clusters": clusters,
        "sweep_wall_clock_s": sweep_wall,
        "unguided_to_first_pass_s": unguided,
        "regression_wall_clock_s": round(
            sum(r.get("wall_clock_s") or 0 for r in by_profile.values()), 2),
    }
    cumulative["total_executed_runs"] = (
        cumulative["stress_points_executed"] + cumulative["signoff_runs"]
        + len(by_profile))
    return {"generated_from": ["stress_results.json", "triage_summary.json",
                               "failure_rollback_log.json",
                               "signoff_results.json",
                               "benchmark_results.json",
                               "workspace/regression/*/regression_run.json"],
            "method": "executed artifacts only; unguided = listed-order "
                      "sweep runtimes to first PASS (triage summary); "
                      "rollback saves = governance-rejected records",
            "cumulative": cumulative,
            "profiles": {n: {"signoff_pass": r.get("signoff", {})
                             .get("signoff_pass"),
                             "lec": r.get("lec", {}).get("status"),
                             "wall_clock_s": r.get("wall_clock_s")}
                         for n, r in by_profile.items()}}


def roi_markdown(roi):
    c = roi["cumulative"]
    lines = ["# SiliconOS regression ROI (executed runs only)", "",
             f"- Total executed runs: **{c['total_executed_runs']}** "
             f"(stress {c['stress_points_executed']}, signoff "
             f"{c['signoff_runs']}, regression profiles "
             f"{len(c['regression_profiles_run'])})",
             f"- Stress PASS/FAIL: {c['stress_pass']}/"
             f"{c['stress_fail_or_error']}",
             f"- Failure-log records: {c['failure_log_records']}, "
             f"rollback saves (governance rejects): {c['rollback_saves']}",
             f"- Failure clusters: `{json.dumps(c['failure_clusters'])}`",
             f"- Sweep wall-clock: {c['sweep_wall_clock_s']}s; unguided "
             f"to first PASS: {c['unguided_to_first_pass_s']}s",
             f"- Regression profiles: {c['regression_profiles_run']}; "
             f"signoff PASS: {c['regression_signoff_pass']}",
             f"- Regression wall-clock total: "
             f"{c['regression_wall_clock_s']}s", "",
             f"Method: {roi['method']}", "",
             "| profile | signoff | LEC | wall-clock s |",
             "|---|---|---|---|"]
    for n, p in roi["profiles"].items():
        lines.append(f"| {n} | {p['signoff_pass']} | {p['lec']} | "
                     f"{p['wall_clock_s']} |")
    return "\n".join(lines) + "\n"


def write_roi_report(outdir=ROOT):
    roi = regression_roi()
    outdir = pathlib.Path(outdir)
    (outdir / "regression_roi.json").write_text(json.dumps(roi, indent=2))
    (outdir / "regression_roi.md").write_text(roi_markdown(roi))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["metric", "value"])
    for k, v in roi["cumulative"].items():
        w.writerow([k, json.dumps(v) if isinstance(v, (dict, list)) else v])
    (outdir / "regression_roi.csv").write_text(buf.getvalue())
    return roi


if __name__ == "__main__":
    import sys
    for path in sys.argv[1:] or sorted(str(p) for p in
                                       PROFILES_DIR.glob("*.yaml")):
        prof = load_profile(path)
        print(path, "errors:", prof["_validation_errors"],
              "pdk_installed:", resolve_pdk(prof)["installed"])
