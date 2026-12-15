#!/usr/bin/env python3
"""SiliconOS V7 — PPA surrogate trained ONLY on real post-route points.

The previous surrogate (surrogate_experiment.json) was trained on
Yosys synthesis STA-lite samples and its error against real OpenROAD
post-route WNS *grew* with training size (MAE 0.52 -> 1.14 ns): it
learned the STA-lite domain, not silicon. This module trains instead
on the real executed post-route OpenROAD points already in the repo
(stress_results.json, signoff_results.json, regression_results.json)
and evaluates honestly with leave-one-out cross-validation.

No synthetic data. Duplicated reports of the same physical run
(signoff / regression / stress-reference all report the PicoRV32
3.75 ns u0.65 point) are de-duplicated to one sample, with every
source listed. Terminated/unmeasured stress points (u0.85, u0.90)
are excluded — they have no metrics to train on.

Models (ridge, standardised features, lambda fixed a priori at 0.1):
  wns_critpath : target = period - WNS (implied critical path),
                 features [utilisation, log10(cell_count)];
                 predicted WNS = period - predicted critical path.
                 Rationale: WNS is period minus a design property;
                 regressing the property removes the trivial period
                 term instead of letting the model relearn it.
  wns_direct   : target = WNS, features [period, utilisation,
                 log10(cell_count)] — comparison model.
  power_log    : target = log10(power_mw), features [period,
                 log10(cell_count)].
Baselines: leave-one-out mean, period-only WNS ridge.

Honest limits, stated in the output: n is tiny (single digits), only
two designs, so LOO still trains on other points of the same design
(design identity leaks via cell count); this measures interpolation
within known designs, NOT generalisation to a new design.
Leave-one-design-out is not estimable with two designs and is not
faked. R2 on n=6 is reported but flagged as unstable.

Usage: python3 postroute_surrogate.py [--out surrogate_postroute.json]
"""
import argparse
import json
import math
import pathlib

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent
LAMBDA = 0.1


def _point(design, period, util, wns, power, cells, synth_area,
           chip_area, source):
    return {"design": design, "clock_period_ns": period,
            "utilization": util, "setup_wns_ns": wns,
            "total_power_mw": power, "cell_count": cells,
            "synth_area_um2": synth_area, "chip_area_um2": chip_area,
            "sources": [source]}


def extract_points(root=ROOT):
    """Real measured post-route points from repo result JSONs, deduped."""
    root = pathlib.Path(root)
    raw = []

    reg = json.loads((root / "regression_results.json").read_text())
    design_meta = {}   # top -> (cells, synth_area) from real synthesis
    for prof in reg["profiles"].values():
        synth = prof.get("synthesis") or {}
        if synth.get("cell_count"):
            design_meta[prof["top"]] = (synth["cell_count"],
                                        synth.get("chip_area_um2"))
        phys = prof.get("physical") or {}
        if phys.get("setup_wns_ns") is not None:
            cells, synth_area = design_meta.get(prof["top"], (None, None))
            raw.append(_point(
                prof["top"], phys["clock_period_ns"], phys["utilization"],
                phys["setup_wns_ns"], phys.get("total_power_mw"), cells,
                synth_area, phys.get("chip_area_um2"),
                f"regression_results.json:{prof['profile']}"))

    stress = json.loads((root / "stress_results.json").read_text())
    cells, synth_area = design_meta.get("picorv32", (None, None))
    for p in stress["points"]:
        if p.get("setup_wns_ns") is None:
            continue  # terminated/unmeasured: nothing real to train on
        raw.append(_point(
            "picorv32", p["clock_period_ns"], p["utilization"],
            p["setup_wns_ns"], p.get("total_power_mw"),
            cells, synth_area, p.get("chip_area_um2"),
            f"stress_results.json:{p['label']}"))
    ref = stress["reference"]
    raw.append(_point(
        "picorv32", ref["clock_period_ns"], ref["utilization"],
        ref["setup_wns_ns"], ref.get("total_power_mw"),
        ref.get("cell_count", cells), synth_area,
        ref.get("chip_area_um2"), "stress_results.json:reference"))

    sign = json.loads((root / "signoff_results.json").read_text())
    t = sign["gate2_physical"]["stages"]["timing"]
    raw.append(_point(
        "picorv32", t["clock_period_ns"], t["utilization"],
        t["setup_wns_ns"], t.get("total_power_mw"), t.get("cell_count"),
        synth_area, t.get("chip_area_um2"),
        "signoff_results.json:gate2.timing"))

    deduped = {}
    for p in raw:
        key = (p["design"], p["clock_period_ns"], p["utilization"],
               p["setup_wns_ns"], p["total_power_mw"])
        if key in deduped:
            deduped[key]["sources"] += p["sources"]
        else:
            deduped[key] = p
    points = sorted(deduped.values(),
                    key=lambda p: (p["design"], p["clock_period_ns"],
                                   p["utilization"]))
    for p in points:
        p["label"] = (f"{p['design']}_p{p['clock_period_ns']}ns"
                      f"_u{p['utilization']}")
        p["implied_critical_path_ns"] = round(
            p["clock_period_ns"] - p["setup_wns_ns"], 4)
    return points


