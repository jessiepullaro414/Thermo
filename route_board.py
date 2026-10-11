"""
Routes Thermo.kicad_pcb with FreeRouting, then adds GND/+3V3 zone
pours on top of the finished routing.

Four steps, each independently verifiable:
  1. Export a Specctra .dsn from the board using KiCad's OWN Python API
     (pcbnew.ExportSpecctraDSN) - the real exporter built into pcbnew, not a
     reimplementation. This runs under KiCad's *bundled* Python interpreter
     (which has the `pcbnew` module), not the Python running this script.
  2. Run FreeRouting headless (java -jar, no GUI) on the .dsn to produce a
     routed .ses session file.
  3. Import that .ses back into the board with KiCad's own
     pcbnew.ImportSpecctraSES and save.
  4. Add GND (In1.Cu) and +3V3 (In4.Cu) zone pours and fill them - done
     AFTER routing, not before, so they're purely additive copper on an
     already-100%-connected-by-traces board rather than something any net's
     connectivity actually depends on (see add_and_fill_zones' own comment
     for why doing this before routing backfired).

Requires:
  - tools/freerouting-2.2.4.jar (see README - Java + FreeRouting setup)
  - KiCad's bundled Python at KICAD_PYTHON below (ships with any KiCad
    install; distinct from the system Python used to run this file)

This does NOT run kicad-cli DRC itself - run run_drc.py afterward to verify
the routed result (clearance, unrouted-net count, etc).
"""
import ast
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PCB = os.path.join(HERE, "Thermo.kicad_pcb")
DSN = os.path.join(HERE, "Thermo.dsn")
SES = os.path.join(HERE, "Thermo.ses")
FREEROUTING_JAR = os.path.join(HERE, "tools", "freerouting-2.2.4.jar")

KICAD_PYTHON = r"C:\Program Files\KiCad\10.0\bin\python.exe"
JAVA_CANDIDATES = [
    r"C:\Program Files\Eclipse Adoptium\jre-25.0.3.9-hotspot\bin\java.exe",
]

# Autorouter effort: cap passes so a bad/congested board fails fast instead of
# spinning forever, rather than trying to tune "good enough" up front.
# `-oit 0` disables FreeRouting's "stop early if the score hasn't improved
# much in the last 10 passes" behavior, so it keeps trying up to MAX_PASSES
# instead of settling for a plateau - cheap insurance on a small board like
# this one, and matters more now that no zones exist yet at routing time
# (see add_and_fill_zones below) - this is genuinely just ordinary trace
# routing, same regime that's reliably reached 0 unrouted before.
# 150 (not the original 60): Thermo's U6 (a 0.5mm-pitch VQFN) creates real
# local congestion FreeRouting sometimes needs several stochastic restarts
# to clear - runs on this board converged anywhere from pass #4 (13s total)
# to pass #18 (45-75s total) with 1-2 nets still stuck right at U6, and one
# fully-clean run. IMPORTANT: only run this on a FRESH unrouted board (via
# build_pcb.py) - re-running route_board.py on a board that already has
# zones filled reliably HANGS FreeRouting indefinitely (confirmed directly:
# two separate attempts sat at flat memory usage for minutes with zero
# output, unlike every real run's steadily-climbing memory - not a "just
# needs more time" situation, a real deadlock specific to that scenario).
# If a re-route is ever needed, regenerate from build_pcb.py first.
MAX_PASSES = 150
FREEROUTING_TIMEOUT_S = 600   # per attempt - see run_freerouting()
OPTIMIZATION_IMPROVEMENT_THRESHOLD = 0


def find_java():
    import shutil
    exe = shutil.which("java")
    if exe:
        return exe
    for candidate in JAVA_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    raise SystemExit("java not found - see README for the Java + FreeRouting setup")


def run_kicad_python(label, script):
    result = subprocess.run([KICAD_PYTHON, "-c", script], capture_output=True, text=True)
    print(result.stdout.strip())
    if result.returncode != 0:
        print(result.stderr.strip(), file=sys.stderr)
        raise SystemExit(f"{label} failed (exit {result.returncode})")


