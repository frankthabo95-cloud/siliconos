#!/usr/bin/env python3
"""SiliconOS V7 — mutation-based RTL verification (real tools, real RTL).

Generates single-site mutants of the real designs in ``designs/`` by
operator replacement, compiles each mutant with Icarus Verilog against
the design's existing self-checking testbench, and reports the real
mutation score (killed / survived / invalid). Surviving mutants are
testbench coverage gaps, listed with file/line/operator — never hidden.

Mutation operators (one site per mutant):
  AOR  arithmetic   + <-> -,  * -> +,  / -> *
  ROR  relational   == <-> !=, < -> <=, > -> >=, >= -> >
                    (``<=`` is never mutated: in Verilog it is usually
                    the nonblocking assignment, not a comparison)
  LOR  logical      && <-> ||,  !x -> x
  BOR  bitwise      & <-> |,  ^ -> &,  ~x -> x,  << <-> >>
  CONST constant    0 -> 1, 1 -> 0, n -> n+1 (incl. sized literals)

Excluded, by design (documented, not silent): comments, strings,
compiler directives, declaration lines (input/output/wire/reg/
parameter/localparam/integer/genvar), and anything inside ``[...]``
part-select/index expressions. This keeps mutants behavioural instead
of interface-width noise; it also means the score is a score over
*behavioural* sites, not over every token in the file.

A mutant is KILLED if the testbench fails / times out / the pass
markers disappear, SURVIVED if the testbench still passes, and
INVALID if it does not compile (excluded from the score denominator).
Survivors additionally get a Verilator lint pass: a survivor is
"lint-detectable" only if it introduces warnings beyond the
unmutated baseline's warning count for that design.

Deterministic: sites are enumerated in file order; when a cap applies
(PicoRV32 has hundreds of sites) the subset is drawn with
``random.Random(seed)`` and re-sorted into file order.

Usage:
  python3 mutation_engine.py                 # full local run
  python3 mutation_engine.py --colab-subset  # smaller, labelled subset
  python3 mutation_engine.py --designs uart,mac_accel --cap-picorv32 120
"""
import argparse
import concurrent.futures
import json
import pathlib
import random
import re
import shutil
import subprocess
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent

DESIGNS = {
    "mac_accel": {
        "rtl": ["designs/mac_accel/mac_accel.v"],
        "tb": "designs/mac_accel/tb_mac_accel.v",
        "top": "mac_accel",
        "pass_markers": ["TB_PASS mac_accel"],
        "fail_markers": ["TB_FAIL"],
        "plusargs": [],
        "default_cap": None,          # all sites
        "colab_cap": None,
    },
    "uart": {
        "rtl": ["designs/uart/uart.v", "designs/uart/uart_rx.v",
                "designs/uart/uart_tx.v"],
        "tb": "designs/uart/tb_uart.v",
        "top": "uart",
        "pass_markers": ["TB_PASS uart"],
        "fail_markers": ["TB_FAIL", "FRAME_ERROR"],
        "plusargs": [],
        "default_cap": None,
        "colab_cap": 24,
    },
    "picorv32": {
        "rtl": ["designs/picorv32/picorv32.v"],
        "tb": "designs/picorv32/tb_picorv32.v",
        "top": "picorv32",
        "pass_markers": ["STORE addr=1024 data=12",
                         "STORE addr=1028 data=13", "TRAP"],
        "fail_markers": ["PROTOCOL_VIOLATION", "TIMEOUT"],
        "plusargs": ["+MEM=designs/picorv32/program.hex"],
        "default_cap": 120,
        "colab_cap": 12,
    },
}

# Longest-first so e.g. && wins over &, <= over <, << over <.
OPERATORS = [
    ("&&", "||", "LOR"), ("||", "&&", "LOR"),
    ("==", "!=", "ROR"), ("!=", "==", "ROR"),
    (">=", ">", "ROR"),
    ("<<", ">>", "BOR"), (">>", "<<", "BOR"),
    ("<=", None, None),            # nonblocking assign: never mutate
    ("+", "-", "AOR"), ("-", "+", "AOR"),
    ("*", "+", "AOR"), ("/", "*", "AOR"),
    ("<", "<=", "ROR"), (">", ">=", "ROR"),
    ("&", "|", "BOR"), ("|", "&", "BOR"), ("^", "&", "BOR"),
    ("!", "", "LOR"), ("~", "", "BOR"),
]
BINARY_OPS = {"+", "-", "*", "/", "&", "|", "^", "<<", ">>",
              "&&", "||", "==", "!=", ">=", "<", ">"}
DECL_START = ("input", "output", "inout", "wire", "reg", "logic",
              "parameter", "localparam", "integer", "genvar", "assign wire")
