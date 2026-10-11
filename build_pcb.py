"""
Generates Thermo.kicad_pcb from Thermo.kicad_sch: real footprints
(loaded from their actual .kicad_mod files, not reinvented) placed in
non-overlapping, section-grouped positions, with every pad assigned the net
name kicad-cli's own netlist export says it should have.

What this does NOT do: route copper. Placement groups parts sensibly (mirrors
the schematic's sections) so a human has a sane starting point, but this is a
netlist-correct *unrouted* board - same state "Update PCB from Schematic"
leaves you in before you route it yourself.

Requires: Thermo.kicad_sch to exist (run build_schematic.py first) and
kicad-cli to be installed (used for: netlist export as ground truth, and
`pcb upgrade` at the end to guarantee current-format output, same as
build_schematic.py does for the .kicad_sch).

*** ADAPTED FROM manifold-pcb (2026-08-10) ***
Started as a close-to-verbatim copy of the manifold-pcb sibling project
(same pattern the ecu-pcb sibling project used before it). Most of the
machinery below (skyline packer, footprint loading, mounting-hole
keepout, back-silkscreen logo, DRC/overlap/net-count self-checks) was
already generic and needed no changes. ONE section WAS Manifold-specific
and has been reworked here: Manifold's board-sizing model anchored
board_width on "J1", a large right-angle AMPSEAL connector (TE 776180-1)
whose real mechanical overhang past the board edge set the width floor.
Thermo has no such connector at all - its 4 real connectors (J2 SWD, J4
thermocouple, J5 stepper, J6 power) are all small, ordinary through-hole
headers with no special overhang/PCB-edge-marker geometry - so instead of
anchoring on one oversized part, board size here comes from a real width
SWEEP: total footprint area (all real parts, computed from their actual
bounding boxes, not guessed) tried across a spread of aspect ratios, each
one actually packed, keeping whichever produces the smallest real board
area. Same "don't hardcode what you can measure" discipline as
manifold-pcb's own J1_PCB_EDGE_Y fix, just applied to a board that has no
single part big enough to anchor on.
"""
import json
import os
import re
import shutil
import subprocess
import uuid as uuid_module

from kiutils.board import Board
from kiutils.footprint import Footprint
from kiutils.items.common import Net, Position
from kiutils.items.brditems import LayerToken
from kiutils.items.gritems import GrLine, GrArc, GrPoly

HERE = os.path.dirname(os.path.abspath(__file__))
SCH = os.path.join(HERE, "Thermo.kicad_sch")
PCB = os.path.join(HERE, "Thermo.kicad_pcb")
KICAD_FOOTPRINTS = r"C:\Program Files\KiCad\10.0\share\kicad\footprints"
PROJECT_FOOTPRINTS = os.path.join(HERE, "footprints")


def find_kicad_cli():
    exe = shutil.which("kicad-cli")
    if exe:
        return exe
    for candidate in [
        r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe",
    ]:
        if os.path.isfile(candidate):
            return candidate
    return None


KICAD_CLI = find_kicad_cli()
if not KICAD_CLI:
    raise SystemExit("kicad-cli not found - needed for netlist export and pcb upgrade")

# ---------------------------------------------------------------------------
# 1. Ground truth: real ref/footprint list from the schematic, real net
#    assignments from kicad-cli's own netlist export (not re-derived from the
#    generator script's internal state, so this catches drift between the two
#    files just like the schematic's own self-checks do).
# ---------------------------------------------------------------------------
from kiutils.schematic import Schematic
from kiutils.utils import sexpr

sch = Schematic.from_sexpr(sexpr.parse_sexp(open(SCH, encoding="utf-8").read()))
parts = {}  # ref -> {"footprint": "lib:name", "value": str, "uuid": str}
for inst in sch.schematicSymbols:
    ref = next(p.value for p in inst.properties if p.key == "Reference")
    if ref.startswith("#"):
        continue  # power-flag symbols aren't physical parts
    fp = next((p.value for p in inst.properties if p.key == "Footprint"), "")
    val = next((p.value for p in inst.properties if p.key == "Value"), "")
    parts[ref] = {"footprint": fp, "value": val, "uuid": inst.uuid}

NETLIST_PATH = os.path.join(os.environ.get("TEMP", HERE), "thermo_netlist_for_pcb.net")
result = subprocess.run([KICAD_CLI, "sch", "export", "netlist", "--format", "kicadsexpr",
                         "--output", NETLIST_PATH, SCH], capture_output=True, text=True)
if result.returncode != 0:
    raise SystemExit(f"netlist export failed: {result.stderr}")

netlist_txt = open(NETLIST_PATH, encoding="utf-8").read()
pad_net = {}  # (ref, pin) -> net_name
net_names = []
for block in re.split(r"\(net\s", netlist_txt)[1:]:
    name = re.search(r'\(name "([^"]+)"\)', block).group(1).lstrip("/")
    nodes = re.findall(r'\(ref "([^"]+)"\)\s*\(pin "([^"]+)"\)', block)
    if len(nodes) < 2:
        continue  # shouldn't happen (schematic validated earlier), skip defensively
    net_names.append(name)
    for ref, pin in nodes:
        pad_net[(ref, pin)] = name

print(f"Loaded {len(parts)} real parts and {len(net_names)} nets from the schematic/netlist.")

# ---------------------------------------------------------------------------
# 2. Footprint loading
# ---------------------------------------------------------------------------
def load_footprint(lib_colon_name):
    lib, _, name = lib_colon_name.partition(":")
    project_path = os.path.join(PROJECT_FOOTPRINTS, f"{lib}.pretty", f"{name}.kicad_mod")
    if os.path.isfile(project_path):
        path = project_path
    else:
        path = os.path.join(KICAD_FOOTPRINTS, f"{lib}.pretty", f"{name}.kicad_mod")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"footprint file not found: {path}")
    fp = Footprint.from_file(path)
    fp.libId = lib_colon_name
    return fp


def footprint_bbox(fp):
    """Bounding box (min/max X/Y) from this footprint's pads AND silkscreen/
    courtyard graphics, in its own local (unplaced) coordinate frame. Pads
    alone undersell the real extent of parts with a body/shroud silkscreen
    outline that sticks out past their pad positions - manifold-pcb's own
    J1 (a right-angle through-hole connector) is the part that originally
    surfaced this (confirmed via DRC: pad-only bbox produced repeated
    silk-clipped-by-board-edge findings no amount of extra margin fully
    cleared, because the margin was being measured from the wrong box) -
    but the fix is generic and applies to any such part, not just J1."""
    xs, ys = [], []
    for pad in fp.pads:
        hw, hh = pad.size.X / 2, pad.size.Y / 2
        xs += [pad.position.X - hw, pad.position.X + hw]
        ys += [pad.position.Y - hh, pad.position.Y + hh]
    for item in fp.graphicItems:
        if hasattr(item, "start") and hasattr(item, "end"):
            xs += [item.start.X, item.end.X]
            ys += [item.start.Y, item.end.Y]
        elif hasattr(item, "coordinates"):
            xs += [p.X for p in item.coordinates]
            ys += [p.Y for p in item.coordinates]
        elif hasattr(item, "center"):
            r = ((item.end.X - item.center.X) ** 2 + (item.end.Y - item.center.Y) ** 2) ** 0.5
            xs += [item.center.X - r, item.center.X + r]
            ys += [item.center.Y - r, item.center.Y + r]
    if not xs:
        return (-2, -2, 2, 2)
    return (min(xs), min(ys), max(xs), max(ys))


def local_to_board_bbox(lx0, ly0, lx1, ly1, x, y, angle):
    """Local footprint-space bbox -> absolute board-space bbox, using the
    same local->board position transform established elsewhere in this file
    for a 90deg rotation: (lx, ly) -> (ly, -lx) relative to the footprint's
    own placement (x, y). Needed for the Value-label lane assignment below,
    which has to compare DIFFERENT footprints' absolute extents against each
    other - unlike ref_label_pos/the pad-angle fix, which only ever needed a
    single part's own local frame."""
    corners = [(lx0, ly0), (lx1, ly0), (lx1, ly1), (lx0, ly1)]
    if angle == 90:
        corners = [(ly, -lx) for lx, ly in corners]
    xs = [x + cx for cx, cy in corners]
    ys = [y + cy for cx, cy in corners]
    return min(xs), min(ys), max(xs), max(ys)


def rotated_bbox(bbox, angle):
    """Local bbox -> bbox after KiCad's "at x y 90" rotation, which maps
    local (x, y) -> (y, -x) (see skyline_pack's note on how that was
    confirmed against real DRC)."""
    x0, y0, x1, y1 = bbox
    return (y0, -x1, y1, -x0) if angle == 90 else bbox


