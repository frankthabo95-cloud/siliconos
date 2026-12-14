# SiliconOS — Autonomous Spec-to-GDS Engine

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/frankthabo95-cloud/siliconos/blob/main/silicon_mcp_benchmark.ipynb)

> ⚠️ Replace `frankthabo95-cloud/siliconos` in the badge URL with your GitHub username/repo
> after publishing (see Publish below).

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

## Publish

```bash
gh auth login
gh repo create frankthabo95-cloud/siliconos --public --source=. --push
```

## License

MIT. PicoRV32 © Clifford Wolf (ISC). Nangate45 via OpenROAD-flow-scripts.