def export_dsn():
    if not os.path.isfile(KICAD_PYTHON):
        raise SystemExit(f"KiCad's bundled Python not found at {KICAD_PYTHON}")
    # repr() on every embedded path, not an f-string splice - Windows paths
    # contain sequences like "\Users" that a plain (non-raw) generated string
    # literal misreads as a unicode escape (\U...); repr() escapes correctly
    # no matter where the path lands in the generated script text.
    run_kicad_python("DSN export", f'''
import pcbnew
board = pcbnew.LoadBoard({PCB!r})
ok = pcbnew.ExportSpecctraDSN(board, {DSN!r})
print("DSN export:", "OK" if ok else "FAILED", "->", {DSN!r})
if not ok:
    raise SystemExit(1)
''')


def run_freerouting(quiet=False):
    """Returns the number of connections FreeRouting reported as still
    unrouted (parsed from its own summary line), or None if that line
    couldn't be found."""
    java = find_java()
    if not os.path.isfile(FREEROUTING_JAR):
        raise SystemExit(f"FreeRouting jar not found at {FREEROUTING_JAR} - see README")
    cmd = [java, "-jar", FREEROUTING_JAR, "-de", DSN, "-do", SES,
           "-mp", str(MAX_PASSES), "-oit", str(OPTIMIZATION_IMPROVEMENT_THRESHOLD),
           "--gui.enabled=false"]
    if not quiet:
        print("Running:", " ".join(cmd), flush=True)
    # Per-attempt time limit (added 2026-10-03): with no limit, one attempt
    # that wandered into a long optimization tail (or the known hang) ate a
    # whole hour-long run before the retry loop ever got a second chance.
    # A timed-out attempt is just an unsuccessful attempt - the next one is
    # a fresh randomized start, which is what actually converges.
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=FREEROUTING_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"FreeRouting attempt timed out after {FREEROUTING_TIMEOUT_S}s", flush=True)
        if os.path.isfile(SES):
            os.remove(SES)
        return None
    # FreeRouting logs to stdout even on success - keep the tail, it's where
    # the final pass/route-completion summary shows up.
    tail = result.stdout.strip().splitlines()[-40:]
    if not quiet:
        print("\n".join(tail))
    if result.returncode != 0:
        print(result.stderr.strip()[-2000:], file=sys.stderr)
        raise SystemExit(f"FreeRouting failed (exit {result.returncode})")
    if not os.path.isfile(SES):
        raise SystemExit("FreeRouting exited OK but did not produce a .ses file")
    # FreeRouting's summary line carries a "(N unrouted)" only when N > 0 - on
    # a fully-routed board it just prints the score and stops. Treating a
    # missing count as "unknown" made every clean run look like a failure and
    # burned all the retries; a completed session with no count IS zero.
    m = None
    for line in result.stdout.splitlines():
        if "session completed" not in line:
            continue
        hit = re.search(r"\((\d+) unrouted\)", line)
        m = int(hit.group(1)) if hit else 0
    return m


# The autorouter is stochastic - it does randomized restarts, and this board's
# 0.5mm-pitch VQFN escapes sit right at the edge of what it can solve. Repeat
# runs of the SAME input have landed anywhere from fully clean to 2 nets stuck
# at U6, which the original single-shot flow simply accepted whichever way it
# fell. Retrying is what actually converges: keep the first clean result, and
# if none of the attempts is clean, keep the best one and say so loudly rather
# than leaving a silently-incomplete board behind.
MAX_ROUTE_ATTEMPTS = 6


def route_until_clean():
    best_unrouted, best_ses = None, None
    for attempt in range(1, MAX_ROUTE_ATTEMPTS + 1):
        unrouted = run_freerouting(quiet=(attempt > 1))
        print(f"route attempt {attempt}/{MAX_ROUTE_ATTEMPTS}: "
              f"{unrouted if unrouted is not None else '?'} unrouted", flush=True)
        if unrouted == 0:
            return 0
        if unrouted is not None and (best_unrouted is None or unrouted < best_unrouted):
            best_unrouted = unrouted
            best_ses = open(SES, encoding="utf-8").read()
    if best_ses is not None:
        open(SES, "w", encoding="utf-8").write(best_ses)
    print(f"WARNING: no fully-routed result in {MAX_ROUTE_ATTEMPTS} attempts - "
          f"keeping the best ({best_unrouted} unrouted). The remaining "
          f"connections need hand-routing in pcbnew before this board is real.")
    return best_unrouted


def import_ses():
    run_kicad_python("SES import", f'''
import pcbnew
board = pcbnew.LoadBoard({PCB!r})
ok = pcbnew.ImportSpecctraSES(board, {SES!r})
print("SES import:", "OK" if ok else "FAILED")
if not ok:
    raise SystemExit(1)
board.Save({PCB!r})
print("Saved routed board to", {PCB!r})
''')


