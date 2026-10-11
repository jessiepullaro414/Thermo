"""
Builds a real VQFN-24 (RGE0024N) footprint for U6 (DRV8434A-Q1) with the
CORRECT exposed-pad size, replacing the two flagged-as-unconfirmed bundled
candidates (RGE0024C, EP 2.1x2.1mm; RGE0024H, EP 2.7x2.7mm) that
build_schematic.py had picked between without verification.

Real number, verified against TI's own DRV8434A-Q1 datasheet (SLOSEC6,
Aug 2024, ti.com/lit/ds/symlink/drv8434a-q1.pdf), package outline drawing
RGE0024N (TI drawing 4224736/A, 12/2018): exposed thermal pad
**2.45mm x 2.45mm +/-0.1mm** - a THIRD value, matching neither bundled
candidate. TI's RGE-suffix system uses the letter suffix specifically to
denote different EP sizes on an otherwise identical 4x4mm/0.5mm-pitch/
24-pin body - confirmed by both candidates sharing every other dimension
(perimeter pad size/position, body outline, courtyard) and differing only
in EP size and its paste-subdivision. This part's real suffix is "N", not
"C" or "H", with EP=2.45mm - not a guess, TI's own drawing states it
directly and unambiguously.

*** RESOLVED 2026-10-02 ***: every dimension below now comes straight from
TI's own "EXAMPLE BOARD LAYOUT" and "EXAMPLE STENCIL DESIGN" pages for
RGE0024N (4224736/A, SLOSEC6 pages 41-42, read from the real PDF's text
layer, not OCR): 24X pads 0.6 x 0.25mm, opposite pad rows 3.8mm apart
center-to-center (so pad centers 1.9mm from body center), EP land 2.45 x
2.45mm, and EP paste as 4 X 1.08mm squares on a 0.64mm offset (78%
coverage). Nothing is reused from RGE0024C or interpolated any more - the
historical note below is kept for context only.

Scope of what's DIRECTLY verified vs. interpolated (HISTORICAL, pre-fix):
  - EP size (2.45 x 2.45mm): direct from TI's real package drawing, high
    confidence.
  - Perimeter pad geometry (position/size for pins 1-24): this build
    reuses the ALREADY-BUNDLED RGE0024C footprint's perimeter pad
    geometry UNCHANGED, on the basis that the C/H suffix variants (both
    built by KiCad's own footprint-generator project from real TI
    drawings) share identical perimeter geometry and differ ONLY in EP -
    a separate research pass's raw extracted text for THIS part's own
    land-pattern pad dimensions came back different-looking (0.60x0.25mm
    vs the bundled 0.875x0.25/0.825x0.25mm) but ambiguous enough (a
    partially-garbled dimension-chain description, not a clean vector
    read) that trusting it over the two already-verified real bundled
    footprints risked introducing a WORSE error than the gap it would
    fix - same "don't trust scrambled OCR over a clean data source"
    judgment call build_u2_footprint.py's own docstring documents for a
    similar situation. If this ever needs re-verifying against the real
    vector drawing directly (not garbled text), flag it, don't just
    trust this comment forever.
  - EP paste-subdivision (the 4 small paste sub-pads inside the EP, for
    void-control during reflow): linearly interpolated between the C
    (EP=2.1, sub-pad 0.85mm, offset 0.525mm, rratio 0.25) and H (EP=2.7,
    sub-pad 1.09mm, offset 0.675mm, rratio 0.229358) bundled real values,
    evaluated at EP=2.45. A manufacturing nicety, not electrically/DRC
    significant - reasonable to interpolate without overclaiming
    precision.

Verify after running: `kicad-cli pcb upgrade` (or load in the KiCad
footprint editor) on the output file, then re-run build_pcb.py.
"""
import os
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "footprints", "TI_RGE0024N_VQFN-24.pretty")
FP_NAME = "TI_RGE0024N_VQFN-24-1EP_4x4mm_P0.5mm_EP2.45x2.45mm"
OUT_FILE = os.path.join(OUT_DIR, f"{FP_NAME}.kicad_mod")

