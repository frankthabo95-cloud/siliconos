#!/usr/bin/env python3
"""SiliconOS physics + root-cause analysis.

1. Critical-path-to-RTL mapper: parse OpenSTA report_checks output from a
   real OpenROAD log — failing reg-to-reg path, start/end points, logic
   depth, per-stage delay/fanout, structural diagnostics (high-fanout
   nets, dominant cell types).
2. Fast PPA/congestion surrogate: numpy ridge regression (sklearn if
   available) trained on prior benchmark runs; pre-screens
   (clock_period, utilization, density) -> predicted WNS/area/power in
   <10ms. Latency and holdout accuracy are measured, never assumed.
"""
import json, pathlib, re, time

import numpy as np

ROOT = pathlib.Path(__file__).parent


def parse_critical_path(log_text):
    """Extract the worst reg-to-reg path from report_checks output."""
    m = re.search(r"Startpoint:\s*(\S+).*?Endpoint:\s*(\S+).*?"
                  r"data arrival time.*?(-?[\d.]+)\s+slack",
                  log_text, re.S)
    stages = []
    for line in log_text.splitlines():
        # Fanout Cap Slew Delay Time Description
        sm = re.match(r"\s*(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+"
                      r"([\d.]+)\s+.*?\((\w+)\)\s*$", line)
        if sm:
            stages.append({"fanout": int(sm.group(1)),
                           "cap": float(sm.group(2)),
                           "slew_ns": float(sm.group(3)),
                           "delay_ns": float(sm.group(4)),
                           "time_ns": float(sm.group(5)),
                           "cell": sm.group(6)})
            continue
        # default report_checks format: [cap slew] delay time ^ pin (CELL)
        sm = re.match(r"\s*(?:[\d.]+\s+[\d.]+\s+)?([\d.]+)\s+([\d.]+)\s+"
                      r"[\^v]\s+\S+\s+\((\w+)\)\s*$", line)
        if sm:
            stages.append({"fanout": 0, "cap": None, "slew_ns": None,
                           "delay_ns": float(sm.group(1)),
                           "time_ns": float(sm.group(2)),
                           "cell": sm.group(3)})
    slack = None
    sm = re.findall(r"(-?[\d.]+)\s+slack", log_text)
    if sm:
        slack = float(sm[-1])
    high_fanout = [s for s in stages if s["fanout"] >= 32]
    cell_counts = {}
    for s in stages:
        cell_counts[s["cell"]] = cell_counts.get(s["cell"], 0) + 1
    diagnostics = []
    if high_fanout:
        diagnostics.append(
            f"{len(high_fanout)} high-fanout stage(s) >=32 loads "
            f"(max {max(s['fanout'] for s in high_fanout)}): "
            "buffer insertion / repair_design recommended")
    if stages:
        worst = max(stages, key=lambda s: s["delay_ns"])
        diagnostics.append(
            f"dominant stage {worst['cell']} delay {worst['delay_ns']}ns "
            f"fanout {worst['fanout']} slew {worst['slew_ns']}ns")
    return {
        "startpoint": m.group(1) if m else None,
        "endpoint": m.group(2) if m else None,
        "slack_ns": slack,
        "logic_depth": len(stages),
        "stages": stages,
        "high_fanout_stages": high_fanout,
        "cell_type_counts": cell_counts,
        "diagnostics": diagnostics,
    }


class PPASurrogate:
    """Ridge surrogate: (period, utilization, density) -> (wns, area, power).

    Trained on prior runs (benchmark_results.json iterations + physical
    iterations). Reports measured pre-screen latency and, when enough
    samples exist, leave-one-out accuracy. With few samples it says so."""

    def __init__(self):
        self.coef = None
        self.n_train = 0
        self.loo_mae = None

    @staticmethod
    def _features(period, util, density):
        return np.array([1.0, period, util, density, period * util,
                         period ** 2, util ** 2])

    def train(self, samples):
        """samples: list of dicts with period/util/density/wns/area/power."""
        rows = [s for s in samples
                if s.get("wns") is not None and s.get("area")]
        self.n_train = len(rows)
        if len(rows) < 3:
            return {"trained": False, "n_train": len(rows),
                    "note": "need >=3 prior runs; surrogate not fitted"}
        X = np.stack([self._features(s["period"], s["util"],
                                     s.get("density", s["util"]))
                      for s in rows])
        Y = np.stack([[s["wns"], s["area"], s.get("power") or 0.0]
                      for s in rows])
        lam = 1e-3
        self.coef = np.linalg.solve(X.T @ X + lam * np.eye(X.shape[1]),
                                    X.T @ Y)
        # leave-one-out MAE for WNS when feasible
        if len(rows) >= 4:
            errs = []
            for i in range(len(rows)):
                mask = [j for j in range(len(rows)) if j != i]
                c = np.linalg.solve(X[mask].T @ X[mask] +
                                    lam * np.eye(X.shape[1]),
                                    X[mask].T @ Y[mask])
                errs.append(abs(float(X[i] @ c[:, 0]) - rows[i]["wns"]))
            self.loo_mae = round(float(np.mean(errs)), 4)
        return {"trained": True, "n_train": len(rows),
                "loo_wns_mae_ns": self.loo_mae,
                "backend": "numpy-ridge"}

    def prescreen(self, period, util, density=None):
        if self.coef is None:
            return {"ok": False, "error_codes": ["SURROGATE_UNTRAINED"]}
        density = util if density is None else density
        t0 = time.perf_counter()
        y = self._features(period, util, density) @ self.coef
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return {"ok": True, "clock_period_ns": period, "utilization": util,
                "density": density,
                "predicted_wns_ns": round(float(y[0]), 4),
                "predicted_area_um2": round(float(y[1]), 1),
                "predicted_power_mw": round(float(y[2]), 3),
                "latency_ms": round(latency_ms, 3),
                "under_10ms": latency_ms < 10.0,
                "n_train": self.n_train, "loo_wns_mae_ns": self.loo_mae}


def samples_from_results(path=None):
    path = pathlib.Path(path) if path else ROOT / "benchmark_results.json"
    if not path.exists():
        return []
    r = json.loads(path.read_text())
    out = []
    for i in r.get("iterations", []):
        out.append({"period": i["clock_period_ns"], "util": i["utilization"],
                    "density": i["utilization"],
                    "wns": i.get("worst_negative_slack_ns"),
                    "area": i.get("chip_area_um2"),
                    "power": i.get("power_mw")})
    for i in r.get("physical_iterations", []):
        out.append({"period": i["clock_period_ns"], "util": i["utilization"],
                    "density": i["utilization"],
                    "wns": i.get("worst_negative_slack_ns"),
                    "area": i.get("chip_area_um2"),
                    "power": i.get("power_mw")})
    for stage, st in (r.get("openroad") or {}).items():
        if st.get("worst_negative_slack_ns") is not None:
            out.append({"period": r.get("final_clock_period_ns", 3.75),
                        "util": 0.65, "density": 0.65,
                        "wns": st["worst_negative_slack_ns"],
                        "area": st.get("chip_area_um2"),
                        "power": st.get("power_mw")})
    return out


if __name__ == "__main__":
    log = ROOT / "workspace/openroad_flow.log"
    if log.exists():
        cp = parse_critical_path(log.read_text(errors="replace"))
        print(json.dumps({k: v for k, v in cp.items() if k != "stages"},
                         indent=2))
    sur = PPASurrogate()
    print(sur.train(samples_from_results()))
    print(sur.prescreen(4.0, 0.65))