def _ridge_fit(X, y, lam=LAMBDA):
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd = np.where(sd == 0, 1.0, sd)
    Z = (X - mu) / sd
    w = np.linalg.solve(Z.T @ Z + lam * np.eye(X.shape[1]),
                        Z.T @ (y - y.mean()))
    return {"feature_mean": mu, "feature_std": sd, "y_mean": float(y.mean()),
            "weights": w, "lambda": lam}


def _ridge_predict(model, X):
    Z = (X - model["feature_mean"]) / model["feature_std"]
    return model["y_mean"] + Z @ model["weights"]


def _metrics(y_true, y_pred):
    y_true, y_pred = np.asarray(y_true, float), np.asarray(y_pred, float)
    err = y_true - y_pred
    ss_res = float((err ** 2).sum())
    ss_tot = float(((y_true - y_true.mean()) ** 2).sum())
    return {"mae": round(float(np.abs(err).mean()), 4),
            "rmse": round(float(np.sqrt((err ** 2).mean())), 4),
            "max_abs_err": round(float(np.abs(err).max()), 4),
            "r2": round(1 - ss_res / ss_tot, 4) if ss_tot else None}


MODELS = {
    "wns_critpath": {
        "target": lambda p: p["clock_period_ns"] - p["setup_wns_ns"],
        "features": lambda p: [p["utilization"],
                               math.log10(p["cell_count"])],
        "feature_names": ["utilization", "log10(cell_count)"],
        "to_wns": lambda p, pred: p["clock_period_ns"] - pred,
    },
    "wns_direct": {
        "target": lambda p: p["setup_wns_ns"],
        "features": lambda p: [p["clock_period_ns"], p["utilization"],
                               math.log10(p["cell_count"])],
        "feature_names": ["clock_period_ns", "utilization",
                          "log10(cell_count)"],
        "to_wns": lambda p, pred: pred,
    },
    "wns_period_only": {
        "target": lambda p: p["setup_wns_ns"],
        "features": lambda p: [p["clock_period_ns"]],
        "feature_names": ["clock_period_ns"],
        "to_wns": lambda p, pred: pred,
    },
    "power_log": {
        "target": lambda p: math.log10(p["total_power_mw"]),
        "features": lambda p: [p["clock_period_ns"],
                               math.log10(p["cell_count"])],
        "feature_names": ["clock_period_ns", "log10(cell_count)"],
        "to_wns": None,
    },
}


