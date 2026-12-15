# SiliconOS — Autonomous Spec-to-GDS Engine

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/frankthabo95-cloud/siliconos/blob/main/silicon_mcp_benchmark.ipynb)


![Slack and DRC Convergence](slack_and_drc_convergence.png)
![Token and Runtime Reduction](token_and_runtime_reduction.png)
![PPA Pareto Frontier](ppa_pareto_frontier.png)

AI agents can write RTL, but EDA tools speak 50,000-line logs. SiliconOS is
the deterministic MCP layer between agents and silicon: real Yosys
synthesis + real OpenROAD floorplan/place/CTS/route/STA/DRC + KLayout GDS
export, every stage returned as strict Pydantic JSON state with immutable
checkpoint branching and PPA/DRC/functional governance — so an agent closes
timing autonomously without drowning in logs, and never trades a functional
or DRC regression for slack.

```mermaid
flowchart LR
    A[Spec / RTL] --> B[Gate 1: Functional<br/>iverilog TBs + Verilator lint]
    B --> C[Yosys synthesis<br/>Nangate45 liberty]
    C --> D[OpenROAD floorplan]
    D --> E[Placement + repair_design]
    E --> F[CTS + repair_clock_nets]
    F --> G[Global + detailed route<br/>TritonRoute DRC]
    G --> H[STA setup/hold + power]
    H --> I[KLayout DEF to GDS]
    I --> J{Gate 2: Physical signoff<br/>WNS/Hold/DRC/PPA/GDS}
    J -- regression --> K[Rollback to checkpoint]
    K --> C
    J -- pass --> L[final_layout.gds]
    M[AI agent via MCP] -. JSON state .-> C
    M -. checkpoint/diff .-> K
    N[PPA surrogate + root-cause] -. prescreen .-> M
```

## Reproduce

Colab: click the badge → Runtime → Run all (micromamba installs
OpenROAD/Yosys/iverilog/Verilator from litex-hub/conda-forge — OpenROAD is
not in Ubuntu apt; PicoRV32 + Nangate45 fetched; benchmark + dual-gate
signoff run; charts render).

Local:

```bash
bash setup_eda.sh                 # micromamba EDA env + PDK + design
python3 benchmark_agent.py        # closed loop -> benchmark_results.json
python3 silicon_orchestrator.py   # dual-gate signoff -> signoff_results.json
python3 make_charts.py            # PNG charts from benchmark_results.json
python3 eda_mcp_server.py         # MCP server (FastMCP or JSON-RPC stdio)
python3 -m unittest discover -s tests -v
```

## Benchmark

PicoRV32 + Nangate45. Synthesis loop (liberty STA-lite) then physical loop
(real OpenROAD post-route setup/hold STA, TritonRoute DRC, report_power),
relaxing the clock until timing closes. Raw-log baseline vs structured MCP
loop are the same physical runs read two ways; exact numbers in
`benchmark_results.json`, signoff in `signoff_results.json`.

## Honest audit — real vs constraints

| Item | Status |
|---|---|
| Yosys synthesis (Nangate45 liberty) | Real |
| OpenROAD floorplan/place/CTS/route/STA/DRC | Real (micromamba litex-hub build) |
| GDS export | Real DEF→GDS via KLayout + Nangate45 cell GDS |
| Functional TBs (PicoRV32, MAC) | Real iverilog self-checking + Verilator lint |
| Synthesis-loop slack | Liberty STA-lite estimate (labelled) |
| Physical slack/power/DRC | OpenROAD/OpenSTA/TritonRoute reports |
| Thermal/PPA surrogate | Trained on prior runs; accuracy reported, small-n |
| OpenROAD version | litex-hub build (older 2.0-era); no write_gds in binary, hence KLayout |
| Signoff | Not foundry signoff: no PDN/tapcell/fill/antenna-fix loop, no SPEF extraction signoff, typical corner only |

Unavailable tools always return explicit `UNAVAILABLE`/`FAIL` +
`error_codes` + stderr tail — never a simulated PASS or fake GDS.

## Stress suite, triage & closed loop (executed runs only)

Real OpenROAD floorplan/place/CTS/global+detailed route/STA/DRC on the
reused Yosys PicoRV32+Nangate45 netlist; only clock constraint +
floorplan utilization varied. Reference signoff point: 3.75ns u0.65,
setup WNS +1.66ns, hold +0.01ns, DRC 0, 6.79mW.

