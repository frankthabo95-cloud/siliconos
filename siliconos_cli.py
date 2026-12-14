#!/usr/bin/env python3
"""SiliconOS headless CLI — on-prem, zero Colab, zero uploads.

  siliconos run --config profiles/uart_nangate45.yaml
  siliconos run --config project.yaml --no-physical   # TB+synth+LEC only
  siliconos validate --config profiles/uart_sky130.yaml
  siliconos profiles
  siliconos roi

Customer RTL/PDK files stay 100% local: every tool (Yosys, OpenROAD,
iverilog) runs on this machine against paths in the profile.
Exit code 0 iff SIGNOFF PASS (run) / profile valid (validate).
"""
import argparse, json, pathlib, sys

from regression_engine import PROFILES_DIR, load_profile, resolve_pdk, \
    run_profile, write_roi_report


def _print_run(run):
    s, lec, phys, sign = (run["synthesis"], run["lec"], run["physical"],
                          run["signoff"])
    print(f"profile={run['profile']} top={run['top']} "
          f"pdk={run['pdk']['name']} installed={run['pdk']['installed']}")
    print(f"functional_tb={run['functional'].get('status')} "
          f"synthesis={s.get('status')} cells={s.get('cell_count')} "
          f"area_um2={s.get('chip_area_um2')}")
    print(f"lec={lec.get('status')} proven={lec.get('equiv_proven')}/"
          f"{lec.get('equiv_cells_total')} "
          f"unproven_po={lec.get('unproven_primary_outputs')}")
    print(f"physical={phys.get('status')} routed={phys.get('routed')} "
          f"setup_wns={phys.get('setup_wns_ns')} "
          f"hold_wns={phys.get('hold_wns_ns')} "
          f"drc={phys.get('drc_violations')} "
          f"power_mw={phys.get('total_power_mw')}")
    print(f"gates={json.dumps(sign['gates'])}")
    print(f"unavailable_gates={sign['unavailable_gates']}")
    print(f"wall_clock_s={run['wall_clock_s']}")
    print(f"SIGNOFF PASS: {sign['signoff_pass']}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="siliconos",
                                 description="SiliconOS regression engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run", help="run a project profile end-to-end")
    run_p.add_argument("--config", required=True, help="profile YAML/JSON")
    run_p.add_argument("--workdir", default=None)
    run_p.add_argument("--no-physical", action="store_true",
                       help="TB + synthesis + LEC only (skip OpenROAD)")
    run_p.add_argument("--json", action="store_true",
                       help="print full run JSON")
    val_p = sub.add_parser("validate", help="validate profile + PDK hook")
    val_p.add_argument("--config", required=True)
    sub.add_parser("profiles", help="list shipped profiles")
    sub.add_parser("roi", help="write regression ROI report (CSV/JSON/MD)")
    args = ap.parse_args(argv)

    if args.cmd == "profiles":
        for p in sorted(PROFILES_DIR.glob("*.yaml")):
            prof = load_profile(p)
            print(p.name, "valid:", not prof["_validation_errors"],
                  "pdk:", prof["pdk"]["name"],
                  "installed:", resolve_pdk(prof)["installed"])
        return 0
    if args.cmd == "roi":
        roi = write_roi_report()
        print(json.dumps(roi["cumulative"], indent=2, default=str))
        print("wrote regression_roi.{json,md,csv}")
        return 0
    prof = load_profile(args.config)
    if args.cmd == "validate":
        pdk = resolve_pdk(prof)
        print(json.dumps({"profile": prof["name"],
                          "validation_errors": prof["_validation_errors"],
                          "pdk": pdk["name"], "installed": pdk["installed"],
                          "missing_files": pdk["missing_files"]}, indent=2))
        return 0 if not prof["_validation_errors"] else 2
    # run
    run = run_profile(prof, workdir=args.workdir,
                      do_physical=not args.no_physical)
    if args.json:
        print(json.dumps(run, indent=2, default=str))
    else:
        _print_run(run)
    return 0 if run["signoff"]["signoff_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