EP_SIZE = 2.45

# Perimeter pads: TI land pattern example, 4224736/A - "24X (0.6)",
# "24X (0.25)", "2X (3.8)" row-to-row center spacing.
PERIM_OFFSET = 3.8 / 2   # pad center distance from body center
PERIM_LEN = 0.6          # pad length (radial direction)
PERIM_WID = 0.25         # pad width (tangential direction)
PERIM_PITCH = 0.5

# EP paste: TI stencil example, 4224736/A - "4X (1.08)" squares, "2X (0.64)"
# center offset from the EP center, 78% printed coverage.
PASTE_OFFSET = 0.64
PASTE_SIZE = 1.08
PASTE_RRATIO = 0.05 / 1.08   # TI's "(R0.05) TYP" corner radius

# Body/courtyard/pin-1 marker: identical between C and H (not EP-dependent
# at all), transcribed directly from the bundled RGE0024C footprint.
BODY = 4.0
Y_ROWS = [-1.25, -0.75, -0.25, 0.25, 0.75, 1.25]  # 6 pads/side, 0.5mm pitch


def u():
    return str(uuid.uuid4())


def perimeter_pads():
    pads = []
    # Left (pins 1-6, top->bottom), horizontal pads (long axis = X)
    for i, y in enumerate(Y_ROWS):
        pads.append((i + 1, -PERIM_OFFSET, y, PERIM_LEN, PERIM_WID))
    # Bottom-of-drawing side in KiCad's Y-down convention is actually the
    # TOP edge here (matches the bundled file's own pin7-12 placement at
    # positive Y with vertical pads): pins 7-12, left->right
    for i, y in enumerate(Y_ROWS):
        x = -1.25 + i * PERIM_PITCH
        pads.append((i + 7, x, PERIM_OFFSET, PERIM_WID, PERIM_LEN))
    # Right (pins 13-18, top->bottom mirrored, i.e. bottom->top of Y_ROWS reversed)
    for i, y in enumerate(reversed(Y_ROWS)):
        pads.append((i + 13, PERIM_OFFSET, y, PERIM_LEN, PERIM_WID))
    # pins 19-24, right->left along negative-Y edge
    for i, y in enumerate(Y_ROWS):
        x = 1.25 - i * PERIM_PITCH
        pads.append((i + 19, x, -PERIM_OFFSET, PERIM_WID, PERIM_LEN))
    return pads