ZONE_INSET_MM = 0.5   # clearance from Edge.Cuts


def add_and_fill_zones():
    # Deliberately done AFTER routing is complete, not before: an earlier
    # version added the GND/+3V3 zone OUTLINES in build_pcb.py, before
    # routing, so FreeRouting's DSN "plane" mechanism would treat In1.Cu/
    # In2.Cu as pre-claimed and route other signals around them. That
    # backfired two ways: (1) it made this already-tight board (0.5mm-pitch
    # LQFP64, ~0.5mm-pitch VQFN12) noticeably harder to fully autoroute -
    # a solid zone removes a WHOLE layer's normal "just drop a via here"
    # flexibility everywhere, not only where the plane's own net needs it;
    # (2) worse, FreeRouting would sometimes report "100% routed" while
    # `run_drc.py` still found real "missing connection" findings between a
    # pad and the plane - it had skipped drawing an explicit trace/via to
    # some pads, ASSUMING the (not-yet-actually-computed) plane fill would
    # cover them, but the REAL fill (computed afterward, accounting for
    # clearance to nearby copper) didn't always reach every such pad.
    #
    # Fix: route everything as ordinary traces first (same reliable, simple
    # regime that got 0 unconnected items before any zones existed), THEN
    # add the zones as purely ADDITIVE copper on top of an already-100%-
    # connected board. Any GND/+3V3 trace or via the zone happens to
    # overlap just becomes redundant (harmless) rather than being the ONLY
    # connection - so there's no longer any way for a pad to end up
    # "connected only via a plane that doesn't quite reach it."
    #
    # Solid (not thermal-relief) pad connections, same reasoning as before:
    # no spoke geometry to fail, and this board isn't hand-soldered at a
    # scale where thermal relief's easier-rework benefit matters more than
    # connection reliability.
    #
    # ONE ZONE PER SUBPROCESS CALL, not both in one script: filling two
    # zones on two different layers in the SAME pcbnew process reliably
    # SEGFAULTS on the subsequent board.Save() (confirmed directly - two
    # zones filled and saved together crashes every time, one zone at a
    # time with identical settings never does) - looks like a real
    # threading/state bug in this KiCad build's zone filler under
    # scripting, not something to route around by tweaking zone settings.
    # Two independent load-add-fill-save cycles, each in its own process,
    # sidesteps it entirely: the second cycle loads the file the first
    # cycle already saved (with its zone intact) and adds/fills only the
    # new one.
    # *** REVISED 2026-10-04 (6-layer, solid planes) ***: the outlines are
    # now added BEFORE routing again (add_plane_outlines below), and this
    # step only FILLS them. Both failure modes above came from the old
    # 4-layer board, where the "plane" layers also carried signals: (1) is
    # moot now that In1/In4 are dedicated planes the router can't use for
    # signals anyway, and (2) happened because other copper on the plane
    # layer carved the fill away from pads - with nothing but via antipads on
    # In1/In4, the fill reaches every via. And DRC (the release gate) checks
    # every plane connection either way. The payoff: with the planes declared
    # in the DSN, every GND/+3V3 pin just drops a via to its plane instead of
    # FreeRouting threading the two biggest nets on the board as traces -
    # which is what left the last few connections unroutable.
    for net_name, layer_name in PLANES:
        run_kicad_python(f"Fill {net_name} zone ({layer_name})", f'''
import pcbnew
board = pcbnew.LoadBoard({PCB!r})
zones = [z for z in board.Zones()
         if z.GetNetname() == {net_name!r} and z.GetLayer() == pcbnew.{layer_name}]
if len(zones) != 1:
    raise SystemExit(f"expected 1 {net_name} zone on {layer_name}, found {{len(zones)}}")
pcbnew.ZONE_FILLER(board).Fill(zones)
board.Save({PCB!r})
print("Filled", {net_name!r}, "zone on", {layer_name!r})
''')


PLANES = [("GND", "In1_Cu"), ("+3V3", "In4_Cu")]