# ---------------------------------------------------------------------------
# 2b. Clusters: an IC plus the parts that have to sit AT its pins.
#
# Added 2026-10-02 (pre-fab review). The skyline packer below optimizes area
# and nothing else - it has no idea which parts connect to which - and on the
# board as first ordered-for-quote it had put the buck's input cap 26mm from
# U2's VIN pins, its output caps 26mm from L1, U6's charge-pump cap 48mm
# from CPH/CPL and its VM decoupling 51mm from the VM pin. Every one of those
# is a part whose datasheet says "as close as possible" because it closes a
# high-di/dt loop; at those distances the buck rings or goes unstable and the
# driver's charge pump runs on trace inductance. Same lesson this file
# already learned for J4/U5 and U6/J5: a placement requirement has to be a
# real input to the placer, not a hope about where the packer drops things.
#
# Each satellite names the anchor SIDE it belongs on (anchor-local frame,
# unrotated, KiCad Y-down: 'T' = -Y), the coordinate ALONG that side it
# should be centered on (the target pad's own coordinate, read from the
# real footprint), and its rotation (0 or 90 - the only two this file's
# transforms support). place_cluster() then puts each one as close to that
# spot as it can without overlapping anything already in the cluster,
# sliding along the side first and stepping out a row only if it must.
# The whole cluster is then ONE item to the packer (never rotated, so the
# side assignments stay true).
# ---------------------------------------------------------------------------
CLUSTER_GAP = 0.3   # courtyard-to-courtyard clearance inside a cluster
# Per-cluster override: U6's 0.5mm-pitch pins need routing ROOM between its
# satellites, not just non-overlap - at 0.3mm FreeRouting failed one-hop
# links like TRQ_CNT -> C23 that had nowhere to squeeze a trace through.
CLUSTER_GAP_BY_ANCHOR = {"U6": 0.8}
CLUSTERS = {
    # LMR33630 (RNX): VIN/PGND pairs on both sides at y=-0.475/-1.126, SW
    # exits the top (pad 12), BOOT/SW(NC) left-bottom, VCC/FB on the bottom.
    # Order matters - earlier entries get first pick of the space. L1 goes
    # first: the SW node is the noisiest copper on the board and must be the
    # shortest, so the HF caps slide out of its way, not the other way round.
    "U2": [("L1", "T", 0.0, 0), ("C25", "L", -0.8, 90), ("C26", "R", -0.8, 90),
           ("C11", "L", 0.425, 90),
           ("C12", "B", -0.5, 0), ("R3", "B", 0.5, 0), ("R2", "B", 1.5, 0),
           ("C1", "R", 1.5, 90), ("C29", "B", 2.5, 0),
           ("C2", "T", 6.0, 90), ("C27", "T", 9.0, 90), ("C28", "T", 12.0, 90)],
    # TLV733P: OUT is pin 5 (right, top).
    "U4": [("C3", "R", -0.95, 90)],
    # LM74700: VCAP pin 1 (left top) to ANODE; GATE pin 5 drives Q1.
    "U3": [("C10", "L", -0.95, 90), ("Q1", "R", 0.0, 0)],
    # S32K144: VDD/VDDA/VREFH/VSS/EXTAL/XTAL are pins 7-12, all left side
    # (y = -0.75..1.75); second VDD/VSS pair is pins 40/41 on the right;
    # RESET is pin 63 on the top edge.
    "U1": [("Y1", "L", 1.5, 0), ("C6", "L", -0.5, 90), ("C8", "L", 0.0, 90),
           ("C4", "L", 3.5, 90), ("C5", "L", -2.5, 90), ("L2", "L", -4.5, 90),
           ("C7", "R", 0.0, 90), ("R1", "T", -3.25, 0),
           # SPI_CS pull-up: a pull-up works anywhere on its net, and at U5's
           # end it left U1 pin 34 -> R11 as the one link FreeRouting couldn't
           # finish. Next to the driving pin (34, right side, y=3.25) instead.
           ("R11", "R", 3.25, 90)],
    # ADS1118: AIN0 = pin 4 (left, y=0.5), CS = pin 2 (left, y=-0.5),
    # VDD = pin 8 (right, y=0).
    # AIN1 = pin 5 (left, y=1.0) reads VPULL through R14/C30; D2 feeds VPULL.
    "U5": [("C24", "L", 0.5, 90), ("R13", "L", 2.5, 90),
           ("C30", "L", 1.0, 90), ("R14", "L", 3.5, 90),
           ("C13", "R", 0.0, 90), ("R12", "R", 2.5, 90), ("D2", "R", -2.5, 90)],
    # DRV8434A (RGE0024N): VM pin 1 left-top, VM pin 8 bottom, CPL/CPH/VCP
    # pins 22/23/24 on the top edge, DVDD pin 10 and VREF pin 12 bottom,
    # TRQ_CNT pin 15 right. Motor outputs (pins 3-6, left) are left clear.
    # ESCAPE LANES matter as much as proximity: the first version put C20/C19
    # across the top edge and C22 across the bottom, which walled in nSLEEP
    # (pin 21, top, x=0.25) and nFAULT (pin 11, bottom, x=0.75) - FreeRouting
    # failed exactly those two nets on 6 of 6 attempts. Now the top caps sit
    # left of x=0 and right of x=1.75 (DIR/ENABLE/nSLEEP at x=1.25/0.75/0.25
    # escape straight up between them), and the bottom caps all sit left of
    # x=0 (DVDD/nFAULT/VREF at x=0.25/0.75/1.25 escape straight down).
    "U6": [("C20", "T", -0.75, 90), ("C21", "T", -2.5, 90), ("C19", "T", 4.0, 0),
           ("C17", "L", -2.5, 90), ("C18", "B", -0.75, 90),
           # Right side = the control pins (STEP/DIR side of the chip), so it
           # stays clear except C23, parked BELOW the pin row (y=3.0) with
           # a short hop from TRQ_CNT; the VREF divider moved to the bottom
           # by VREF (pin 12, x=1.25).
           ("C23", "R", 3.0, 90), ("R4", "B", 2.0, 90), ("R5", "B", 3.6, 90),
           # C22 (DVDD) moved off the bottom-left corner: it sat in the
           # motor phases' path down to J5 and left AOUT2 as the one
           # unroutable net. DVDD is also on pin 13 (right side, y=1.25,
           # strapped M0), so it bypasses just as well from below that row.
           ("C22", "R", 4.6, 90)],
}
SATELLITES = {s[0]: anchor for anchor, sats in CLUSTERS.items() for s in sats}
cluster_members = {}   # anchor -> {sat: (dx, dy, angle)} relative to anchor origin
cluster_bbox = {}      # anchor -> bbox of the whole cluster, anchor-origin frame


def _boxes_hit(a, b, gap):
    return (a[0] < b[2] + gap and b[0] < a[2] + gap and
            a[1] < b[3] + gap and b[1] < a[3] + gap)


def place_cluster(anchor, sats):
    CLUSTER_GAP = CLUSTER_GAP_BY_ANCHOR.get(anchor, globals()["CLUSTER_GAP"])
    a_box = footprint_bbox(load_footprint(parts[anchor]["footprint"]))
    placed_boxes = [a_box]
    members = {}
    for ref, side, along, angle in sats:
        x0, y0, x1, y1 = rotated_bbox(footprint_bbox(load_footprint(parts[ref]["footprint"])), angle)
        w, h = x1 - x0, y1 - y0
        best = None
        # Candidate spots: rows outward from the anchor, and slides along the
        # side in 0.25mm steps. Cost = slide distance + a row penalty, so a
        # part only steps out a row when sliding would take it further away.
        for row in range(4):
            for k in range(0, 81):
                slide = (k + 1) // 2 * 0.25 * (1 if k % 2 else -1)
                cost = abs(slide) + row * 3.0
                if best is not None and cost >= best[0]:
                    continue
                c = along + slide
                # Row 0 hugs the anchor; each further row steps out by this
                # part's own depth plus the gap.
                depth = (w if side in "LR" else h) + CLUSTER_GAP
                if side == "L":
                    bx1 = a_box[0] - CLUSTER_GAP - row * depth
                    box = (bx1 - w, c - h / 2, bx1, c + h / 2)
                elif side == "R":
                    bx0 = a_box[2] + CLUSTER_GAP + row * depth
                    box = (bx0, c - h / 2, bx0 + w, c + h / 2)
                elif side == "T":
                    by1 = a_box[1] - CLUSTER_GAP - row * depth
                    box = (c - w / 2, by1 - h, c + w / 2, by1)
                else:
                    by0 = a_box[3] + CLUSTER_GAP + row * depth
                    box = (c - w / 2, by0, c + w / 2, by0 + h)
                if any(_boxes_hit(box, pb, CLUSTER_GAP) for pb in placed_boxes):
                    continue
                best = (cost, box)
        if best is None:
            raise RuntimeError(f"cluster {anchor}: no free spot for {ref} on side {side}")
        box = best[1]
        placed_boxes.append(box)
        # Footprint origin such that its rotated bbox lands on `box`.
        members[ref] = (round(box[0] - x0, 3), round(box[1] - y0, 3), angle)
    cluster_members[anchor] = members
    cluster_bbox[anchor] = (min(b[0] for b in placed_boxes), min(b[1] for b in placed_boxes),
                            max(b[2] for b in placed_boxes), max(b[3] for b in placed_boxes))


for _anchor, _sats in CLUSTERS.items():
    place_cluster(_anchor, _sats)
    _b = cluster_bbox[_anchor]
    print(f"cluster {_anchor}: {len(_sats)} satellites, {_b[2] - _b[0]:.1f} x {_b[3] - _b[1]:.1f}mm")


def item_bbox(ref):
    """What the packer sees: a cluster's whole extent for an anchor, the
    part's own footprint bbox otherwise."""
    if ref in cluster_bbox:
        return cluster_bbox[ref]
    return footprint_bbox(load_footprint(parts[ref]["footprint"]))


# ---------------------------------------------------------------------------
# 3. Board scaffold
# ---------------------------------------------------------------------------
board = Board.create_new()

# 6-layer stackup (2026-10-04, user decision): F.Cu(0)/B.Cu(31) come from
# create_new(); four inner layers go in at ordinals 1-4.
#   F.Cu   signal + parts
#   In1.Cu GND plane  (solid - route_board.py won't route on it)
#   In2.Cu signal
#   In3.Cu signal
#   In4.Cu +3V3 plane (solid - route_board.py won't route on it)
#   B.Cu   signal
# Every signal layer sits next to a solid plane. Was 4-layer with In1/In2 as
# "planes" that the router actually ran traces through (review finding:
# slotted ground); keeping In1 solid on 4 layers left 9 connections the
# autorouter couldn't finish around U6's 0.5mm-pitch pins, so the user chose
# 2 more layers over a slotted plane or hand-routing.
for _ord, _name in ((1, "In1.Cu"), (2, "In2.Cu"), (3, "In3.Cu"), (4, "In4.Cu")):
    board.layers.insert(_ord, LayerToken(ordinal=_ord, name=_name, type='signal'))

net_registry = {}  # name -> number
def net_number(name):
    if name not in net_registry:
        n = len(net_registry) + 1
        net_registry[name] = n
        board.nets.append(Net(number=n, name=name))
    return net_registry[name]


# ---------------------------------------------------------------------------
# 4. Placement: a single skyline bin-pack across ALL real parts at once. No
#    single part on this board is disproportionately larger than the rest
#    (unlike manifold-pcb's J1) - there's no anchor part to pack "against",
#    every part is just another item for the shared skyline profile.
#
#    An earlier version split parts into two independent blocks ("actives"
#    column + "caps" grid) sized by a pre-computed proportional-area target,
#    then tried to drop small headers into whatever rectangular gap that
#    pairing left. That structurally can't reach true density: caps are
#    small and uniform and pack far more efficiently per mm^2 than actives,
#    so even a "correct" area-proportional width split left the caps block
#    shorter than the actives column, and the leftover rectangle only fit
#    parts that happened to match its exact shape - real open space stayed
#    open, which is exactly what got flagged. A single shared skyline (a
#    running height profile across the full width) lets ANY part drop into
#    ANY low spot in the profile, not just its own block's slice, and every
#    part (not just small headers) is tried at 0deg and 90deg to find the
#    tightest fit - so nothing is exempt from being moved or rotated to
#    close a gap.
# ---------------------------------------------------------------------------
MARGIN = 2.0    # tight but leaves courtyard clearance - 1.27mm (50 mil) turned
                # out too tight and produced a real courtyard-overlap DRC
                # error between two parts; this is a placement draft, not a
                # final hand-routed layout, so still err small, not generous