def loo_evaluate(points, model_name):
    spec = MODELS[model_name]
    X = np.array([spec["features"](p) for p in points], float)
    y = np.array([spec["target"](p) for p in points], float)
    preds = []
    for i in range(len(points)):
        train = [j for j in range(len(points)) if j != i]
        model = _ridge_fit(X[train], y[train])
        preds.append(float(_ridge_predict(model, X[i:i + 1])[0]))
    full = _ridge_fit(X, y)
    out = {
        "features": spec["feature_names"], "lambda": LAMBDA,
        "loo": _metrics(y, preds),
        "loo_predictions": [
            {"label": p["label"], "actual": round(float(y[i]), 4),
             "predicted": round(preds[i], 4),
             "abs_err": round(abs(float(y[i]) - preds[i]), 4)}
            for i, p in enumerate(points)],
        "full_fit": {
            "feature_mean": [round(float(v), 6)
                             for v in full["feature_mean"]],
            "feature_std": [round(float(v), 6)
                            for v in full["feature_std"]],
            "y_mean": round(full["y_mean"], 6),
            "weights_standardised": [round(float(v), 6)
                                     for v in full["weights"]],
        },
    }
    if spec["to_wns"] is not None:
        wns_pred = [spec["to_wns"](p, preds[i])
                    for i, p in enumerate(points)]
        wns_true = [p["setup_wns_ns"] for p in points]
        out["loo_wns_ns"] = _metrics(wns_true, wns_pred)
        # Same 4 stress points the STA-lite surrogate was scored on,
        # for an apples-to-apples domain-shift comparison. (Protocol
        # differs: LOO trains on other post-route points; the old
        # model never saw any post-route point. Stated, not hidden.)
        stress_idx = [i for i, p in enumerate(points)
                      if any(s.startswith("stress_results.json:p")
                             for s in p["sources"])]
        out["loo_wns_stress4_subset"] = {
            "n": len(stress_idx),
            **_metrics([wns_true[i] for i in stress_idx],
                       [wns_pred[i] for i in stress_idx])}
    else:  # power: also score back in mW
        out["loo_power_mw"] = _metrics(
            [p["total_power_mw"] for p in points],
            [10 ** pr for pr in preds])
    return out


def run(root=ROOT):
    points = extract_points(root)
    y_wns = np.array([p["setup_wns_ns"] for p in points], float)
    mean_preds = [float(np.delete(y_wns, i).mean())
                  for i in range(len(points))]
    prev_path = pathlib.Path(root) / "surrogate_experiment.json"
    previous = None
    if prev_path.exists():
        prev = json.loads(prev_path.read_text())
        previous = {
            "source": "surrogate_experiment.json (STA-lite-trained)",
            "domain_shift_vs_post_route": {
                n: {"mae_ns": v["mae"], "r2": v["r2"]}
                for n, v in
                prev["domain_shift_vs_openroad"]["by_n"].items()},
            "note": "Trained on synthesis STA-lite WNS, scored on the "
                    "4 measured stress points; error grew with n.",
        }
    return {
        "version": "V7",
        "method": "ridge regression, leave-one-out CV, trained ONLY on "
                  "real executed OpenROAD post-route points from repo "
                  "result JSONs; no synthetic samples",
        "n_points": len(points),
        "designs": sorted({p["design"] for p in points}),
        "points": points,
        "models": {name: loo_evaluate(points, name) for name in MODELS},
        "baseline_loo_mean_wns": _metrics(y_wns, mean_preds),
        "previous_sta_lite_surrogate": previous,
        "honest_limits": [
            f"n={len(points)} post-route points, "
            f"{len({p['design'] for p in points})} designs: LOO "
            "interpolates within known designs (cell count identifies "
            "the design); it does not measure generalisation to a "
            "new design.",
            "Leave-one-design-out is not estimable with two designs "
            "and was not faked.",
            "R2 at this n is unstable; MAE is the headline metric.",
            "Utilisation effect is identified by a single u0.75 point "
            "(+0.01ns vs u0.65 at 3.0ns); treat its weight as noise.",
            "Power LOO is dominated by the single UART point: leaving "
            "it out, the model has never seen a small design.",
        ],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "surrogate_postroute.json"))
    args = ap.parse_args(argv)
    results = run()
    pathlib.Path(args.out).write_text(json.dumps(results, indent=1))
    for name, m in results["models"].items():
        key = "loo_wns_ns" if "loo_wns_ns" in m else "loo"
        print(name, "LOO", m[key],
              ("stress4 MAE " + str(m["loo_wns_stress4_subset"]["mae"]))
              if "loo_wns_stress4_subset" in m else "")
    print(f"n={results['n_points']} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