# ---------------------------------------------------------------------------
# Plane fanout (added 2026-10-05, user decision)
# ---------------------------------------------------------------------------
# With the planes declared in the DSN, FreeRouting KNOWS a GND/+3V3 pad is
# unconnected until something reaches the plane - but it won't drop that via
# itself: the first planes-declared run left 45 of them hanging. Without the
# planes declared it routes GND/+3V3 as ordinary traces instead, and those
# two nets (63 pins between them) are the congestion that left the last 2-4
# signal connections unroutable on every attempt. So do what a human layout
# engineer does first: give every SMD pad on a plane net its own short stub
# + via straight down to the plane, BEFORE routing. FreeRouting then sees
# those nets as complete and spends all four signal layers on signals.
#
# Placement is a plain search, checked against every other-net pad, via and
# track (axis-aligned bounding boxes - conservative for rotated pads): try
# the outward direction (away from the part's center) first, nearest
# distance and smallest sideways offset first. A pad that finds no legal
# spot is reported, not forced - the DRC release gate then flags it.
FANOUT_SCRIPT = r'''
import math
import pcbnew

PCB = __PCB__
PLANE_NETS = ("GND", "+3V3")
VIA_D, VIA_DRILL, STUB_W = 0.6, 0.3, 0.25
CLR = 0.22           # copper clearance, a little over the board's 0.2mm rule
EDGE_CLR = 0.6       # via-to-board-edge
MM, NM = pcbnew.ToMM, pcbnew.FromMM

board = pcbnew.LoadBoard(PCB)
eb = board.GetBoardEdgesBoundingBox()
edge = (MM(eb.GetLeft()), MM(eb.GetTop()), MM(eb.GetRight()), MM(eb.GetBottom()))

def rect_of(item):
    bb = item.GetBoundingBox()
    return (MM(bb.GetLeft()), MM(bb.GetTop()), MM(bb.GetRight()), MM(bb.GetBottom()))

def pt_rect(px, py, r):
    dx = max(r[0] - px, 0.0, px - r[2])
    dy = max(r[1] - py, 0.0, py - r[3])
    return math.hypot(dx, dy)

# Obstacles: (rect, netcode, is_through) - SMD pads only block their own layer,
# but every part here is top-side, so treating all copper as one plane of
# obstacles is conservative and simple.
obstacles = []
for fp in board.GetFootprints():
    for pad in fp.Pads():
        obstacles.append((rect_of(pad), pad.GetNetCode()))
for t in board.GetTracks():
    obstacles.append((rect_of(t), t.GetNetCode()))

new_vias = []    # (x, y, netcode)
new_stubs = []   # (x1, y1, x2, y2, netcode)

def via_ok(x, y, net):
    r = VIA_D / 2
    if (x - r < edge[0] + EDGE_CLR or x + r > edge[2] - EDGE_CLR or
            y - r < edge[1] + EDGE_CLR or y + r > edge[3] - EDGE_CLR):
        return False
    for rect, n in obstacles:
        if n != net and pt_rect(x, y, rect) < r + CLR:
            return False
    for vx, vy, n in new_vias:
        need = (VIA_D + CLR) if n != net else VIA_D + 0.1
        if math.hypot(x - vx, y - vy) < need:
            return False
    for x1, y1, x2, y2, n in new_stubs:
        if n != net and seg_pt(x1, y1, x2, y2, x, y) < r + STUB_W / 2 + CLR:
            return False
    return True

def seg_pt(x1, y1, x2, y2, px, py):
    dx, dy = x2 - x1, y2 - y1
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

def stub_ok(x1, y1, x2, y2, net, own_rect):
    L = math.hypot(x2 - x1, y2 - y1)
    steps = max(2, int(L / 0.05))
    for i in range(steps + 1):
        px = x1 + (x2 - x1) * i / steps
        py = y1 + (y2 - y1) * i / steps
        # Where the stub still lies on top of its own pad it IS the pad - that
        # copper already sits at the footprint's own pin-to-pin spacing, so
        # only the part of the stub outside the pad is new copper to check.
        if pt_rect(px, py, own_rect) == 0:
            continue
        for rect, n in obstacles:
            if n != net and pt_rect(px, py, rect) < STUB_W / 2 + CLR:
                return False
        for vx, vy, n in new_vias:
            if n != net and math.hypot(px - vx, py - vy) < VIA_D / 2 + STUB_W / 2 + CLR:
                return False
    return True

placed, failed, skipped, shared = 0, [], 0, 0
for fp in board.GetFootprints():
    fx, fy = MM(fp.GetPosition().x), MM(fp.GetPosition().y)
    ref = fp.GetReference()
    for pad in fp.Pads():
        net = pad.GetNetname()
        if net not in PLANE_NETS or pad.HasHole():
            continue      # through-hole pads reach the plane on their own
        netcode = pad.GetNetCode()
        r = rect_of(pad)
        cx, cy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
        # already has a same-net via inside it (U6's exposed pad)?
        if any(n == netcode and pt_rect(MM(t.GetPosition().x), MM(t.GetPosition().y), r) == 0
               for t in board.GetTracks() if t.GetClass() == "PCB_VIA" for n in [t.GetNetCode()]):
            skipped += 1
            continue
        vx0, vy0 = cx - fx, cy - fy
        dirs = []
        if abs(vx0) >= abs(vy0) and vx0 != 0:
            dirs.append((math.copysign(1, vx0), 0.0))
        if vy0 != 0:
            dirs.append((0.0, math.copysign(1, vy0)))
        if abs(vx0) < abs(vy0) and vx0 != 0:
            dirs.append((math.copysign(1, vx0), 0.0))
        for d in [(1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)]:
            if d not in dirs:
                dirs.append(d)
        best = None
        for di, (ux, uy) in enumerate(dirs):
            half = (r[2] - r[0]) / 2 if ux else (r[3] - r[1]) / 2
            for k in range(0, 30):
                dist = half + VIA_D / 2 + CLR + k * 0.15
                for lat in (0.0, 0.4, -0.4, 0.8, -0.8, 1.2, -1.2):
                    x = cx + ux * dist + (-uy) * lat
                    y = cy + uy * dist + ux * lat
                    cost = dist + abs(lat) + di * 2.0
                    if best is not None and cost >= best[0]:
                        continue
                    if via_ok(x, y, netcode) and stub_ok(cx, cy, x, y, netcode, r):
                        best = (cost, x, y)
        share = False
        if best is None:
            # Fallback: no room for a NEW via (mid-row pin, or a decoupling cap
            # parked right outside the row by design) - share the nearest
            # same-net via already placed, if a clean stub reaches it.
            for vx, vy, n in sorted(new_vias, key=lambda v: math.hypot(v[0] - cx, v[1] - cy)):
                if n == netcode and math.hypot(vx - cx, vy - cy) <= 2.5 and                         stub_ok(cx, cy, vx, vy, netcode, r):
                    best, share = (0.0, vx, vy), True
                    break
        if best is None:
            failed.append(f"{ref}.{pad.GetNumber()}({net})")
            continue
        _, x, y = best
        layer = pcbnew.F_Cu if pad.IsOnLayer(pcbnew.F_Cu) else pcbnew.B_Cu
        trk = pcbnew.PCB_TRACK(board)
        trk.SetStart(pcbnew.VECTOR2I(NM(cx), NM(cy)))
        trk.SetEnd(pcbnew.VECTOR2I(NM(x), NM(y)))
        trk.SetWidth(NM(STUB_W))
        trk.SetLayer(layer)
        trk.SetNetCode(netcode)
        board.Add(trk)
        new_stubs.append((cx, cy, x, y, netcode))
        if share:
            shared += 1
            continue
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(NM(x), NM(y)))
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        try:
            via.SetWidth(NM(VIA_D))
        except TypeError:
            via.SetWidth(pcbnew.F_Cu, NM(VIA_D))
        via.SetDrill(NM(VIA_DRILL))
        via.SetNetCode(netcode)
        board.Add(via)
        new_vias.append((x, y, netcode))
        obstacles.append(((x - VIA_D / 2, y - VIA_D / 2, x + VIA_D / 2, y + VIA_D / 2), netcode))
        placed += 1

board.Save(PCB)
print(f"Plane fanout: {placed} pad(s) given a stub + via, {shared} sharing a neighbour's via, {skipped} already had one")
if failed:
    print("Plane fanout: NO legal spot for", ", ".join(failed), "- left for the router/DRC")
'''