# Every real part from the schematic, in the order build_schematic.py
# registered them (parts is built from sch.schematicSymbols above, which
# preserves that order) - not a hand-typed list. manifold-pcb's own ORDER
# was a hand-maintained ref list that had to be kept in sync with its
# schematic by hand; deriving it from `parts` instead means this can never
# drift out of sync with whatever build_schematic.py actually generated,
# and needs no maintenance when the schematic's part list changes again.
#
# J6 (power input) is the one exception, pulled out of the general packer
# (2026-08-11, user request): it's a real off-board wire connection, and
# the generic packer only optimizes for area/clearance - it has no idea
# a screw terminal needs to be reachable from OUTSIDE an enclosure, so
# left to its own devices it happily buried J6 in the middle of the
# interior grid. Same "pull the one part that needs a fixed edge position
# out of the general packer" move manifold-pcb made for J1, just for a
# much smaller part with no special mechanical "PCB EDGE" marker of its
# own - placed explicitly, below, in its own dedicated edge strip.
#
# J4/U5 are the OTHER exception (2026-08-12, review finding), for a thermal
# reason rather than a mechanical one. U5 (ADS1118-Q1) does cold-junction
# compensation using a temperature sensor on its own DIE - that reading is
# only a valid cold-junction reference if the die is genuinely at the same
# temperature as the point where the thermocouple's dissimilar metals meet
# copper, which is J4. Every degree of gradient between U5 and J4 is a
# degree of error in every temperature this board ever reports.
# Left to the general packer (which optimizes area and nothing else), this
# came out actively wrong: J4 landed 15.8mm from U5, while U6 - the stepper
# driver, by far the biggest heat source on the board - sat 13.5mm away on
# the opposite side. So the ADC die was better thermally coupled to the
# heat source than to the connector it's supposed to track. Same lesson as
# the mounting holes and J6: a placement constraint has to be a real input
# the placer respects, not a hope about where things land.
#
# U6/J5 are pulled out for the mirror-image reason (2026-08-12). The four
# motor phases are chopped current at up to 1.5A - the loop they make with
# the driver is the noisiest thing on this board, and every millimetre of it
# is both a radiator and series resistance. They want to be SHORT, which
# means the motor connector belongs hard against the driver that feeds it.
# Left to the packer those two landed 15.6mm apart with other parts in
# between, and two of the four phases then failed to route at all once the
# traces were widened to a realistic size for their current.
#
# Together with the analog column this gives the board a deliberate
# left-to-right partition, which is the real reason to do any of this:
#   LEFT   motor    U6 + J5, hot and electrically noisy
#   MIDDLE mixed    MCU, crystal, power supply, decoupling
#   RIGHT  analog   J4 + U5, quiet and thermally isolated
# (mirrored 2026-10-04 so U6's control pins face U1 - see COLUMNS SWAPPED)
ORDER = [r for r in parts.keys()
         if r not in ("J6", "J7", "J4", "U5", "U6", "J5") and r not in SATELLITES]


def skyline_pack(refs, max_width, margin, sort_key=None, initial_skyline=None):
    """Skyline bottom-left bin-packing: maintains a height profile (a list of
    contiguous (x, width, height) segments) across max_width. Parts are
    placed largest-area-first; each part is tried both unrotated and rotated
    90deg, and goes wherever it yields the lowest resulting top edge (ties
    broken by leftmost x). This is the standard algorithm for "fill a fixed
    width as short as possible" - unlike shelf-packing into pre-sized blocks,
    every part can land in any gap the current profile has, so small parts
    naturally backfill the low spots next to big ones instead of being
    confined to a same-size-peers-only block. Returns (placed_dict,
    rotated_set, used_width, used_height).

    initial_skyline, if given, seeds the starting height profile instead of
    a flat 0 - used to reserve real keepout space (e.g. the two corner
    mounting holes) before any part is placed, so the packer naturally
    routes around it instead of needing a separate post-hoc overlap check."""
    sized = []
    for ref in refs:
        x0, y0, x1, y1 = item_bbox(ref)
        sized.append((ref, x1 - x0, y1 - y0, x0, y0, x1, y1))
    sized.sort(key=sort_key or (lambda t: t[1] * t[2]), reverse=True)  # default: largest area first

    skyline = initial_skyline if initial_skyline is not None else [(0.0, max_width, 0.0)]

    def profile_height(x, w):
        h = 0.0
        for sx, sw, sh in skyline:
            if sx + sw <= x + 1e-9 or sx >= x + w - 1e-9:
                continue
            h = max(h, sh)
        return h

    def best_position(w):
        best = None
        # Try every segment's LEFT edge as a candidate, plus (per segment)
        # the position that right-justifies the item against that segment's
        # RIGHT edge - the plain left-edge-only version missed placements
        # where snugging an item up against a taller neighbor from the right
        # fits better than starting at the nearest lower step to its left.
        candidates = set()
        for sx, sw, sh in skyline:
            candidates.add(sx)
            candidates.add(sx + sw - w)
        for x in candidates:
            if x < -1e-9 or x + w > max_width + 1e-9:
                continue
            y = profile_height(x, w)
            if best is None or (y, x) < (best[0], best[1]):
                best = (y, x)
        return best

    def update_skyline(x, w, top):
        x_end = x + w
        segs = []
        for sx, sw, sh in skyline:
            s_end = sx + sw
            if s_end <= x + 1e-9 or sx >= x_end - 1e-9:
                segs.append((sx, sw, sh))
                continue
            if sx < x:
                segs.append((sx, x - sx, sh))
            if s_end > x_end:
                segs.append((x_end, s_end - x_end, sh))
        segs.append((x, w, top))
        segs.sort(key=lambda t: t[0])
        merged = []
        for seg in segs:
            if merged and abs(merged[-1][0] + merged[-1][1] - seg[0]) < 1e-6 \
                    and abs(merged[-1][2] - seg[2]) < 1e-6:
                merged[-1] = (merged[-1][0], merged[-1][1] + seg[1], merged[-1][2])
            else:
                merged.append(seg)
        return merged

    placed = {}
    rotated = set()
    for ref, w, h, x0, y0, x1, y1 in sized:
        # margin is folded into the reserved width/height so it lands as
        # trailing clearance on the right/top of every placed part - two
        # neighbors placed side by side or stacked always end up >= margin
        # apart, in either orientation.
        options = []
        pos0 = best_position(w + margin)
        if pos0 is not None:
            y, x = pos0
            options.append((y + h + margin, x, False))
        # A cluster is never rotated: its satellites were placed on specific
        # SIDES of the anchor, and rotating the block would need every member
        # rotated with it - this file's transforms only handle 0/90.
        pos90 = None if ref in CLUSTERS else best_position(h + margin)
        if pos90 is not None:
            y, x = pos90
            options.append((y + w + margin, x, True))
        if not options:
            raise RuntimeError(f"skyline_pack: {ref} ({w:.1f}x{h:.1f}mm) doesn't "
                                f"fit in max_width={max_width:.1f}mm even alone")
        options.sort(key=lambda o: (o[0], o[1]))
        top, x, is_rot = options[0]
        if is_rot:
            rw, rh = h + margin, w + margin
            skyline = update_skyline(x, rw, top)
            # KiCad's "at x y 90" rotates local (x,y) -> (y,-x) - confirmed
            # empirically against real kicad-cli DRC output (an earlier
            # (-y,x) assumption placed a rotated part's pads on the OPPOSITE
            # side from where KiCad actually renders them, which the bbox
            # math didn't catch but real pad-to-pad clearance DRC did: a
            # rotated header's far pads landed almost touching a neighboring
            # IC's pads instead of facing away from it). Bbox corners
            # (x0,y0)-(x1,y1) map to (y0,-x1)-(y1,-x0), so local origin is
            # (y0,-x1).
            placed[ref] = (x - y0, (top - rh) + x1)
            rotated.add(ref)
        else:
            rw, rh = w + margin, h + margin
            skyline = update_skyline(x, rw, top)
            placed[ref] = (x - x0, (top - rh) - y0)

    used_w, used_h = 0.0, 0.0
    for ref, w, h, x0, y0, x1, y1 in sized:
        px, py = placed[ref]
        if ref in rotated:
            used_w = max(used_w, px + y1)
            used_h = max(used_h, py - x0)
        else:
            used_w = max(used_w, px + x1)
            used_h = max(used_h, py + y1)
    return placed, rotated, used_w, used_h


def best_skyline_pack(refs, max_width, margin, initial_skyline=None):
    """skyline_pack is a greedy heuristic - its result depends on the order
    parts are considered in, and "largest area first" isn't always the order
    that packs shortest (e.g. a few very elongated parts, sorted by area
    alone, can land before smaller-but-taller parts that would have made a
    better anchor for the profile). Cheap to just try several reasonable
    orderings for ~27 parts and keep whichever one actually produces the
    smallest board: largest-area, longest-side, tallest, and widest first
    are all standard bin-packing tiebreak strategies, each better suited to
    different part-shape mixes."""
    strategies = {
        "area-desc": lambda t: t[1] * t[2],
        "max-side-desc": lambda t: max(t[1], t[2]),
        "height-desc": lambda t: t[2],
        "width-desc": lambda t: t[1],
        "perimeter-desc": lambda t: t[1] + t[2],
    }
    best_name, best_result = None, None
    for name, key in strategies.items():
        result = skyline_pack(refs, max_width, margin, sort_key=key, initial_skyline=initial_skyline)
        used_w, used_h = result[2], result[3]
        if best_result is None or (used_h, used_w) < (best_result[3], best_result[2]):
            best_name, best_result = name, result
    print(f"skyline pack: tried {len(strategies)} orderings, best was "
          f"'{best_name}' ({best_result[2]:.1f}x{best_result[3]:.1f}mm used)")
    return best_result


BOARD_MARGIN = 3.0

# Two real screw-mount holes (user request, carried over from manifold-pcb:
# mount the board in a case), placed in the two top corners. Reserved as
# real keepout space IN THE PACKER (an elevated starting skyline at each
# end, rather than placing components freely and discovering the collision
# afterward via DRC) - the same lesson manifold-pcb learned from J1's own
# overhang: a keepout needs to be a real input the placer respects, not a
# hope that nothing lands there. _hole_keepout is a fixed absolute value
# (doesn't depend on board width), so it's computed once here and reused
# for every candidate width in the sweep below.
MOUNTING_HOLE_FP = "MountingHole:MountingHole_3.2mm_M3"
MOUNTING_HOLE_INSET = 7.0    # hole center, from the board's own left/top or right/top edge
MOUNTING_HOLE_CLEARANCE = 5.0  # keepout radius around the hole center beyond its own courtyard
_hole_keepout = (MOUNTING_HOLE_INSET - BOARD_MARGIN) + MOUNTING_HOLE_CLEARANCE


# Analog column geometry (see the ORDER comment above for why this exists).
# Since 2026-10-04 this is the column APPENDED on the right (the motor column
# is the left skyline reserve) - see the COLUMNS SWAPPED note below.
_j4_fp = load_footprint(parts["J4"]["footprint"])
_j4x0, _j4y0, _j4x1, _j4y1 = footprint_bbox(_j4_fp)
J4_W, J4_H = _j4x1 - _j4x0, _j4y1 - _j4y0
_u5x0, _u5y0, _u5x1, _u5y1 = item_bbox("U5")   # U5's whole cluster, not just the chip
U5_W, U5_H = _u5x1 - _u5x0, _u5y1 - _u5y0

# Deliberately tighter than the general MARGIN: these two parts WANT to be
# thermally coupled to each other, which is the opposite of every other
# clearance decision in this file. Still >= the 1.27mm that previously caused
# a real courtyard-overlap DRC error, and DRC re-checks it after generation
# rather than this being trusted on its own.
ANALOG_PAIR_GAP = 1.5
ANALOG_COL_W = max(J4_W, U5_W) + MARGIN
ANALOG_COL_H = J4_H + ANALOG_PAIR_GAP + U5_H + MARGIN

# Motor column, on the far right. Unlike the analog column this is NOT a
# skyline reserve - it's appended past the packer's own used_w afterwards,
# the same way J6's strip is appended past used_h. A right-side reserve would
# have to be measured from max_width (the candidate width being tried), and
# any candidate that packed narrower than its target would leave the reserve
# floating in space beyond the real board edge.
_u6x0, _u6y0, _u6x1, _u6y1 = item_bbox("U6")   # U6's whole cluster, not just the chip
U6_W, U6_H = _u6x1 - _u6x0, _u6y1 - _u6y0
_j5_fp = load_footprint(parts["J5"]["footprint"])
_j5x0, _j5y0, _j5x1, _j5y1 = footprint_bbox(_j5_fp)
J5_W, J5_H = _j5x1 - _j5x0, _j5y1 - _j5y0