![Stress slack](stress_slack.png)

| label | period ns | util | setup WNS | hold WNS | DRC | power mW | runtime s |
|---|---|---|---|---|---|---|---|
| p300_u065 | 3.0 | 0.65 | 0.94 | 0.03 | 0 | 8.18 | 622.7 |
| p250_u065 | 2.5 | 0.65 | 0.44 | 0.03 | 0 | 9.74 | 620.5 |
| p200_u065 | 2.0 | 0.65 | -0.06 | 0.03 | 0 | 12.1 | 619.9 |
| p300_u085 | 3.0 | 0.85 | None | None | None | None | 1283.4 |
| p250_u085 | 2.5 | 0.85 | None | None | None | None | 1154.4 |
| p375_u090 | 3.75 | 0.9 | None | None | None | None | 6.2 |
| p300_u075 | 3.0 | 0.75 | 0.95 | 0.03 | 0 | 8.2 | 617.6 |

Honest failures: 2.0ns fails setup (-0.06ns, implied critical path
~2.06ns) and exceeds the 1.5x power governance bound (12.1mW).
u0.85 points were operator-terminated after 1154-1283s (congestion
route-runtime blowup vs ~620s at u0.65) and u0.90 was terminated at
start to bound wall time — classified TOOL_ERROR, no metrics claimed
for them. Best passing candidate: 2.5ns u0.65 (WNS +0.44, DRC 0,
9.74mW). Hold margin is thin everywhere (+0.03ns).

Every point is governance-evaluated into the structured failure &
rollback log (`failure_rollback_log.json`/`.jsonl`): parameter changed,
exact metrics moved vs reference, deterministic rollback reason.
Unmeasured/terminated runs are rejected, never accepted.
`sweep_engine.py` auto-classifies PASS/TIMING_FAIL/DRC_FAIL/
POWER_OR_AREA_REGRESS/TOOL_ERROR, triages failing stage + likely
cause, clusters failures, and runs closed-loop adjustment: the 2.0ns
TIMING_FAIL proposes 2.35ns (deficit + margin), checked against the
already-executed 2.5ns PASS point (reused, 0 extra route runs),
decision keep_adjustment; TOOL_ERROR points roll back with no auto
adjustment. Audit trail: `closed_loop_audit.json`/`.md`; commercial
summary: `triage_summary.csv`/`.json`/`.md` (savings method stated
there, executed runtimes only).

## Surrogate sample-size experiment (n=7/15/30)

40 real Yosys synthesis samples (8 PicoRV32 RTL parameter configs x 5
abc delay targets, all 40 PASS), ridge surrogate, fixed held-out set
(n=10, seed 42). Targets are synthesis STA-lite WNS/area — labelled
domain, not post-route.

![Surrogate scaling](surrogate_scaling.png)

| train n | WNS MAE ns | WNS R2 | area MAE um2 | area R2 | WNS MAE vs OpenROAD post-route | R2 vs post-route |
|---|---|---|---|---|---|---|
| 7 | 0.3509 | 0.6987 | 1544.4419 | -1.4694 | 0.5189 | -0.5502 |
| 15 | 0.2278 | 0.7623 | 466.8991 | 0.587 | 0.7205 | -1.9874 |
| 30 | 0.0152 | 0.9996 | 9.1285 | 0.9999 | 1.1405 | -6.4855 |

Weak spot, reported not hidden: in-domain error collapses by n=30,
but domain-shift error vs real post-route WNS *grows* with n
(0.52 -> 1.14ns MAE) — the surrogate overfits the STA-lite offset
while OpenROAD repair/CTS improves real slack by ~1.1ns. Utilization
is not a synthesis feature, so same-period stress points share a
prediction. Use the surrogate for synthesis-domain prescreening only
until it is trained on post-route samples.

Reproduce the new layers:

```bash
python3 stress_suite.py --stress-only   # 6-point sweep (long; u0.85 slow)
python3 stress_suite.py --surrogate-only
python3 sweep_engine.py                 # triage/cluster/closed-loop/summary
```

## Multi-design regression engine, LEC & on-prem packaging

Designs onboard via YAML/JSON **project profiles** (`profiles/`), not code
edits. PDK hooks: Nangate45 (installed), Sky130 + ASAP7 (schema-validated
hooks — PDK files not bundled, engine reports `TOOL_ERROR /
PDK_NOT_INSTALLED` with exact missing files, never fake-runs).