def fanout_planes():
    run_kicad_python("Plane fanout", FANOUT_SCRIPT.replace("__PCB__", repr(PCB)))


def add_plane_outlines():
    """Unfilled plane outlines, added before DSN export so FreeRouting
    routes GND/+3V3 pins to the planes by via. One zone per subprocess -
    see add_and_fill_zones for the two-zones-one-process segfault."""
    for net_name, layer_name in PLANES:
        run_kicad_python(f"Add {net_name} plane outline ({layer_name})", f'''
import pcbnew
board = pcbnew.LoadBoard({PCB!r})
if any(z.GetNetname() == {net_name!r} and z.GetLayer() == pcbnew.{layer_name}
       for z in board.Zones()):
    raise SystemExit("plane outline already present - route_board.py must run on a FRESH board from build_pcb.py")
bbox = board.GetBoardEdgesBoundingBox()
inset = pcbnew.FromMM({ZONE_INSET_MM})
x0, y0 = bbox.GetLeft() + inset, bbox.GetTop() + inset
x1, y1 = bbox.GetRight() - inset, bbox.GetBottom() - inset
net = board.FindNet({net_name!r})
if net is None:
    raise SystemExit(f"net {net_name!r} not found on board")
zone = pcbnew.ZONE(board)
zone.SetLayer(pcbnew.{layer_name})
zone.SetNet(net)
zone.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
zone.SetLocalClearance(pcbnew.FromMM(0.2))
zone.SetMinThickness(pcbnew.FromMM(0.2))
outline = pcbnew.SHAPE_POLY_SET()
outline.NewOutline()
for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]:
    outline.Append(pcbnew.VECTOR2I(int(x), int(y)))
zone.SetOutline(outline)
board.Add(zone)
board.Save({PCB!r})
print("Added", {net_name!r}, "plane outline on", {layer_name!r})
''')


