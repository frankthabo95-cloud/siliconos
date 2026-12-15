#!/usr/bin/env python3
"""Structured failure & rollback log for SiliconOS governance.

Every governance evaluation (accept or reject) appends one JSON record:
  (a) parameter/action changed vs the reference checkpoint,
  (b) exact metric(s) that moved (setup WNS, hold WNS, DRC, power, area,
      functional test status) with before/after/delta/threshold,
  (c) why the deterministic rollback triggered (or why it did not).

Records are append-only JSONL (failure_rollback_log.jsonl) plus a JSON
summary rewritten from the JSONL. Nothing here invents a metric: missing
measurements stay null and are named in `unmeasured`.
"""
import datetime, json, pathlib

ROOT = pathlib.Path(__file__).parent
DEFAULT_LOG = ROOT / "failure_rollback_log.jsonl"
DEFAULT_SUMMARY = ROOT / "failure_rollback_log.json"

# metric -> (state field, threshold description, violation code, is_bad)
RULES = [
    ("setup_wns_ns", ">= 0", "SETUP_TIMING_VIOLATION",
     lambda v, ref, lim: v is not None and v < 0),
    ("hold_wns_ns", ">= 0", "HOLD_VIOLATION",
     lambda v, ref, lim: v is not None and v < 0),
    ("drc_violations", "<= {drc_max}", "DRC_REGRESSION",
     lambda v, ref, lim: v is not None and v > lim.get("drc_max", 0)),
    ("total_power_mw", "<= {power_max_mw}", "POWER_BOUND_VIOLATED",
     lambda v, ref, lim: (v is not None and lim.get("power_max_mw") is not None
                          and v > lim["power_max_mw"])),
    ("chip_area_um2", "<= {area_max_um2}", "AREA_BOUND_VIOLATED",
     lambda v, ref, lim: (v is not None and lim.get("area_max_um2") is not None
                          and v > lim["area_max_um2"])),
    ("functional_pass", "== True", "FUNCTIONAL_REGRESSION",
     lambda v, ref, lim: v is False),
]


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def evaluate(reference, candidate, limits=None):
    """Deterministic governance verdict + per-metric movement table.

    reference/candidate: state dicts. Returns (accepted, violations, movements).
    A metric that was not measured cannot pass or fail a rule; it is reported
    as unmeasured rather than silently treated as good."""
    limits = limits or {}
    violations, movements, unmeasured = [], [], []
    for field, thresh, code, is_bad in RULES:
        before, after = reference.get(field), candidate.get(field)
        if after is None:
            unmeasured.append(field)
        bad = bool(is_bad(after, before, limits))
        if bad:
            violations.append(code)
        delta = None
        if isinstance(before, (int, float)) and isinstance(after, (int, float)) \
                and not isinstance(before, bool) and not isinstance(after, bool):
            delta = round(after - before, 4)
        movements.append({
            "metric": field, "before": before, "after": after,
            "delta": delta,
            "threshold": thresh.format(
                **{"drc_max": 0, "power_max_mw": None,
                   "area_max_um2": None, **limits})
            if "{" in thresh else thresh,
            "violated": bad,
            "violation_code": code if bad else None,
        })
    # A run that produced no setup/DRC measurement (tool error, timeout,
    # operator termination) must never be accepted as "no violation".
    if candidate.get("setup_wns_ns") is None or \
            candidate.get("drc_violations") is None:
        violations.append("UNMEASURED_METRICS_TOOL_OR_TIMEOUT")
    return (not violations), violations, movements, unmeasured


class FailureRollbackLog:
    """Append-only structured log; one record per governance decision."""

    def __init__(self, path=None, summary_path=None):
        self.path = pathlib.Path(path) if path else DEFAULT_LOG
        self.summary_path = (pathlib.Path(summary_path) if summary_path
                             else DEFAULT_SUMMARY)

    def records(self):
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines()
                if l.strip()]

    def record(self, *, run_id, action, parameter_changed, reference,
               candidate, checkpoint, limits=None, rolled_back=False,
               extra=None):
        accepted, violations, movements, unmeasured = evaluate(
            reference, candidate, limits)
        moved = [m for m in movements
                 if m["delta"] not in (None, 0) or m["violated"]
                 or m["before"] != m["after"]]
        if accepted:
            why = ("no governance rule violated; candidate accepted, "
                   "rollback not triggered")
        else:
            why = ("deterministic rollback triggered by "
                   + ", ".join(violations)
                   + f"; state restored to checkpoint '{checkpoint}' "
                     "(candidate rejected regardless of any slack gain)")
        rec = {
            "timestamp_utc": _now(),
            "run_id": run_id,
            "action": action,
            "parameter_changed": parameter_changed,
            "reference_checkpoint": checkpoint,
            "accepted": accepted,
            "violations": violations,
            "metrics_moved": moved,
            "all_metrics": movements,
            "unmeasured_metrics": unmeasured,
            "rollback": {"triggered": bool(violations),
                         "executed": bool(rolled_back),
                         "to_checkpoint": checkpoint if violations else None,
                         "reason": why},
        }
        if extra:
            rec["extra"] = extra
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        self.write_summary()
        return rec

    def write_summary(self):
        recs = self.records()
        summary = {
            "generated_utc": _now(),
            "record_count": len(recs),
            "accepted_count": sum(1 for r in recs if r["accepted"]),
            "rejected_count": sum(1 for r in recs if not r["accepted"]),
            "rollback_triggered_count":
                sum(1 for r in recs if r["rollback"]["triggered"]),
            "violation_counts": {},
            "records": recs,
        }
        for r in recs:
            for v in r["violations"]:
                summary["violation_counts"][v] = \
                    summary["violation_counts"].get(v, 0) + 1
        self.summary_path.write_text(json.dumps(summary, indent=2,
                                                default=str))
        return summary


