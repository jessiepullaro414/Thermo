"""
Builds a real VSSOP-10 (DGS0010A) footprint for U5 (ADS1118-Q1), replacing
the wrong bundled HVSSOP-10-1EP placeholder (which has an exposed thermal
pad the real DGS package doesn't have) flagged in build_schematic.py.

Where these numbers came from: TI's own ADS1118-Q1 datasheet (SBAS740B,
Oct 2015 / rev. May 2020, ti.com/lit/ds/symlink/ads1118-q1.pdf), package
outline drawing DGS0010A (TI drawing 4221984/A, 05/2015, JEDEC MO-187
variation BA per the drawing's own note 5) and its "Land Pattern Example"
(scale 10X, IPC-7351-based per note 6) - a complete, ready-to-use TI-
published land pattern, not re-derived from the package outline alone:
  - Body: 3.1/2.9mm x 3.1/2.9mm -> nominal 3.00 x 3.00mm
  - Pitch: 0.5mm, 10 pins, 5 per side (confirmed "8X 0.5" on the outline)
  - Land pattern pad size: 1.45mm (length) x 0.30mm (width)
  - Overall pad span, outer-to-outer: 4.4mm -> pad center X =
    +/-(4.4/2 - 1.45/2) = +/-1.475mm
Real pin numbering (standard SOIC-style CCW, confirmed against this
board's own schematic registration in build_schematic.py, which already
uses these real numbers): pins 1-5 down the LEFT side (SCLK, CS, GND,
AIN0, AIN1), pins 6-10 up the RIGHT side (AIN2, AIN3, VDD, DOUT/DRDY,
DIN). 5 rows/side at 0.5mm pitch, centered on Y=0: -1.0/-0.5/0/0.5/1.0.

Verify after running: `kicad-cli pcb upgrade` (or load in the KiCad
footprint editor) on the output file, then re-run build_pcb.py.
"""
import os
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "footprints", "TI_DGS0010A_VSSOP-10.pretty")
FP_NAME = "TI_DGS0010A_VSSOP-10_3x3mm_P0.5mm"
OUT_FILE = os.path.join(OUT_DIR, f"{FP_NAME}.kicad_mod")

PAD_X = 1.475
PAD_SIZE = (1.45, 0.30)
ROWS = [-1.0, -0.5, 0.0, 0.5, 1.0]

# (pad number, x_mm, y_mm) - size is the same PAD_SIZE for every pad
PADS = (
    [(i + 1, -PAD_X, y) for i, y in enumerate(ROWS)] +          # 1-5, left, top->bottom
    [(i + 6, PAD_X, y) for i, y in enumerate(reversed(ROWS))]   # 6-10, right, bottom->top
)

BODY = 3.0
COURTYARD_MARGIN = 0.25  # beyond the real MAX body (3.1mm), not the nominal 3.0mm


def u():
    return str(uuid.uuid4())


def build():
    os.makedirs(OUT_DIR, exist_ok=True)
    lines = []
    lines.append(f'(footprint "{FP_NAME}"')
    lines.append('\t(version 20260206)')
    lines.append('\t(generator "build_u5_footprint.py")')
    lines.append('\t(generator_version "10.0")')
    lines.append('\t(layer "F.Cu")')
    lines.append(f'\t(uuid "{u()}")')
    lines.append('\t(descr "TI ADS1118-Q1, VSSOP-10 (DGS0010A), 3x3mm body, 0.5mm pitch, no exposed pad - TI package drawing 4221984/A 05/2015 (JEDEC MO-187 BA), land pattern per TI\'s own Land Pattern Example")')
    lines.append('\t(tags "TI VSSOP DGS ADS1118")')
    lines.append(f'\t(property "Reference" "REF**" (at 0 -2.2 0) (layer "F.SilkS") (uuid "{u()}")')
    lines.append('\t\t(effects (font (size 1 1) (thickness 0.15)))')
    lines.append('\t)')
    lines.append(f'\t(property "Value" "{FP_NAME}" (at 0 2.2 0) (layer "F.Fab") (uuid "{u()}")')
    lines.append('\t\t(effects (font (size 1 1) (thickness 0.15)))')
    lines.append('\t)')

    hx, hy = BODY / 2, BODY / 2
    corners = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy), (-hx, -hy)]
    for (x0, y0), (x1, y1) in zip(corners, corners[1:]):
        lines.append(f'\t(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.1) (type solid)) (layer "F.Fab") (uuid "{u()}"))')

    cx, cy = hx + COURTYARD_MARGIN + (3.1 - BODY) / 2, hy + COURTYARD_MARGIN + (3.1 - BODY) / 2
    ccorners = [(-cx, -cy), (cx, -cy), (cx, cy), (-cx, cy), (-cx, -cy)]
    for (x0, y0), (x1, y1) in zip(ccorners, ccorners[1:]):
        lines.append(f'\t(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{u()}"))')

    # Pin-1 marker: small silkscreen dog-ear clear of pin 1's pad, top-left
    lines.append(f'\t(fp_line (start {-hx} {-hy - 0.3}) (end {-hx + 0.4} {-hy - 0.3}) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{u()}"))')
    lines.append(f'\t(fp_line (start {-hx} {-hy - 0.3}) (end {-hx} {-hy}) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{u()}"))')

    sx, sy = PAD_SIZE
    for num, x, y in PADS:
        lines.append(
            f'\t(pad "{num}" smd roundrect (at {x} {y}) (size {sx} {sy}) '
            f'(layers "F.Cu" "F.Paste" "F.Mask") (roundrect_rratio 0.25) (uuid "{u()}"))'
        )

    lines.append(
        '\t(model "${KIPRJMOD}/3dmodels/TI_DGS0010A_VSSOP-10_3x3mm.step"\n'
        '\t\t(offset (xyz 0 0 0))\n'
        '\t\t(scale (xyz 1 1 1))\n'
        '\t\t(rotate (xyz 0 0 0))\n'
        '\t)'
    )
    lines.append(')')
    content = "\n".join(lines) + "\n"
    with open(OUT_FILE, "w", newline="\n") as f:
        f.write(content)
    print("Wrote", OUT_FILE)


if __name__ == "__main__":
    build()