# ---------------------------------------------------------------------------
# Neck-down: widen the power/motor trunks after routing
# ---------------------------------------------------------------------------
# The autorouter has to route VIN_PROT and the four motor phases at 0.35mm,
# because that is the widest trace that physically fits between neighbouring
# pads on a 0.5mm-pitch VQFN at this board's 0.2mm clearance (see
# build_pcb.py's NET_CLASSES comment for the measurement). 0.35mm is fine for
# the last fraction of a millimetre into the pad, and NOT fine for the rest of
# the run: VIN_PROT sits behind a 2A fuse and each phase carries up to 1.5A.
#
# So do what a human hand-routing this would do - keep the escape narrow, widen
# everything past it. A segment is widened only if BOTH endpoints clear every
# fine-pitch pad by enough room for the wider trace plus clearance; anything
# touching the escape region keeps its routed width. FreeRouting can't express
# this itself (it has one width per net class), which is the only reason it
# happens here instead of at routing time.
#
# This is verified, not assumed: run_drc.py afterwards re-checks clearance with
# KiCad's own engine, and any widening that created a real conflict shows up
# there as a clearance violation rather than passing silently.
FINE_PITCH_REFS = ("U6", "U2", "U5", "U1")   # every part with <=0.65mm pitch
TRACK_CLEARANCE = 0.2