# COLUMNS SWAPPED 2026-10-04: the motor column is now the LEFT reserve and
# the analog column is appended on the RIGHT. U6's control pins (STEP/DIR/
# nSLEEP/STL_MODE/STL_REP/M0/M1, its right and top sides) used to face the
# board's right edge and MH2's keepout, with the MCU on the far side of the
# chip - the 6-layer autoroute still failed nSLEEP and STL_MODE on 6 of 6
# attempts for exactly that reason. Mirrored, those pins face the board
# interior and U1. U5 is symmetric enough not to care which edge it's on,
# and the two columns are still at opposite ends (thermal separation).
COLUMN_GAP = 2.0       # between the packed grid's right edge and the analog column
MOTOR_PAIR_GAP = 2.0   # between U6 and J5 themselves
MOTOR_COL_W = max(U6_W, J5_W)
MOTOR_COL_H = U6_H + MOTOR_PAIR_GAP + J5_H + MARGIN


def _initial_skyline(max_width):
    # Left reserve holds MH1's corner keepout AND, directly below it, the
    # motor column - so the packer treats the whole strip as occupied and
    # naturally pushes everything else away from it. No right-hand keepout:
    # the appended analog column occupies the right edge, under MH2.
    left_w = max(_hole_keepout, MOTOR_COL_W + MARGIN)
    left_h = _hole_keepout + MOTOR_COL_H
    return [
        (0.0, left_w, left_h),
        (left_w, max_width - left_w, 0.0),
    ]


# No single part anchors board width the way manifold-pcb's J1 did, so
# instead of a fixed target, sweep real candidate widths (derived from this
# board's actual total footprint area, not a guessed range) and keep
# whichever one the packer turns into the smallest real board area. Total
# area is computed from every real part's own measured bounding box
# (footprint_bbox, same function used everywhere else in this file) plus
# its margin, not estimated or hardcoded.
import math

_total_area = 0.0
for _ref in ORDER:
    _x0, _y0, _x1, _y1 = item_bbox(_ref)
    _total_area += (_x1 - _x0 + MARGIN) * (_y1 - _y0 + MARGIN)

# Aspect ratios span narrow-and-tall to wide-and-short; sqrt(area*aspect)
# gives a width whose implied height is area/width - not every candidate
# will actually pack that tightly (the skyline packer's real efficiency
# depends on this specific part-size mix), which is exactly why each one
# gets ACTUALLY packed and measured below rather than trusting the formula
# on its own.
_candidates = sorted({round(math.sqrt(_total_area * aspect), 1)
                       for aspect in (0.4, 0.6, 0.85, 1.15, 1.5, 2.0, 2.6, 3.4)})
# A candidate narrower than the mounting-hole keepouts can't even seat both
# holes side by side - not a real option regardless of what the area
# formula says. The left reserve now also carries the analog column, so the
# minimum is that reserve plus the right hole keepout plus real room for at
# least the widest single part to still land between them.
_min_width = max(_hole_keepout, MOTOR_COL_W + MARGIN) + _hole_keepout + 2 * MARGIN
_candidates = [w for w in _candidates if w > _min_width]
assert _candidates, (
    f"no candidate width survives the {_min_width:.1f}mm minimum - the motor "
    f"column plus a hole keepout no longer fits any swept width")

_best = None  # (area, width, placed_rel, rotated_refs, used_w, used_h)
for _w in _candidates:
    _pr, _rot, _uw, _uh = best_skyline_pack(
        ORDER, max_width=_w, margin=MARGIN, initial_skyline=_initial_skyline(_w))
    _area = _uw * _uh
    if _best is None or _area < _best[0]:
        _best = (_area, _w, _pr, _rot, _uw, _uh)

_, pack_width, placed_rel, rotated_refs, used_w, used_h = _best
print(f"width sweep: tried {len(_candidates)} candidate widths "
      f"({min(_candidates):.1f}-{max(_candidates):.1f}mm), best was "
      f"{pack_width:.1f}mm target -> {used_w:.1f}x{used_h:.1f}mm actual")

# Motor pair, placed by hand into the column the skyline reserved above: U6
# directly under MH1's keepout with J5 immediately below it, so the four
# phase traces run straight from the driver's output pins into the
# connector, and U6's control pins face right, into the board, toward U1.
_u6_top = _hole_keepout
_j5_top = _u6_top + U6_H + MOTOR_PAIR_GAP
placed_rel["U6"] = ((MOTOR_COL_W - U6_W) / 2 - _u6x0, _u6_top - _u6y0)
placed_rel["J5"] = ((MOTOR_COL_W - J5_W) / 2 - _j5x0, _j5_top - _j5y0)

# The packer computes used_w/used_h only over the parts IT placed, so the
# hand-placed column has to be folded in explicitly - otherwise a board
# sized from used_h alone could crop J5 right off the bottom of its reserve.
used_w = max(used_w, MOTOR_COL_W)
used_h = max(used_h, _j5_top + J5_H)

# Analog column, appended past the packed grid's right edge: J4 under MH2's
# corner keepout (its pigtail exits top-right, away from J5's motor wires),
# U5 stacked ANALOG_PAIR_GAP below it - the tightest spacing on the board.
_analog_left = used_w + COLUMN_GAP
_analog_w = ANALOG_COL_W - MARGIN
_j4_top = _hole_keepout
placed_rel["J4"] = (_analog_left + (_analog_w - J4_W) / 2 - _j4x0, _j4_top - _j4y0)
_u5_top = _j4_top + J4_H + ANALOG_PAIR_GAP
placed_rel["U5"] = (_analog_left + (_analog_w - U5_W) / 2 - _u5x0, _u5_top - _u5y0)
used_w = _analog_left + _analog_w
used_h = max(used_h, _u5_top + U5_H)

# J6 gets its own dedicated strip below the packed interior grid, centered
# in X, with 2 more mounting holes (MH3/MH4) flanking it at the bottom
# corners - mirroring MH1/MH2 at the top (user request: better case-
# mounting, 4 corners instead of 2). Real footprint bbox drives the strip
# height, not a guessed constant.
J6_GAP = 2.0   # breathing room between the packed grid's bottom edge and J6
j6_fp = load_footprint(parts["J6"]["footprint"])
j6x0, j6y0, j6x1, j6y1 = footprint_bbox(j6_fp)
j6_w, j6_h = j6x1 - j6x0, j6y1 - j6y0

# Same coordinate convention the packer itself uses: placed_rel[ref] is the
# footprint ORIGIN such that the bbox's own (x0, y0) corner lands at the
# target (left, top) point - centered in the packed width, flush against
# the strip's own top edge (right below the interior grid).
j6_target_left = (used_w - j6_w) / 2
j6_target_top = used_h + J6_GAP
placed_rel["J6"] = (j6_target_left - j6x0, j6_target_top - j6y0)

# J7 (home/limit switch, added 2026-10-04) is an off-board wire connection
# like J6, so it gets the same treatment: pulled out of the general packer
# (which would bury it mid-board) and put in the bottom edge strip, left of
# J6, top-aligned with it. Must stay clear of MH3's corner keepout.
J7_GAP = 3.0
j7_fp = load_footprint(parts["J7"]["footprint"])
j7x0, j7y0, j7x1, j7y1 = footprint_bbox(j7_fp)
j7_left = j6_target_left - J7_GAP - (j7x1 - j7x0)
_mh3_clear = (MOUNTING_HOLE_INSET - BOARD_MARGIN) + MOUNTING_HOLE_CLEARANCE
assert j7_left >= _mh3_clear, (
    f"J7 at x={j7_left:.1f} would sit in MH3's keepout (needs >= {_mh3_clear:.1f})")
placed_rel["J7"] = (j7_left - j7x0, j6_target_top - j7y0)
assert (j7y1 - j7y0) <= j6_h, "J7 is taller than the J6 strip it shares"

# Expand every cluster: satellites ride along at their fixed offsets from
# wherever the packer (or the analog/motor column code) put the anchor.
for _anchor, _members in cluster_members.items():
    _ax, _ay = placed_rel[_anchor]
    for _ref, (_dx, _dy, _angle) in _members.items():
        placed_rel[_ref] = (_ax + _dx, _ay + _dy)
        if _angle == 90:
            rotated_refs.add(_ref)
        else:
            rotated_refs.discard(_ref)

placed = {ref: (x + BOARD_MARGIN, y + BOARD_MARGIN) for ref, (x, y) in placed_rel.items()}
if rotated_refs:
    print(f"skyline pack: rotated 90deg to fill gaps: {sorted(rotated_refs)}")

board_width = used_w + 2 * BOARD_MARGIN
board_height = BOARD_MARGIN + used_h + J6_GAP + j6_h + BOARD_MARGIN

# Board.create_new() defaults to an A4 landscape page (297x210mm), and every
# coordinate up to here was computed as if (0, 0) were the board's own
# corner - which is exactly what KiCad's page origin (top-left) is too, so
# the board ends up jammed into the page's top-left corner instead of
# sitting anywhere near the middle of it. Centering is a single shift
# applied once, here, to every already-computed placement, rather than
# reworking the packer itself to target a different origin -
# the packer's own internal geometry (skyline profile, margins) is still
# relative to a (0, 0) corner, it's just that "corner" that moves.
PAGE_W, PAGE_H = 297.0, 210.0
BOARD_OFFSET_X = round((PAGE_W - board_width) / 2, 2)
BOARD_OFFSET_Y = round((PAGE_H - board_height) / 2, 2)
placed = {ref: (round(x + BOARD_OFFSET_X, 2), round(y + BOARD_OFFSET_Y, 2))
          for ref, (x, y) in placed.items()}

# --- analog placement check -------------------------------------------------
# The whole point of the reserved column is a thermal relationship, and a
# thermal relationship is a DISTANCE - so assert the distances, rather than
# assuming the reserve produced them. Measured between footprint origins,
# which is what the pre-fix review measured too, so the numbers are directly
# comparable (was: J4<->U5 15.8mm, U5<->U6 13.5mm - the ADC closer to the
# heat source than to its own connector).
def _origin_dist(a, b):
    (ax, ay), (bx, by) = placed[a], placed[b]
    return math.hypot(ax - bx, ay - by)

_d_j4_u5 = _origin_dist("J4", "U5")
_d_u5_u6 = _origin_dist("U5", "U6")
_d_u6_j5 = _origin_dist("U6", "J5")
print(f"placement: J4<->U5 {_d_j4_u5:.1f}mm (analog pair, want small), "
      f"U6<->J5 {_d_u6_j5:.1f}mm (motor pair, want small), "
      f"U5<->U6 {_d_u5_u6:.1f}mm (want large)")
if _d_j4_u5 > 12.0:
    raise RuntimeError(
        f"analog placement: J4<->U5 is {_d_j4_u5:.1f}mm - the cold-junction "
        f"reference only works if these two stay near-isothermal, so they "
        f"must be adjacent. Check the ANALOG_COL_* reserve.")