| profile | TB | cells | area µm² | LEC (PO) | setup WNS | hold WNS | DRC | power | signoff | wall |
|---|---|---|---|---|---|---|---|---|---|---|
| picorv32_nangate45 (3.75ns, u0.65) | PASS | 9,183 | 16,402 | PASS 2063/2070 | +1.66ns | +0.01ns | 0 | 6.79mW | **PASS** | 457.8s |
| uart_nangate45 (10ns, u0.5) | PASS | 455 | 775 | PASS 15/15 | +9.19ns | 0.00ns | 0 | 0.142mW | **PASS** | 50.4s |
| uart_sky130 | PASS | — | — | NOT_RUN | — | — | — | — | TOOL_ERROR (PDK missing) | 0.05s |

Profile 2 RTL: AXI4-Stream UART from alexforencich/verilog-uart (MIT,
unmodified; `designs/uart/ATTRIBUTION.md`) with a self-checking loopback
TB (0xA5/0x3C). Formal equivalence: Yosys `equiv_make + equiv_simple +
equiv_induct`, RTL vs liberty-mapped netlist; criterion = every
primary-output $equiv cell proven. PicoRV32: 7 internal same-name cells
remain unproven (`mem_la_*`, `mem_do_rinst`, `count_cycle[0]`) — listed in
`regression_results.json`, not hidden. UART hold WNS is exactly 0.00ns as
reported by OpenROAD (2dp).

Multi-corner honesty: OpenROAD-flow-scripts ships only the Nangate45
**typical** liberty (checked 2026-12-14), so slow/fast corners report
`UNAVAILABLE`; LVS reports `NOT_RUN` (no netgen/magic in toolchain).
`SIGNOFF PASS` covers measured gates only and names unavailable ones.

On-prem, zero Colab, RTL/PDK stay local:

```bash
siliconos run --config profiles/uart_nangate45.yaml   # or: python3 -m siliconos_cli ...
siliconos validate --config profiles/uart_sky130.yaml
siliconos roi        # regression_roi.{csv,json,md} from executed artifacts
docker build -t siliconos .   # Dockerfile: micromamba OpenROAD/Yosys image
docker run --rm -v "$PWD:/work" -w /work siliconos siliconos run --config profiles/uart_nangate45.yaml
```

Regression ROI (`regression_roi.md`): 11 executed runs (7 stress + 1
signoff + 3 profiles), 11 failure-log records, 7 rollback saves, sweep
wall-clock 4,924.7s vs unguided-to-first-PASS 622.7s (method stated in
report; executed numbers only).

## Publish

```bash
gh auth login
gh repo create frankthabo95-cloud/siliconos --public --source=. --push
```

## License

MIT. PicoRV32 © Clifford Wolf (ISC). UART © Alex Forencich (MIT). Nangate45 via OpenROAD-flow-scripts.

## V7 — Mutation verification + post-route surrogate (2026-12-15)

- Mutation testing: 225 real single-site mutants (PicoRV32/UART/MAC, iverilog + TBs, 37.8s), score **0.350** (78 killed / 145 survived / 2 invalid). Survivors = TB coverage gaps, listed with file/line/operator in `mutation_results.json`.
- Post-route surrogate trained only on 6 real executed OpenROAD points: LOO MAE **0.251ns** (vs STA-lite domain-shift 0.52–1.14ns). `surrogate_postroute.json`.
- Colab Run-all clean 2026-12-15, SIGNOFF PASS PicoRV32 + UART. Tests 68 pass, 1 skipped.

Run V7 modules headless (needs iverilog on PATH or in `.tools/eda-env/bin`):

```bash
python3 mutation_engine.py --designs uart,mac_accel  # + mutation_audit.md rollback log
python3 mutation_engine.py                           # full, incl. PicoRV32 (cap 120)
python3 postroute_surrogate.py                       # -> surrogate_postroute.json
```

Surrogate MAE, apples-to-apples (WNS, ns): the STA-lite surrogate's
in-domain MAE at n=30 was 0.015, but scored against real OpenROAD
post-route WNS its error was 0.519 (n=7) / 0.721 (n=15) / 1.141 (n=30) —
domain shift grew with training size. The V7 post-route surrogate
(trained only on 6 real post-route points, LOO) MAE is 0.251 overall
and 0.112 on the 4 PicoRV32 stress points. That is a domain-shift
reduction vs 0.52-1.14, NOT an improvement over the 0.015 in-domain
number, which measured a different (easier) target.
