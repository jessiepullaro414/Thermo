"""
Exports everything a JLCPCB PCB + assembly order needs, from the current
Thermo.kicad_sch / Thermo.kicad_pcb:

  fab_output/            gerbers + Excellon drill (kicad-cli)
  Thermo_gerbers.zip     the same, zipped for upload
  fab_output/Thermo-JLC-BOM.csv   Comment, Designator, Footprint, LCSC Part #
  fab_output/Thermo-JLC-CPL.csv   Designator, Mid X, Mid Y, Layer, Rotation

The BOM is built from each part's LCSC field (set in build_schematic.py),
NOT from its Value text. Value-only matching is what JLCPCB's tool does on
its own, and on the first quote (2026-10-02) it put a 10V cap on the 12V
rail and a 150mA signal inductor in the buck. A part with no LCSC field is
deliberately left OUT of both files - those are the parts the user fits by
hand (F1 holder, J4/J5/J6 connectors, U1 S32K144, which JLCPCB doesn't stock)
or that aren't parts at all (J2 is Tag-Connect pads) - and they're listed at
the end so nothing is dropped silently.

Rotation: no per-package rotation corrections are applied. JLCPCB's zero-
orientation convention differs from KiCad's for some packages, and a wrong
"correction" is worse than none - order with "Confirm Parts Placement: Yes"
and check JLCPCB's placement preview before approving.
"""
import csv
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
SCH = os.path.join(HERE, "Thermo.kicad_sch")
PCB = os.path.join(HERE, "Thermo.kicad_pcb")
OUT = os.path.join(HERE, "fab_output")
ZIP = os.path.join(HERE, "Thermo_gerbers.zip")
LAYERS = "F.Cu,In1.Cu,In2.Cu,In3.Cu,In4.Cu,B.Cu,F.Paste,B.Paste,F.Silkscreen,B.Silkscreen,F.Mask,B.Mask,Edge.Cuts"


def find_kicad_cli():
    exe = shutil.which("kicad-cli")
    if exe:
        return exe
    for v in ("10.0", "9.0", "8.0"):
        p = rf"C:\Program Files\KiCad\{v}\bin\kicad-cli.exe"
        if os.path.isfile(p):
            return p
    raise SystemExit("kicad-cli not found")


def run(cli, *args):
    r = subprocess.run([cli, *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"kicad-cli {' '.join(args[:3])} failed:\n{r.stderr}")


def natural(ref):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref)]


def main():
    # Release gate (2026-10-04): refuse to produce order files from a board
    # that isn't fully routed and DRC-clean - stale or failing fab files are
    # how the 2026-10-02 quote ended up describing a board that didn't exist.
    gate = subprocess.run([sys.executable, os.path.join(HERE, "run_drc.py")],
                          capture_output=True, text=True)
    if gate.returncode != 0:
        print(gate.stdout[-1500:])
        raise SystemExit("export_fab: board fails the DRC release gate - no fab files written")
    cli = find_kicad_cli()
    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    os.makedirs(OUT)

    # --- gerbers + drill ---------------------------------------------------
    run(cli, "pcb", "export", "gerbers", "--layers", LAYERS, "-o", OUT + os.sep, PCB)
    run(cli, "pcb", "export", "drill", "--format", "excellon", "--drill-origin", "plot",
        "--excellon-separate-th", "-o", OUT + os.sep, PCB)
    fab_files = sorted(f for f in os.listdir(OUT) if not f.endswith(".csv"))
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as z:
        for f in fab_files:
            z.write(os.path.join(OUT, f), f)
    print(f"gerbers: {len(fab_files)} files -> {ZIP}")

    # --- LCSC numbers from the schematic's own netlist ---------------------
    net = os.path.join(OUT, "_netlist.net")
    run(cli, "sch", "export", "netlist", "--format", "kicadsexpr", "-o", net, SCH)
    text = open(net, encoding="utf-8").read()
    os.remove(net)
    parts = {}   # ref -> (value, footprint, lcsc or None)
    for block in re.split(r"\(comp\s", text)[1:]:
        ref = re.search(r'\(ref "([^"]+)"\)', block).group(1)
        value = re.search(r'\(value "([^"]*)"\)', block).group(1)
        fp = re.search(r'\(footprint "([^"]*)"\)', block)
        lcsc = re.search(r'\(name "LCSC"\)\s*"([^"]+)"', block) or \
            re.search(r'\(name "LCSC"\)\s*\(value "([^"]+)"\)', block)
        parts[ref] = (value, fp.group(1).split(":")[-1] if fp else "", lcsc.group(1) if lcsc else None)

    # --- BOM, grouped by LCSC number ----------------------------------------
    groups = OrderedDict()
    for ref in sorted(parts, key=natural):
        value, fp, lcsc = parts[ref]
        if lcsc:
            groups.setdefault(lcsc, {"refs": [], "value": value, "fp": fp})["refs"].append(ref)
    with open(os.path.join(OUT, "Thermo-JLC-BOM.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for lcsc, g in groups.items():
            w.writerow([g["value"], ",".join(g["refs"]), g["fp"], lcsc])

    # --- CPL from kicad-cli's own position export ---------------------------
    pos = os.path.join(OUT, "_pos.csv")
    run(cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both", "-o", pos, PCB)
    rows = list(csv.DictReader(open(pos, encoding="utf-8")))
    os.remove(pos)
    placed = 0
    with open(os.path.join(OUT, "Thermo-JLC-CPL.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        for r in sorted(rows, key=lambda r: natural(r["Ref"])):
            if r["Ref"] in parts and parts[r["Ref"]][2]:
                w.writerow([r["Ref"], f'{float(r["PosX"]):.4f}mm', f'{float(r["PosY"]):.4f}mm',
                            "Top" if r["Side"] == "top" else "Bottom", f'{float(r["Rot"]):.0f}'])
                placed += 1

    assembled = sum(len(g["refs"]) for g in groups.values())
    assert placed == assembled, f"CPL has {placed} placements but BOM has {assembled} parts"
    left_out = sorted((r for r, p in parts.items() if not p[2]), key=natural)
    print(f"JLC BOM: {len(groups)} lines / {assembled} parts; CPL: {placed} placements")
    print(f"not assembled by JLCPCB (no LCSC field - fit by hand): {', '.join(left_out)}")


if __name__ == "__main__":
    main()
