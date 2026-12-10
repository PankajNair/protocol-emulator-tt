#!/usr/bin/env python3
"""Merge per-seed coverage JSON (test/seq_coverage.py) and report bin
closure. Port of the sibling 5-Stage-Pipelined-RISC-V-Processor
project's ooo/scripts/merge_coverage.py.

Usage:
    merge_coverage.py [COV_DIR] [--gate] [--profile NAME]
        COV_DIR default: $COV_DIR or /tmp/seq_coverage
        --profile default: $STIM_PROFILE (empty = default generator)

Without --gate: report only, exit 0. With --gate: exit 1 on a coverage
regression -- for the default generator, any bin not in EXPECTED_OPEN
left open; for a stimulus profile, any of PROFILE_REQUIRED[profile] left
open (a profile is only gated on the bins it exists to reach, since
EXPECTED_OPEN is scoped to the default generator and would otherwise
hide a profile that stopped reaching its targets).

EXPECTED_OPEN lists bins test/random_gen.py structurally cannot reach,
each for a stated reason -- reported apart from real gaps so closure %
isn't polluted either way. A bin leaving this list means the generator
changed; a bin needing to join it means someone should explain why.
"""

import glob
import json
import os
import sys

EXPECTED_OPEN = {
    # THREAD (two hardware threads) is not in the single-thread generator's
    # scope; test_random_threads.py and test_threads.py cover it.
    # Default generator never emits reserved opcodes 30-31, RR functions
    # 6/7 or THREAD cond 11; test.py's
    # test_illegal_opcode* cover NOP-fallthrough + sticky flag, and
    # STIM_PROFILE=illegal_mix reaches this bin and debug_flag_bins.illegal_op.
    "opcode_bins": {"ILLEGAL", "THREAD"},
    # random_gen.py makes both return-stack misuses structurally
    # unreachable (subroutine chains at most 4 deep, RET only via CALL)
    # and never emits illegal encodings; test.py's directed misuse and
    # illegal tests cover these.
    "debug_flag_bins": {"illegal_op", "stack_overflow", "orphan_ret"},
    # random_gen.py's JR blocks are forward jumps inside the program
    # (words 0-255); test.py's test_jr_jump_table covers page 1.
    "rr_bins": {"JR.p1"},
    # WAIT always gets a mandatory nonzero timeout (random_gen.py header:
    # unbounded WAIT against random stimulus has no termination bound).
    "wait_bins": {"unbounded"},
    # Default pin stimulus is a fresh 50/50 bit per cycle, so a WAIT
    # blocking 32+ cycles needs ~32 consecutive wrong-level samples
    # (~2^-32). A stimulus-space limit, not a burst-closable gap:
    # reached by STIM_PROFILE=protocol_pins (level-holding bus waveforms).
    "wait_k_bins": {"32-479", "480+"},
    # Default mantissa clamps only cover exponents 0/1 (keeps a default
    # regression's cycle cost bounded; exponent 3 reaches ~16.7M cycles).
    # Reachable via STIM_PROFILE=wide_timing (delay exp 3 also needs
    # MAX_CYCLES=50000) -- expected-open for the DEFAULT generator only.
    "delay_exp_bins": {"2", "3"},
    "wait_exp_bins": {"2", "3"},
    # LOOP counters are always seeded by LDI 1-8 and protected from body
    # writes (forbid_write_reg), so Rd=0 on LOOP entry never happens.
    "loop_bins": {"wrap_from_0"},
    # Default generator never nests LOOP/CALL in a LOOP body (random_gen.py
    # header). branch_in_loop IS reached by default since the WAIT-tie
    # closure burst's BNE sits inside its retry loop, so it's not listed.
    # Target of STIM_PROFILE=nested_flow.
    "loop_nest_bins": {"depth2", "depth3+", "call_in_loop"},
}

