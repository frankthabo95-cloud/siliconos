#!/usr/bin/env python3
"""Silicon Intelligence — deterministic EDA MCP server.

Wraps real Yosys synthesis (Nangate45 liberty-mapped) and, when installed,
OpenROAD floorplan/place/route/timing. Every tool returns the same strict
Pydantic JSON state so AI agents never parse raw EDA logs:

  {stage, cell_count, chip_area_um2, worst_negative_slack_ns,
   total_negative_slack_ns, drc_violations, status PASS/FAIL, error_codes[]}

Timing slack: liberty-based STA-lite over the real synthesized netlist
(cell delays averaged from Nangate45 liberty timing tables, longest path
between sequential elements / IO). Labelled estimate — not signoff STA.
If OpenROAD is unavailable, P&R stages return FAIL + OPENROAD_UNAVAILABLE.
Nothing is simulated or faked.

Run as MCP server:
  python3 eda_mcp_server.py            # FastMCP if installed, else JSON-RPC stdio
Import as library:
  from eda_mcp_server import EDASession
"""
import json, pathlib, re, shutil, subprocess, sys, time
from typing import Optional

try:
    from pydantic import BaseModel, Field
    HAS_PYDANTIC = True
except ImportError:  # minimal shim so the server still runs without pydantic
    HAS_PYDANTIC = False
    class BaseModel:  # type: ignore
        def __init__(self, **kw):
            for k, v in vars(type(self)).items():
                if not k.startswith("_") and not callable(v):
                    setattr(self, k, list(v) if isinstance(v, list) else
                            dict(v) if isinstance(v, dict) else v)
            for k, v in kw.items():
                setattr(self, k, v)
        def model_dump(self):
            return dict(self.__dict__)
    def Field(default=None, **kw):  # type: ignore
        if "default_factory" in kw:
            return kw["default_factory"]()
        return default

ROOT = pathlib.Path(__file__).parent
LIBERTY = ROOT / "pdk/nangate45/NangateOpenCellLibrary_typical.lib"
LEF_TECH = ROOT / "pdk/nangate45/NangateOpenCellLibrary.tech.lef"
LEF_MACRO = ROOT / "pdk/nangate45/NangateOpenCellLibrary.macro.lef"
WORKSPACE = ROOT / "workspace"
CHECKPOINTS = WORKSPACE / "checkpoints"


def find_tool(name):
    """PATH first, then project-local micromamba env (.tools/eda-env/bin).

    OpenROAD is not in Ubuntu apt; setup_eda.sh installs it via micromamba
    (litex-hub/conda-forge) into .tools/eda-env. Auto-discovery means the
    server works on Colab/local without manual PATH juggling."""
    found = shutil.which(name)
    if found:
        return found
    for cand in (ROOT / ".tools/eda-env/bin" / name,
                 pathlib.Path.home() / ".local/share/mamba/envs/eda/bin" / name):
        if cand.exists():
            return str(cand)
    return None


class EDAState(BaseModel):
    stage: str = "init"
    cell_count: Optional[int] = None
    chip_area_um2: Optional[float] = None
    worst_negative_slack_ns: Optional[float] = None
    total_negative_slack_ns: Optional[float] = None
    drc_violations: Optional[int] = None
    power_mw: Optional[float] = None
    total_power_mw: Optional[float] = None
    setup_wns_ns: Optional[float] = None
    setup_tns_ns: Optional[float] = None
    hold_wns_ns: Optional[float] = None
    congestion_overflow: Optional[float] = None
    functional_pass: Optional[bool] = None
    gds_generated: bool = False
    status: str = "FAIL"               # PASS | FAIL
    error_codes: list = Field(default_factory=list)
    design: str = ""
    top: str = ""
    clock_period_ns: Optional[float] = None
    utilization: Optional[float] = None
    raw_log_bytes: int = 0
    runtime_s: float = 0.0
    detail: dict = Field(default_factory=dict)


# --------------------------------------------------------------- parsers
def parse_yosys_log(text, top="picorv32"):
    blocks = re.findall(r"=== " + re.escape(top) + r" ===(.*?)(?=\n\d+\. |\Z)",
                        text, re.S)
    block = blocks[-1] if blocks else text
    def grab(pat, cast=int):
        m = re.search(pat, block)
        return cast(m.group(1)) if m else None
    area = re.search(r"Chip area for module[^:]*:\s*([\d.]+)", text)
    return {"cell_count": grab(r"Number of cells:\s+(\d+)"),
            "chip_area_um2": float(area.group(1)) if area else None,
            "wires": grab(r"Number of wires:\s+(\d+)"),
            "warnings": len(re.findall(r"^Warning:", text, re.M)),
            "errors": len(re.findall(r"^ERROR:", text, re.M))}