TOKEN_RE = re.compile(r"""
      (?P<sized>\d+'[bodhBODH]\s*[0-9a-fA-FxzXZ_]+|'
                [bodhBODH][0-9a-fA-FxzXZ_]+)
    | (?P<number>\d[\d_]*)
    | (?P<ident>[A-Za-z_$][A-Za-z0-9_$]*)
    | (?P<op>&&|\|\||==|!=|>=|<=|<<|>>|\+|-|\*|/|<|>|&|\||\^|!|~)
    | (?P<punct>[()\[\]{};,:?#@.])
    | (?P<ws>\s+)
    | (?P<other>.)
""", re.VERBOSE)


def find_tool(name):
    local = ROOT / ".tools" / "eda-env" / "bin" / name
    if local.exists():
        return str(local)
    return shutil.which(name)


def _blank_comments_and_strings(src):
    """Replace comment/string bodies with spaces, preserving offsets."""
    out = list(src)
    i, n = 0, len(src)
    while i < n:
        if src.startswith("(*", i):  # attribute instance, e.g. (* full_case *)
            j = src.find("*)", i + 2)
            j = n if j < 0 else j + 2
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
        elif src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
        elif src[i] == '"':
            j = i + 1
            while j < n and src[j] != '"':
                j += 2 if src[j] == "\\" else 1
            j = min(j + 1, n)
        else:
            i += 1
            continue
        for k in range(i, j):
            if out[k] != "\n":
                out[k] = " "
        i = j
    return "".join(out)


def _mutated_constant(text):
    if "'" in text:  # sized literal, e.g. 1'b1, 32'h00100073
        size, rest = text.split("'", 1)
        base, digits = rest[0].lower(), rest[1:]
        if any(c in digits.lower() for c in "xz"):
            return None
        try:
            value = int(digits.replace("_", ""), {"b": 2, "o": 8,
                                                  "d": 10, "h": 16}[base])
        except ValueError:
            return None
        value = 1 if value == 0 else 0 if value == 1 else value + 1
        fmt = {"b": "b", "o": "o", "d": "d", "h": "x"}[base]
        width = len(digits.replace("_", ""))
        return f"{size}'{base}{value:0{width}{fmt}}"
    value = int(text.replace("_", ""))
    return str(1 if value == 0 else 0 if value == 1 else value + 1)


def enumerate_sites(rel_path, src):
    """All behavioural mutation sites in one RTL file, in file order."""
    clean = _blank_comments_and_strings(src)
    lines = clean.splitlines()
    # Byte offset of each line start, for line lookup + decl skipping.
    line_starts, pos = [], 0
    for line in clean.splitlines(keepends=True):
        line_starts.append(pos)
        pos += len(line)

    def line_no(offset):
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo  # 0-based

    tokens = [(m.lastgroup, m.group(), m.start(), m.end())
              for m in TOKEN_RE.finditer(clean) if m.lastgroup != "ws"]
    sites, bracket_depth = [], 0
    prev = None  # previous significant token (kind, text)
    for idx, (kind, text, start, end) in enumerate(tokens):
        if text == "[":
            bracket_depth += 1
        elif text == "]":
            bracket_depth = max(0, bracket_depth - 1)
        ln = line_no(start)
        stripped = lines[ln].strip() if ln < len(lines) else ""
        skip_line = (stripped.startswith("`")
                     or any(stripped.startswith(d + " ") or
                            stripped.startswith(d + "\t") or
                            stripped == d for d in DECL_START))
        if not skip_line and bracket_depth == 0:
            replacement = category = None
            if kind == "op":
                for op, repl, cat in OPERATORS:
                    if text == op:
                        replacement, category = repl, cat
                        break
                if replacement is not None and text in BINARY_OPS:
                    # Only binary uses: prev token must end an operand.
                    if prev is None or not (prev[0] in ("ident", "number",
                                                        "sized")
                                            or prev[1] in (")", "]")):
                        replacement = None
                if replacement is not None and text in ("!", "~"):
                    nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
                    if nxt is None or not (nxt[0] == "ident"
                                           or nxt[1] == "("):
                        replacement = None
            elif kind in ("number", "sized"):
                # Skip delays (#5) — TBs are not mutated, but be safe.
                if prev is None or prev[1] != "#":
                    replacement = _mutated_constant(text)
                    category = "CONST" if replacement is not None else None
            if replacement is not None and replacement != text:
                sites.append({
                    "file": rel_path, "line": ln + 1,
                    "column": start - line_starts[ln] + 1,
                    "offset": start, "length": end - start,
                    "original": text, "replacement": replacement,
                    "category": category,
                    "source_line": src.splitlines()[ln].strip(),
                })
        prev = (kind, text)
    return sites