def widen_trunks():
    # The ladder and net list live in build_pcb.py so the routing width and the
    # final width are defined next to each other; read them out rather than
    # keeping a second copy here that could drift.
    src = open(os.path.join(HERE, "build_pcb.py"), encoding="utf-8").read()
    ladder_m = re.search(r"^TRUNK_WIDTH_LADDER = (\[.*?\])", src, re.S | re.M)
    nets_m = re.search(r"^TRUNK_NETS = (\[.*?\])", src, re.S | re.M)
    if not (ladder_m and nets_m):
        raise SystemExit("build_pcb.py no longer defines TRUNK_WIDTH_LADDER/TRUNK_NETS")
    ladder = ast.literal_eval(ladder_m.group(1))
    trunk_nets = ast.literal_eval(nets_m.group(1))

    run_kicad_python("Trunk widening", f'''
import math
import pcbnew

LADDER = {ladder!r}
TRUNK_NETS = set({trunk_nets!r})
TRACK_CLEARANCE = {TRACK_CLEARANCE!r}

board = pcbnew.LoadBoard({PCB!r})
MM = pcbnew.ToMM

def seg_point_dist(ax, ay, bx, by, px, py):
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

def seg_seg_dist(a1, a2, b1, b2):
    # No proper intersection test: two copper segments that genuinely cross
    # are either the same net (fine) or already a DRC error the router
    # wouldn't have produced. Endpoint-to-segment minimum is what matters for
    # the near-miss case this is actually guarding.
    return min(
        seg_point_dist(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1]),
        seg_point_dist(a1[0], a1[1], a2[0], a2[1], b2[0], b2[1]),
        seg_point_dist(b1[0], b1[1], b2[0], b2[1], a1[0], a1[1]),
        seg_point_dist(b1[0], b1[1], b2[0], b2[1], a2[0], a2[1]))

# Build the full obstacle list ONCE: every pad, via and track on the board,
# with the layers it occupies, its net, and a half-extent.
#
# An earlier version of this check only looked at the pads of the fine-pitch
# parts. That was the wrong question - it asked "is this segment inside a
# pad escape region", when what actually matters is "does this segment, once
# it is wider, still clear everything around it". It let through 9 real
# clearance violations, which is exactly the kind of thing that would have
# reached fab looking fine.
pads, vias, tracks = [], [], []
for fp in board.GetFootprints():
    for pad in fp.Pads():
        pos = pad.GetPosition()
        sz = pad.GetSize()
        pads.append((MM(pos.x), MM(pos.y),
                     math.hypot(MM(sz.x), MM(sz.y)) / 2,
                     pad.GetNetCode(), set(pad.GetLayerSet().Seq())))
for t in board.GetTracks():
    if t.GetClass() == "PCB_VIA":
        pos = t.GetPosition()
        # GetWidth() with NO layer argument trips a wxWidgets assert inside
        # PCB_VIA in KiCad 10 ("called without a layer argument"). Under
        # kicad-cli's headless python that assert does not raise and does not
        # print - it BLOCKS, forever, with the process sitting at 0% CPU. Cost
        # an entire hung routing run to find. Always pass the layer.
        vias.append((MM(pos.x), MM(pos.y), MM(t.GetWidth(pcbnew.F_Cu)) / 2,
                     t.GetNetCode(), None))          # None = all layers
    else:
        s, e = t.GetStart(), t.GetEnd()
        tracks.append((t, (MM(s.x), MM(s.y)), (MM(e.x), MM(e.y)),
                       MM(t.GetWidth()) / 2, t.GetNetCode(), t.GetLayer()))
print("obstacles:", len(pads), "pads,", len(vias), "vias,", len(tracks), "tracks")

def can_widen(track, s, e, layer, netcode, target):
    half = target / 2
    for px, py, pr, pnet, players in pads:
        if pnet == netcode or (players is not None and layer not in players):
            continue
        if seg_point_dist(s[0], s[1], e[0], e[1], px, py) < half + pr + TRACK_CLEARANCE:
            return False
    for vx, vy, vr, vnet, _ in vias:
        if vnet == netcode:
            continue
        if seg_point_dist(s[0], s[1], e[0], e[1], vx, vy) < half + vr + TRACK_CLEARANCE:
            return False
    for ot, os_, oe, ohalf, onet, olayer in tracks:
        if onet == netcode or olayer != layer or ot is track:
            continue
        if seg_seg_dist(s, e, os_, oe) < half + ohalf + TRACK_CLEARANCE:
            return False
    return True

# Split trunk traces into short chunks BEFORE deciding widths. This is the
# difference between neck-down working and not working at all.
#
# The router emits each trace as a few long segments. A single 10mm phase run
# from U6 to J5 is often one segment, and it passes within a fraction of a
# millimetre of U6's neighbouring pads at the very start. Testing that whole
# segment as one unit means the pinch at one end vetoes widening the other
# nine millimetres - which is exactly what happened: all four motor phases
# came back 100% unwidened while VIN_PROT, made of many shorter segments,
# widened fine. Chunking makes the decision local, so the escape stays thin
# and the run past it fattens up, which is the entire point of neck-down.
CHUNK_MM = 0.4
made = 0
for track, s, e, half, netcode, layer in tracks:
    if track.GetNetname() not in TRUNK_NETS:
        continue
    length = math.hypot(e[0] - s[0], e[1] - s[1])
    n = max(1, int(math.ceil(length / CHUNK_MM)))
    if n == 1:
        made += 1
        continue
    for i in range(n):
        t0, t1 = i / n, (i + 1) / n
        a = (s[0] + (e[0] - s[0]) * t0, s[1] + (e[1] - s[1]) * t0)
        b = (s[0] + (e[0] - s[0]) * t1, s[1] + (e[1] - s[1]) * t1)
        nt = pcbnew.PCB_TRACK(board)
        nt.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(a[0]), pcbnew.FromMM(a[1])))
        nt.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(b[0]), pcbnew.FromMM(b[1])))
        nt.SetWidth(track.GetWidth())
        nt.SetLayer(layer)
        nt.SetNetCode(netcode)
        board.Add(nt)
        made += 1
    board.Remove(track)
print("split trunk traces into", made, "chunks at", CHUNK_MM, "mm")

# The obstacle list still holds the ORIGINAL long segments, which would now
# veto their own replacements. Rebuild it from what is actually on the board.
# Entries are LISTS, not tuples, because a chunk that gets widened has to be
# seen at its NEW width by every chunk tested after it - otherwise two
# neighbouring nets could each widen against the other's stale narrow width
# and end up genuinely too close, with nothing catching it until fab.
# (SWIG's PCB_TRACK is not hashable, so no dict keyed by track - the widening
# loop below just iterates the obstacle entries themselves and mutates them in
# place, which needs no lookup at all.)
tracks = []
trunk_entries = []
for t in board.GetTracks():
    if t.GetClass() == "PCB_VIA":
        continue
    s2, e2 = t.GetStart(), t.GetEnd()
    entry = [t, (MM(s2.x), MM(s2.y)), (MM(e2.x), MM(e2.y)),
             MM(t.GetWidth()) / 2, t.GetNetCode(), t.GetLayer()]
    tracks.append(entry)
    if t.GetNetname() in TRUNK_NETS:
        trunk_entries.append(entry)

hist = {{}}
total_len = {{}}
for entry in trunk_entries:
    track, s, e, half, netcode, layer = entry
    seg_len = math.hypot(e[0] - s[0], e[1] - s[1])
    chosen = half * 2
    for target in LADDER:
        if target <= chosen + 1e-6:
            break
        if can_widen(track, s, e, layer, netcode, target):
            track.SetWidth(pcbnew.FromMM(target))
            entry[3] = target / 2      # keep the obstacle list honest
            chosen = target
            break
    key = round(chosen, 2)
    hist[key] = hist.get(key, 0) + 1
    total_len[key] = total_len.get(key, 0.0) + seg_len

board.Save({PCB!r})
grand = sum(total_len.values()) or 1.0
print("Trunk widening, final width distribution on", sorted(TRUNK_NETS), ":")
for w in sorted(hist, reverse=True):
    print(f"  {{w:.2f}}mm: {{hist[w]:3d}} segments, {{total_len[w]:6.1f}}mm "
          f"({{100 * total_len[w] / grand:4.1f}}% of trunk length)")
''')