def parse_openroad_log(text):
    """Parse OpenROAD/OpenSTA-style report text into state fields.

    Handles real OpenROAD output, e.g.:
      Design area 16669 u^2 42% utilization.
      worst slack -1.45
      tns -56.32
    Last occurrence wins (final stage report)."""
    def grab_last(pat, cast=float):
        ms = re.findall(pat, text, re.I)
        return cast(ms[-1]) if ms else None
    setup_text = text.split("SI_HOLD")[0]
    _ms = re.findall(r"worst slack\s+(-?[\d.]+)", setup_text, re.I)
    wns = float(_ms[-1]) if _ms else None
    if wns is None:
        wns = grab_last(r"\bwns\s+(-?[\d.]+)")
    tns = grab_last(r"total negative slack\s+(-?[\d.]+)")
    if tns is None:
        tns = grab_last(r"\btns\s+(-?[\d.]+)")
    drc = grab_last(r"(?:drc violations?|violations? found)[:\s]+(\d+)", int)
    area = grab_last(r"design area\s+([\d.]+)\s*u\^2")
    if area is None:
        area = grab_last(r"(?:design area|chip area)[^\d]*([\d.]+)\s*um")
    util = grab_last(r"design area\s+[\d.]+\s*u\^2\s+([\d.]+)%\s*utilization")
    power_mw = grab_last(r"total power[^\d]*([\d.eE+-]+)\s*mW")
    if power_mw is None:
        # OpenSTA report_power table: "Total  <internal> <switching> <leakage> <total> ..."
        m = re.findall(r"^Total\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)",
                       text, re.M)
        if m:
            power_mw = float(m[-1][3]) * 1000.0  # liberty power unit W -> mW
    hold = grab_last(r"hold slack\s+(-?[\d.]+)")
    return {"worst_negative_slack_ns": wns, "total_negative_slack_ns": tns,
            "hold_wns_ns": hold,
            "drc_violations": drc, "chip_area_um2": area,
            "utilization_pct": util, "power_mw": power_mw}


def count_drc_report(path):
    """Count violations in a TritonRoute detailed_route -output_drc file.
    Format: one block per violation starting with 'violation type:'.
    Empty/missing-content file written by a clean route => 0 only if the
    file exists (route actually ran); None if file absent."""
    path = pathlib.Path(path)
    if not path.exists():
        return None
    text = path.read_text(errors="replace")
    n = len(re.findall(r"violation type:", text, re.I))
    if n == 0 and text.strip():
        # fallback: count violation headers some versions emit
        n = len(re.findall(r"^\s*Violation\b", text, re.M))
    return n


_liberty_cache = {}

def liberty_cell_data(path=LIBERTY):
    """cell -> (area_um2, avg_delay_ns) from real liberty timing tables."""
    path = pathlib.Path(path)
    if str(path) in _liberty_cache:
        return _liberty_cache[str(path)]
    text = path.read_text(errors="replace")
    cells = {}
    for m in re.finditer(r"\n\s*cell\s*\(\s*([A-Za-z0-9_]+)\s*\)\s*\{", text):
        name, start = m.group(1), m.end()
        nxt = text.find("\n  cell (", start)
        body = text[start:nxt if nxt != -1 else len(text)]
        area_m = re.search(r"area\s*:\s*([\d.]+)", body)
        delays = []
        for tbl in re.finditer(r"(?:cell_rise|cell_fall)\s*\([^)]*\)\s*\{(.*?)\}",
                               body, re.S):
            vals = [float(v) for v in
                    re.findall(r"values\s*\(([^)]*)\)", tbl.group(1))
                    for v in re.findall(r"[\d.]+", v)]
            if vals:
                delays.append(sum(vals) / len(vals))
        cells[name] = (float(area_m.group(1)) if area_m else 0.0,
                       sum(delays) / len(delays) if delays else 0.05)
    _liberty_cache[str(path)] = cells
    return cells