# 14mm (was 12): measured origin-to-origin, so it now includes U6's own
# bottom-row satellites (C18/C22/R4/R5) between the chip and J5 - J5 still
# sits MOTOR_PAIR_GAP below the cluster edge, the phase traces didn't grow.
if _d_u6_j5 > 14.0:
    raise RuntimeError(
        f"motor placement: U6<->J5 is {_d_u6_j5:.1f}mm - the phase loop is the "
        f"noisiest current path on the board and needs to stay short. Check "
        f"the MOTOR_COL_* placement.")
if _d_u5_u6 < _d_j4_u5 * 1.5:
    raise RuntimeError(
        f"analog placement: U5 is {_d_u5_u6:.1f}mm from the U6 stepper driver "
        f"but {_d_j4_u5:.1f}mm from J4 - the ADC must be better coupled to its "
        f"own connector than to the board's biggest heat source.")

# ---------------------------------------------------------------------------
# 5. Build footprint instances: real part, real pads, real nets, real position
# ---------------------------------------------------------------------------
ref_label_pos = {}  # ref -> local (dx, dy) for the Reference silkscreen text,
                     # computed from each part's own real bbox - see the note
val_layout = {}      # ref -> (abs_bbox, angle) for lane-assigning Value text
                     # AFTER every part is placed - see the note further down
                     # by board.to_file() below for why this has to be patched
                     # back into the file after writing it, not set here.
for ref, info in parts.items():
    fp = load_footprint(info["footprint"])
    x, y = placed[ref]
    angle = 90 if ref in rotated_refs else 0
    fp.position = Position(round(x, 3), round(y, 3), angle)
    fp.path = f"/{info['uuid']}"
    # A pad's own local (at x y [angle]) angle isn't summed with the parent
    # footprint's rotation for DRC/rendering purposes the way you'd expect -
    # confirmed directly (isolated minimal-footprint test, both via kiutils
    # and a 100% hand-written .kicad_pcb, no kiutils involved at all): a
    # rotated footprint's pads get their POSITION rotated correctly but keep
    # their ORIGINAL (unrotated) SHAPE unless the pad's own angle is set to
    # match. Only surfaced now because every previously-rotated part (R2, R3,
    # J3, Y1) happens to have near-square pads, where an unrotated-vs-rotated
    # shape swap is invisible - U2's 0.5mm-pitch, 0.6x0.25mm pads are the
    # first asymmetric-enough pads on this board to turn it into a real
    # solder-mask-bridge/clearance DRC failure. Fix: give every pad the same
    # explicit angle as its parent footprint, not just the footprint itself.
    if angle:
        for pad in fp.pads:
            pad.position.angle = angle
    lx0, ly0, lx1, ly1 = footprint_bbox(fp)
    # This offset is a LOCAL-frame point that KiCad rotates along with the
    # footprint when placing it (position-only rotation, which - unlike pad
    # shape above - has always worked correctly). "0.5mm above the local top
    # edge" only lands clear of the part in board space when angle==0: for a
    # 90deg-rotated part, local +Y maps to board -X (not board -Y), so the
    # same (0, ly0-0.5) offset instead lands the label to the SIDE of the
    # rotated part, in-line with whatever pads sit in that band - exactly the
    # silk_over_copper hit found on U2's rotated instance. Using the inverse
    # of the established local->board 90deg transform ((x,y)->(y,-x), so the
    # inverse is (X,Y)->(-Y,X)) for the same "just clear of the board-space
    # top edge" target point gives (lx1+0.5, 0) instead.
    if angle == 90:
        ref_label_pos[ref] = (round(lx1 + 0.5, 2), 0.0)
    else:
        ref_label_pos[ref] = (0.0, round(ly0 - 0.5, 2))
    val_layout[ref] = (local_to_board_bbox(lx0, ly0, lx1, ly1, x, y, angle),
                       angle, (lx0, ly0, lx1, ly1))
    for item in fp.graphicItems:
        if getattr(item, "type", None) == "reference":
            item.text = ref
        elif getattr(item, "type", None) == "value":
            item.text = info["value"]
    # The graphicItems text above is only the silkscreen drawing - KiCad's own
    # tools (DRC reports, BOM, the 3D viewer) read the Reference/Value from
    # this separate properties dict instead. Without this, every part showed
    # up everywhere as "REF**" - confirmed via the DRC JSON and the 3D render.
    fp.properties["Reference"] = ref
    fp.properties["Value"] = info["value"]
    # Many bundled footprints (mostly the small passives) carry a
    # "KiLib_Generator" property - KiCad's own footprint-wizard metadata,
    # e.g. "SMD_2terminal_chip_molded" - which unlike Description/Datasheet
    # does NOT default to hidden when left bare: it renders visibly on
    # F.Fab at (0, 0, 0) same as the original Reference bug did, and was
    # the real remaining cause of the text pile-up after fixing Value (this
    # only surfaced once Value stopped drowning it out). It's pure library
    # metadata, not documentation this board needs, so just drop it rather
    # than also lane-positioning a third kind of label.
    fp.properties.pop("KiLib_Generator", None)
    # U1 used to be special-cased here and left fully unwired: its schematic
    # pin numbers were a generic 48-pin placeholder that didn't reflect real
    # silicon, so mapping them onto real footprint pads by number coincidence
    # would have produced confidently WRONG connections. That's resolved now
    # - U1's pin numbers are the real, NXP-Reference-Manual-verified S32K144
    # 64-pin LQFP pinout (see build_schematic.py), so U1 gets normal net
    # assignment like every other part, no special case needed.
    unmatched = []
    for pad in fp.pads:
        # str() the pad number: most bundled footprints use quoted pad numbers
        # (parsed as str), but at least one real download (the AMPSEAL
        # connector) uses KiCad's legacy unquoted syntax, which kiutils parses
        # as a Python int - silently failing every lookup for that footprint
        # otherwise, since schematic pin numbers are always strings.
        key = (ref, str(pad.number))
        if key in pad_net:
            name = pad_net[key]
            pad.net = Net(number=net_number(name), name=name)
        else:
            unmatched.append(pad.number)
    if unmatched:
        print(f"  {ref}: {len(unmatched)} pad(s) with no schematic net "
              f"(spare/mechanical, e.g. U5's unused AIN2/AIN3 or U6's "
              f"NC'd STL_REP): {unmatched}")
    board.footprints.append(fp)

# Four case-mounting screw holes, one per corner (MH1/MH2 top, MH3/MH4
# bottom - see initial_skyline above for why the packer already left real
# room for the top pair rather than placing them and hoping nothing
# collided; the bottom pair sits in the dedicated J6 strip, which the
# packer never touches at all). Not a schematic part - no net - but it
# turns out it DOES need the same bare-
# Reference-property fix as every real part below (see the big comment
# by ref_label_pos's patch loop): the bundled footprint's own Reference
# is already sensibly positioned at (0, -4.15) in the library file, but
# `fp.properties["Reference"] = mh_ref` overwrites that with a position-
# less bare string (kiutils limitation), so it silently fell back to
# KiCad's own (0,0,0) default - dead center on the part, on top of its
# own NPTH pad - confirmed via a real silk_over_copper DRC hit. Fixed by
# feeding the SAME real offset the bundled footprint already chose into
# ref_label_pos, so the existing patch loop picks these up too.
# MH3/MH4 (2026-08-11, user request): same treatment as MH1/MH2, mirrored
# to the bottom two corners - same MOUNTING_HOLE_INSET from the board's
# own left/right edges, measured from the BOTTOM edge instead of the top.
# board_height now has real room for these (see the J6 strip above), so
# no separate packer-side keepout is needed the way MH1/MH2's top-corner
# one is - these sit in a region the packer never touches at all.
for mh_ref, mh_x, mh_y in (
        ("MH1", BOARD_OFFSET_X + MOUNTING_HOLE_INSET, BOARD_OFFSET_Y + MOUNTING_HOLE_INSET),
        ("MH2", BOARD_OFFSET_X + board_width - MOUNTING_HOLE_INSET, BOARD_OFFSET_Y + MOUNTING_HOLE_INSET),
        ("MH3", BOARD_OFFSET_X + MOUNTING_HOLE_INSET, BOARD_OFFSET_Y + board_height - MOUNTING_HOLE_INSET),
        ("MH4", BOARD_OFFSET_X + board_width - MOUNTING_HOLE_INSET, BOARD_OFFSET_Y + board_height - MOUNTING_HOLE_INSET)):
    mh_fp = load_footprint(MOUNTING_HOLE_FP)
    mh_fp.position = Position(round(mh_x, 3), round(mh_y, 3), 0)
    mh_fp.path = f"/{uuid_module.uuid4()}"
    mh_fp.properties["Reference"] = mh_ref
    ref_label_pos[mh_ref] = (0.0, -4.15)
    board.footprints.append(mh_fp)

# ---------------------------------------------------------------------------
# 5b. Value-label lane assignment - a real readability bug, not cosmetic:
# KiCad's own default position for a bare "Value" property (used below,
# same reasoning as the Reference patch) is a single fixed offset applied
# identically to every part. That's fine for a loosely-spaced board, but on
# this one's densely skyline-packed strip (many parts only ~2-4mm apart),
# every part's Value string - "SMCJ33A automotive (AEC-Q101)", "22uF X7R
# (AEC-Q200)", etc, all much WIDER than that spacing even at a small font -
# ends up smeared across its neighbors, illegible. Unlike the Reference fix
# (clearing a part's OWN bbox is enough, since References are short),
# Value text needs to be checked against NEIGHBORING parts too - a real
# label-placement problem, not just "clear my own pads".
#
# Fixed with a small font (0.5mm, vs Reference's 0.8mm - Value strings are
# much longer) plus greedy horizontal-interval "lane" assignment: sort
# parts left-to-right by their Value label's own center X, and place each
# one's label in the lowest lane whose last-placed label doesn't overlap
# it; each successive lane sits further above the part (more vertical
# clearance), so two parts can share a lane only if their (estimated) text
# widths don't actually collide.
VALUE_FONT = 0.5
VALUE_CHAR_W = 0.62 * VALUE_FONT   # empirical width-per-char for KiCad's default vector font at this size
VALUE_MARGIN = 0.6                 # minimum horizontal gap between two labels' estimated extents
LANE_STEP = 1.7                    # vertical spacing between lanes (font height + clearance)

val_order = sorted(val_layout.keys(),
                    key=lambda r: (val_layout[r][0][0] + val_layout[r][0][2]) / 2)
lane_right_edge = []  # lane index -> rightmost X reached so far in that lane
val_label_pos = {}    # ref -> local (dx, dy) for the Value text, patched in below
for ref in val_order:
    (bx0, by0, bx1, by1), angle, (lx0, ly0, lx1, ly1) = val_layout[ref]
    cx = (bx0 + bx1) / 2
    half_w = len(parts[ref]["value"]) * VALUE_CHAR_W / 2
    lane = next((i for i, edge in enumerate(lane_right_edge)
                 if cx - half_w > edge + VALUE_MARGIN), len(lane_right_edge))
    if lane == len(lane_right_edge):
        lane_right_edge.append(cx + half_w)
    else:
        lane_right_edge[lane] = cx + half_w
    clearance = 0.5 + lane * LANE_STEP
    # Same local->board rotation handling as ref_label_pos: for a 90deg part,
    # local +Y maps to board -X, so "clear of the board-space top edge"
    # needs the local X coordinate offset instead (mirrors the Reference fix
    # exactly, see its own comment above for the full derivation).
    if angle == 90:
        val_label_pos[ref] = (round(lx1 + clearance, 2), 0.0)
    else:
        val_label_pos[ref] = (0.0, round(ly0 - clearance, 2))