# Bins each stimulus profile (test/stim/) exists to reach. Gated with
# --gate --profile NAME. Keep in sync with test/stim/AGENT_CONTRACT.md.
PROFILE_REQUIRED = {
    "protocol_pins": {"wait_bins.timeout", "flag_writer_bins.WAIT.1",
                      "wait_k_bins.32-479", "wait_k_bins.480+"},
    "wide_timing": {"delay_exp_bins.2", "wait_exp_bins.2", "wait_exp_bins.3"},
    "illegal_mix": {"opcode_bins.ILLEGAL", "debug_flag_bins.illegal_op"},
    "nested_flow": {"loop_nest_bins.depth2", "loop_nest_bins.depth3+",
                    "loop_nest_bins.branch_in_loop", "loop_nest_bins.call_in_loop"},
}

META_KEYS = {"seed", "commit_count"}


def load_files(cov_dir: str) -> list[dict]:
    records = []
    for p in sorted(glob.glob(os.path.join(cov_dir, "seed_*.json"))):
        with open(p) as fh:
            records.append(json.load(fh))
    return records


def merge(records: list[dict]) -> dict:
    agg: dict = {"seeds": len(records), "commit_count": 0}
    for d in records:
        agg["commit_count"] += d.get("commit_count", 0)
        for section, bins in d.items():
            if section in META_KEYS:
                continue
            tgt = agg.setdefault(section, {})
            for k, v in bins.items():
                tgt[k] = tgt.get(k, 0) + v
    return agg


def print_section(section: str, bins: dict) -> tuple[list[str], list[str]]:
    hit = sum(1 for v in bins.values() if v > 0)
    print(f"\n{section} ({hit}/{len(bins)} hit):")
    real_open, expected_open = [], []
    expected = EXPECTED_OPEN.get(section, set())
    for k, v in bins.items():
        tag = "HIT     " if v > 0 else ("OPEN(ok)" if k in expected else "OPEN    ")
        print(f"  [{tag}] {k:<18} {v:>8}")
        if v == 0:
            (expected_open if k in expected else real_open).append(f"{section}.{k}")
    return real_open, expected_open


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("cov_dir", nargs="?", default=os.environ.get("COV_DIR", "/tmp/seq_coverage"))
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--profile", default=os.environ.get("STIM_PROFILE", ""))
    args = ap.parse_args()
    if args.profile and args.profile not in PROFILE_REQUIRED:
        print(f"ERROR: no PROFILE_REQUIRED entry for profile {args.profile!r}", file=sys.stderr)
        return 1
    cov_dir = args.cov_dir
    records = load_files(cov_dir)
    if not records:
        print(f"No coverage files in {cov_dir} -- nothing to merge.")
        return 1 if args.gate else 0

    agg = merge(records)
    W = 64
    print(f"\n{'=' * W}")
    print(f"Coverage Closure Report -- {agg['seeds']} seeds, {agg['commit_count']} commits")
    print("=" * W)

    real_open: list[str] = []
    expected_open: list[str] = []
    total = hit = 0
    for section, bins in agg.items():
        if section in META_KEYS or section == "seeds":
            continue
        ro, eo = print_section(section, bins)
        real_open += ro
        expected_open += eo
        total += len(bins)
        hit += sum(1 for v in bins.values() if v > 0)

    real_total = total - len(expected_open)
    print(f"\n{'=' * W}")
    print(f"TOTAL: {hit}/{total} bins hit ({100 * hit // total if total else 0}%)")
    print(f"REAL (excluding expected-open): {hit}/{real_total} ({100 * hit // real_total if real_total else 0}%)")
    if real_open:
        print(f"Open (unexpected -- investigate): {', '.join(real_open)}")
    if expected_open:
        print(f"Open (expected -- see EXPECTED_OPEN): {', '.join(expected_open)}")
    print("=" * W)

    if not args.gate:
        return 0
    if args.profile:
        hit_keys = {f"{s}.{k}" for s, b in agg.items() if isinstance(b, dict) for k, v in b.items() if v > 0}
        missing = sorted(PROFILE_REQUIRED[args.profile] - hit_keys)
        label = f"profile {args.profile}"
    else:
        missing = real_open
        label = "default generator"
    if missing:
        print(f"COVERAGE GATE FAIL ({label}): {', '.join(missing)}")
        return 1
    print(f"COVERAGE GATE PASS ({label})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