def sta_lite(netlist_text, liberty=LIBERTY):
    """Longest-path delay estimate (ns) through a mapped gate netlist.
    Sequential cells are path endpoints; combinational delay accumulates
    per-cell average liberty delay. Returns (critical_path_ns, endpoints)."""
    cells = liberty_cell_data(liberty)
    # instances: CELLTYPE inst (.PIN(net), ...);
    inst_re = re.compile(r"^\s*([A-Z][A-Za-z0-9_]*)\s+\\\S+|^\s*([A-Z][A-Za-z0-9_]*)\s+\w+\s*\(",
                         re.M)
    # simpler: split statements
    drivers = {}   # net -> (cell_type, [input nets])
    seq_outputs = set()
    for stmt in netlist_text.split(";"):
        m = re.match(r"\s*([A-Z][A-Za-z0-9_]*)\s+(?:\\\S+|\w+)\s*\((.*)\)\s*$",
                     stmt, re.S)
        if not m or m.group(1) not in cells:
            continue
        ctype, conns = m.group(1), m.group(2)
        pins = re.findall(r"\.(\w+)\s*\(\s*([^)]*?)\s*\)", conns)
        outs = [n.strip() for p, n in pins if p in ("ZN", "Z", "Q", "QN", "CO", "S")]
        ins = [n.strip() for p, n in pins if p not in ("ZN", "Z", "Q", "QN", "CO", "S")]
        for o in outs:
            drivers[o] = (ctype, ins)
            if "DFF" in ctype or "SDFF" in ctype:
                seq_outputs.add(o)
    # longest path ending at any net, sources = seq outputs / primary inputs (0)
    memo, visiting = {}, set()
    def delay_of(net):
        if net in seq_outputs or net not in drivers:
            return 0.0
        if net in memo:
            return memo[net]
        if net in visiting:
            return 0.0
        visiting.add(net)
        ctype, ins = drivers[net]
        d = cells[ctype][1] + max([delay_of(i) for i in ins] or [0.0])
        visiting.discard(net)
        memo[net] = d
        return d
    sys.setrecursionlimit(100000)
    endpoints = [n for n in drivers if n not in seq_outputs]
    crit = max([delay_of(n) for n in endpoints] or [0.0])
    return round(crit, 4), len(endpoints)