# ---------------------------------------------------------------------------
# 6. Board outline: rounded rectangle on Edge.Cuts (user request - a case-
#    mounted board looks and handles better without sharp corners, and it's
#    a real stress-concentration reduction too, not just cosmetic).
# ---------------------------------------------------------------------------
ox, oy = BOARD_OFFSET_X, BOARD_OFFSET_Y
ex, ey = BOARD_OFFSET_X + board_width, BOARD_OFFSET_Y + board_height
CORNER_RADIUS = 3.0
# Comfortably inside both the packed grid's own margin and the mounting-hole
# keepout (MOUNTING_HOLE_INSET=7 minus this radius still clears the hole's
# own courtyard - checked via DRC after generation, not just by eye).
R = CORNER_RADIUS
K = R * (1 - 2 ** -0.5)  # straight-line inset of a 90deg arc's own midpoint from its square corner

def _arc(start, mid, end):
    board.graphicItems.append(GrArc(
        start=Position(round(start[0], 3), round(start[1], 3)),
        mid=Position(round(mid[0], 3), round(mid[1], 3)),
        end=Position(round(end[0], 3), round(end[1], 3)),
        layer="Edge.Cuts", width=0.1))

def _line(p1, p2):
    board.graphicItems.append(GrLine(
        start=Position(round(p1[0], 3), round(p1[1], 3)),
        end=Position(round(p2[0], 3), round(p2[1], 3)),
        layer="Edge.Cuts", width=0.1))

# Clockwise from top edge: top -> TR corner -> right edge -> BR corner ->
# bottom edge -> BL corner -> left edge -> TL corner -> (back to top start).
_line((ox + R, oy), (ex - R, oy))                       # top
_arc((ex - R, oy), (ex - K, oy + K), (ex, oy + R))       # TR corner
_line((ex, oy + R), (ex, ey - R))                        # right
_arc((ex, ey - R), (ex - K, ey - K), (ex - R, ey))       # BR corner
_line((ex - R, ey), (ox + R, ey))                        # bottom
_arc((ox + R, ey), (ox + K, ey - K), (ox, ey - R))       # BL corner
_line((ox, ey - R), (ox, oy + R))                        # left
_arc((ox, oy + R), (ox + K, oy + K), (ox + R, oy))       # TL corner

# ---------------------------------------------------------------------------
# 6b. Back-silkscreen logo. B.SilkS is otherwise completely empty - nothing
#     is mounted on the back of this board - so there's no density tradeoff
#     here the way there would be on the front, and no need to dodge any
#     front-side layout at all (opposite faces of the board don't interact).
#     Anchored to board center where a clear pocket exists there, or the
#     nearest clear pocket to it otherwise (see _find_logo_spot below) -
#     manifold-pcb's own version of this had a J1-specific "shadow region"
#     special case that doesn't apply here (Thermo has no single oversized
#     connector), so this version just always does the general dynamic
#     search instead of trying a fixed anchor first.
#
#     Source: both.kicad_sym, a bitmap2component-generated schematic symbol
#     (real vector-traced artwork - 29 polylines / 1457 points, ~81.5x60.4mm
#     in the symbol's own units, not something this script invents).
#
#     Two kiutils/gr_poly pitfalls, both confirmed against a REAL gr_poly
#     from pcbnew.PCB_SHAPE(SHAPE_T_POLY) (not guessed) - same underlying
#     lesson as gr_text's segfault, different token:
#     1. uuid is not optional - kiutils' `tstamp` field writes an UNQUOTED
#        `(tstamp xxxx-xxxx...)`, but real KiCad wants a quoted
#        `(uuid "xxxx-xxxx...")`, and kicad-cli SEGFAULTS loading a gr_poly
#        missing one entirely. Patched post-write below, same string-replace
#        pattern as the Reference-label fix.
#     2. Shapes on a back layer are NOT auto-mirrored by KiCad - only TEXT
#        glyphs get a `mirror` flag (see gr_text's `Justify`); a plain
#        polygon's points are used as literal board coordinates, so artwork
#        drawn in front-view coordinates reads backwards once the physical
#        board is flipped over. Mirrored by hand below (negate X around the
#        shape's own center before placing) - same visual-correctness fix as
#        the text's Justify(mirror=True), just done on the point data since
#        polygons have no equivalent flag.
# ---------------------------------------------------------------------------
def load_logo_polylines(path):
    text = open(path, encoding="utf-8").read()
    polylines = []
    for block in re.findall(r'\(polyline\s*\(pts(.*?)\)\s*\(stroke', text, re.S):
        pts = [(float(m.group(1)), float(m.group(2)))
               for m in re.finditer(r'\(xy ([\-0-9.]+) ([\-0-9.]+)\)', block)]
        if pts:
            polylines.append(pts)
    return polylines

# A back-side logo only needs to dodge PLATED holes (thru_hole/np_thru_hole
# pads punch through the entire board, unlike smd pads which live on one
# face only) - not every front-side footprint. Gathered from the actual
# placed board.footprints (all already appended by this point in the
# script), in absolute board coordinates, inflated by a small clearance.
PAD_CLEARANCE_MM = 1.0
thru_hole_boxes = []
for _fp in board.footprints:
    _fx, _fy = _fp.position.X, _fp.position.Y
    _fangle = _fp.position.angle or 0
    for _pad in _fp.pads:
        if _pad.type not in ("thru_hole", "np_thru_hole"):
            continue
        _lx, _ly = _pad.position.X, _pad.position.Y
        _hw, _hh = _pad.size.X / 2, _pad.size.Y / 2
        if _fangle == 90:
            _ax, _ay = _fx + _ly, _fy - _lx
            _hw, _hh = _hh, _hw
        else:
            _ax, _ay = _fx + _lx, _fy + _ly
        thru_hole_boxes.append((_ax - _hw - PAD_CLEARANCE_MM, _ay - _hh - PAD_CLEARANCE_MM,
                                 _ax + _hw + PAD_CLEARANCE_MM, _ay + _hh + PAD_CLEARANCE_MM))


def _overlaps(bx0, by0, bx1, by1, boxes):
    return any(bx0 < ox1 and bx1 > ox0 and by0 < oy1 and by1 > oy0 for ox0, oy0, ox1, oy1 in boxes)


LOGO_PATH = os.path.join(HERE, "both.kicad_sym")
logo_uuids = []
if os.path.isfile(LOGO_PATH):
    logo_polylines = load_logo_polylines(LOGO_PATH)
    all_x = [x for poly in logo_polylines for x, y in poly]
    all_y = [y for poly in logo_polylines for x, y in poly]
    lx0, lx1, ly0, ly1 = min(all_x), max(all_x), min(all_y), max(all_y)
    lcx, lcy = (lx0 + lx1) / 2, (ly0 + ly1) / 2
    board_cx = BOARD_OFFSET_X + board_width / 2
    board_cy = BOARD_OFFSET_Y + board_height / 2
    EDGE_CLEARANCE_MM = 1.0  # keep the logo's own silkscreen off the board edge too

    def _find_logo_spot(height_mm):
        """Scan both X and Y (not just Y at a fixed board-center X) for a
        position clear of every thru-hole pad - this board's connectors
        (J2/J4/J5/J6) and through-hole passives are skyline-packed, not
        laid out by hand, so there's no way to predict ahead of time
        whether the board-center column happens to be clear; this checks
        for real instead of assuming. Returns (cx, cy, half_w, half_h) for
        the found spot (falling back to dead-center if truly nothing
        clears, which the caller's shrinking retry loop is meant to avoid
        needing)."""
        scale = height_mm / (ly1 - ly0)
        half_w, half_h = (lx1 - lx0) * scale / 2, height_mm / 2
        candidates = []
        x = BOARD_OFFSET_X + half_w + EDGE_CLEARANCE_MM
        x_end = BOARD_OFFSET_X + board_width - half_w - EDGE_CLEARANCE_MM
        while x <= x_end:
            y = BOARD_OFFSET_Y + half_h + EDGE_CLEARANCE_MM
            y_end = BOARD_OFFSET_Y + board_height - half_h - EDGE_CLEARANCE_MM
            while y <= y_end:
                if not _overlaps(x - half_w, y - half_h, x + half_w, y + half_h, thru_hole_boxes):
                    candidates.append((x, y))
                y += 0.5
            x += 0.5
        if candidates:
            return min(candidates, key=lambda c: (c[0] - board_cx) ** 2 + (c[1] - board_cy) ** 2) + (half_w, half_h)
        return (board_cx, board_cy, half_w, half_h)

    # Start at the old fixed size and shrink until an actually-clear pocket
    # is found, rather than assuming any particular size will fit - this
    # board's remaining free space depends on the exact pad layout, not a
    # fraction of board_height alone.
    LOGO_HEIGHT_MM = min(20.0, board_height * 0.55)
    for _ in range(30):
        logo_cx, logo_cy, logo_half_w, logo_half_h = _find_logo_spot(LOGO_HEIGHT_MM)
        if (logo_cx, logo_cy) != (board_cx, board_cy) or not thru_hole_boxes:
            break
        LOGO_HEIGHT_MM *= 0.9
    scale = LOGO_HEIGHT_MM / (ly1 - ly0)
    for poly in logo_polylines:
        # Two DIFFERENT flips, easy to conflate: (a) both.kicad_sym is a
        # schematic SYMBOL file, and symbol space is Y-up while PCB board
        # space is Y-down (the exact same convention gotcha build_schematic.py
        # documents for placing symbol pins) - not flipping Y here left the
        # first attempt upside down. (b) the back-layer mirror (negate X)
        # for physical readability, same reasoning as gr_text's mirror flag.
        # Both apply together, not either/or.
        coords = [Position(round(-(x - lcx) * scale + logo_cx, 3),
                            round(-(y - lcy) * scale + logo_cy, 3))
                  for x, y in poly]
        poly_uuid = str(uuid_module.uuid4())
        logo_uuids.append(poly_uuid)
        board.graphicItems.append(GrPoly(
            layer="B.SilkS", coordinates=coords, width=0.05, fill="yes",
            tstamp=poly_uuid))
    print(f"Added {len(logo_polylines)}-polygon logo to B.SilkS from {LOGO_PATH}")
else:
    print(f"NOTE: {LOGO_PATH} not found - skipping logo")

