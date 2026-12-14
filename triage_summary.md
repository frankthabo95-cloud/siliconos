# SiliconOS signoff / triage summary

| label | period ns | util | class | setup WNS | hold WNS | DRC | power mW | area um2 | runtime s |
|---|---|---|---|---|---|---|---|---|---|
| p300_u065 | 3.0 | 0.65 | PASS | 0.94 | 0.03 | 0 | 8.18 | 17777.0 | 622.7 |
| p250_u065 | 2.5 | 0.65 | PASS | 0.44 | 0.03 | 0 | 9.74 | 17777.0 | 620.5 |
| p200_u065 | 2.0 | 0.65 | TIMING_FAIL | -0.06 | 0.03 | 0 | 12.1 | 17777.0 | 619.9 |
| p300_u085 | 3.0 | 0.85 | TOOL_ERROR | None | None | None | None | None | 1283.4 |
| p250_u085 | 2.5 | 0.85 | TOOL_ERROR | None | None | None | None | None | 1154.4 |
| p375_u090 | 3.75 | 0.9 | TOOL_ERROR | None | None | None | None | None | 6.2 |
| p300_u075 | 3.0 | 0.75 | PASS | 0.95 | 0.03 | 0 | 8.2 | 17813.0 | 617.6 |

Best passing candidate: **p250_u065**

## Failure clusters (prioritized)
1. TOOL_ERROR @ tool x3 ['p300_u085', 'p250_u085', 'p375_u090'] — tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
2. TIMING_FAIL @ place x1 ['p200_u065'] — clock period below post-route critical-path delay (~2.06ns implied) at this utilization

## Time / iterations (executed runs only)
- Method: executed runs only: unguided = sweep points in listed order until first PASS (sum of their measured runtimes); guided closed-loop reuses already-executed check points, so adjustment verification adds 0 extra route runs
- Unguided iterations to first PASS: 1 (622.7s measured)
- Total sweep time: 4924.7s measured
- Closed-loop extra route runs: 0

## Remaining violations / risks
- p200_u065: TIMING_FAIL at place — clock period below post-route critical-path delay (~2.06ns implied) at this utilization
- p300_u085: TOOL_ERROR at tool — tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- p250_u085: TOOL_ERROR at tool — tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- p375_u090: TOOL_ERROR at tool — tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- hold slack margin <0.05ns on passing points: sensitive to corner/parasitic variation
- typical corner only; no SPEF/PDN/fill/antenna-fix signoff loop (see README honest audit)

# Closed-loop audit trail

## p200_u065 — TIMING_FAIL
- Baseline: 2.0ns u0.65 setup WNS -0.06 hold 0.03 DRC 0 power 12.1mW
- Likely cause: clock period below post-route critical-path delay (~2.06ns implied) at this utilization
- Proposal: relax_clock_period -> {'clock_period_ns': 2.35, 'utilization': 0.65} (setup deficit 0.06ns + 0.25ns margin, rounded up to 0.05ns grid)
- Check: p250_u065 (reused_executed_sweep_point) PASS WNS 0.44
- Decision: **keep_adjustment** — check point p250_u065 (reused_executed_sweep_point) passes all gates
- Reproduce: `python3 stress_suite.py --stress-only  # or sweep_engine.build_all()` log: /home/hatch/workspace/silicon-intelligence/workspace/stress/p200_u065/openroad.log

## p300_u085 — TOOL_ERROR
- Baseline: 3.0ns u0.85 setup WNS None hold None DRC None power NonemW
- Likely cause: tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- Proposal: no_auto_adjustment -> None (tool error is not a design signal; fix tool/flow first, then re-run same point)
- Check: none (-)  WNS -
- Decision: **rollback** — no passing check available
- Reproduce: `python3 stress_suite.py --stress-only  # or sweep_engine.build_all()` log: /home/hatch/workspace/silicon-intelligence/workspace/stress/p300_u085/openroad.log

## p250_u085 — TOOL_ERROR
- Baseline: 2.5ns u0.85 setup WNS None hold None DRC None power NonemW
- Likely cause: tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- Proposal: no_auto_adjustment -> None (tool error is not a design signal; fix tool/flow first, then re-run same point)
- Check: none (-)  WNS -
- Decision: **rollback** — no passing check available
- Reproduce: `python3 stress_suite.py --stress-only  # or sweep_engine.build_all()` log: /home/hatch/workspace/silicon-intelligence/workspace/stress/p250_u085/openroad.log

## p375_u090 — TOOL_ERROR
- Baseline: 3.75ns u0.9 setup WNS None hold None DRC None power NonemW
- Likely cause: tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict
- Proposal: no_auto_adjustment -> None (tool error is not a design signal; fix tool/flow first, then re-run same point)
- Check: none (-)  WNS -
- Decision: **rollback** — no passing check available
- Reproduce: `python3 stress_suite.py --stress-only  # or sweep_engine.build_all()` log: /home/hatch/workspace/silicon-intelligence/workspace/stress/p375_u090/openroad.log