# Inner layers that must stay SOLID planes (added 2026-10-04, review
# finding). KiCad's DSN export declares every copper layer "signal", so
# FreeRouting happily ran traces through the layers meant to be planes, and
# the GND/+3V3 pours added afterwards were carved up around them - planes
# full of slots, with return currents forced the long way round. The plane
# layers are re-declared "power" in the DSN: FreeRouting won't route on
# them, but vias still pass through. On the 6-layer stackup (see
# build_pcb.py) that leaves F.Cu/In2/In3/B.Cu for signals.
PLANE_LAYERS = ["In1.Cu", "In4.Cu"]


def reserve_plane_layers():
    text = open(DSN, encoding="utf-8").read()
    for layer in PLANE_LAYERS:
        if re.search(rf"\(layer {re.escape(layer)}\s*\(type power\)", text):
            continue   # KiCad already exported it as a plane layer
        block = re.search(rf"\(layer {re.escape(layer)}\s*\(type signal\)", text)
        if not block:
            raise SystemExit(f"DSN layer block for {layer} not found in the expected form")
        text = text[:block.start()] + block.group(0).replace("signal", "power") + text[block.end():]
    open(DSN, "w", encoding="utf-8").write(text)
    print(f"DSN: reserved {', '.join(PLANE_LAYERS)} as plane layer(s) - no signal routing", flush=True)


if __name__ == "__main__":
    # Order matters (settled 2026-10-05 after five variants were measured):
    # route signals first with the planes UNdeclared (FreeRouting won't drop
    # a via to a declared plane, and through-vias placed BEFORE routing wall
    # off fine-pitch escapes on every layer), THEN fan out every GND/+3V3 pad
    # that has room, THEN pour. Post-route fanout vias can't block anything,
    # and they close the plane connections the router left as long traces
    # or didn't finish.
    export_dsn()
    reserve_plane_layers()
    route_until_clean()
    import_ses()
    widen_trunks()
    fanout_planes()
    add_plane_outlines()
    add_and_fill_zones()
    # Verdict = KiCad's DRC on the finished, poured board - not FreeRouting's
    # own count, which can't see the planes and so counts every plane pin
    # it didn't trace-route as "unrouted".
    gate = subprocess.run([sys.executable, os.path.join(HERE, "run_drc.py")],
                          capture_output=True, text=True)
    print(gate.stdout.strip().splitlines()[-1] if gate.stdout.strip() else "run_drc.py gave no output")
    if gate.returncode != 0:
        print("\nINCOMPLETE: the routed board fails the DRC release gate - NOT manufacturable as-is.")
        sys.exit(1)
    print("\nDone: fully connected, DRC release gate passed.")