# ---------------------------------------------------------------------------
# 6b. Thermal via array under U6's exposed pad
# ---------------------------------------------------------------------------
# Added 2026-08-12 (review finding). U6's EP is tied to GND in the schematic,
# but that only makes it electrically GND - it says nothing about where the
# heat goes. Before this, the finished board had ZERO vias anywhere under the
# EP, so the pad's only real heat path was F.Cu copper spreading sideways
# under the part. TI's own package drawing note requires the EP be soldered
# to a copper pour, and TI's stated full-scale current for this part is
# explicitly "dependent on PCB thermal design" - a VQFN with an unstitched EP
# is exactly the case that caveat is about.
#
# These are generated HERE rather than left to FreeRouting because the
# autorouter places vias to solve CONNECTIVITY, and the EP's connectivity is
# already satisfied the moment any GND trace reaches it - it has no reason to
# add nine more. Thermal stitching is a thermal requirement, so it's a real
# input to the layout, not a routing byproduct.
#
# Geometry: 3x3 at 0.8mm pitch, 0.6mm/0.3mm (same via size the rest of the
# board already uses). Outermost via extent is 0.8 + 0.3 = 1.1mm from center,
# inside the EP's own 1.225mm half-width, so every via lands fully on the pad.
# FAB NOTE: this is via-in-pad. It needs the vias tented/plugged (or the
# assembler briefed) or solder wicks down the barrels during reflow and
# starves the EP joint. Standard for this package, but it IS a real
# fabrication requirement, not a free choice.
THERMAL_VIA_GRID = 3
THERMAL_VIA_PITCH = 0.8
THERMAL_VIA_SIZE = 0.6
THERMAL_VIA_DRILL = 0.3
EP_HALF_WIDTH = 2.45 / 2

from kiutils.items.brditems import Via

_u6x, _u6y = placed["U6"]
_gnd_net = net_number("GND")
_span = (THERMAL_VIA_GRID - 1) * THERMAL_VIA_PITCH / 2
_thermal_vias = 0
for _i in range(THERMAL_VIA_GRID):
    for _j in range(THERMAL_VIA_GRID):
        _vx = -_span + _i * THERMAL_VIA_PITCH
        _vy = -_span + _j * THERMAL_VIA_PITCH
        # Guard rather than trust the arithmetic: if the grid/pitch is ever
        # retuned, a via that would hang off the EP edge is a short to the
        # perimeter pads, not a cosmetic issue.
        if abs(_vx) + THERMAL_VIA_SIZE / 2 > EP_HALF_WIDTH or \
           abs(_vy) + THERMAL_VIA_SIZE / 2 > EP_HALF_WIDTH:
            raise RuntimeError(
                f"thermal via at local ({_vx:.2f}, {_vy:.2f}) extends past U6's "
                f"{EP_HALF_WIDTH * 2:.2f}mm exposed pad - retune "
                f"THERMAL_VIA_GRID/THERMAL_VIA_PITCH")
        board.traceItems.append(Via(
            position=Position(round(_u6x + _vx, 3), round(_u6y + _vy, 3)),
            size=THERMAL_VIA_SIZE, drill=THERMAL_VIA_DRILL,
            layers=["F.Cu", "B.Cu"], net=_gnd_net,
            tstamp=str(uuid_module.uuid4())))
        _thermal_vias += 1
from kiutils.items.brditems import Segment

# F1's fuse holder (Keystone 3568) has TWO pads per terminal (3.4mm apart,
# 0.62mm copper gap), joined physically by the metal clip - but KiCad needs
# them joined in copper too, and FreeRouting left exactly these two links
# unrouted on every 6-layer attempt. A straight strap between same-numbered
# pads, entirely inside the holder's own footprint (no other net can be in
# that gap), is deterministic and DRC-checked like any other copper.
_f1 = next(fp for fp in board.footprints if fp.properties.get("Reference") == "F1")
_fx, _fy, _fa = _f1.position.X, _f1.position.Y, _f1.position.angle or 0
_by_num = {}
for _pad in _f1.pads:
    _lx, _ly = _pad.position.X, _pad.position.Y
    _ax, _ay = (_fx + _ly, _fy - _lx) if _fa == 90 else (_fx + _lx, _fy + _ly)
    _by_num.setdefault(str(_pad.number), []).append((_ax, _ay, _pad.net))
_straps = 0
for _num, _pts in _by_num.items():
    if len(_pts) != 2 or _pts[0][2] is None:
        continue
    (_x1, _y1, _net), (_x2, _y2, _) = _pts
    for _layer in ("F.Cu", "B.Cu"):
        board.traceItems.append(Segment(
            start=Position(round(_x1, 3), round(_y1, 3)), end=Position(round(_x2, 3), round(_y2, 3)),
            width=1.0, layer=_layer, net=_net.number, tstamp=str(uuid_module.uuid4())))
    _straps += 1
assert _straps == 2, f"expected 2 F1 terminal straps, made {_straps}"
print("Added F1 terminal straps (both pad pairs, F.Cu + B.Cu)")

print(f"Added {_thermal_vias} thermal vias under U6's exposed pad "
      f"({THERMAL_VIA_GRID}x{THERMAL_VIA_GRID} @ {THERMAL_VIA_PITCH}mm, "
      f"{THERMAL_VIA_SIZE}/{THERMAL_VIA_DRILL}mm, net GND)")

print(f"Board outline: {board_width:.1f} x {board_height:.1f} mm, "
      f"{len(board.footprints)} footprints, {len(net_registry)} nets")

# ---------------------------------------------------------------------------
# 7. Verification on the IN-MEMORY board (before writing/upgrading): overlap
#    check and net pin-count check. Done here rather than by re-parsing the
#    written file, because kiutils' own reader can't parse the abbreviated
#    "(net 0)" token KiCad's real writer uses for unconnected pads once the
#    file has gone through `pcb upgrade` - a kiutils reader limitation, not a
#    problem with the file itself (same issue hit and worked around in
#    build_schematic.py). The in-memory `board.footprints` is authoritative
#    for what was actually generated either way.
# ---------------------------------------------------------------------------
MECHANICAL_FOOTPRINT_COUNT = 4  # MH1-MH4 case-mounting holes - not schematic parts
assert len(board.footprints) == len(parts) + MECHANICAL_FOOTPRINT_COUNT, \
    (f"footprint count mismatch: {len(board.footprints)} vs {len(parts)} parts "
     f"+ {MECHANICAL_FOOTPRINT_COUNT} mechanical")

boxes = []
for fp in board.footprints:
    x0, y0, x1, y1 = footprint_bbox(fp)
    if fp.position.angle == 90:
        # Same KiCad rotation used at placement time: local (x,y) -> (y,-x),
        # so the local bbox corners map to (y0,-x1)-(y1,-x0). Skipping this
        # for rotated parts (as an earlier version did) produces a false
        # overlap-or-clear here - it checks the UNROTATED footprint against
        # neighbors placed relative to its actual ROTATED footprint. (An
        # earlier version of this transform used the wrong rotation
        # direction (-y,x) - it looked internally consistent, since both the
        # placer and this check used the same wrong formula, but it didn't
        # match KiCad's real rotation, so real DRC caught pad clearance
        # violations this bbox check couldn't see either way.)
        x0, y0, x1, y1 = y0, -x1, y1, -x0
    boxes.append((fp.path, fp.position.X + x0, fp.position.Y + y0,
                 fp.position.X + x1, fp.position.Y + y1))
overlaps = []
for i in range(len(boxes)):
    for j in range(i + 1, len(boxes)):
        _, ax0, ay0, ax1, ay1 = boxes[i]
        _, bx0, by0, bx1, by1 = boxes[j]
        if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
            overlaps.append((boxes[i][0], boxes[j][0]))
assert not overlaps, f"overlapping footprint bounding boxes: {overlaps}"
print("Placement OK: no overlapping footprint bounding boxes")

pcb_net_pins = {}
seen_logical_pins = set()
for fp in board.footprints:
    ref = fp.properties.get("Reference")
    for pad in fp.pads:
        if pad.net and pad.net.name:
            # Some real footprints (e.g. F1's Keystone 3568 Mini blade fuse
            # holder) have TWO physical pads sharing the same pad NUMBER per
            # terminal (redundant solder joints for mechanical strength) -
            # that's one logical connection point, same as the schematic's
            # one pin, so dedupe by (ref, pad.number) rather than counting
            # every physical pad instance.
            logical_pin = (ref, pad.number)
            if logical_pin in seen_logical_pins:
                continue
            seen_logical_pins.add(logical_pin)
            pcb_net_pins.setdefault(pad.net.name, 0)
            pcb_net_pins[pad.net.name] += 1
sch_net_pins = {}
for (ref, pin), name in pad_net.items():
    sch_net_pins[name] = sch_net_pins.get(name, 0) + 1
mismatches = {n: (sch_net_pins[n], pcb_net_pins.get(n, 0)) for n in sch_net_pins
              if sch_net_pins[n] != pcb_net_pins.get(n, 0)}
assert not mismatches, f"net pin-count mismatches (schematic vs PCB): {mismatches}"
print(f"Net check OK: all {len(sch_net_pins)} nets have matching pin "
      f"counts between schematic and PCB")

# ---------------------------------------------------------------------------
# 7b. Net classes: real trace widths for the nets that carry real current
# ---------------------------------------------------------------------------
# Added 2026-08-12 (review finding). Before this, the project defined exactly
# one net class ("Default", 0.2mm) and every one of the ~690 routed segments on
# the finished board came out 0.2mm wide - the 12V input path and all four
# motor phases included. 0.2mm on 1oz copper is roughly a 0.5A trace at a 10C
# rise; this board fuses its input at 2A and chops 1.5A per motor phase, in an
# engine bay where ambient alone can be 125C. That's not a margin problem, the
# traces were simply undersized for their own circuit.
#
# Widths below are IPC-2221 external-layer, 1oz, 10C rise, then checked to
# leave real headroom over each net's actual worst case rather than sized
# exactly to it:
#   1.0mm -> ~2.4A capability, carrying a 2A-fused input      (Power)
#   0.8mm -> ~2.0A capability, carrying 1.5A/phase motor coils (Motor)
# The 10C-rise figure is a room-temperature reference number, which is why
# both are sized well above the actual load rather than at it - at 125C
# ambient the same copper carries meaningfully less.
#
# GND deliberately stays on Default: its return path is the full In1.Cu plane,
# and route_board.py fills that zone with ZONE_CONNECTION_FULL (solid pad
# connection, no thermal relief), so GND pads tie straight into a whole layer
# of copper. Forcing 1.0mm GND traces on top of that would add nothing
# electrically while making a 0.5mm-pitch VQFN board much harder to route.
# /SW (the buck switch node) also stays narrow ON PURPOSE - it carries little
# current here (the 5V rail only feeds the 3.3V LDO), and widening a
# high-dv/dt switching node just turns it into a better antenna.
#
# Net names here carry NO sheet-path prefix. build_schematic.py's exported
# netlist shows local labels as "/VIN_PROT", but build_pcb.py registers nets
# under the bare label text, so that is what actually lands in the .kicad_pcb
# and what KiCad matches these patterns against. The assertion below is what
# caught the "/"-prefixed first attempt - it matched nothing, which would have
# left every trace at 0.2mm while still printing a cheerful success line.
#
# Two tiers, because the limit is geometric, not electrical. Any trace landing
# on U2 or U6 has to fit between neighbouring pads on a 0.5mm-pitch VQFN:
# with 0.25mm pads and the board's 0.2mm clearance that caps the trace at
# 0.35mm right at the pad, no matter how much current it carries. (Measured
# from the real footprints, not assumed - see the pad-pitch check in the
# review notes.) VIN/VIN_FUSED never touch a fine-pitch part - they only see
# J6's 5.08mm screw terminal, F1's blade holder and two SOT-23s - so they can
# take a genuinely wide trace.
#
# The fine-pitch nets are NOT left at 0.35mm on the finished board: route_
# board.py widens their trunks afterwards (see widen_power_traces there),
# which is the normal neck-down practice a human would hand-route. These
# values are the ROUTING width, the width the autorouter needs to physically
# escape the pads.
NET_CLASSES = {
    "PowerIn": {
        "nets": ["VIN", "VIN_FUSED"],
        "track_width": 0.8,
        "via_diameter": 0.8,
        "via_drill": 0.4,
    },
    # These two route at the DEFAULT 0.2mm and get their real width afterwards
    # from route_board.py's widening pass. That is deliberate, and it is the
    # opposite of the obvious approach, so it needs saying plainly:
    #
    # Forcing the router to use a wide trace here does not produce a wide
    # board, it produces an UNROUTED board. Every width tried above the
    # default left connections dead at U6's escape - 0.35mm with 0.8mm vias
    # left 2, 0.35mm with 0.6mm vias left 4 - because four phase nets have to
    # fan from a 0.5mm-pitch pad row out to a 2.54mm-pitch connector, and the
    # wider each one is, the less room the others have. Meanwhile the escape
    # itself is about a millimetre long: its width is nearly irrelevant to
    # temperature rise, because the pad and the trunk on either side sink the
    # heat. Wide where it matters, narrow where it must be - that is what
    # neck-down IS, and it is what a person hand-routing this would do.
    #
    # Vias stay at the board default too. An 0.8mm via needs a 1.0mm keepout,
    # more than a 0.5mm-pitch pad field has anywhere, so oversizing them just
    # blocks the layer changes the middle escapes need.
    # NO per-class clearance override here, and that is a measured decision
    # rather than an omission. Reserving extra space around these nets at
    # routing time would let the widening pass below take more of the trunk to
    # full width - the idea is sound and it demonstrably works on the widening
    # side. This board is simply too dense to pay for it: 0.45mm clearance
    # left 19 nets unrouted, 0.3mm left 12. Both were tried end to end.
    # A board that carries more copper on five nets but does not connect is
    # not a better board, so connectivity wins and the widening pass takes
    # whatever room the default 0.2mm spacing happens to leave.
    "PowerDist": {
        "nets": ["VIN_PROT"],
        "track_width": 0.2,
        "via_diameter": 0.6,
        "via_drill": 0.3,
    },
    "Motor": {
        "nets": ["AOUT1", "AOUT2", "BOUT1", "BOUT2"],
        "track_width": 0.2,
        "via_diameter": 0.6,
        "via_drill": 0.3,
    },
}