# --------------------------------------------------------------- session
class EDASession:
    def __init__(self, design_path=None, top="picorv32"):
        self.design_path = pathlib.Path(design_path) if design_path else \
            ROOT / "designs/picorv32/picorv32.v"
        self.top = top
        self.state = EDAState(design=self.design_path.name, top=top)
        WORKSPACE.mkdir(exist_ok=True)
        CHECKPOINTS.mkdir(parents=True, exist_ok=True)

    def _run(self, cmd, timeout=600):
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, cwd=ROOT)
        return r, round(time.time() - t0, 2)

    def synthesize(self, clock_period_ns=10.0, utilization=0.7):
        """Real Yosys liberty-mapped synthesis + STA-lite slack."""
        st = EDAState(stage="synthesize", design=self.design_path.name,
                      top=self.top, clock_period_ns=clock_period_ns,
                      utilization=utilization)
        yosys = find_tool("yosys")
        if not yosys:
            st.error_codes = ["YOSYS_UNAVAILABLE"]
            self.state = st
            return st
        if not LIBERTY.exists():
            st.error_codes = ["PDK_LIBERTY_MISSING"]
            self.state = st
            return st
        netlist = WORKSPACE / "synth_netlist.v"
        log_path = WORKSPACE / "yosys_synth.log"
        delay_ps = int(clock_period_ns * 1000)
        script = (f"read_verilog {self.design_path}; "
                  f"hierarchy -top {self.top} -check; synth -top {self.top} -flatten; "
                  f"dfflibmap -liberty {LIBERTY}; "
                  f"abc -liberty {LIBERTY} -D {delay_ps}; "
                  # tie cells so constants are real LOGIC0/1 instances,
                  # routable by TritonRoute (no bare zero_/one_ nets)
                  f"hilomap -hicell LOGIC1_X1 Z -locell LOGIC0_X1 Z; clean; "
                  f"stat -liberty {LIBERTY}; write_verilog {netlist}")
        r, secs = self._run([yosys, "-q", "-p", script, "-l", str(log_path)])
        log = log_path.read_text(errors="replace") if log_path.exists() else ""
        parsed = parse_yosys_log(log, self.top)
        st.cell_count = parsed["cell_count"]
        st.chip_area_um2 = parsed["chip_area_um2"]
        st.raw_log_bytes = len(log.encode())
        st.runtime_s = secs
        st.detail = {"warnings": parsed["warnings"], "errors": parsed["errors"],
                     "netlist": str(netlist)}
        if r.returncode != 0 or st.cell_count is None:
            st.error_codes = ["SYNTHESIS_FAILED"]
            self.state = st
            return st
        crit_ns, endpoints = sta_lite(netlist.read_text(errors="replace"))
        wns = round(clock_period_ns - crit_ns, 4)
        st.worst_negative_slack_ns = wns
        st.total_negative_slack_ns = round(min(wns, 0.0), 4)
        st.detail["critical_path_ns_sta_lite"] = crit_ns
        st.detail["timing_endpoints"] = endpoints
        st.detail["timing_method"] = "liberty STA-lite estimate (not signoff STA)"
        st.status = "PASS" if wns >= 0 else "FAIL"
        if wns < 0:
            st.error_codes = ["TIMING_VIOLATION"]
        self.state = st
        return st

    # ---------------------------------------------- real OpenROAD flow
    def _openroad_tcl(self, clock_period_ns, utilization):
        """Full real physical flow Tcl with SI_STAGE markers per stage.

        floorplan -> place_pins -> global/detailed placement -> CTS ->
        global route -> detailed route (DRC report) -> timing reports.
        Die/core sized from synthesized cell area and target utilization."""
        import math
        area = self.state.chip_area_um2 or 17000.0
        # 1.3x headroom over target utilization for CTS buffers + routing
        core_side = int(math.ceil(1.3 * math.sqrt(area / max(utilization, 0.1))))
        core_side = max(core_side, 80)
        die_side = core_side + 20
        netlist = WORKSPACE / "synth_netlist.v"
        return f"""
read_lef {LEF_TECH}
read_lef {LEF_MACRO}
read_liberty {LIBERTY}
read_verilog {netlist}
link_design {self.top}
create_clock -name clk -period {clock_period_ns} [get_ports clk]
set_input_delay -clock clk 0 [all_inputs]
set_output_delay -clock clk 0 [all_outputs]
initialize_floorplan -die_area "0 0 {die_side} {die_side}" -core_area "10 10 {10+core_side} {10+core_side}" -site FreePDK45_38x28_10R_NP_162NW_34O
make_tracks
place_pins -hor_layers metal3 -ver_layers metal4
puts "SI_STAGE floorplan"
report_design_area
report_worst_slack
report_tns
global_placement -density {min(utilization + 0.1, 0.9)}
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
global_route -guide_file {WORKSPACE}/route_guide.txt
set db [ord::get_db]
set block [[$db getChip] getBlock]
foreach n {{zero_ one_}} {{
  set net [$block findNet $n]
  if {{$net ne "NULL" && $net ne ""}} {{ $net setSigType SIGNAL }}
}}
detailed_route -bottom_routing_layer metal2 -output_drc {WORKSPACE}/drc.rpt
puts "SI_STAGE route"
report_design_area
report_worst_slack
report_tns
report_power
write_def {WORKSPACE}/picorv32_routed.def
check_antennas -report_file {WORKSPACE}/antenna.rpt
puts "SI_STAGE timing"
report_design_area
report_worst_slack
report_tns
report_power
puts "SI_HOLD"
report_worst_slack -min
report_clock_skew
report_checks -path_delay max
"""

    def _run_openroad_flow(self, clock_period_ns, utilization):
        """Run the full OpenROAD flow once per (period, utilization) and
        cache per-stage parsed states. Returns dict stage->EDAState."""
        key = (round(clock_period_ns, 4), round(utilization, 4))
        if getattr(self, "_or_cache_key", None) == key and \
                getattr(self, "_or_cache", None):
            return self._or_cache
        openroad = find_tool("openroad")
        base = dict(design=self.design_path.name, top=self.top,
                    clock_period_ns=clock_period_ns, utilization=utilization,
                    cell_count=self.state.cell_count,
                    chip_area_um2=self.state.chip_area_um2)
        if not openroad:
            stages = {}
            for stage in ("floorplan", "place", "route", "timing"):
                st = EDAState(stage=stage, **base)
                st.error_codes = ["OPENROAD_UNAVAILABLE"]
                st.detail = {"note": "OpenROAD not installed; stage not run, "
                                     "not simulated. Run setup_eda.sh "
                                     "(micromamba litex-hub)."}
                stages[stage] = st
            self._or_cache, self._or_cache_key = stages, key
            return stages
        if not (WORKSPACE / "synth_netlist.v").exists() or \
                self.state.cell_count is None:
            self.synthesize(clock_period_ns, utilization)
            base["cell_count"] = self.state.cell_count
            base["chip_area_um2"] = self.state.chip_area_um2
        for f in ("drc.rpt", "picorv32_routed.def"):
            (WORKSPACE / f).unlink(missing_ok=True)
        script_path = WORKSPACE / "openroad_flow.tcl"
        script_path.write_text(self._openroad_tcl(clock_period_ns, utilization))
        r, secs = self._run([openroad, "-no_init", "-exit", str(script_path)],
                            timeout=1800)
        log = r.stdout + r.stderr
        (WORKSPACE / "openroad_flow.log").write_text(log)
        drc = count_drc_report(WORKSPACE / "drc.rpt")
        # split log by SI_STAGE markers; parse each stage segment
        segments, current = {}, None
        for line in log.splitlines():
            m = re.match(r"SI_STAGE (\w+)", line)
            if m:
                current = m.group(1)
                segments[current] = []
            elif current:
                segments[current].append(line)
        stages = {}
        for stage in ("floorplan", "place", "route", "timing"):
            st = EDAState(stage=stage, **base)
            seg = "\n".join(segments.get(stage, []))
            # timing segment = final reports; route segment has DRC context
            parsed = parse_openroad_log(seg) if seg else {}
            for k in ("worst_negative_slack_ns", "total_negative_slack_ns",
                      "chip_area_um2", "power_mw"):
                if parsed.get(k) is not None:
                    setattr(st, k, parsed[k])
            st.raw_log_bytes = len(log.encode())
            st.runtime_s = secs
            if r.returncode != 0:
                st.detail = {}
            st.detail = {"openroad": openroad,
                         "stderr_tail": (r.stderr or log)[-2000:] if r.returncode != 0 else "",
                         "utilization_pct": parsed.get("utilization_pct"),
                         "log": str(WORKSPACE / "openroad_flow.log"),
                         "def": str(WORKSPACE / "picorv32_routed.def")}
            if stage in ("route", "timing"):
                st.drc_violations = drc
            st.total_power_mw = st.power_mw
            st.setup_wns_ns = st.worst_negative_slack_ns
            st.setup_tns_ns = st.total_negative_slack_ns
            if parsed.get("hold_wns_ns") is not None:
                st.hold_wns_ns = parsed["hold_wns_ns"]
            if stage == "timing":
                # hold slack reported after SI_HOLD marker in timing segment
                hm = re.search(r"SI_HOLD\s*\nworst slack\s+(-?[\d.]+)", log)
                if hm:
                    st.hold_wns_ns = float(hm.group(1))
                ov = re.findall(r"Total overflow:\s*([\d.]+)", log)
                if ov:
                    st.congestion_overflow = float(ov[-1])
            reached = stage in segments
            timing_ok = (st.worst_negative_slack_ns is not None and
                         st.worst_negative_slack_ns >= 0)
            drc_ok = (drc == 0) if stage in ("route", "timing") else True
            flow_ok = (r.returncode == 0) if stage in ("route", "timing") else True
            if reached and flow_ok and drc_ok and \
                    (timing_ok or stage == "floorplan"):
                st.status = "PASS"
            else:
                st.status = "FAIL"
                if not reached:
                    st.error_codes = ["OPENROAD_FLOW_FAILED"]
                elif not drc_ok:
                    st.error_codes = ["DRC_VIOLATIONS"]
                elif not timing_ok:
                    st.error_codes = ["TIMING_VIOLATION"]
                else:
                    st.error_codes = ["OPENROAD_STAGE_FAILED"]
            stages[stage] = st
        self._or_cache, self._or_cache_key = stages, key
        return stages

    def _openroad_stage(self, stage, clock_period_ns=10.0, utilization=0.7):
        stages = self._run_openroad_flow(clock_period_ns, utilization)
        st = stages[stage]
        self.state = st
        return st

    def floorplan(self, clock_period_ns=10.0, utilization=0.7):
        return self._openroad_stage("floorplan", clock_period_ns, utilization)

    def place(self, clock_period_ns=10.0, utilization=0.7):
        return self._openroad_stage("place", clock_period_ns, utilization)

    def route(self, clock_period_ns=10.0, utilization=0.7):
        return self._openroad_stage("route", clock_period_ns, utilization)

    def timing(self, clock_period_ns=10.0, utilization=0.7):
        return self._openroad_stage("timing", clock_period_ns, utilization)

    def gds_export(self, out_path=None):
        """DEF -> GDS via KLayout merging Nangate45 cell GDS.

        Returns state dict; gds_generated True only if a non-empty .gds
        was actually written. Explicit error codes otherwise."""
        out = pathlib.Path(out_path) if out_path else ROOT / "final_layout.gds"
        def_path = WORKSPACE / "picorv32_routed.def"
        st = EDAState(stage="gds_export", design=self.design_path.name,
                      top=self.top, cell_count=self.state.cell_count,
                      chip_area_um2=self.state.chip_area_um2,
                      worst_negative_slack_ns=self.state.worst_negative_slack_ns,
                      setup_wns_ns=self.state.setup_wns_ns,
                      hold_wns_ns=self.state.hold_wns_ns,
                      drc_violations=self.state.drc_violations,
                      power_mw=self.state.power_mw,
                      total_power_mw=self.state.total_power_mw)
        if not def_path.exists():
            st.error_codes = ["DEF_MISSING_RUN_ROUTE_FIRST"]
            return st
        try:
            import klayout.db as db
        except ImportError:
            st.error_codes = ["KLAYOUT_UNAVAILABLE"]
            st.detail = {"note": "pip install klayout"}
            return st
        try:
            layout = db.Layout()
            opts = db.LoadLayoutOptions()
            # LEF/DEF reader: technology + macro LEF, then DEF, then merge cell GDS
            layout.read(str(LEF_TECH), opts)
            layout.read(str(LEF_MACRO), opts)
            layout.read(str(def_path), opts)
            cell_gds = ROOT / "pdk/nangate45/NangateOpenCellLibrary.gds"
            if cell_gds.exists():
                layout.read(str(cell_gds), opts)
            layout.write(str(out))
        except Exception as e:  # explicit, never faked
            st.error_codes = ["GDS_EXPORT_FAILED"]
            st.detail = {"stderr_tail": str(e)[-2000:]}
            return st
        size = out.stat().st_size if out.exists() else 0
        st.gds_generated = size > 0
        st.status = "PASS" if st.gds_generated else "FAIL"
        if not st.gds_generated:
            st.error_codes = ["GDS_EMPTY"]
        st.detail = {"gds_path": str(out), "gds_size_bytes": size}
        self.state = st
        return st

    # --------------------------------------- PPA+DRC governance
    def evaluate_candidate(self, candidate, checkpoint_label,
                           area_max_um2=None, power_max_mw=None,
                           drc_max=0, failure_log=None,
                           parameter_changed=None, reference_state=None,
                           run_id="governance"):
        """Deterministic multi-objective governance.

        A candidate that regresses DRC beyond drc_max or violates
        area/power bounds is rejected and state rolls back to the named
        checkpoint — WNS/TNS gains cannot blow PPA/DRC unchecked.
        Returns dict with accepted flag + violations; never silent.
        When failure_log (failure_log.FailureRollbackLog) is supplied, the
        decision is appended to the structured failure & rollback log:
        parameter changed, exact metrics moved, rollback reason."""
        violations = []
        setup_wns = candidate.setup_wns_ns
        if setup_wns is None:
            setup_wns = candidate.worst_negative_slack_ns
        if setup_wns is not None and setup_wns < 0:
            violations.append("SETUP_TIMING_VIOLATION")
        if candidate.drc_violations is not None and \
                candidate.drc_violations > drc_max:
            violations.append("DRC_REGRESSION")
        if area_max_um2 is not None and candidate.chip_area_um2 is not None \
                and candidate.chip_area_um2 > area_max_um2:
            violations.append("AREA_BOUND_VIOLATED")
        if power_max_mw is not None and candidate.power_mw is not None \
                and candidate.power_mw > power_max_mw:
            violations.append("POWER_BOUND_VIOLATED")
        if candidate.functional_pass is False:
            violations.append("FUNCTIONAL_REGRESSION")
        if candidate.hold_wns_ns is not None and candidate.hold_wns_ns < 0:
            violations.append("HOLD_VIOLATION")
        cand_dict = candidate.model_dump()
        if cand_dict.get("total_power_mw") is None:
            cand_dict["total_power_mw"] = cand_dict.get("power_mw")
        if cand_dict.get("setup_wns_ns") is None:
            cand_dict["setup_wns_ns"] = cand_dict.get(
                "worst_negative_slack_ns")
        if violations:
            rb = self.rollback_to_checkpoint(checkpoint_label)
            result = {"accepted": False, "violations": violations,
                      "rolled_back": rb.get("ok", False),
                      "checkpoint": checkpoint_label,
                      "candidate": candidate.model_dump(),
                      "state": self.state.model_dump()}
        else:
            self.state = candidate
            result = {"accepted": True, "violations": [],
                      "checkpoint": checkpoint_label,
                      "candidate": candidate.model_dump(),
                      "state": self.state.model_dump()}
        if failure_log is not None:
            ref = reference_state or {}
            if not ref:  # reference = checkpoint state being protected
                ckpt = CHECKPOINTS / (re.sub(r"[^A-Za-z0-9_-]", "_",
                                             checkpoint_label) + ".json")
                if ckpt.exists():
                    ref = json.loads(ckpt.read_text()).get("state", {})
            if ref.get("total_power_mw") is None:
                ref = {**ref, "total_power_mw": ref.get("power_mw")}
            if ref.get("setup_wns_ns") is None:
                ref = {**ref, "setup_wns_ns":
                       ref.get("worst_negative_slack_ns")}
            rec = failure_log.record(
                run_id=run_id, action="governance_evaluation",
                parameter_changed=parameter_changed or {},
                reference=ref, candidate=cand_dict,
                checkpoint=checkpoint_label,
                limits={"drc_max": drc_max, "area_max_um2": area_max_um2,
                        "power_max_mw": power_max_mw},
                rolled_back=result.get("rolled_back", False))
            result["failure_log_record"] = rec
        return result

    # ---------------------------------------------------- checkpoints
    def save_checkpoint(self, label, parent=None):
        """Immutable branching checkpoint tree node.

        Each checkpoint records parent + content hash; re-saving the same
        label with different state is rejected (branch with a new label),
        re-saving identical state is idempotent."""
        import hashlib
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", label)
        path = CHECKPOINTS / f"{safe}.json"
        payload = {"label": safe, "parent": parent,
                   "state": self.state.model_dump()}
        digest = hashlib.sha256(json.dumps(payload["state"], sort_keys=True,
                                           default=str).encode()).hexdigest()
        payload["hash"] = digest
        if path.exists():
            existing = json.loads(path.read_text())
            if existing.get("hash") not in (None, digest):
                return {"ok": False,
                        "error_codes": ["CHECKPOINT_IMMUTABLE"],
                        "checkpoint": safe,
                        "note": "label exists with different state; "
                                "branch with a new label"}
            return {"ok": True, "checkpoint": safe, "hash": digest,
                    "state": self.state.model_dump()}
        path.write_text(json.dumps(payload, indent=2, default=str))
        return {"ok": True, "checkpoint": safe, "hash": digest,
                "parent": parent, "state": self.state.model_dump()}

    def diff_checkpoints(self, label_a, label_b):
        def load(label):
            safe = re.sub(r"[^A-Za-z0-9_-]", "_", label)
            path = CHECKPOINTS / f"{safe}.json"
            if not path.exists():
                return None
            d = json.loads(path.read_text())
            return d.get("state", d)
        a, b = load(label_a), load(label_b)
        if a is None or b is None:
            return {"ok": False, "error_codes": ["CHECKPOINT_NOT_FOUND"]}
        diff = {}
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                diff[k] = {"from": a.get(k), "to": b.get(k)}
        return {"ok": True, "from": label_a, "to": label_b, "diff": diff}

    def rollback_to_checkpoint(self, label):
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", label)
        path = CHECKPOINTS / f"{safe}.json"
        if not path.exists():
            return {"ok": False, "error_codes": ["CHECKPOINT_NOT_FOUND"],
                    "checkpoints": sorted(p.stem for p in CHECKPOINTS.glob("*.json"))}
        data = json.loads(path.read_text())
        self.state = EDAState(**data.get("state", data))
        return {"ok": True, "rolled_back_to": safe,
                "state": self.state.model_dump()}

    def get_state(self):
        return self.state.model_dump()


