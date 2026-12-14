# SiliconOS regression ROI (executed runs only)

- Total executed runs: **11** (stress 7, signoff 1, regression profiles 3)
- Stress PASS/FAIL: 3/4
- Failure-log records: 11, rollback saves (governance rejects): 7
- Failure clusters: `[{"classification": "TOOL_ERROR", "failing_stage": "tool", "labels": ["p300_u085", "p250_u085", "p375_u090"], "likely_cause": "tool/flow failure before metrics were produced; see error_codes/log tail, not a design verdict", "worst_severity": 0.0, "priority": 1, "count": 3}, {"classification": "TIMING_FAIL", "failing_stage": "place", "labels": ["p200_u065"], "likely_cause": "clock period below post-route critical-path delay (~2.06ns implied) at this utilization", "worst_severity": 1.9149999999999991, "priority": 2, "count": 1}]`
- Sweep wall-clock: 4924.7s; unguided to first PASS: 622.7s
- Regression profiles: ['picorv32_nangate45', 'uart_nangate45', 'uart_sky130']; signoff PASS: ['picorv32_nangate45', 'uart_nangate45']
- Regression wall-clock total: 508.23s

Method: executed artifacts only; unguided = listed-order sweep runtimes to first PASS (triage summary); rollback saves = governance-rejected records

| profile | signoff | LEC | wall-clock s |
|---|---|---|---|
| picorv32_nangate45 | True | PASS | 457.82 |
| uart_nangate45 | True | PASS | 50.36 |
| uart_sky130 | False | NOT_RUN | 0.05 |