def build():
    os.makedirs(OUT_DIR, exist_ok=True)
    lines = []
    lines.append(f'(footprint "{FP_NAME}"')
    lines.append('\t(version 20260206)')
    lines.append('\t(generator "build_u6_footprint.py")')
    lines.append('\t(generator_version "10.0")')
    lines.append('\t(layer "F.Cu")')
    lines.append(f'\t(uuid "{u()}")')
    lines.append('\t(descr "TI DRV8434A-Q1, VQFN-24 (RGE0024N), 4x4mm body, 0.5mm pitch, EP 2.45x2.45mm per TI package drawing 4224736/A 12/2018 - perimeter pad geometry reused from the bundled RGE0024C footprint, see build_u6_footprint.py for exactly what is/isn\'t independently verified")')
    lines.append('\t(tags "TI VQFN RGE0024N DRV8434A")')
    lines.append(f'\t(property "Reference" "REF**" (at 0 -3.33 0) (layer "F.SilkS") (uuid "{u()}")')
    lines.append('\t\t(effects (font (size 1 1) (thickness 0.15)))')
    lines.append('\t)')
    lines.append(f'\t(property "Value" "{FP_NAME}" (at 0 3.33 0) (layer "F.Fab") (uuid "{u()}")')
    lines.append('\t\t(effects (font (size 1 1) (thickness 0.15)))')
    lines.append('\t)')

    hx = hy = BODY / 2 - 0.4  # matches bundled file's fab outline notch style below
    # Fab outline: same notched-corner shape as the bundled RGE0024C file
    # (a plain square with one corner cut at the pin-1 end), transcribed
    # directly rather than re-derived.
    lines.append(
        '\t(fp_poly (pts (xy -1 -2) (xy 2 -2) (xy 2 2) (xy -2 2) (xy -2 -1)) '
        '(stroke (width 0.1) (type solid)) (fill no) (layer "F.Fab") (uuid "' + u() + '"))'
    )

    # Corner silkscreen marks + pin-1 triangle: transcribed directly from
    # the bundled RGE0024C footprint (body-relative, not EP-dependent).
    for (x0, y0, x1, y1) in [
        (-2.11, -2.11, -1.635, -2.11), (-2.11, -1.635, -2.11, -2.11),
        (-2.11, 2.11, -2.11, 1.635), (-1.635, 2.11, -2.11, 2.11),
        (1.635, -2.11, 2.11, -2.11), (2.11, -2.11, 2.11, -1.635),
        (2.11, 1.635, 2.11, 2.11), (2.11, 2.11, 1.635, 2.11),
    ]:
        lines.append(f'\t(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{u()}"))')
    lines.append(
        '\t(fp_poly (pts (xy -2.64 -1.25) (xy -2.97 -1.01) (xy -2.97 -1.49)) '
        '(stroke (width 0.12) (type solid)) (fill yes) (layer "F.SilkS") (uuid "' + u() + '"))'
    )

    # Courtyard: transcribed directly from the bundled RGE0024C footprint.
    for (x0, y0, x1, y1) in [
        (-2.63, -1.63, -2.25, -1.63), (-2.63, 1.63, -2.63, -1.63),
        (-2.25, -2.25, -1.63, -2.25), (-2.25, -1.63, -2.25, -2.25),
        (-2.25, 1.63, -2.63, 1.63), (-2.25, 2.25, -2.25, 1.63),
        (-1.63, -2.63, 1.63, -2.63), (-1.63, -2.25, -1.63, -2.63),
        (-1.63, 2.25, -2.25, 2.25), (-1.63, 2.63, -1.63, 2.25),
        (1.63, -2.63, 1.63, -2.25), (1.63, -2.25, 2.25, -2.25),
        (1.63, 2.25, 1.63, 2.63), (1.63, 2.63, -1.63, 2.63),
        (2.25, -2.25, 2.25, -1.63), (2.25, -1.63, 2.63, -1.63),
        (2.25, 1.63, 2.25, 2.25), (2.25, 2.25, 1.63, 2.25),
        (2.63, -1.63, 2.63, 1.63), (2.63, 1.63, 2.25, 1.63),
    ]:
        lines.append(f'\t(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.05) (type solid)) (layer "F.CrtYd") (uuid "{u()}"))')

    for num, x, y, sx, sy in perimeter_pads():
        lines.append(
            f'\t(pad "{num}" smd roundrect (at {x} {y}) (size {sx} {sy}) '
            f'(layers "F.Cu" "F.Mask" "F.Paste") (roundrect_rratio 0.25) (uuid "{u()}"))'
        )

    # EP paste sub-pads (4 quadrants, void-control per TI's own stencil guidance)
    for dx in (-1, 1):
        for dy in (-1, 1):
            lines.append(
                f'\t(pad "" smd roundrect (at {dx * PASTE_OFFSET} {dy * PASTE_OFFSET}) '
                f'(size {PASTE_SIZE} {PASTE_SIZE}) (layers "F.Paste") '
                f'(roundrect_rratio {PASTE_RRATIO}) (uuid "{u()}"))'
            )

    # EP copper/mask pad - the real, corrected 2.45x2.45mm value.
    lines.append(
        f'\t(pad "25" smd rect (at 0 0) (size {EP_SIZE} {EP_SIZE}) '
        f'(property pad_prop_heatsink) (layers "F.Cu" "F.Mask") (zone_connect 2) (uuid "{u()}"))'
    )

    lines.append(
        '\t(model "${KIPRJMOD}/3dmodels/TI_RGE0024N_VQFN-24_4x4mm.step"\n'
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
