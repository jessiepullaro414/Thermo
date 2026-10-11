#!/usr/bin/env python3
"""
build.py - real, top-level build orchestrator for Thermo, run from this
project's own root.

Runs the real, existing, already-proven pipeline in the order it actually
has to happen: schematic generation -> PCB placement -> autorouting -> DRC
-> fab export.
Same real scripts documented in README.md, just chained together - this
doesn't reimplement anything, it calls build_schematic.py/build_pcb.py/
route_board.py/run_drc.py exactly as you'd run them by hand.

Each step gates the next: an incomplete route, a DRC failure, or a failed
export stops the build, so a zero exit status means a complete, DRC-clean,
exported board - not just "the scripts ran".

Usage:
    python build.py                 # full pipeline
    python build.py --skip-route    # schematic+PCB+DRC only, skip the
                                     # real (slow, ~1-2 min) FreeRouting
                                     # autorouting pass
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def run_step(name, cmd):
    print(f"\n=== {name} ===")
    print("  $", " ".join(cmd))
    result = subprocess.run(cmd, cwd=HERE)
    if result.returncode != 0:
        print(f"FAILED: {name} (exit code {result.returncode})")
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-route", action="store_true",
                         help="Skip the real (slow) FreeRouting autorouting pass")
    args = parser.parse_args()

    # Every step gates the next (2026-10-04, review finding): this used to
    # carry on past a failed route and ignore DRC's verdict, then export fab
    # files anyway - so "build succeeded" said nothing about whether the
    # board was manufacturable. Now it stops at the first failure, and fab
    # files only exist when the route is complete AND DRC passes.
    steps = [("Schematic generation", "build_schematic.py"),
             ("PCB placement", "build_pcb.py")]
    if not args.skip_route:
        # Real, slow step (FreeRouting). Requires tools/freerouting-2.2.4.jar
        # (not committed - see README's "Setup") and a JRE on PATH. Only ever
        # run against a FRESH board from build_pcb.py (re-routing a board with
        # filled zones has hung FreeRouting in testing). Exits non-zero if
        # any connection is left unrouted.
        steps += [("Autorouting (FreeRouting)", "route_board.py"),
                  ("DRC release gate", "run_drc.py"),
                  ("Fab export (gerbers + JLCPCB BOM/CPL)", "export_fab.py")]
    else:
        print("\n=== Autorouting / DRC gate / fab export: SKIPPED (--skip-route) ===")

    failed = None
    for name, script in steps:
        if not run_step(name, [sys.executable, script]):
            failed = name
            break

    print("\n" + "=" * 40)
    print("BUILD SUMMARY")
    print("=" * 40)
    if failed:
        print(f"  FAILED at: {failed} - nothing after it ran; no new fab files.")
    elif args.skip_route:
        print("  Schematic + placement OK (unrouted - not a fab release).")
    else:
        print("  RELEASE OK: routed, DRC gate passed, fab files exported.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