# Post-route widening ladder, applied by route_board.py. Each segment on these
# nets is widened to the FIRST width here that still clears everything around
# it, so a segment in open board takes the full 0.6mm while one threading past
# a neighbour takes whatever it can - rather than an all-or-nothing test that
# leaves anything awkward at the bare 0.2mm default.
# Capability on 1oz external copper (IPC-2221, 20C rise):
#   0.60mm -> 2.24A     0.50mm -> 1.96A
#   0.40mm -> 1.67A     0.30mm -> 1.33A
# against a 2A fuse on VIN_PROT and 1.5A/phase on the motor outputs.
TRUNK_WIDTH_LADDER = [0.6, 0.5, 0.4, 0.3]
TRUNK_NETS = ["VIN_PROT", "AOUT1", "AOUT2", "BOUT1", "BOUT2"]

PRO = os.path.join(HERE, "Thermo.kicad_pro")
_pro = json.load(open(PRO, encoding="utf-8"))
_net_settings = _pro.setdefault("net_settings", {})
_existing = {c["name"]: c for c in _net_settings.get("classes", [])}
_default = _existing.get("Default")
assert _default is not None, "Thermo.kicad_pro has no Default net class to base others on"

# Build each new class by copying Default and overriding only the fields that
# differ - so clearance, diff-pair and microvia settings stay consistent with
# whatever Default already uses instead of being re-specified (and drifting)
# here.
_classes = [_default]
_patterns = []
for _name, _spec in NET_CLASSES.items():
    _cls = dict(_default)
    _cls["name"] = _name
    _cls["track_width"] = _spec["track_width"]
    _cls["via_diameter"] = _spec["via_diameter"]
    _cls["via_drill"] = _spec["via_drill"]
    if "clearance" in _spec:
        _cls["clearance"] = _spec["clearance"]
    _cls["priority"] = len(_classes)   # any real number beats Default's INT_MAX
    _classes.append(_cls)
    for _net in _spec["nets"]:
        _patterns.append({"netclass": _name, "pattern": _net})

_net_settings["classes"] = _classes
_net_settings["netclass_patterns"] = _patterns
json.dump(_pro, open(PRO, "w", encoding="utf-8"), indent=2)
print(f"Net classes: wrote {len(_classes)} classes / {len(_patterns)} patterns "
      f"to Thermo.kicad_pro "
      + ", ".join(f"{n}={s['track_width']}mm" for n, s in NET_CLASSES.items()))

# The patterns above are matched by KiCad against its OWN net names, which
# carry a sheet-path prefix for local labels ("/VIN_PROT") but not for power
# symbols ("VIN"). Getting that wrong fails SILENTLY - the class simply never
# matches and every trace stays 0.2mm, which is exactly the bug being fixed -
# so check every pattern against the real net registry rather than trusting
# the prefix convention.
_unmatched = [p["pattern"] for p in _patterns if p["pattern"] not in net_registry]
assert not _unmatched, (
    f"net class patterns match no real net: {_unmatched}. Real nets carrying "
    f"current: {sorted(n for n in net_registry if 'VIN' in n or 'OUT' in n)}")

board.to_file(PCB)
print("Wrote", PCB)

# kiutils' Footprint.properties is a plain {name: value} str dict (see
# gotchas doc) - it has no field for a property's own position/layer/font, so
# to_file() can only write a bare `(property "Reference" "REF")` token for
# every part, with the position stripped out even if the original library
# footprint had one. KiCad's own `pcb upgrade` below fills in whatever's
# missing on a bare property using ITS OWN built-in default for that
# property NAME - Reference defaults to (at 0 0 0) on F.SilkS at 1.27mm -
# which lands every single reference designator dead center on the part, on
# top of its own pads, no matter how small the part is. That's the actual
# cause of every silk_over_copper/silk_overlap DRC finding on this board
# (confirmed: Value/Datasheet/Description bare properties DON'T show up in
# those violations, because KiCad's default for THOSE property names is an
# F.Fab/hidden placement, not visible silkscreen - it's specifically
# Reference's default that's the problem). Patched here, before the upgrade
# step, by giving each Reference its own real position (just clear of that
# part's own bbox, computed above) and a font size that actually fits at 2mm
# part spacing - exact string match (not upgrade-tolerant regex) because this
# runs BEFORE upgrade, while the bare one-line form kiutils writes is still
# exactly known.
text = open(PCB, encoding="utf-8").read()
for ref, (dx, dy) in ref_label_pos.items():
    old = f'(property "Reference" "{ref}")'
    # Cluster members (anchor + satellites) sit ~2mm apart BY DESIGN, so
    # there's no clear spot for a readable 0.8mm label next to each one -
    # their references go on F.Fab (the assembly drawing, which is where an
    # assembler or a debugging human actually looks them up) instead of
    # silkscreen they'd only smear across neighboring pads.
    layer = "F.Fab" if (ref in CLUSTERS or ref in SATELLITES) else "F.SilkS"
    new = (f'(property "Reference" "{ref}" (at {dx} {dy} 0) (layer "{layer}") '
           f'(effects (font (size 0.8 0.8) (thickness 0.12))))')
    count = text.count(old)
    assert count == 1, f"expected exactly 1 bare Reference property for {ref}, found {count}"
    text = text.replace(old, new, 1)

# Same bare-property patch as Reference above, but Value text is NOT unique
# per part (several caps share "100nF (AEC-Q200)", for instance) - matching
# and replacing by value-string content alone, in val_order (sorted by lane
# position, not file position), would consume the FIRST matching occurrence
# in the FILE regardless of which part's computed position it's supposed to
# get, silently assigning the wrong (dx, dy) to the wrong part whenever two
# parts share a value. Iterating val_layout in its own insertion order
# instead - which matches parts.items()'s order, which is the same order
# footprints were appended to the board and therefore the same order they
# appear in the file - keeps each sequential .replace(old, new, 1) call
# consuming occurrences left-to-right in true file order, so it lines up
# with the intended part even when several bare properties are textually
# identical.
for ref in val_layout:
    dx, dy = val_label_pos[ref]
    value = parts[ref]["value"]
    old = f'(property "Value" "{value}")'
    new = (f'(property "Value" "{value}" (at {dx} {dy} 0) (layer "F.Fab") '
           f'(effects (font (size {VALUE_FONT} {VALUE_FONT}) (thickness 0.08))))')
    assert old in text, f"expected a bare Value property for {ref} ({value!r})"
    text = text.replace(old, new, 1)

# Same kiutils-output-doesn't-match-real-KiCad problem, different token: each
# back-silkscreen logo polygon's uuid was set via GrPoly's `tstamp` field,
# which kiutils writes as a bare, UNQUOTED `(tstamp xxxx)` - not the quoted
# `(uuid "xxxx")` a real KiCad-written gr_poly has. Same fix, same reasoning
# as the Reference patch above: exact string replace, not regex.
for poly_uuid in logo_uuids:
    old_tstamp = f"(tstamp {poly_uuid})"
    new_uuid = f'(uuid "{poly_uuid}")'
    count = text.count(old_tstamp)
    assert count == 1, f"expected exactly 1 logo-polygon tstamp token for {poly_uuid}, found {count}"
    text = text.replace(old_tstamp, new_uuid, 1)

open(PCB, "w", encoding="utf-8").write(text)
print(f"Repositioned {len(ref_label_pos)} Reference labels clear of their own footprints")

# ---------------------------------------------------------------------------
# 8. Upgrade to current KiCad format (same reasoning as build_schematic.py),
#    then run a real DRC via kicad-cli (KiCad's own engine, not kiutils).
# ---------------------------------------------------------------------------
result = subprocess.run([KICAD_CLI, "pcb", "upgrade", PCB], capture_output=True, text=True)
print("Upgraded to current KiCad format:" if result.returncode == 0 else "WARNING: upgrade failed:",
      (result.stdout or result.stderr).strip())

drc_path = os.path.join(os.environ.get("TEMP", HERE), "thermo_pcb_drc.json")
result = subprocess.run([KICAD_CLI, "pcb", "drc", "--format", "json",
                         "--output", drc_path, "--exit-code-violations", PCB],
                        capture_output=True, text=True)
drc = json.load(open(drc_path, encoding="utf-8"))
violations = drc.get("violations", [])
by_type = {}
for v in violations:
    t = v.get("type", "unknown")
    by_type[t] = by_type.get(t, 0) + 1
print("DRC violation summary (unrouted board - 'unconnected_items' is EXPECTED "
      "for every net, everything else is worth a look):")
for t, count in sorted(by_type.items()):
    print(f"  {t}: {count}")
unexpected = {t: c for t, c in by_type.items() if t != "unconnected_items"}
if unexpected:
    print("NOTE: non-routing DRC findings present, see", drc_path, "for details:", unexpected)
else:
    print("No unexpected DRC findings (only unrouted-net warnings, as expected).")