SESSION = EDASession()

TOOL_DEFS = [
    ("synthesize", "Real Yosys liberty-mapped synthesis + STA-lite slack. "
     "Args: clock_period_ns, utilization."),
    ("floorplan", "OpenROAD floorplan (FAIL+OPENROAD_UNAVAILABLE if not installed)."),
    ("place", "OpenROAD placement."),
    ("route", "OpenROAD routing + DRC."),
    ("timing", "OpenROAD timing report (WNS/TNS)."),
    ("save_checkpoint", "Save workspace state checkpoint. Args: label."),
    ("rollback_to_checkpoint", "Restore state checkpoint. Args: label."),
    ("gds_export", "Export routed DEF to final_layout.gds via KLayout."),
    ("diff_checkpoints", "Diff two checkpoints. Args: label, label_b."),
    ("state", "Current structured EDA state."),
    ("classify_run", "Classify an executed run PASS/TIMING_FAIL/DRC_FAIL/"
     "POWER_OR_AREA_REGRESS/TOOL_ERROR. Args: run (dict)."),
    ("triage_report", "Triage+cluster+closed-loop+commercial summary from "
     "stress_results.json (executed runs only)."),
    ("closed_loop_proposal", "Deterministic adjustment proposal for a "
     "failing run. Args: run (dict)."),
]


