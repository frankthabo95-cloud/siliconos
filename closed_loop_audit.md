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