def apply_mutant(src, site):
    return (src[:site["offset"]] + site["replacement"]
            + src[site["offset"] + site["length"]:])


def select_sites(sites, cap, seed):
    if cap is None or len(sites) <= cap:
        return list(sites), False
    chosen = random.Random(seed).sample(sites, cap)
    chosen.sort(key=lambda s: (s["file"], s["offset"]))
    return chosen, True


def _run_tb(design, rtl_paths, timeout_s=20):
    """Compile rtl_paths + TB with iverilog, run vvp. Returns verdict."""
    spec = DESIGNS[design]
    iverilog, vvp = find_tool("iverilog"), find_tool("vvp")
    if not iverilog or not vvp:
        return {"status": "UNAVAILABLE", "detail": "iverilog/vvp not found"}
    with tempfile.TemporaryDirectory(prefix="si-mutant-") as td:
        out = str(pathlib.Path(td) / "tb.vvp")
        cmd = [iverilog, "-o", out] + [str(p) for p in rtl_paths] \
            + [str(ROOT / spec["tb"])]
        try:
            comp = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout_s, cwd=ROOT)
        except subprocess.TimeoutExpired:
            return {"status": "INVALID", "detail": "compile timeout"}
        if comp.returncode != 0:
            return {"status": "INVALID",
                    "detail": (comp.stderr or comp.stdout).strip()[:300]}
        try:
            run = subprocess.run([vvp, out] + spec["plusargs"],
                                 capture_output=True, text=True,
                                 timeout=timeout_s, cwd=ROOT)
            log = run.stdout + run.stderr
        except subprocess.TimeoutExpired as exc:
            log = (exc.stdout or b"").decode(errors="replace") \
                if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            return {"status": "KILLED", "detail": "wall-clock timeout",
                    "log_tail": log[-300:]}
    passed = all(m in log for m in spec["pass_markers"])
    failed = any(m in log for m in spec["fail_markers"])
    if passed and not failed:
        return {"status": "SURVIVED", "detail": "TB still passes"}
    return {"status": "KILLED",
            "detail": "TB fail marker" if failed else "pass marker missing",
            "log_tail": log[-300:]}


def _lint_warning_count(design, rtl_paths):
    verilator = find_tool("verilator")
    if not verilator:
        return None
    try:
        r = subprocess.run(
            [verilator, "--lint-only", "--top-module",
             DESIGNS[design]["top"]] + [str(p) for p in rtl_paths],
            capture_output=True, text=True, timeout=60, cwd=ROOT)
    except subprocess.TimeoutExpired:
        return None
    return (r.stdout + r.stderr).count("%Warning")


def _wilson95(killed, denom):
    """Wilson 95% interval for a sampled mutation score (None if n=0)."""
    if not denom:
        return None
    import math
    z, phat = 1.96, killed / denom
    centre = (phat + z * z / (2 * denom)) / (1 + z * z / denom)
    half = z * math.sqrt(phat * (1 - phat) / denom
                         + z * z / (4 * denom * denom)) \
        / (1 + z * z / denom)
    return [round(max(0.0, centre - half), 4),
            round(min(1.0, centre + half), 4)]


