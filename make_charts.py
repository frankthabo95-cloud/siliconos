#!/usr/bin/env python3
"""Generate Slack Convergence + Token Burn PNGs from benchmark_results.json."""
import json, pathlib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = pathlib.Path(globals().get("__file__", "make_charts.py")).resolve().parent
OUT = ROOT / "docs"
OUT.mkdir(exist_ok=True)
r = json.loads((ROOT / "benchmark_results.json").read_text())

# Slack convergence: synthesis iterations + physical iterations
synth = r.get("iterations", [])
phys = r.get("physical_iterations", [])
fig, ax = plt.subplots(figsize=(8, 4.5))
if synth:
    ax.plot([i["iteration"] for i in synth],
            [i["worst_negative_slack_ns"] for i in synth],
            "o-", label="Synthesis loop (STA-lite)")
if phys:
    off = len(synth)
    ax.plot([off + i["iteration"] for i in phys],
            [i["worst_negative_slack_ns"] for i in phys],
            "s-", label="Physical loop (OpenROAD post-route)")
ax.axhline(0, color="green", linestyle="--", label="Timing closed (WNS >= 0)")
if phys and any(i.get("drc_violations") is not None for i in phys):
    ax2 = ax.twinx()
    ax2.plot([len(synth) + i["iteration"] for i in phys],
             [i.get("drc_violations") or 0 for i in phys],
             "x--", color="red", label="DRC violations")
    ax2.set_ylabel("DRC violations")
ax.set_xlabel("Autonomous iteration")
ax.set_ylabel("Worst slack (ns)")
ax.set_title("Slack Convergence — PicoRV32 + Nangate45")
ax.legend(); ax.grid(alpha=0.3); fig.tight_layout()
fig.savefig(OUT / "slack_convergence.png", dpi=160)
fig.savefig(ROOT / "slack_and_drc_convergence.png", dpi=160)
plt.close(fig)

# Token burn
t = r["tokens"]
fig, ax = plt.subplots(figsize=(8, 4.5))
bars = ax.bar(["Baseline\n(raw EDA logs)", "Structured MCP\n(JSON state)"],
              [t["baseline_tokens_est"], t["structured_tokens_est"]],
              color=["#c0392b", "#27ae60"])
ax.set_ylabel("Tokens (est., bytes/4)")
ax.set_title(f"Token Burn Comparison — {t['token_reduction_pct']}% reduction "
             f"({t['reduction_x']}x)")
for b, v in zip(bars, [t["baseline_tokens_est"], t["structured_tokens_est"]]):
    ax.text(b.get_x() + b.get_width() / 2, v, f"{v:,}", ha="center",
            va="bottom")
ax.grid(axis="y", alpha=0.3); fig.tight_layout()
fig.savefig(OUT / "token_burn.png", dpi=160)
fig.savefig(ROOT / "token_and_runtime_reduction.png", dpi=160)
plt.close(fig)
print("wrote", OUT / "slack_convergence.png", OUT / "token_burn.png")

# Pareto / PPA chart: area vs WNS, marker size ~ power (if measured)
pts = [(i.get("chip_area_um2"), i.get("worst_negative_slack_ns"),
        i.get("power_mw"), f"synth{i['iteration']}") for i in synth] + \
      [(i.get("chip_area_um2"), i.get("worst_negative_slack_ns"),
        i.get("power_mw"), f"phys{i['iteration']}") for i in phys]
pts = [p for p in pts if p[0] is not None and p[1] is not None]
fig, ax = plt.subplots(figsize=(8, 4.5))
for area, wns, power, label in pts:
    ax.scatter(area, wns, s=(80 + (power or 0)), alpha=0.75)
    ax.annotate(label + (f"\n{power:.1f}mW" if power else ""),
                (area, wns), fontsize=8, xytext=(4, 4),
                textcoords="offset points")
ax.axhline(0, color="green", linestyle="--", label="Timing closed")
ax.set_xlabel("Chip area (um2)")
ax.set_ylabel("Worst slack WNS (ns)")
ax.set_title("Pareto / PPA — area vs slack (marker size ~ power)")
ax.legend(); ax.grid(alpha=0.3); fig.tight_layout()
fig.savefig(OUT / "pareto_ppa.png", dpi=160)
fig.savefig(ROOT / "ppa_pareto_frontier.png", dpi=160)
plt.close(fig)
print("wrote", OUT / "pareto_ppa.png")