def record_mutation(log, *, design, mutant, candidate_metrics=None,
                    lec_pass=None, checkpoint="unmutated-rtl"):
    """Governance record for one mutated candidate.

    A mutant is never merged: KILLED (TB caught logic change), INVALID
    (compile fail), LEC failure, or measured timing/DRC violation all
    trigger deterministic rollback to the unmutated RTL. SURVIVED means
    the TB did not observe the change — a coverage gap, flagged and
    discarded, not accepted. Timing/DRC are only judged when actually
    measured (candidate_metrics); per-mutant P&R is not run by default
    and stays unmeasured, never faked."""
    m = candidate_metrics or {}
    status = mutant.get("status")
    violations = []
    if status == "KILLED":
        violations.append("FUNCTIONAL_REGRESSION_MUTANT_KILLED")
    if status == "INVALID":
        violations.append("MUTANT_INVALID_COMPILE_FAIL")
    if lec_pass is False:
        violations.append("LEC_EQUIVALENCE_FAIL")
    if m.get("setup_wns_ns") is not None and m["setup_wns_ns"] < 0:
        violations.append("SETUP_TIMING_VIOLATION")
    if m.get("hold_wns_ns") is not None and m["hold_wns_ns"] < 0:
        violations.append("HOLD_VIOLATION")
    if m.get("drc_violations") is not None and m["drc_violations"] > 0:
        violations.append("DRC_REGRESSION")
    diff = {"file": mutant.get("file"), "line": mutant.get("line"),
            "column": mutant.get("column"),
            "category": mutant.get("category"),
            "original": mutant.get("original"),
            "replacement": mutant.get("replacement"),
            "source_line": mutant.get("source_line"),
            "status": status, "detail": mutant.get("detail")}
    rec = {
        "timestamp_utc": _now(), "run_id": mutant.get("id"),
        "action": f"mutation candidate on {design}",
        "parameter_changed": diff,
        "reference_checkpoint": checkpoint,
        "accepted": False,
        "violations": violations,
        "coverage_gap": status == "SURVIVED",
        "lec_pass": lec_pass,
        "candidate_metrics": m or None,
        "unmeasured_metrics": [k for k in
                               ("setup_wns_ns", "hold_wns_ns",
                                "drc_violations") if m.get(k) is None],
        "rollback": {
            "triggered": bool(violations) or status == "SURVIVED",
            "executed": True, "to_checkpoint": checkpoint,
            "reason": ("deterministic rollback: " + ", ".join(violations)
                       if violations else
                       "surviving mutant = TB coverage gap; candidate "
                       "discarded, unmutated RTL retained")},
    }
    log.path.parent.mkdir(parents=True, exist_ok=True)
    with log.path.open("a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    log.write_summary()
    return rec


def write_mutation_audit_md(log, md_path, results):
    recs = log.records()
    lines = ["# SiliconOS mutation rollback audit", "",
             f"Mutants recorded: {len(recs)}; rollback executed: "
             f"{sum(1 for r in recs if r['rollback']['executed'])}; "
             f"coverage gaps (survived): "
             f"{sum(1 for r in recs if r.get('coverage_gap'))}; "
             f"accepted mutants: 0 (mutants are never merged).", "",
             "| mutant | design/file:line | diff | status | violations | rollback |",
             "|---|---|---|---|---|---|"]
    for r in recs:
        d = r["parameter_changed"]
        lines.append(
            f"| {r['run_id']} | {d['file']}:{d['line']} | "
            f"`{d['original']}` -> `{d['replacement']}` ({d['category']}) | "
            f"{d['status']} | {', '.join(r['violations']) or '-'} | "
            f"{r['rollback']['to_checkpoint']} |")
    lines += ["", "Per-mutant timing/DRC: unmeasured (no per-mutant "
              "P&R run); judged only when candidate_metrics supplied. "
              "LEC judged only when lec_pass supplied."]
    pathlib.Path(md_path).write_text("\n".join(lines) + "\n")
    return md_path