def call_tool(name, args=None):
    args = args or {}
    clk = float(args.get("clock_period_ns", 10.0))
    util = float(args.get("utilization", 0.7))
    if name == "synthesize":
        return SESSION.synthesize(clk, util).model_dump()
    if name in ("floorplan", "place", "route", "timing"):
        return getattr(SESSION, name)(clk, util).model_dump()
    if name == "save_checkpoint":
        return SESSION.save_checkpoint(args.get("label", "default"))
    if name == "rollback_to_checkpoint":
        return SESSION.rollback_to_checkpoint(args.get("label", ""))
    if name == "gds_export":
        return SESSION.gds_export().model_dump()
    if name == "diff_checkpoints":
        return SESSION.diff_checkpoints(args.get("label", ""),
                                        args.get("label_b", ""))
    if name == "state":
        return SESSION.get_state()
    if name in ("classify_run", "triage_report", "closed_loop_proposal"):
        import sweep_engine as sw
        if name == "triage_report":
            if not (ROOT / "stress_results.json").exists():
                return {"ok": False,
                        "error_codes": ["STRESS_RESULTS_MISSING"]}
            return sw.build_all()
        run = args.get("run") or {}
        ref = sw.__dict__.get("REFERENCE")
        from stress_suite import reference_state
        tri = sw.triage_run(run, reference_state())
        if name == "classify_run":
            return {"classification": tri["classification"], "triage": tri}
        return {"triage": tri,
                "proposal": sw.propose_adjustment(run, tri)}
    return {"ok": False, "error_codes": ["UNKNOWN_TOOL"], "tool": name}