def run_design(design, cap=None, seed=42, workers=4):
    spec = DESIGNS[design]
    t0 = time.time()
    sources = {rel: (ROOT / rel).read_text() for rel in spec["rtl"]}
    all_sites = []
    for rel in spec["rtl"]:
        all_sites += enumerate_sites(rel, sources[rel])
    chosen, sampled = select_sites(all_sites, cap, seed)

    baseline = _run_tb(design, [ROOT / r for r in spec["rtl"]])
    baseline_lint = _lint_warning_count(design,
                                        [ROOT / r for r in spec["rtl"]])
    result = {
        "design": design, "seed": seed,
        "sites_total": len(all_sites), "sites_sampled": sampled,
        "cap": cap, "baseline_tb": baseline["status"],
        "baseline_verilator_warnings": baseline_lint,
        "mutants": [],
    }
    if baseline["status"] != "SURVIVED":
        result["error"] = f"baseline TB did not pass: {baseline}"
        result["runtime_s"] = round(time.time() - t0, 2)
        return result

    def one(i_site):
        i, site = i_site
        with tempfile.TemporaryDirectory(prefix="si-mutant-src-") as td:
            paths = []
            for rel in spec["rtl"]:
                p = pathlib.Path(td) / pathlib.Path(rel).name
                p.write_text(apply_mutant(sources[rel], site)
                             if rel == site["file"] else sources[rel])
                paths.append(p)
            verdict = _run_tb(design, paths)
            lint = None
            if verdict["status"] == "SURVIVED":
                lint = _lint_warning_count(design, paths)
        return {"id": f"{design}-{i:03d}", **site,
                "status": verdict["status"], "detail": verdict["detail"],
                "verilator_warnings": lint,
                "lint_detectable": (lint is not None
                                    and baseline_lint is not None
                                    and lint > baseline_lint)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        result["mutants"] = list(ex.map(one, enumerate(chosen)))

    killed = sum(m["status"] == "KILLED" for m in result["mutants"])
    survived = sum(m["status"] == "SURVIVED" for m in result["mutants"])
    invalid = sum(m["status"] == "INVALID" for m in result["mutants"])
    denom = killed + survived
    result["score_wilson95"] = _wilson95(killed, denom)
    result.update({
        "generated": len(chosen), "killed": killed, "survived": survived,
        "invalid": invalid,
        "mutation_score": round(killed / denom, 4) if denom else None,
        "survivors": [m for m in result["mutants"]
                      if m["status"] == "SURVIVED"],
        "runtime_s": round(time.time() - t0, 2),
    })
    by_cat = {}
    for m in result["mutants"]:
        c = by_cat.setdefault(m["category"],
                              {"generated": 0, "killed": 0, "survived": 0,
                               "invalid": 0})
        c["generated"] += 1
        c[m["status"].lower()] += 1
    result["by_category"] = by_cat
    return result


def run_all(designs=("mac_accel", "uart", "picorv32"), seed=42,
            caps=None, workers=4, subset_label=None):
    t0 = time.time()
    caps = caps or {}
    per_design = {}
    for d in designs:
        cap = caps.get(d, DESIGNS[d]["default_cap"])
        per_design[d] = run_design(d, cap=cap, seed=seed, workers=workers)
        r = per_design[d]
        print(f"{d}: generated={r.get('generated')} killed={r.get('killed')} "
              f"survived={r.get('survived')} invalid={r.get('invalid')} "
              f"score={r.get('mutation_score')} runtime={r['runtime_s']}s")
    tot = {k: sum(r.get(k, 0) or 0 for r in per_design.values())
           for k in ("generated", "killed", "survived", "invalid")}
    denom = tot["killed"] + tot["survived"]
    return {
        "version": "V7", "method": "single-site operator mutation, "
        "iverilog compile+run vs existing self-checking TBs, "
        "Verilator lint on survivors vs baseline warning count",
        "seed": seed, "subset": subset_label,
        "tools": {t: find_tool(t) for t in ("iverilog", "vvp", "verilator")},
        "designs": per_design, "totals": {
            **tot,
            "mutation_score": round(tot["killed"] / denom, 4) if denom
            else None},
        "runtime_s": round(time.time() - t0, 2),
        "interpretation": "Survivors are TB coverage gaps (behaviour the "
        "TB never observes), not proof the mutant is equivalent; "
        "equivalent mutants cannot be distinguished without formal "
        "equivalence checking per mutant, which was not run.",
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--designs", default="mac_accel,uart,picorv32")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--cap-picorv32", type=int, default=None)
    ap.add_argument("--cap-uart", type=int, default=None)
    ap.add_argument("--colab-subset", action="store_true",
                    help="smaller labelled subset for free-Colab runtime")
    ap.add_argument("--out", default=str(ROOT / "mutation_results.json"))
    ap.add_argument("--no-audit", action="store_true",
                    help="skip mutation rollback audit log")
    args = ap.parse_args(argv)
    caps = {}
    if args.colab_subset:
        caps = {d: DESIGNS[d]["colab_cap"] for d in DESIGNS}
    if args.cap_picorv32 is not None:
        caps["picorv32"] = args.cap_picorv32
    if args.cap_uart is not None:
        caps["uart"] = args.cap_uart
    results = run_all(designs=tuple(args.designs.split(",")),
                      seed=args.seed, caps=caps, workers=args.workers,
                      subset_label="colab-subset" if args.colab_subset
                      else None)
    pathlib.Path(args.out).write_text(json.dumps(results, indent=1))
    if not args.no_audit:
        from failure_log import (FailureRollbackLog, record_mutation,
                                 write_mutation_audit_md)
        out_dir = pathlib.Path(args.out).resolve().parent
        log = FailureRollbackLog(out_dir / "mutation_rollback_log.jsonl",
                                 out_dir / "mutation_rollback_log.json")
        for design, r in results["designs"].items():
            for mutant in r.get("mutants", []):
                record_mutation(log, design=design, mutant=mutant)
        write_mutation_audit_md(log, out_dir / "mutation_audit.md", results)
        print(f"mutation audit: {len(log.records())} records -> "
              f"{out_dir / 'mutation_audit.md'}")
    print(json.dumps(results["totals"], indent=1),
          f"runtime {results['runtime_s']}s -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