def serve():
    try:
        from fastmcp import FastMCP
    except ImportError:
        return serve_jsonrpc()
    mcp = FastMCP("silicon-intelligence-eda")
    for name, desc in TOOL_DEFS:
        def make(n=name):
            def tool(clock_period_ns: float = 10.0, utilization: float = 0.7,
                     label: str = "default") -> dict:
                return call_tool(n, {"clock_period_ns": clock_period_ns,
                                     "utilization": utilization, "label": label})
            tool.__name__ = n
            return tool
        mcp.tool(name=name, description=desc)(make())
    mcp.run()


def serve_jsonrpc(stdin=None, stdout=None):
    """MCP-style JSON-RPC 2.0 over stdio (fallback when FastMCP absent)."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "silicon-intelligence-eda",
                                     "version": "3.0.0"}}
        elif method == "tools/list":
            result = {"tools": [{"name": n, "description": d,
                                 "inputSchema": {"type": "object", "properties": {
                                     "clock_period_ns": {"type": "number"},
                                     "utilization": {"type": "number"},
                                     "label": {"type": "string"}}}}
                                for n, d in TOOL_DEFS]}
        elif method == "tools/call":
            out = call_tool(params.get("name"), params.get("arguments"))
            result = {"content": [{"type": "text", "text": json.dumps(out)}],
                      "isError": out.get("status") == "FAIL" and
                                 "OPENROAD_UNAVAILABLE" not in out.get("error_codes", [])}
        elif method and method.startswith("notifications/"):
            continue
        elif mid is None:
            continue
        else:
            stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error":
                {"code": -32601, "message": f"method not found: {method}"}}) + "\n")
            stdout.flush()
            continue
        if mid is not None:
            stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                     "result": result}) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
