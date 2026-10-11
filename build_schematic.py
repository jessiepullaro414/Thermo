"""
Generates a KiCad schematic (.kicad_sch) for "Thermo", a specialized
automotive-grade sibling to manifold-pcb/ecu-pcb: reads engine
temperature (off-board, via a resistive automotive temp sending unit +
TI ADS1118-Q1) and drives one on-board
NEMA14-class stepper motor (via TI DRV8434A-Q1). Same 12V/AEC-Q/engine-
bay-rated constraint as the rest of the family. Self-contained: all
symbols are embedded generic placeholders (rectangle body, correct pin
count/names/electrical types).

*** STARTING POINT COPIED FROM manifold-pcb, PARTIALLY ADAPTED ***
The generator FRAMEWORK below (register_symbol/place/wire_pins/
section_text/the validation checks, etc) and the 12V power-input-
protection + 5V-buck + 3.3V-LDO + MCU-core sections are reused
near-verbatim from manifold-pcb's own proven, real circuit - no reason
to re-derive a protection stage or MCU wiring that's already correct.
Manifold's own I/O (the 35-pin AMPSEAL Nano-pinout connector and
everything wired to it) is REMOVED - Thermo's real I/O is much smaller
and doesn't need it. The ADS1118-Q1 temp-sensor front-end and
DRV8434A-Q1 stepper driver sections are NEW circuitry, pending real
datasheet pin-table research before they can be wired correctly.

Connectivity model (same convention as manifold-pcb/ecu-pcb):
  * REAL WIRES for the main signal flow.
  * POWER SYMBOLS (+5V / +3V3 / GND / VIN) everywhere a power net is touched.
    Power nets NEVER use local labels (mixing local labels with power-symbol
    nets splits them into separate nets in KiCad).
  * LOCAL LABELS only for genuine cross-sheet-style references.

Geometry: KiCad symbol space is Y-UP; the schematic sheet is Y-DOWN. A pin
defined at (px, py) in a symbol placed at (x, y) rot 0 lands at (x+px, y-py).
Pin 'at' is the electrical connection point; pin angle points TOWARD the body.
"""
import os
import uuid as uuid_lib

from kiutils.schematic import Schematic
from kiutils.symbol import Symbol, SymbolPin
from kiutils.items.common import (Position, Property, Effects, Font, Stroke,
                                  PageSettings, TitleBlock, Justify)
from kiutils.items.syitems import SyRect, SyPolyLine
from kiutils.items.schitems import (SchematicSymbol, Connection, LocalLabel,
                                    SymbolInstance, Text as SchText, NoConnect)


def U():
    return str(uuid_lib.uuid4())


PITCH = 2.54
LEAD = 2.54
POWER_NETS = {"+5V", "+3V3", "GND", "VIN"}

# KiCad's default schematic grid (50 mil). Every pin offset baked into a
# symbol via layout() below is already an exact multiple of this (PITCH=2.54
# is 2x it, and layout()'s own half-pitch centering math only ever produces
# other multiples of it) - confirmed by inspection, not assumed. The one
# thing NOT guaranteed to land on this grid is the raw (x, y) passed to
# place() at each call site, which are just "looks right on the page"
# numbers (60, 100, 85, RAIL=50.0, etc.), none of which are multiples of
# 1.27. snap() is applied once, at place()'s entry point below - since every
# pin/wire/label/power-symbol position in the file is computed FROM that
# snapped (x, y) plus a grid-clean symbol offset, snapping there alone is
# enough to put the whole sheet on-grid, without having to touch every call
# site. Found via `kicad-cli sch erc`'s endpoint_off_grid check (259 hits
# before this fix): real KiCad schematics rely on exact-grid pin/wire
# endpoints, not just "looks connected in the editor at the default zoom".
GRID = 1.27


def snap(v):
    return round(round(v / GRID) * GRID, 2)

# pin angle points from connection tip toward body (KiCad convention)
SIDE_ANGLE = {'L': 0, 'R': 180, 'T': 270, 'B': 90}
# outward direction of a stub on the SHEET (Y-down) for each side
STUB_DIR = {'L': (-1, 0), 'R': (1, 0), 'T': (0, -1), 'B': (0, 1)}
# label rotation so text reads away from the symbol
LABEL_ANGLE = {'L': 180, 'R': 0, 'T': 90, 'B': 270}


# ---------------------------------------------------------------------------
# Symbol factory
# ---------------------------------------------------------------------------
def layout(sides):
    """sides: {'L'/'R'/'T'/'B': [(number, name, etype), ...]} in top-to-bottom
    (L/R) or left-to-right (T/B) SHEET order. Returns (w, h, pins, side_map)."""
    nL, nR = len(sides.get('L', [])), len(sides.get('R', []))
    nT, nB = len(sides.get('T', [])), len(sides.get('B', []))
    height = max(max(nL, nR, 1) * PITCH + PITCH, PITCH * 2)
    width = max(max(nT, nB, 1) * PITCH + PITCH, PITCH * 2)
    pins, side_map = [], {}

    def add_vertical(entries, x_tip, angle, side):
        n = len(entries)
        for i, (num, name, etype) in enumerate(entries):
            # symbol space is Y-up: first entry gets largest py -> top on sheet
            py = ((n - 1) * PITCH) / 2 - i * PITCH
            pins.append(SymbolPin(electricalType=etype, graphicalStyle="line",
                                  position=Position(round(x_tip, 2), round(py, 2), angle),
                                  length=LEAD, name=name, number=str(num)))
            side_map[str(num)] = side

    def add_horizontal(entries, y_tip, angle, side):
        n = len(entries)
        for i, (num, name, etype) in enumerate(entries):
            px = -((n - 1) * PITCH) / 2 + i * PITCH
            pins.append(SymbolPin(electricalType=etype, graphicalStyle="line",
                                  position=Position(round(px, 2), round(y_tip, 2), angle),
                                  length=LEAD, name=name, number=str(num)))
            side_map[str(num)] = side

    if 'L' in sides:
        add_vertical(sides['L'], -(width / 2 + LEAD), SIDE_ANGLE['L'], 'L')
    if 'R' in sides:
        add_vertical(sides['R'], width / 2 + LEAD, SIDE_ANGLE['R'], 'R')
    if 'T' in sides:
        add_horizontal(sides['T'], height / 2 + LEAD, SIDE_ANGLE['T'], 'T')
    if 'B' in sides:
        add_horizontal(sides['B'], -(height / 2 + LEAD), SIDE_ANGLE['B'], 'B')
    return width, height, pins, side_map


lib_symbols = {}   # lib_id -> (Symbol, side_map, width, height)


def register_symbol(lib_id, ref_prefix, value, footprint, sides,
                    datasheet="~", hide_pin_names=False):
    w, h, pins, side_map = layout(sides)
    sym = Symbol.create_new(id=lib_id, reference=ref_prefix, value=value,
                            footprint=footprint, datasheet=datasheet)
    sym.pinNames = True
    sym.pinNamesOffset = 0.508
    sym.pinNamesHide = hide_pin_names
    sym.hidePinNumbers = False
    sym.properties[0].position = Position(0, h / 2 + 1.8, 0)    # Ref above (sym Y-up)
    sym.properties[1].position = Position(0, -(h / 2 + 1.8), 0)  # Value below
    sym.graphicItems.append(SyRect(
        start=Position(-w / 2, -h / 2), end=Position(w / 2, h / 2),
        stroke=Stroke(width=0.254, type="default")))
    sym.graphicItems[-1].fill.type = "background"
    sym.pins = pins
    lib_symbols[lib_id] = (sym, side_map, w, h)


def register_power_symbol(net, is_gnd):
    lib_id = f"{LIB}:PWR_{net}"
    sym = Symbol.create_new(id=lib_id, reference="#PWR", value=net)
    sym.isPower = True
    sym.pinNames = True
    sym.pinNamesOffset = 0
    sym.pinNamesHide = True
    sym.hidePinNumbers = True
    sym.properties[0].effects.hide = True                      # hide "#PWR" ref
    stroke = Stroke(width=0.254, type="default")
    if is_gnd:
        sym.properties[1].position = Position(0, -4.6, 0)      # value below
        for pts in ([(0, 0), (0, -1.27)],
                    [(-1.27, -1.27), (1.27, -1.27)],
                    [(-0.762, -1.905), (0.762, -1.905)],
                    [(-0.254, -2.54), (0.254, -2.54)]):
            sym.graphicItems.append(SyPolyLine(
                points=[Position(a, b) for a, b in pts], stroke=stroke))
    else:
        sym.properties[1].position = Position(0, 3.9, 0)       # value above bar
        for pts in ([(0, 0), (0, 2.54)],
                    [(-1.016, 2.54), (1.016, 2.54)]):
            sym.graphicItems.append(SyPolyLine(
                points=[Position(a, b) for a, b in pts], stroke=stroke))
    sym.pins = [SymbolPin(electricalType="power_in", graphicalStyle="line",
                          position=Position(0, 0, 90), length=0,
                          name=net, number="1", hide=True)]
    lib_symbols[lib_id] = (sym, {"1": 'T'}, 0, 0)


def register_pwr_flag(net):
    """Real KiCad PWR_FLAG equivalent: a power_out pin merged onto `net` via
    the same same-name-global-net mechanism every other power symbol here
    already relies on. VIN and GND both enter this board from OFF-SHEET
    (the battery, via J1) with nothing on this sheet electrically "driving"
    them - ERC's power_pin_not_driven correctly flags that (2 hits) unless
    something asserts "this net IS driven, just not visibly on this sheet",
    which is exactly what a real PWR_FLAG is for. Drawn as a simple upward
    arrow (distinct from the T-bar/GND-fork power symbols) purely so it
    reads as a flag, not another supply source, if anyone opens this in the
    KiCad GUI."""
    lib_id = f"{LIB}:PWR_FLAG_{net}"
    sym = Symbol.create_new(id=lib_id, reference="#FLG", value=net)
    sym.isPower = True
    sym.pinNames = True
    sym.pinNamesOffset = 0
    sym.pinNamesHide = True
    sym.hidePinNumbers = True
    sym.properties[0].effects.hide = True
    sym.properties[1].position = Position(0, 3.9, 0)
    stroke = Stroke(width=0.254, type="default")
    for pts in ([(0, 0), (0, 2.54)], [(0, 2.54), (-0.889, 1.651)],
                [(0, 2.54), (0.889, 1.651)]):
        sym.graphicItems.append(SyPolyLine(
            points=[Position(a, b) for a, b in pts], stroke=stroke))
    sym.pins = [SymbolPin(electricalType="power_out", graphicalStyle="line",
                          position=Position(0, 0, 90), length=0,
                          name=net, number="1", hide=True)]
    lib_symbols[lib_id] = (sym, {"1": 'T'}, 0, 0)


# ---------------------------------------------------------------------------
# Schematic scaffolding
# ---------------------------------------------------------------------------
sch = Schematic.create_new()
sch.paper = PageSettings(paperSize="A2")
# A3 (420x297mm) is what this was originally - grown to A2 (594x420mm)
# because the 36-line NOTES block (see NOTE_LINES far below) genuinely
# doesn't fit in A3's remaining vertical room below the circuitry: at
# NOTES_START_Y=250 and 4mm/line spacing, 36 lines reaches y=390, a full
# 93mm past A3's 297mm height - confirmed by rendering and finding the
# text physically clipped at the page edge, not just eyeballed. Nothing
# else on the sheet needed to move: every existing section already sits
# well inside A2's larger canvas too (rightmost real content ~x=395 of
# A2's 594 width), this purely buys the NOTES block room to breathe.
# Thermo has no existing Thermo.kicad_pro yet (first-time creation, unlike
# manifold-pcb's own fixed UUID which had to match an already-cached
# "sheets" entry) - a fresh random UUID here is correct for now. Once a
# real Thermo.kicad_pro exists, switch this to a fixed value the same way
# manifold-pcb did, so future regenerations don't desync the two files.
sch.uuid = U()
sch.titleBlock = TitleBlock(
    title="Thermo - resistive temp sending unit + NEMA14 stepper, automotive board",
    date="2026-08-12", revision="C",
    company="Generated design spec - verify before fab",
    comments={1: "Power stage + MCU + ADS1118-Q1 temp-sensor ADC + DRV8434A-Q1 "
                 "stepper driver wired. Connectors are real board-side parts "
                 "(Molex KK-254 / Phoenix MKDS) for sealed DTM06 pigtails."})

wires, labels, texts, no_connects = [], [], [], []
pin_pos = {}        # (ref, pin_number_str) -> (x, y) on sheet
pwr_count = 0


def add_wire(x1, y1, x2, y2):
    wires.append(Connection(type="wire",
                            points=[Position(round(x1, 2), round(y1, 2)),
                                    Position(round(x2, 2), round(y2, 2))],
                            stroke=Stroke(width=0.0, type="default"), uuid=U()))


def add_label(text, x, y, angle):
    assert text not in POWER_NETS, f"power net {text} must use a power symbol, not a label"
    labels.append(LocalLabel(text=text, position=Position(round(x, 2), round(y, 2), angle),
                             effects=Effects(font=Font(width=1.27, height=1.27)),
                             uuid=U()))


def _instance(lib_id, ref, value, x, y, ref_hidden=False, footprint=None, lcsc=None):
    sym, _, _, h = lib_symbols[lib_id]
    inst = SchematicSymbol()
    inst.libId = lib_id
    inst.position = Position(x, y, 0)
    inst.unit = 1
    inst.inBom = not ref.startswith("#")
    inst.onBoard = True
    inst.uuid = U()
    # Per-instance footprint override: a generic symbol (C_V, L_H) carries a
    # 0603/1210 default, but a part whose real VOLTAGE or CURRENT rating
    # needs a bigger case (C1/C19 10uF 50V, C2 22uF 25V, L1's power
    # inductor) has to be able to say so without a whole new symbol.
    fp = footprint or next((p.value for p in sym.properties if p.key == "Footprint"), "")
    ref_eff = Effects(font=Font(width=1.27, height=1.27), hide=ref_hidden)
    val_y = y - sym.properties[1].position.Y   # sheet Y-down flip of value pos
    ref_y = y - sym.properties[0].position.Y
    inst.properties = [
        Property(key="Reference", value=ref, id=0, position=Position(x, ref_y, 0), effects=ref_eff),
        Property(key="Value", value=value, id=1, position=Position(x, val_y, 0),
                 effects=Effects(font=Font(width=1.27, height=1.27))),
        Property(key="Footprint", value=fp, id=2, position=Position(x, y, 0),
                 effects=Effects(font=Font(width=1.27, height=1.27), hide=True)),
    ]
    # LCSC part number: the EXACT part the assembler places. Without it,
    # JLCPCB matches by value string alone - which on 2026-10-02 put a 10V
    # 10uF cap on the 12V rail and a 150mA signal inductor in the buck. The
    # value string says what the part is for; this says which part it IS.
    if lcsc:
        inst.properties.append(Property(
            key="LCSC", value=lcsc, id=len(inst.properties), position=Position(x, y, 0),
            effects=Effects(font=Font(width=1.27, height=1.27), hide=True)))
    for pin in sym.pins:
        inst.pins[pin.number] = U()
    sch.schematicSymbols.append(inst)
    sch.symbolInstances.append(SymbolInstance(
        path=f"/{inst.uuid}", reference=ref, unit=1, value=value, footprint=fp))
    return inst


def place_power(net, x, y):
    """Power symbol whose connection point is exactly (x, y)."""
    global pwr_count
    pwr_count += 1
    _instance(f"{LIB}:PWR_{net}", f"#PWR{pwr_count:03d}", net, x, y, ref_hidden=True)


flg_count = 0


def place_pwr_flag(net, x, y):
    """PWR_FLAG instance - joins `net`'s global net by name, same mechanism
    as place_power, doesn't need to sit at any particular existing wire/pin
    coordinate."""
    global flg_count
    flg_count += 1
    _instance(f"{LIB}:PWR_FLAG_{net}", f"#FLG{flg_count:03d}", net, x, y, ref_hidden=True)


def place(lib_id, ref, value, x, y, conn=None, footprint=None, lcsc=None):
    """Place a part. conn maps pin number -> one of:
         ('wire',)                   no stub; a wire will be drawn to the pin later
         ('label', NAME[, stub_len]) stub outward + local label
         ('pwr', NET[, stub_len])    stub (+riser if horizontal) + power symbol
         ('nc',)                     no-connect flag directly on the pin - for a
                                     pin whose real electrical type ISN'T
                                     no_connect (e.g. a genuine, driveable
                                     output like U2's PG) but is deliberately
                                     left unused in this design; a no-connect
                                     flag documents that intent to ERC
                                     correctly, unlike a same-named ('label',
                                     'NC_...') stub, which ERC reads as a
                                     dangling/orphaned label since nothing
                                     else in the design should ever share
                                     that name
       default: ('label', <pin name>, LEAD)"""
    x, y = snap(x), snap(y)
    conn = {str(k): v for k, v in (conn or {}).items()}
    sym, side_map, w, h = lib_symbols[lib_id]
    _instance(lib_id, ref, value, x, y, footprint=footprint, lcsc=lcsc)

    for pin in sym.pins:
        num = pin.number
        px = round(x + pin.position.X, 2)
        py = round(y - pin.position.Y, 2)   # Y-flip: symbol Y-up -> sheet Y-down
        pin_pos[(ref, num)] = (px, py)
        # A pin whose own electrical type is "no_connect" (e.g. U1's spare
        # MCU GPIOs) needs a real no-connect flag, not a stub+label - the
        # earlier stub+label default gave each one a same-named
        # "RESERVED_N" label that's unique in the whole design by
        # definition (nothing else should ever connect to a spare pin),
        # which ERC correctly reads as a dangling/orphaned label (25 hits).
        # A no-connect marker is the actual, correct way to say "yes, this
        # is deliberately unconnected" - unless a conn override explicitly
        # asks to wire this specific pin anyway, honor that instead.
        if pin.electricalType == "no_connect" and num not in conn:
            no_connects.append(NoConnect(position=Position(px, py), uuid=U()))
            continue
        mode = conn.get(num, ('label', pin.name, LEAD))
        kind = mode[0]
        if kind == 'wire':
            continue
        if kind == 'nc':
            no_connects.append(NoConnect(position=Position(px, py), uuid=U()))
            continue
        side = side_map[num]
        dx, dy = STUB_DIR[side]
        stub = mode[2] if len(mode) > 2 else LEAD
        ex, ey = round(px + dx * stub, 2), round(py + dy * stub, 2)
        add_wire(px, py, ex, ey)
        if kind == 'label':
            name = mode[1]
            if name in ("~", ""):
                raise ValueError(f"{ref}.{num}: generic pin needs a net in conn")
            add_label(name, ex, ey, LABEL_ANGLE[side])
        elif kind == 'pwr':
            net = mode[1]
            if side in ('T', 'B'):
                place_power(net, ex, ey)
            else:
                rise = PITCH if net == "GND" else -PITCH   # sheet Y-down: up = -Y
                add_wire(ex, ey, ex, ey + rise)
                place_power(net, ex, ey + rise)


def off(lib_id, num):
    """Sheet-space offset of a pin from its symbol origin."""
    sym, _, _, _ = lib_symbols[lib_id]
    for p in sym.pins:
        if p.number == str(num):
            return p.position.X, -p.position.Y
    raise KeyError(num)


def wire_pins(refA, pinA, refB, pinB, label=None, label_x=None):
    (x1, y1), (x2, y2) = pin_pos[(refA, str(pinA))], pin_pos[(refB, str(pinB))]
    assert abs(y1 - y2) < 0.01 or abs(x1 - x2) < 0.01, \
        f"{refA}.{pinA} -> {refB}.{pinB} not aligned: ({x1},{y1}) vs ({x2},{y2})"
    add_wire(x1, y1, x2, y2)
    if label:
        lx = label_x if label_x is not None else (x1 + x2) / 2
        add_label(label, lx, y1, 0)


def section_text(s, x, y):
    # Left-justified, not KiCad's bare-text default of CENTER: a long
    # section title (this file's longest is 48 chars) at font height 2.0
    # renders wide enough that a center anchor near the left edge of the
    # sheet pushes real text into negative X, clipped clean off the page
    # in any export - confirmed directly (kicad-cli sch export pdf, then
    # rendered to PNG - "POWER INPUT, REVERSE-BATTERY..." came out
    # truncated to "...PUT, REVERSE-BATTERY..."). Left-justify makes the
    # anchor the text's own start, independent of string length, so this
    # doesn't need per-title x-tuning and can't regress if a title changes.
    texts.append(SchText(text=s, position=Position(x, y, 0),
                         effects=Effects(font=Font(height=2.0, width=2.0,
                                                   thickness=0.35, bold=True),
                                          justify=Justify(horizontally="left"))))


# ---------------------------------------------------------------------------
# Symbol definitions
# ---------------------------------------------------------------------------
LIB = "Thermo"
def P(num, name, etype):
    return (num, name, etype)

for net in ("+5V", "+3V3", "VIN"):
    register_power_symbol(net, is_gnd=False)
register_power_symbol("GND", is_gnd=True)
register_pwr_flag("VIN")
register_pwr_flag("GND")

# Traditional automotive Mini blade fuse, not an SMD fuse (2026-07-19, user
# request: "easier for the user" to source/replace at any auto parts store).
# Two real parts: this footprint is the Keystone 3568 THT fuse HOLDER
# (bundled directly in KiCad's own Fuse.pretty, 3D model included - unlike
# the earlier NANO2 footprint, no missing-model workaround needed here) -
# the actual replaceable fuse element (Littelfuse 297 series MINI, 2A,
# SAE J2077/ISO 8820-3 compliant) is a separate physical part that plugs
# into this holder, not soldered down, so it isn't itself a PCB footprint.
# 2A, not 1A: traditional blade-style automotive fuses don't come in a 1A
# rating (2A is the lowest standard rating in this real fuse family) -
# confirmed fine against Q1's real 2.5A@100C headroom (see PMV37ENEA note).
register_symbol(f"{LIB}:Fuse", "F", "2A holder for Littelfuse 297-series MINI blade fuse",
                "Fuse:Fuseholder_Blade_Mini_Keystone_3568",
                {'L': [P(1, "~", "passive")], 'R': [P(2, "~", "passive")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:TVS_V", "D", "SMCJ33A", "Diode_SMD:D_SMC",
                {'T': [P(1, "~", "passive")], 'B': [P(2, "~", "passive")]},
                hide_pin_names=True)
# Small-signal diode, pin 1 = cathode (KiCad's D_SOD-123 pad 1 is K).
register_symbol(f"{LIB}:D_V", "D", "1N4148W", "Diode_SMD:D_SOD-123",
                {'T': [P(1, "K", "passive")], 'B': [P(2, "A", "passive")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:C_V", "C", "100nF", "Capacitor_SMD:C_0603_1608Metric",
                {'T': [P(1, "~", "passive")], 'B': [P(2, "~", "passive")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:L_H", "L", "10uH", "Inductor_SMD:L_1210_3225Metric",
                {'L': [P(1, "~", "passive")], 'R': [P(2, "~", "passive")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:R_V", "R", "10k", "Resistor_SMD:R_0603_1608Metric",
                {'T': [P(1, "~", "passive")], 'B': [P(2, "~", "passive")]},
                hide_pin_names=True)
# Real footprint has 4 pads: on a 3225 4-pad crystal the crystal itself is
# between pins 1 and 3 (DIAGONAL corners), and pins 2/4 are the metal lid -
# KiCad's own Crystal_GND24 symbol for this footprint numbers it exactly
# that way, as does every 3225 datasheet checked (TXC 7M, Yangxing X322).
# FIXED 2026-10-02: this used to say pin1+pin3 were one terminal and 2+4 the
# other, which put OSC_IN on BOTH crystal terminals (crystal shorted, never
# oscillates) and OSC_OUT on the lid. Pin numbers below are the real ones;
# the R side still faces U1 so the OSC_IN/OSC_OUT wires stay straight.
register_symbol(f"{LIB}:XTAL", "Y", "8MHz", "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm",
                {'R': [P(1, "OSC_IN", "passive"), P(3, "OSC_OUT", "passive")],
                 'L': [P(2, "LID", "passive"), P(4, "LID", "passive")]},
                hide_pin_names=True)
# Real part, real pinout (Nexperia PMV37ENEA SOT-23/TO-236AB, verified
# against the actual datasheet's pinning table): pin1=Gate, pin2=Source,
# pin3=Drain - same package AND same pinout as the PMV230ENEA this replaces,
# so no footprint/placement changes needed, just a part swap. Replaced
# because PMV230ENEA's rating (1.5A@25C, derating to 0.9A@100C - BELOW F1's
# 1A fuse rating at engine-bay ambient) was a genuine problem, not just a
# margin note: a fuse can't protect a part that overheats at its own rated
# current. PMV37ENEA's RDSon (37-49mOhm typ/max) is ~4.5x lower than
# PMV230ENEA's (176-222mOhm), giving 3.5A@25C / 2.5A@100C - comfortably
# above F1's 2A rating with real margin at high temperature, same 60V VDS
# (no TVS/clamping rework needed), AEC-Q101 qualified, -55 to 175C range
# (wider than before). One minor, honestly-noted mismatch: PMV37ENEA's Vth
# max (2.7V) is slightly above LM74700-Q1's own stated preference ("2V to
# 2.5V maximum") for its light-load regulation scheme - not a hard limit,
# worth a bench check at light load before final part lock.
register_symbol(f"{LIB}:MOSFET_N", "Q", "PMV37ENEA automotive (AEC-Q101)", "Package_TO_SOT_SMD:SOT-23",
                {'L': [P(2, "S", "passive")], 'R': [P(3, "D", "passive")],
                 'B': [P(1, "G", "input")]})
# Real part: TI LM74700-Q1 "Low IQ Reverse Battery Protection Ideal Diode
# Controller" - this replaces LM74670-Q1, which turned out to be the wrong
# part (that one's for alternator/rectifier diode emulation, not reverse-
# battery protection at a power input). Real package: DBV, 6-pin SOT-23.
# Real pinout verified against TI's actual datasheet pin table.
register_symbol(f"{LIB}:IC_IdealDiode", "U", "LM74700-Q1", "Package_TO_SOT_SMD:SOT-23-6",
                {'L': [P(1, "VCAP", "passive"), P(2, "GND", "power_in"),
                       P(3, "EN", "input")],
                 'R': [P(4, "CATHODE", "input"), P(5, "GATE", "output"),
                       P(6, "ANODE", "input")]},
                datasheet="https://www.ti.com/lit/ds/symlink/lm74700-q1.pdf")
# Real part: TI LMR33630-Q1. Real package is VQFN-HR-12 (RNX0012C, 2x3x1mm),
# NOT HTSSOP-16 - that was a mistake caught during PCB footprint research;
# LMR33630 was never offered in HTSSOP-16 at all. Real 12-pin table verified
# against TI's actual datasheet Table 5-1 (pins 1/11=PGND, 2/10=VIN symmetric
# for EMI cancellation, 3=NC-tie-to-SW-per-datasheet, 4=BOOT, 5=VCC(internal
# 5V, do not load), 6=AGND, 7=FB, 8=PG(unused here), 9=EN, 12=SW). NO exposed
# pad on this package - an earlier version of this file had a 13th "EP" pin
# tied to GND, which was wrong: TI's own Pin Functions table has no EP row at
# all for the VQFN-HR variant, and the real land pattern (measured directly
# out of the datasheet's vector artwork, see build_u2_footprint.py) has
# exactly 12 pad clusters, not 13.
# Footprint: custom-built from TI's real package drawing (4225021/C 05/2022),
# not the bundled 4x4mm/11-pad placeholder - see build_u2_footprint.py for how
# the land pattern was derived and footprints/TI_RNX0012C_VQFN-HR.pretty for
# the result.
register_symbol(f"{LIB}:IC_Buck", "U", "LMR33630-Q1", "TI_RNX0012C_VQFN-HR:TI_RNX0012C_VQFN-HR-12_2x3mm_P0.5mm",
                {'L': [P(2, "VIN", "power_in"), P(10, "VIN", "power_in"),
                       P(1, "PGND", "power_in"), P(11, "PGND", "power_in")],
                 'R': [P(12, "SW", "output"), P(4, "BOOT", "passive"),
                       P(7, "FB", "input"), P(9, "EN", "input")],
                 'T': [P(5, "VCC", "power_out"), P(8, "PG", "output")],
                 'B': [P(6, "AGND", "power_in"), P(3, "NC", "passive")]},
                datasheet="https://www.ti.com/lit/ds/symlink/lmr33630-q1.pdf")
# Real part: TI TLV733P-Q1, AEC-Q100. Real package DBV, 5-pin SOT-23 (not the
# earlier assumed 3-pin package). Real pinout verified against TI's datasheet.
register_symbol(f"{LIB}:IC_LDO33", "U", "TLV733P-Q1", "Package_TO_SOT_SMD:SOT-23-5",
                {'L': [P(1, "IN", "power_in")], 'R': [P(5, "OUT", "power_out")],
                 'B': [P(2, "GND", "power_in"), P(3, "EN", "input"),
                       P(4, "NC", "no_connect")]},
                datasheet="https://www.ti.com/lit/ds/symlink/tlv733p-q1.pdf")

# Real, VERIFIED S32K144 64-pin LQFP pinout - same real Reference Manual +
# embedded-attachment-spreadsheet technique manifold-pcb's own MCU pinout
# used (see that project's memory/comments for the full method). Thermo
# only needs a small, SPECIFIC pin set (not Manifold's generic 58-pin
# Nano-pinout exposure) - confirmed via a fresh pin-mux research pass
# reading the real IO Signal Table attachment directly:
#   - LPSPI0 (this chip's real SPI peripheral name - confirmed there is
#     no "DSPI" on this part at all, unlike ecu-pcb's different MCU),
#     all 4 signals as a genuinely complete, contiguous single-module bus:
#     SCK=pin32(PTB2), SOUT=pin33(PTB1), SIN=pin31(PTB3), PCS0=pin34(PTB0) -
#     talks to the ADS1118-Q1 temp-sensor ADC below.
#   - 4 plain GPIO pins, contiguous with the SPI block: STEP=pin38(PTA6),
#     DIR=pin37(PTA7), nSLEEP=pin36(PTC8), nFAULT=pin35(PTC9) - drives the
#     DRV8434A-Q1 stepper driver below. All confirmed genuine standard-GPIO
#     pads (not NMI/oscillator/interrupt-restricted), reset state ALT0.
# Checked for conflicts against every fixed pin this whole board family
# already dedicates regardless of application (crystal/SWD/RESET/power,
# listed below) - no overlap, confirmed pin-by-pin.
MCU_LEFT = [P(11, "OSC_IN", "passive"), P(12, "OSC_OUT", "passive"),
            P(64, "SWDIO", "bidirectional"), P(62, "SWCLK", "input")]
MCU_RIGHT = [P(32, "SPI_SCK", "output"), P(33, "SPI_SOUT", "output"),
             P(31, "SPI_SIN", "input"), P(34, "SPI_CS", "output"),
             P(38, "STEP", "output"), P(37, "DIR", "output"),
             P(36, "nSLEEP", "output"), P(35, "nFAULT", "input"),
             # Added 2026-10-04 (review finding: step counting alone can't
             # recover actuator position after a reset, jam or power loss).
             # Pins 23/24/39 are plain GPIO per manifold-pcb's NXP-RM-verified
             # S32K144 pin map (its D11/D12/D17). HOME_SW = limit/home switch
             # input (J7); STL_MODE/STL_REP = U6's stall-detection control and
             # report, so firmware can learn a stall threshold and use stall
             # as a jam detector / homing backup to the switch.
             P(23, "HOME_SW", "input"), P(24, "STL_MODE", "output"),
             P(39, "STL_REP", "input")]
register_symbol(f"{LIB}:MCU_STM32", "U", "NXP S32K144 automotive (AEC-Q100)",
                "Package_QFP:LQFP-64_10x10mm_P0.5mm",
                {'L': MCU_LEFT,
                 'R': MCU_RIGHT,
                 # Pin 9 = VREFH, the ADC's positive voltage-reference input.
                 # Added 2026-08-12 (review finding): it was omitted from this
                 # symbol entirely, which left a real silicon supply-class pin
                 # FLOATING on the board - not merely undocumented. Manifold's
                 # own verified pinout research (see manifold-pcb/build_
                 # schematic.py's MCU comment) already established pin 9 is
                 # VREFH on this exact package; Manifold routes it out to J1's
                 # AREF because that board exposes an Arduino-style analog
                 # reference. Thermo has no J1 and never uses the S32K144's
                 # internal ADC (the temp sensor is read by the external
                 # ADS1118-Q1 over SPI instead), so there's nothing to expose
                 # it TO - the right treatment for an unused-but-must-be-
                 # biased reference input is tying it to the already-filtered
                 # analog supply, which is what the VDDA label below does.
                 # VREFL (pin 13 on this package) is bonded to VSSA
                 # internally, so it needs no schematic-side treatment.
                 'T': [P(7, "VDD", "power_in"), P(41, "VDD", "power_in"),
                       P(8, "VDDA", "power_in"), P(9, "VREFH", "power_in")],
                 'B': [P(10, "VSS", "power_in"), P(40, "VSS", "power_in"),
                       P(63, "RESET", "input")]},
                datasheet="https://www.nxp.com/products/processors-and-microcontrollers/s32-automotive-platform/s32k-auto-general-purpose-mcus:S32K-MCUS")
# Real 25 other free GPIO pins this package has (used for Manifold's much
# bigger Nano-pinout exposure) are simply NOT included on this symbol at
# all, unlike Manifold's approach of registering every real pad and
# marking unused ones no_connect - acceptable here since Thermo's symbol
# is meant to represent only the pins this specific board actually uses,
# not a general-purpose breakout. NOTE: this means the symbol's pin COUNT
# does not match the real chip's 64 physical pads - fine for schematic/ERC
# purposes (kiutils/KiCad don't require it), but the real PCB footprint
# (LQFP-64) still has all 64 real pads; build_pcb.py's net-vs-footprint
# pin-count check only compares pins that have a real schematic net, so
# unused real pads simply need no schematic-side representation at all -
# confirm this assumption holds once build_pcb.py actually runs, don't
# just trust it in the abstract.

# Real part: TI ADS1118-Q1, AEC-Q100 Grade 1 (-40 to 125C). Real package
# VSSOP-10 (TI code DGS, NOT MSOP - confirmed from TI's own Device
# Information table). Real pin table + SPI mode (CPOL=0/CPHA=1) verified
# directly against TI's real datasheet (SBAS740B). Single VDD/GND pair
# powers both analog and digital sections - no separate AVDD/DVDD split
# on this part (unlike U2/LMR33630-Q1 elsewhere on this board).
#
# *** SENSOR REDESIGN (2026-08-12, user request) ***: originally wired
# for a K-type thermocouple (TI Fig. 44 differential front-end + the
# internal die temp sensor for cold-junction compensation). Replaced
# with a real automotive resistive temp sending unit instead (a GM-style
# closed-element NTC sensor via DIYAutoTune, -40..210F, 2-wire isolated,
# real resistance curve -40F=100700ohm/86F=2238ohm/210.2F=177ohm) - the
# board no longer does thermocouple linearization/CJC math at all, just
# a simple resistive-divider read + a real resistance-to-temperature
# lookup table in firmware. AIN0 (single-ended vs GND, not differential)
# now reads the divider node directly - see the placement section below
# for the new circuit. ADS1118-Q1's internal die-temp sensor (previously
# used for CJC) goes unused now - no cold junction to compensate for.
register_symbol(f"{LIB}:IC_TempSensorADC", "U", "ADS1118-Q1",
                "TI_DGS0010A_VSSOP-10:TI_DGS0010A_VSSOP-10_3x3mm_P0.5mm",
                {'L': [P(1, "SCLK", "input"), P(2, "CS", "input"),
                       P(10, "DIN", "input")],
                 'R': [P(9, "DOUT", "output"), P(4, "AIN0", "passive"),
                       P(5, "AIN1", "passive"), P(6, "AIN2", "no_connect"),
                       P(7, "AIN3", "no_connect")],
                 'T': [P(8, "VDD", "power_in")],
                 'B': [P(3, "GND", "power_in")]},
                datasheet="https://www.ti.com/lit/ds/symlink/ads1118-q1.pdf")
# FOOTPRINT RESOLVED (2026-08-10): the earlier HVSSOP-10-1EP placeholder
# (wrong - has an exposed thermal pad the real DGS package doesn't have,
# and KiCad's bundled libraries have no plain VSSOP-10-no-EP footprint at
# all) is replaced with a real, hand-built one - see build_u5_footprint.py.
# Every dimension traces to TI's own ADS1118-Q1 datasheet (SBAS740B)
# package drawing DGS0010A (4221984/A) and its own published Land Pattern
# Example, not a guess or a third-party download.

# Real part: TI DRV8434A-Q1, AEC-Q100 qualified (TI's own product page
# states this explicitly). Real package VQFN-24, TI code RGE, 4x4mm,
# exposed thermal pad (must be soldered to a copper pour per TI's own
# package-drawing note). Real pin table, real application-circuit values,
# and confirmation this part needs NO SPI for basic STEP/DIR/ENABLE/
# nSLEEP/nFAULT operation (TI's own words: "does not require an SPI
# interface") all verified directly against TI's real datasheet
# (SLOSEC6). Current sensing is fully integrated (no external sense
# resistor - TI: "No Sense Resistors Required"); full-scale phase current
# is set by the VREF pin per TI's own formula IFS(A) = VREF(V)/1.32(V/A) -
# R4/R5 below derive VREF=1.98V (IFS=1.5A, matched to the real chosen
# NEMA14 motor) from the board's own +3V3 rail, NOT from DVDD (an
# internally-generated logic rail TI doesn't state the exact voltage of -
# using a rail this board already knows the real value of is a safer,
# equally-valid choice TI's own topology diagram allows).
register_symbol(f"{LIB}:IC_StepperDriver", "U", "DRV8434A-Q1",
                "TI_RGE0024N_VQFN-24:TI_RGE0024N_VQFN-24-1EP_4x4mm_P0.5mm_EP2.45x2.45mm",
                {'L': [P(18, "STEP", "input"), P(19, "DIR", "input"),
                       P(21, "nSLEEP", "input"), P(20, "ENABLE", "input"),
                       P(11, "nFAULT", "open_collector")],
                 'R': [P(3, "AOUT1", "output"), P(4, "AOUT2", "output"),
                       P(5, "BOUT2", "output"), P(6, "BOUT1", "output"),
                       P(12, "VREF", "input")],
                 'T': [P(1, "VM", "power_in"), P(8, "VM", "power_in"),
                       P(24, "VCP", "passive"), P(23, "CPH", "passive"),
                       P(22, "CPL", "passive"), P(10, "DVDD", "power_out")],
                 'B': [P(2, "PGND", "power_in"), P(7, "PGND", "power_in"),
                       P(9, "GND", "power_in"),
                       # Exposed thermal pad (footprint pad "25") - TI's own
                       # package-drawing note says it must be soldered to a
                       # copper pour; giving it a real schematic pin (rather
                       # than leaving it as an unmapped/floating footprint
                       # pad, which is what would happen by default - build_
                       # pcb.py's unmatched-pad check would have silently
                       # filed it under "spare/mechanical" otherwise) ties it
                       # into the GND pour build_pcb.py already generates.
                       P(25, "EP", "power_in"),
                       # Mode-select/diagnostic pins tied to a fixed simple
                       # default this pass (full-step, default stall-detect
                       # mode) rather than wired to the MCU - real per-pin
                       # truth tables for M0/M1/STL_MODE were not part of
                       # this session's research scope; confirm against
                       # TI's real datasheet table before fab if a specific
                       # microstepping resolution or stall-detect mode is
                       # actually wanted, don't trust "tied low" as
                       # deliberately chosen, it's a documented placeholder.
                       P(13, "M0", "input"), P(17, "M1", "input"),
                       P(16, "STL_MODE", "input"),
                       P(15, "TRQ_CNT_STL_TH", "passive"),
                       P(14, "STL_REP", "open_collector")]},
                datasheet="https://www.ti.com/lit/ds/symlink/drv8434a-q1.pdf")
# FOOTPRINT RESOLVED (2026-08-10): neither bundled candidate (RGE0024C
# EP2.1x2.1mm, RGE0024H EP2.7x2.7mm) was TI's real number for this part -
# real package is RGE0024N, EP 2.45x2.45mm, confirmed against TI's own
# DRV8434A-Q1 datasheet (SLOSEC6) package drawing 4224736/A. Hand-built
# footprint (perimeter pad geometry reused from the bundled RGE0024C file,
# EP corrected to the real value) - see build_u6_footprint.py for exactly
# what's independently verified vs. reused, stated honestly there.

# SWD (not AVR ICSP) - same physical Tag-Connect footprint, different signals.
# Pin 4 was BOOT0 back when this was an STM32 - no confirmed equivalent pin
# exists on the NXP S32K1 family, so it's now a spare/NC on the header rather
# than a guessed connection.
register_symbol(f"{LIB}:CONN_SWD", "J", "SWD (Tag-Connect)",
                "Connector:Tag-Connect_TC2030-IDC-NL_2x03_P1.27mm_Vertical",
                {'L': [P(1, "SWDIO", "bidirectional"), P(3, "SWCLK", "input"),
                       P(5, "RST", "input")],
                 'R': [P(2, "VCC", "power_in"), P(4, "NC", "no_connect"),
                       P(6, "GND", "power_in")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:CONN_UART", "J", "UART header",
                "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                {'L': [P(1, "VCC", "power_in"), P(2, "GND", "power_in"),
                       P(3, "TX", "bidirectional"), P(4, "RX", "bidirectional")]},
                hide_pin_names=True)
# *** REGISTERED BUT DELIBERATELY NOT PLACED THIS PASS ***: unlike U1's LPSPI0/
# stepper-GPIO pins (real, researched, conflict-checked), no real MCU pin has
# been allocated for TX/RX yet - wiring this header now would mean guessing
# 2 more physical pin numbers, which this whole project family's discipline
# explicitly avoids. Kept registered (harmless) so it's ready to place once a
# debug/telemetry UART is actually wanted and its real pins are researched.

# Real connector strategy decided via background research (2026-08-10):
# TE/Deutsch DTM series - real, in-production, sealed (-55 to 125C,
# IP68/IP6K9K), TPA secondary lock (vibration-rated), single-unit
# available at Digikey today (not an OEM-MOQ-gated part). Confirmed via
# the same research pass that manifold-pcb's own AMPSEAL connector family
# would genuinely be oversized/wrong here (its smallest variant is still a
# heavy-duty 13A-class harness part, priced ~1.7x a DTM for ~2x the
# current headroom this board's ~8 total low-current signals ever need) -
# so this is a deliberate DIFFERENT choice from Manifold's J1, not an
# oversight.
#
# *** REAL DESIGN CORRECTION (2026-08-10) ***: DTM06-2S/4S turned out to
# be WIRE-TO-WIRE crimp connectors, not PCB-mount parts at all - verified
# directly against TE's own real product data (Termination Method: Crimp,
# Mounting Type: Cable Mount) and TE's own "DEUTSCH DTM Headers" catalog
# sheet, which confirms a real PCB-mount DTM header sub-family EXISTS but
# only in 12-position and 48-position - nothing at J4/J5/J6's 2-4 position
# count. So "give J4/J5/J6 a DTM footprint" was never physically possible;
# the earlier placeholder-footprint flag on these three wasn't a minor
# gap, it was masking a real architecture mistake. The DTM06 housings/
# contacts chosen above are still the RIGHT part for the actual off-board,
# outboard connector - they just don't live ON this board. Real fix:
# each of J4/J5/J6 is a short pigtail wire, DTM06 crimped on the free
# (engine-bay) end, soldered/crimped to a real BOARD-MOUNT part on this
# end - which is what J4/J5/J6 below actually represent now:
#   J4 (temp sensor pigtail landing, 2-pin): Molex KK-254 (real part
#     22-27-2021, bundled KiCad footprint's own descr field cites this
#     exact modern part number), 2.54mm pitch, friction-lock, 4-5A/contact
#     rating per Molex's own datasheet - vast margin over this signal
#     (a resistive divider reading, not a raw mV thermocouple junction).
#     Outboard DTM06-2S contacts downgraded from gold to NICKEL (2026-08-
#     12, matching J5/J6) now that the sensor swapped from a thermocouple
#     to a resistive sending unit: gold's real benefit (lower/more stable
#     contact resistance for a critical low-level signal) mattered when
#     this carried a raw microvolt-scale junction EMF - a divided-down
#     0-3.3V signal from a few-hundred-to-100k-ohm sensor is far more
#     robust to ordinary contact resistance, so gold no longer buys
#     anything real here. (The isothermal-placement/CJC reasoning that
#     used to justify keeping U5 physically close to J4 no longer applies
#     either - this sensor has no cold junction to compensate for.)
#   J5 (stepper pigtail landing, 4-pin): Molex KK-254 (real part
#     22-27-2041), same family/rating as J4 - comfortable margin over
#     DRV8434A-Q1's real 1.50A IFS setting (see NOTE_LINES for the motor
#     this was matched to).
#   J6 (power pigtail landing, 2-pin): Phoenix Contact MKDS 1,5/2-5,08
#     (order code 1715721) screw terminal, 5.08mm pitch, 17.5A/400V rated
#     per Phoenix's own datasheet - deliberately a heavier-duty physical
#     interface than KK-254 for the 12V power pigtail (screw-with-tension-
#     sleeve is the standard real-world termination for an automotive
#     power pigtail, vs. a friction-lock signal header) - comfortable
#     margin over F1's own 2A fuse rating, which is expected/normal (this
#     is the smallest standard MKDS size, not an oversized choice).
# All three board-side parts use REAL, BUNDLED KiCad 10 footprints
# (verified directly against the actual .kicad_mod files' own descr
# fields citing these exact part numbers) - no custom footprint-building
# or SnapEDA download needed, unlike U5/U6 above.
register_symbol(f"{LIB}:CONN_TC", "J", "Molex KK-254 22-27-2021 (board side; DTM06-2S nickel 0460-202-16141/0462-201-16141 on the outboard pigtail end)",
                "Connector_Molex:Molex_KK-254_AE-6410-02A_1x02_P2.54mm_Vertical",
                {'L': [P(1, "TSENSE_RAW", "passive"), P(2, "GND", "passive")]},
                hide_pin_names=True)
# Pin ORDER here is layout-driven (2026-08-12), not arbitrary. U6's four phase
# pads run AOUT1, AOUT2, BOUT2, BOUT1 in physical order down its left edge
# (pins 3, 4, 5, 6). J5 previously ran AOUT1, AOUT2, BOUT1, BOUT2 - the last
# two transposed - so the BOUT pair had to CROSS on the way from driver to
# connector. That crossing needs a via and a layer change in the single most
# congested spot on the board (a 0.5mm-pitch VQFN escape fanning out to
# 2.54mm pitch), and it was a hard blocker: 6 consecutive autoroute attempts
# left exactly those two nets unrouted, every time. Matching J5's order to
# U6's makes all four phases straight, parallel, non-crossing runs.
# This is SAFE, not a shortcut: the two leads of one coil are interchangeable
# (swapping them reverses that phase's direction and nothing else - see J5's
# own conn-note about identifying coil pairs). What must never happen is
# mixing leads BETWEEN coils, and that isn't what this does - pins 1/2 are
# still both coil A, pins 3/4 still both coil B.
register_symbol(f"{LIB}:CONN_STEPPER", "J", "Molex KK-254 22-27-2041 (board side; DTM06-4S nickel 0460-202-16141/0462-201-16141 on the outboard pigtail end)",
                "Connector_Molex:Molex_KK-254_AE-6410-04A_1x04_P2.54mm_Vertical",
                {'L': [P(1, "AOUT1", "passive"), P(2, "AOUT2", "passive"),
                       P(3, "BOUT2", "passive"), P(4, "BOUT1", "passive")]},
                hide_pin_names=True)
register_symbol(f"{LIB}:CONN_PWR", "J", "Phoenix MKDS 1,5/2-5,08 (board side; DTM06-2S nickel 0460-202-16141/0462-201-16141 on the outboard pigtail end)",
                "TerminalBlock_Phoenix:TerminalBlock_Phoenix_MKDS-1,5-2-5.08_1x02_P5.08mm_Horizontal",
                {'L': [P(1, "VIN", "passive"), P(2, "GND", "passive")]},
                hide_pin_names=True)

# ---------------------------------------------------------------------------
# Placement + wiring
# ---------------------------------------------------------------------------
RAIL = 50.0

section_text("POWER INPUT, REVERSE-BATTERY + TRANSIENT PROTECTION", 30, 28)
section_text("5V BUCK + 3.3V LDO", 200, 28)
section_text("MCU CORE (NXP S32K1, 3.3V LOGIC)", 30, 175)
section_text("TEMP SENSOR INPUT (ADS1118-Q1)", 230, 175)
section_text("STEPPER DRIVER (DRV8434A-Q1)", 430, 175)

# --- 12V rail, left to right ---
# Grade key on Value strings: Q100 G1 = AEC-Q100 Grade 1 (ICs, -40..125C);
# Q101 = AEC-Q101 (discrete semis); Q200 = AEC-Q200 (passives). Fuses and
# connectors are qualified under other automotive standards, not AEC-Qxxx.
place(f"{LIB}:CONN_PWR", "J6", "DTM06-2S nickel, 12V input (sealed)", 40, RAIL,
      # J6 doesn't need to sit wire-adjacent to F1 - it joins the same VIN/
      # GND nets purely by matching power-symbol name, same mechanism as
      # every other power tie in this file. x=40 (not e.g. x=15) and these
      # particular stub lengths are deliberate: an earlier x=15/stub=10.16
      # attempt pushed the GND riser to a NEGATIVE sheet X (off the page's
      # left edge entirely) - confirmed by a clipped "ND" in a rendered
      # export, same class of bug as the NOTES-block page-overflow this
      # project family has hit before. These values keep every stub
      # endpoint comfortably positive.
      conn={'1': ('pwr', 'VIN', 5.08), '2': ('pwr', 'GND', 7.62)})
place(f"{LIB}:Fuse", "F1", "Mini blade holder, 2A Littelfuse 297 fuse (SAE J2077/ISO 8820-3)", 50, RAIL,
      conn={'1': ('pwr', 'VIN'), '2': ('wire',)})
# LCSC C553095 is the genuine Nexperia PMV37ENEAR (PMV37ENEA, reel-packed):
# 60V, 3.5A, RDSon 49mOhm@10V, Ciss 450pF, -55..175C - every figure the
# register_symbol comment above chose this part for. Checked against LCSC's
# own listing 2026-10-11. It REPLACES C3647059, which is a Leiditech part that
# merely reuses the name "PMV37ENEA": 100mOhm@10V, 3A, 715pF, -55..150C, and
# not AEC-Q101 qualified - a ~2x worse RDSon in the reverse-battery path, so
# not the part this design was verified against.
# STOCK WARNING (2026-10-11): LCSC and JLCPCB both show only 1 unit of C553095.
# Fine for a single prototype; for more boards either buy it from
# DigiKey/Mouser/Farnell and hand-fit it (delete the lcsc= argument below so
# export_fab.py leaves it out of the JLC BOM/CPL, like U1), or re-qualify a
# stocked AEC-Q101 60V SOT-23 N-FET against the LM74700-Q1 notes above.
place(f"{LIB}:MOSFET_N", "Q1", "PMV37ENEA automotive (AEC-Q101)", 85, RAIL,
      conn={'2': ('wire',), '3': ('wire',),
            '1': ('label', 'GATE_DRV', 7.62)},
      lcsc="C553095")
# LM74700-Q1: real pins verified against TI's datasheet. ANODE=battery-side
# (same net as Q1's Source), CATHODE=downstream-side (same net as Q1's
# Drain), EN tied to ANODE for always-on, VCAP needs an external charge-pump
# cap (C10) across VCAP and ANODE per the datasheet's own instruction. Value
# confirmed against TI's real design guidance (section 10.1.1.2.3): "VCAP:
# Minimum 0.1uF is required; recommended value of VCAP(uF) >= 10 x
# CISS(MOSFET)(uF)". Q1 (PMV37ENEA)'s real Ciss is 450pF (10x that is only
# 4.5nF), far below the flat 0.1uF minimum, so the minimum governs here -
# matches TI's own 12V-battery-protection example circuit (Figure 10-2),
# which uses exactly 0.1uF. Re-verified after swapping Q1 from PMV230ENEA
# to PMV37ENEA (see that symbol's registration comment) - still 0.1uF either
# way, since both parts' Ciss is tiny next to the flat minimum.
place(f"{LIB}:IC_IdealDiode", "U3", "LM74700-Q1 (AEC-Q100 G1)", 85, 85,
      conn={'6': ('label', 'VIN_FUSED', 5.08),
            # GND's stub MUST differ from pin 3's (both on the 'L' side, pin 3
            # directly below pin 2) - the GND riser continues one more PITCH
            # in the same direction pin 3's own stub already reaches, and a
            # matching length would land both on the same point, silently
            # shorting EN's "VIN_FUSED" label onto GND. Confirmed via netlist
            # diff during verification - don't reuse 5.08 here.
            '2': ('pwr', 'GND', 7.62),
            '5': ('label', 'GATE_DRV', 5.08), '4': ('label', 'VIN_PROT', 5.08),
            '3': ('label', 'VIN_FUSED', 5.08), '1': ('label', 'VCAP', 5.08)},
      lcsc="C2941042")
place(f"{LIB}:C_V", "C10", "100nF X7R 50V (LM74700 VCAP)", 60, 100,
      conn={'1': ('label', 'VCAP'), '2': ('label', 'VIN_FUSED')}, lcsc="C14663")
# TVS: SMCJ24A, not SMCJ33A (changed 2026-10-02). The buck (U2,
# LMR33630) has a 38V ABSOLUTE MAX on VIN. SMCJ33A only starts conducting
# at 36.7-40.6V and clamps at up to 53.3V - it let VIN_PROT sit above the
# buck's abs max for the whole transient, i.e. it protected everything
# except the part that needed it most. SMCJ24A: 24V standoff (a 24V
# jump-start doesn't make it conduct), 26.7-29.5V breakdown, 38.9V clamp
# at its full 38.6A rating - under 38V at any realistic surge current.
# Honest limit: a full unsuppressed ISO 7637 load dump carries more energy
# than any SMC-size TVS absorbs; that's the alternator's job to suppress.
# 2026-10-04: now the AEC-Q101 SMCJ24AQ-13-F (same 24V/26.7-29.5V/38.9V
# electricals). And the margin argument above is now real, not "at realistic
# currents": U2 is a 60V part (LMR36015-Q1, 66V abs max), so the weakest part
# on VIN_PROT is U6 at 50V abs max - above SMCJ24A's 38.9V max clamp even
# with ~10% added for a hot TVS. Every VIN_PROT cap is 50V-rated.
place(f"{LIB}:TVS_V", "D1", "SMCJ24AQ-13-F TVS (AEC-Q101)", 113, 70,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')}, lcsc="C1976646")
# Buck input caps, per TI LMR33630-Q1 datasheet 8.2.2.6: >=10uF ceramic
# "rated for at least the maximum input voltage ... preferably twice", PLUS
# a 220nF-class HF cap "as close as possible", and on the RNX package the
# two VIN/PGND pairs sit on opposite sides so TI's own BOM uses one HF cap
# per pair (C25 at pins 1/2, C26 at pins 10/11). C1 used to be a lone
# value-only "10uF" that JLCPCB matched to a 10V 0603 part, with no HF caps
# at all.
place(f"{LIB}:C_V", "C1", "10uF X7R 50V 1210 (buck CIN)", 150, 70,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')},
      footprint="Capacitor_SMD:C_1210_3225Metric", lcsc="C138687")
place(f"{LIB}:C_V", "C25", "220nF X7R 50V (buck CHF, VIN pin 2)", 330, 70,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')}, lcsc="C64705")
place(f"{LIB}:C_V", "C26", "220nF X7R 50V (buck CHF, VIN pin 10)", 345, 70,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')}, lcsc="C64705")

# VIN and GND both come from off-sheet (the battery, via J1) with nothing
# HERE electrically "driving" them, per ERC - a real PWR_FLAG (not a supply
# symbol) tells ERC that's expected, not a missing connection. A bare,
# unwired flag isn't enough though (tried first, got "pin not connected" -
# same-name global-net merging isn't sufficient for ERC's own connectivity
# graph, unlike KiCad's actual netlist export): it has to be wired to a
# real point on the target net, same as any other symbol. Placed directly
# above/below its anchor pin (same X) so the wire is a plain vertical
# segment, matching this sheet's straight-wire style everywhere else.
vin_x, vin_y = pin_pos[("F1", "1")]
place_pwr_flag("VIN", vin_x, snap(vin_y - 10))
add_wire(vin_x, snap(vin_y - 10), vin_x, vin_y)
gnd_x, gnd_y = pin_pos[("D1", "2")]
place_pwr_flag("GND", gnd_x, snap(gnd_y + 10))
add_wire(gnd_x, snap(gnd_y + 10), gnd_x, gnd_y)

# LMR33630-Q1 real VQFN-12 pinout verified against TI's datasheet: symmetric
# VIN/PGND pairs for EMI cancellation, NC(3) tied to SW per the datasheet's
# own instruction, BOOT needs a cap to SW, VCC (internal 5V rail, don't load)
# needs its own decoupling cap, PG (power-good) unused here.
y_u2 = RAIL - off(f"{LIB}:IC_Buck", 2)[1]      # align U2 pin 2 (VIN) with the rail
# *** 2026-10-04: LMR36015AQRNXRQ1 replaces LMR33630 *** (review finding).
# The LMR33630's 38V abs max sat BELOW the TVS's 38.9V max clamp - no real
# margin. LMR36015-Q1 is a 60V (66V abs max), 1.5A, 400kHz part in the SAME
# RNX0012B/C package with the SAME pinout (checked pin by pin against TI
# SNVSAY8D), so the footprint is unchanged. 1.5A is still ~10x this board's
# 5V load. And it's the genuine AEC-Q100 part, in stock at JLCPCB - not a
# commercial stand-in. Support parts follow TI's Table 3 for 400kHz/5V:
# L = 15uH, COUT 3 x 22uF, RFBT/RFBB = 100k/24.9k with CFF = 20pF,
# CIN = 4.7uF+ (C1 is 10uF) + 2 x 220nF. L1 must not saturate below
# ILIMIT (2.07A max) and ideally not below ISC (2.8A max): SRN6045TA-150M
# saturates at 3.8A and is AEC-Q200.
place(f"{LIB}:IC_Buck", "U2", "LMR36015AQRNXRQ1 60V 400kHz (AEC-Q100)", 170, y_u2,
      conn={'2': ('wire',), '10': ('label', 'VIN_PROT', 5.08),
            '1': ('pwr', 'GND', 5.08), '11': ('pwr', 'GND', 5.08),
            '12': ('wire',), '4': ('label', 'BOOT_CAP'),
            '7': ('label', 'FB'), '9': ('label', 'VIN_PROT', 5.08),
            '5': ('label', 'VCC_INT'), '8': ('nc',),
            '6': ('pwr', 'GND'), '3': ('label', 'SW')},
      lcsc="C2863325")
place(f"{LIB}:C_V", "C11", "100nF X7R 50V (BOOT)", 195, 90,
      conn={'1': ('label', 'BOOT_CAP'), '2': ('label', 'SW')}, lcsc="C14663")
place(f"{LIB}:C_V", "C12", "1uF X5R 50V (VCC)", 218, 90,
      conn={'1': ('label', 'VCC_INT'), '2': ('pwr', 'GND')}, lcsc="C15849")
y_l1 = pin_pos[("U2", "12")][1] - off(f"{LIB}:L_H", 1)[1]
place(f"{LIB}:L_H", "L1", "15uH 3.8Asat (Bourns SRN6045TA-150M, AEC-Q200)", 205, y_l1,
      conn={'1': ('wire',), '2': ('pwr', '+5V')},
      footprint="Inductor_SMD:L_Bourns_SRN6045TA", lcsc="C1330797")
# 25V X7R 1210: at 5V DC bias a 22uF/25V/1210 keeps most of its rated
# capacitance; the old 22uF/6.3V/0603 X5R JLCPCB matched kept ~25% of it.
# Three of them (C2/C27/C28) = TI's nominal COUT for 400kHz/5V.
place(f"{LIB}:C_V", "C2", "22uF X7R 25V 1210 (buck COUT)", 232, 70,
      conn={'1': ('pwr', '+5V'), '2': ('pwr', 'GND')},
      footprint="Capacitor_SMD:C_1210_3225Metric", lcsc="C309062")
place(f"{LIB}:C_V", "C27", "22uF X7R 25V 1210 (buck COUT)", 360, 70,
      conn={'1': ('pwr', '+5V'), '2': ('pwr', 'GND')},
      footprint="Capacitor_SMD:C_1210_3225Metric", lcsc="C309062")
place(f"{LIB}:C_V", "C28", "22uF X7R 25V 1210 (buck COUT)", 375, 70,
      conn={'1': ('pwr', '+5V'), '2': ('pwr', 'GND')},
      footprint="Capacitor_SMD:C_1210_3225Metric", lcsc="C309062")
place(f"{LIB}:C_V", "C29", "20pF C0G 50V (FB feed-forward CFF)", 390, 70,
      conn={'1': ('pwr', '+5V'), '2': ('label', 'FB')}, lcsc="C1648")
# FB divider - real bug found in final review, not just an unverified
# placeholder: TI's own datasheet (Section 8.2.2.3) gives Vout = VREF x
# (RFBT/RFBB + 1), VREF = 1V nominal, and TI's own worked 5V example uses
# RFBT=100k/RFBB=24.9k. The values this board had (R2=10k, R3=3.3k) solve
# to 1V x (10k/3.3k + 1) = ~4.03V, not 5V - a real 1V-low output, not a
# rounding nitpick: J1 exposes this rail as a Nano-compatible +5V pin for
# EXTERNAL peripherals, so mislabeling ~4V as +5V would under-power or
# malfunction anything expecting real 5V plugged into it, and it eats
# most of U4's LDO dropout margin too. Fixed by solving for RFBB with
# RFBT held at 10k: 10k / (5V/1V - 1) = 2.5k, standard E96 value 2.49k
# (suspiciously exactly TI's own 24.9k scaled by 10x - 3.3k was likely a
# typo/substitution for 2.49k at some point, not a deliberate choice).
place(f"{LIB}:R_V", "R2", "100k 1% FB top", 155, 128,
      conn={'1': ('pwr', '+5V'), '2': ('label', 'FB')}, lcsc="C25803")
place(f"{LIB}:R_V", "R3", "24.9k 1% FB bottom", 155, 148,
      conn={'1': ('label', 'FB'), '2': ('pwr', 'GND')}, lcsc="C25962")

# +5V exists ONLY as the intermediate step between the 12V buck (U2) and the
# 3.3V LDO (U4) - nothing on Thermo consumes it directly. (An older revision
# of this comment claimed +5V was kept "so J1 can offer a Nano-style 5V pin";
# that was copied verbatim from manifold-pcb and is wrong here - Thermo has no
# J1 and no Nano pinout at all, as the MCU-core comment below correctly says.)
# Two-stage 12V->5V->3.3V is still the right topology regardless: a single
# 12V->3.3V LDO would burn ~2.9W at this board's load, and the buck's own
# efficiency is far better handling the big step down first.
# TLV733P-Q1 real pinout verified against TI's datasheet (DBV, 5-pin SOT-23).
place(f"{LIB}:IC_LDO33", "U4", "TLV73333PQDBVRQ1 3.3V (AEC-Q100 G1)", 275, RAIL,
      conn={'1': ('pwr', '+5V'), '5': ('pwr', '+3V3'), '2': ('pwr', 'GND'),
            '3': ('pwr', '+5V')},
      lcsc="C2862550")
place(f"{LIB}:C_V", "C3", "1uF X5R 50V (LDO out)", 305, 70,
      conn={'1': ('pwr', '+3V3'), '2': ('pwr', 'GND')}, lcsc="C15849")

# rail wires
wire_pins("F1", 2, "Q1", 2, label="VIN_FUSED")
wire_pins("Q1", 3, "U2", 2, label="VIN_PROT")
wire_pins("U2", 12, "L1", 1, label="SW")

# --- MCU core ---
# 3.3V logic throughout (same headline consequence as manifold-pcb's own
# AEC-Q100 MCU swap): +5V survives only as the buck's own output net
# (unused elsewhere on this board - Thermo has no Nano-pinout J1 to expose
# it to), everything real runs on +3V3.
place(f"{LIB}:MCU_STM32", "U1", "NXP S32K144 automotive (AEC-Q100)", 110, 250,
      conn={'11': ('wire',), '12': ('wire',),
            '7': ('pwr', '+3V3', 2.54), '41': ('pwr', '+3V3', 7.62),
            '10': ('pwr', 'GND', 2.54), '40': ('pwr', 'GND', 7.62),
            # VREFH explicitly joins the VDDA net rather than taking
            # place()'s default (which would label it with its own pin name,
            # "VREFH", creating a one-pin net that is exactly the floating
            # input this fix exists to remove). Longer stub than pin 8's own
            # 2.54 default purely so the two identical "VDDA" labels don't
            # render on top of each other - same legibility-only reason as
            # U6's GND-family stub ladder below, not a connectivity need.
            '9': ('label', 'VDDA', 7.62)})
            # Every other pin (SWDIO/SWCLK/VDDA/RESET/SPI_SCK/SPI_SOUT/
            # SPI_SIN/SPI_CS/STEP/DIR/nSLEEP/nFAULT) falls through to
            # place()'s own default - a stub labeled with the pin's own
            # name (each P(...) entry above already IS the real net name:
            # "SPI_SCK", "STEP", etc). ADS1118-Q1 and DRV8434A-Q1 below
            # deliberately reuse those SAME net names on their own matching
            # pins so the two parts connect by label, not by geometric
            # wire alignment (they aren't row-aligned with U1 at all).

y_y1 = pin_pos[("U1", "11")][1] - off(f"{LIB}:XTAL", 1)[1]
# Crystal: 8MHz, 12pF load (Taitien XXDCELNANF-8MHZ, LCSC C367183). Load
# caps check: CL = C4*C5/(C4+C5) + Cstray = 9pF + ~3pF = 12pF - so 18pF
# caps are CORRECT for a 12pF crystal, not a mismatch.
# This was previously labelled "Yangxing X322508MSB4SI", but C367183 has
# always been the Taitien part: LCSC lists it as "CRYSTAL 8MHz 12pF SMD",
# SMD3225-4P, +/-30ppm stability, +/-20ppm tolerance (checked 2026-10-11).
# Electrically it is exactly what this circuit needs, so only the NAME was
# wrong, not the part. NOTE its rated range is -40..+85C - narrower than
# the 125C the rest of this family targets; worth a check before the board
# goes anywhere near an engine-bay temperature.
place(f"{LIB}:XTAL", "Y1", "8MHz 12pF (Taitien XXDCELNANF-8MHZ)", 65, y_y1,
      conn={'1': ('wire',), '3': ('wire',),
            '2': ('pwr', 'GND', 2.54), '4': ('pwr', 'GND', 7.62)},
      lcsc="C367183")
wire_pins("Y1", 1, "U1", 11, label="OSC_IN")
wire_pins("Y1", 3, "U1", 12, label="OSC_OUT")
place(f"{LIB}:C_V", "C4", "18pF C0G 50V", 45, y_y1 + 30,
      conn={'1': ('label', 'OSC_IN'), '2': ('pwr', 'GND')}, lcsc="C1647")
place(f"{LIB}:C_V", "C5", "18pF C0G 50V", 68, y_y1 + 30,
      conn={'1': ('label', 'OSC_OUT'), '2': ('pwr', 'GND')}, lcsc="C1647")

place(f"{LIB}:C_V", "C6", "100nF X7R 50V", 150, 190,
      conn={'1': ('pwr', '+3V3'), '2': ('pwr', 'GND')}, lcsc="C14663")
place(f"{LIB}:C_V", "C7", "100nF X7R 50V", 170, 190,
      conn={'1': ('pwr', '+3V3'), '2': ('pwr', 'GND')}, lcsc="C14663")
place(f"{LIB}:L_H", "L2", "ferrite 1k@100MHz 2.5A (FBMH3225HM102NT)", 150, 210,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'VDDA')}, lcsc="C21520")
place(f"{LIB}:C_V", "C8", "1uF X5R 50V", 175, 210,
      conn={'1': ('label', 'VDDA'), '2': ('pwr', 'GND')}, lcsc="C15849")
place(f"{LIB}:R_V", "R1", "10k 1% RESET pull-up", 150, 300,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'RESET')}, lcsc="C25804")

# pin4 (was BOOT0 back when this was an STM32-based design) is a spare/NC on
# this header - no confirmed S32K1 equivalent, same as manifold-pcb's own J2.
place(f"{LIB}:CONN_SWD", "J2", "SWD Tag-Connect", 110, 320,
      conn={'1': ('label', 'SWDIO'), '3': ('label', 'SWCLK'),
            '5': ('label', 'RESET'),
            '2': ('pwr', '+3V3', 5.08), '6': ('pwr', 'GND', 5.08)})

# --- temp sensor input (ADS1118-Q1) ---
# Real pin table + SPI mode verified against TI's real ADS1118-Q1
# datasheet (SBAS740B).
# PROTOTYPE PART: JLCPCB stocks the commercial ADS1118IDGSR (same die, same
# DGS pinout, -40..125C) but not the -Q1; production should use ADS1118-Q1.
place(f"{LIB}:IC_TempSensorADC", "U5", "ADS1118IDGSR (proto; ADS1118-Q1 for production)", 280, 250,
      conn={'1': ('label', 'SPI_SCK'), '2': ('label', 'SPI_CS'),
            '10': ('label', 'SPI_SOUT'), '9': ('label', 'SPI_SIN'),
            '4': ('label', 'TSENSE_ADC'), '5': ('label', 'VPULL_ADC'),
            '8': ('pwr', '+3V3'), '3': ('pwr', 'GND')},
      lcsc="C55347")
            # AIN0 (pin 4) reads the resistive-divider node below, single-
            # ended vs GND (ADS1118 MUX config, not a pin-level distinction -
            # nothing on the schematic changes for that, it's a firmware
            # register setting). AIN1 (pin 5) is no longer used now that
            # there's no second differential leg - tied to GND rather than
            # left floating (cheap noise-pickup insurance on an unused
            # analog input, real practice, not strictly required by the
            # part). AIN2/AIN3 were already no_connect and stay that way.
place(f"{LIB}:C_V", "C13", "100nF X7R 50V (U5 VDD)", 300, 210,
      conn={'1': ('pwr', '+3V3'), '2': ('pwr', 'GND')}, lcsc="C14663")
# CS pull-up (added 2026-08-12, review finding). U1 drives SPI_CS, but its
# GPIOs are high-impedance inputs while the MCU is in reset / before firmware
# configures the pin, so CS floats during every power-up and every debugger
# reset. A floating CS on the ADS1118-Q1 can read as asserted, letting bus
# noise clock in a garbage config-register write. Idle state for this part's
# CS is HIGH (deasserted), so a pull-up - not a pull-down - is the safe
# default. 10k matches the nFAULT pull-up (R6) already on this board.
place(f"{LIB}:R_V", "R11", "10k 1% SPI_CS pull-up", 258, 210,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'SPI_CS')}, lcsc="C25804")

# *** SENSOR REDESIGN (2026-08-12, user request) *** - real automotive
# resistive temp sending unit (GM-style closed-element NTC, via
# DIYAutoTune, real published resistance curve: -40F=100700ohm,
# 86F=2238ohm, 210.2F=177.0ohm - a wide-range NTC, NOT a linear
# thermistor or a thermocouple). 2-wire isolated (no body/chassis ground
# reference), so this is a plain resistive divider, not a differential
# measurement - the whole thermocouple-specific filter network (R_DIFF
# pair, common-mode caps, differential cap, open-lead pull-up/pull-down)
# is GONE, replaced by one reference resistor and one smoothing cap:
#   +3V3 --- R12 (1.00k) ---+--- TSENSE --- R13 (10k) ---+--- TSENSE_ADC (-> U5 AIN0)
#                            |                             |
#                        J4.1 (sensor signal lead)       C24 (100nF) --- GND
#   J4.2 (sensor return lead) --- GND
# No series resistor between J4 and the divider node (unlike the old
# thermocouple circuit's R7/R8): one there would shift the divider ratio
# by a fraction that ISN'T negligible against this sensor's 177ohm low end.
# R13 (added 2026-10-02) is a different thing: it sits AFTER the divider
# node, in series with the ADC's own high-impedance input, so it doesn't
# touch the ratio (ADS1118 input impedance is MOhm-class - 10k is <0.2%).
# What it buys: J4 is a wire running into an engine bay. A chafed sender
# lead touching +12V used to put 12V straight onto AIN0 (abs max VDD+0.3V)
# and kill the ADC; now R13 limits that fault to ~0.9mA into AIN0's ESD
# clamp, inside the part's 10mA input-current rating. With C24 moved to
# the ADC side, R13+C24 is also a real 160Hz anti-alias RC instead of a
# bare cap on a long cable.
# R12 = 1.00k is a DELIBERATE choice, not a spec from the sensor: sized
# to center ADC resolution on the sensor's real 86-210F range (2238ohm
# down to 177ohm) - the normal engine-running band - rather than the
# -40F cold-start extreme (100.7kohm), which only needs to be
# distinguishable as "cold", not finely resolved. At 1.00k, the divider
# output spans from ~2.28V (86F) down to ~0.50V (210F), with -40F at
# ~3.27V (recomputed 2026-10-02 - this used to say 3.26V at 86F, which is
# actually the -40F point; the design conclusion was unaffected) - a strong swing
# across exactly the range that matters, confirmed by hand-checking both
# endpoints against the ADC's 0-3.3V input range, not just assumed
# because 1k is a common resistor value. Firmware needs a real
# resistance-to-temperature lookup/interpolation against the sensor's
# published curve (not a linear formula - NTC sensors are exponential) -
# real new firmware scope, flagged here same as the thermocouple
# linearization scope note used to be.
# Same self-detecting fault behavior the old open-lead pull-up/pull-down
# pair used to provide, now free: a disconnected sensor pulls TSENSE to
# +3V3 through R12 (reads as "colder than -40F", an impossible/flaggable
# value); a shorted sensor pulls TSENSE to GND (reads as "hotter than the
# sensor's real 177ohm-at-210F floor", also impossible/flaggable) - no
# extra parts needed for either fault case.
place(f"{LIB}:CONN_TC", "J4", "DTM06-2S nickel, GM-style resistive temp sender input (sealed)", 230, 260,
      conn={'1': ('label', 'TSENSE'), '2': ('pwr', 'GND')})
# SENDER SHORT-TO-BATTERY (added 2026-10-04, review finding): R13 protected
# the ADC, but a chafed sender wire touching +12V still drove current
# battery -> J4 -> R12 -> +3V3: ~11mA into the 3.3V rail (back-powering the
# MCU even with the board off) and 123mW in a 100mW 0603 resistor. D2 now
# blocks that path - R12's top end (VPULL) is fed THROUGH a diode, so a
# battery-voltage fault just lifts VPULL and stops there. The diode's drop
# (~0.6V, temperature-dependent) would be a measurement error on its own,
# so VPULL is MEASURED on U5's AIN1 (through R14/C30, same 10k/100nF as the
# AIN0 path) and firmware computes the sender ratiometrically:
#     R_sender = R12 x V(AIN0) / (V(AIN1) - V(AIN0))
# which also cancels the 3.3V rail's own tolerance - more accurate than the
# old fixed-3.3V assumption, not less. Both readings stay under ~2.7V, so
# the ADS1118's +-4.096V range covers them. 1N4148W: 75V continuous
# reverse rating, well above a 14.4V charging-system short.
place(f"{LIB}:D_V", "D2", "1N4148W (VPULL back-feed block)", 340, 210,
      conn={'1': ('label', 'VPULL'), '2': ('pwr', '+3V3')}, lcsc="C81598")
place(f"{LIB}:R_V", "R12", "1.00k 1% sender pull-up", 270, 230,
      conn={'1': ('label', 'VPULL'), '2': ('label', 'TSENSE')}, lcsc="C21190")
place(f"{LIB}:R_V", "R14", "10k 1% VPULL sense", 355, 210,
      conn={'1': ('label', 'VPULL'), '2': ('label', 'VPULL_ADC')}, lcsc="C25804")
place(f"{LIB}:C_V", "C30", "100nF X7R 50V VPULL sense filter", 370, 210,
      conn={'1': ('label', 'VPULL_ADC'), '2': ('pwr', 'GND')}, lcsc="C14663")

# HOME / LIMIT SWITCH (added 2026-10-04, review finding): the actuator's
# position needs a physical reference - step counts don't survive a reset,
# a jam, a power loss or back-driving. J7 takes a normally-open switch to
# GND at one end of travel (same KK-254 + sealed DTM06 pigtail scheme as
# J4). R15 pulls it up; R16 (47k) + C31 (100nF) debounce it (4.7ms) and
# limit a switch-wire-to-battery fault to ~0.2mA into U1's pin (or ~1.6mA
# at an 80V load dump) instead of an unlimited clamp current. R15's fault
# current into +3V3 is ~1.1mA at 14.4V - small next to the board's own
# load, unlike R12's 11mA, so it needs no blocking diode.
place(f"{LIB}:CONN_TC", "J7", "DTM06-2S nickel, home/limit switch input (sealed)", 360, 260,
      conn={'1': ('label', 'HOME_SW_RAW'), '2': ('pwr', 'GND')})
place(f"{LIB}:R_V", "R15", "10k 1% HOME_SW pull-up", 385, 240,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'HOME_SW_RAW')}, lcsc="C25804")
place(f"{LIB}:R_V", "R16", "47k 1% HOME_SW series", 400, 260,
      conn={'1': ('label', 'HOME_SW_RAW'), '2': ('label', 'HOME_SW')}, lcsc="C25819")
place(f"{LIB}:C_V", "C31", "100nF X7R 50V HOME_SW debounce", 415, 280,
      conn={'1': ('label', 'HOME_SW'), '2': ('pwr', 'GND')}, lcsc="C14663")
place(f"{LIB}:R_V", "R13", "10k 1% ADC input protection", 250, 295,
      conn={'1': ('label', 'TSENSE'), '2': ('label', 'TSENSE_ADC')}, lcsc="C25804")
place(f"{LIB}:C_V", "C24", "100nF X7R 50V ADC filter", 270, 260,
      conn={'1': ('label', 'TSENSE_ADC'), '2': ('pwr', 'GND')}, lcsc="C14663")

# --- stepper driver (DRV8434A-Q1) ---
# Real pin table + application-circuit values verified against TI's real
# DRV8434A-Q1 datasheet (SLOSEC6). Design decisions made here (not TI-
# mandated, but documented rather than silently guessed):
#   - ENABLE tied permanently HIGH (this board controls sleep/wake via
#     nSLEEP instead, which IS wired to a real MCU pin - having both
#     ENABLE and nSLEEP under firmware control would be redundant).
#   - VM (motor supply) tied to VIN_PROT, NOT raw VIN - the same reverse-
#     battery/transient-protected 12V rail the buck (U2) already runs
#     from, not a second unprotected path to the battery.
#   - VREF divider (R4/R5) is SELF-CALCULATED from TI's own formula
#     (IFS(A) = VREF(V)/1.32(V/A)) against this board's own +3V3 rail.
#     Target is now 1.5A, MATCHED TO THE REAL CHOSEN MOTOR (StepperOnline
#     14C19S1504GF5-025RS, NEMA14 captive linear, 1.5A/phase rated):
#     R4=1.00k/R5=1.50k (both exact E96) -> VREF = 3.3V x 1.50/2.50 =
#     1.980V -> IFS = 1.980/1.32 = 1.500A exactly.
#     WAS 2.00A (R5=4.02k), set back when the motor was only specified as
#     "NEMA17-class" with no real part behind it. That 2.0A is legal for
#     the CHIP (TI's full-scale max is 2.5A, VREF max 3.3V - checked, it
#     was never an over-range), but it let firmware command 33% more than
#     the actual motor's rated phase current. The ceiling belongs at the
#     weakest real part in the chain, which is the motor.
#     Recompute if the motor ever changes: R5 = R4 x (IFS x 1.32) /
#     (3.3 - IFS x 1.32).
#   - Step mode (RESOLVED 2026-10-02 against SLOSEC6 Table 6-2): M0 = M1 =
#     logic 1 -> 1/8 microstep. Both tied to DVDD, which is TI's own stated
#     method for a permanently-high mode pin (Section 6.3.7: DVDD's
#     regulator shuts off in sleep, so no current flows through the ~200k
#     input pulldowns then). Was M0 = M1 = 0 -> full step at 100% current:
#     legal, but the roughest, most resonant, loudest mode the chip has,
#     for an actuator that moves slowly and wants smooth, quiet motion.
#     1/8 needs 8 STEP pulses per 1.8deg full step - firmware sets the rate.
#   - Stall detection (REVISED 2026-10-04): STL_MODE and STL_REP both go to
#     the MCU (U1 pins 24/39), with STL_REP's required pull-up (R17). The
#     2026-10-02 pass had grounded STL_REP to silence stall reporting and
#     left end stops to step counting - but step counts are meaningless
#     after a reset, jam or power loss, so position needs a real physical
#     reference. That's now J7's home/limit switch (primary), with stall
#     detection as the jam detector and homing backup. STL_MODE is quad-
#     level: MCU drives 0 (torque count) or 1 (stall threshold, 2.7V min -
#     a 3.3V GPIO clears it), or floats it (Hi-Z = learn). During MCU reset
#     the GPIO floats -> learn mode, harmless because nSLEEP's internal
#     pulldown holds the driver asleep until firmware runs. Firmware must
#     NOT trust nFAULT alone: read STL_REP to tell a stall from a real fault.
#   - TRQ_CNT/STL_TH's 1nF cap (C23) is required by the datasheet
#     regardless of which mode is selected.
# PROTOTYPE PART: JLCPCB stocks DRV8434ARGER (commercial grade, same RGE
# package and pinout) but not the -Q1; production should use DRV8434A-Q1.
place(f"{LIB}:IC_StepperDriver", "U6", "DRV8434ARGER (proto; DRV8434A-Q1 for production)", 480, 260,
      # The GND-family ties below (PGNDx2/GND/EP/STL_MODE/STL_REP, on the
      # 'B' side 2.54mm apart) each get a DIFFERENT stub length - purely for
      # label legibility (their "GND" text otherwise renders as an
      # unreadable overlapping smear, confirmed by inspecting a rendered
      # export), not a connectivity requirement.
      conn={'20': ('pwr', '+3V3', 10.16),
            '1': ('label', 'VIN_PROT'), '8': ('label', 'VIN_PROT'),
            '2': ('pwr', 'GND', 2.54), '7': ('pwr', 'GND', 6.35),
            '9': ('pwr', 'GND', 10.16), '25': ('pwr', 'GND', 13.97),
            '13': ('label', 'DVDD', 17.78), '17': ('label', 'DVDD', 21.59),
            # 16 (STL_MODE) and 14 (STL_REP) fall through to labels named
            # after the pin, matching U1's pins 24/39.
            },
      lcsc="C2866434")
            # STEP/DIR/nSLEEP/nFAULT (matching U1's own net names),
            # AOUT1/AOUT2/BOUT1/BOUT2 (matching J5 below), VREF (matching
            # R4/R5's divider node), VCP/CPH/CPL/DVDD (matching the charge-
            # pump/bypass caps below), and TRQ_CNT_STL_TH (matching C23)
            # all fall through to the default label-with-pin-name stub.

place(f"{LIB}:CONN_STEPPER", "J5", "DTM06-4S nickel, NEMA14 stepper output (sealed)", 560, 260,
      conn={'1': ('label', 'AOUT1'), '2': ('label', 'AOUT2'),
            '3': ('label', 'BOUT2'), '4': ('label', 'BOUT1')})

# Voltage ratings are now explicit (2026-10-02): every cap that touches
# VIN_PROT is rated 50V, since D1 lets that rail reach ~30-39V in a
# transient. C19 was a value-only "10uF" that JLCPCB matched to a 10V 0603
# part - on a 12-14V rail, that's a cap that fails on first power-up.
place(f"{LIB}:C_V", "C17", "10nF X7R 50V (U6 VM pin 1)", 460, 210,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')}, lcsc="C57112")
place(f"{LIB}:C_V", "C18", "10nF X7R 50V (U6 VM pin 8)", 480, 210,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')}, lcsc="C57112")
place(f"{LIB}:C_V", "C19", "10uF X7R 50V 1210 (U6 VM bulk)", 500, 210,
      conn={'1': ('label', 'VIN_PROT'), '2': ('pwr', 'GND')},
      footprint="Capacitor_SMD:C_1210_3225Metric", lcsc="C138687")
place(f"{LIB}:C_V", "C20", "22nF X7R 50V (CPH-CPL)", 430, 230,
      conn={'1': ('label', 'CPH'), '2': ('label', 'CPL')}, lcsc="C21122")
place(f"{LIB}:C_V", "C21", "220nF X7R 25V (VCP-VM)", 430, 255,
      conn={'1': ('label', 'VCP'), '2': ('label', 'VIN_PROT')}, lcsc="C21120")
place(f"{LIB}:C_V", "C22", "470nF X7R 25V (DVDD)", 430, 280,
      conn={'1': ('label', 'DVDD'), '2': ('pwr', 'GND')}, lcsc="C1623")
place(f"{LIB}:C_V", "C23", "1nF X7R 50V (TRQ_CNT/STL_TH)", 500, 320,
      conn={'1': ('label', 'TRQ_CNT_STL_TH'), '2': ('pwr', 'GND')}, lcsc="C1588")
place(f"{LIB}:R_V", "R4", "1.00k 1% VREF upper", 540, 220,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'VREF')}, lcsc="C21190")
place(f"{LIB}:R_V", "R5", "1.50k 1% VREF lower (IFS=1.5A)", 540, 240,
      conn={'1': ('label', 'VREF'), '2': ('pwr', 'GND')}, lcsc="C22843")
place(f"{LIB}:R_V", "R6", "10k 1% nFAULT pull-up", 500, 290,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'nFAULT')}, lcsc="C25804")
place(f"{LIB}:R_V", "R17", "10k 1% STL_REP pull-up", 520, 290,
      conn={'1': ('pwr', '+3V3'), '2': ('label', 'STL_REP')}, lcsc="C25804")

NOTE_LINES = [
    "NOTES:",
    "1. Power nets (+5V, +3V3, GND, VIN) use power symbols throughout; signal nets use",
    "   drawn wires, with local labels only where pins are legitimately shared.",
    "2. Power stage (F1/Q1/U2/U3/U4 + supporting passives) reused VERBATIM from",
    "   manifold-pcb's own proven, real circuit - see that project for its own history.",
    "3. U1/U5/U6 pin numbers are REAL, verified against NXP's/TI's own datasheets this",
    "   session (S32K1xx Reference Manual, ADS1118-Q1 SBAS740B, DRV8434A-Q1 SLOSEC6) -",
    "   not generic placeholders. U1 exposes only the small pin set THIS board needs",
    "   (LPSPI0 + 4 stepper GPIO), not manifold-pcb's full 58-pin Nano-pinout exposure.",
    "4. J4/J5/J6 are BOARD-SIDE landings for short pigtails, not the sealed connector",
    "   itself: Molex KK-254 (J4 22-27-2021, J5 22-27-2041) and Phoenix MKDS 1,5/2-5,08",
    "   (J6). The sealed TE/Deutsch DTM06-2S/4S (-55..125C, IP68/IP6K9K, NICKEL contacts",
    "   on all three now - J4 downgraded from gold once the sensor stopped being a raw",
    "   mV thermocouple signal) crimps on the FREE end of each pigtail - DTM06 is a",
    "   wire-to-wire part with no 2-4 position PCB header at all.",
    "5. Every assembled part carries an LCSC field = the exact part JLCPCB places, with",
    "   voltage ratings in the Value. U5/U6 are commercial-grade PROTOTYPE parts",
    "   (JLCPCB doesn't stock the -Q1s); U1 (S32K144) is not stocked - hand-solder.",
    "6. Footprints: all RESOLVED, none are placeholders. U5 uses a hand-built VSSOP-10",
    "   (no EP) from TI's own DGS0010A drawing; U6 uses RGE0024N with the real",
    "   EP 2.45x2.45mm (NOT the bundled RGE0024C/H, neither of which was TI's number",
    "   for this part); J4/J5/J6 use real bundled KiCad footprints whose own descr",
    "   fields cite these exact Molex/Phoenix part numbers.",
    "7. R4/R5 (VREF divider) and C19 (VM bulk cap) are SELF-CALCULATED/SELF-SELECTED",
    "   values, not TI-specified - see U6's own registration comment for the math.",
    "   R4=1.00k/R5=1.50k sets IFS=1.50A, matched to the real chosen motor",
    "   (StepperOnline 14C19S1504GF5-025RS, 1.5A/phase) - not the chip's 2.5A max.",
    "8. U6 straps (SLOSEC6 Table 6-2): M0=M1=DVDD -> 1/8 microstep. STL_MODE/STL_REP go",
    "   to U1 (stall learn/detect under firmware control); J7 = home/limit switch.",
    "9. kicad-cli sch erc is clean except 4 EXPECTED findings, the same tool-limitation",
    "   pattern manifold-pcb's own schematic has: VDDA/U2-VIN/+5V show 'not driven'",
    "   because ERC can't trace power through the ferrite/FET/diode between them and",
    "   their real source; J2 SWCLK shows 'not driven' because it's genuinely driven",
    "   off-sheet, by the debug probe. None of the 4 are real wiring bugs.",
    "10. U1 pin 9 (VREFH) is tied to VDDA. Thermo never uses the S32K144's internal",
    "   ADC (the temp sensor is read by U5 over SPI), but a reference input still",
    "   must be biased, not left floating.",
    "11. SENSOR REDESIGN (2026-08-12): the K-type thermocouple front-end was replaced",
    "   with a real automotive resistive temp sending unit (GM-style closed-element",
    "   NTC, via DIYAutoTune, real curve -40F=100700ohm/86F=2238ohm/210.2F=177ohm).",
    "   R12 (1.00k pull-up) + C24 (100nF) replace the old R7-R10/C14-C16 thermocouple",
    "   filter/open-lead network - U5 AIN0 now reads a simple resistive divider,",
    "   single-ended, not a differential mV signal. Firmware needs a real NTC",
    "   resistance-to-temperature lookup against the sensor's published curve, NOT",
    "   the old thermocouple linearization/CJC math (U5's internal die-temp sensor,",
    "   previously used for cold-junction compensation, goes unused now).",
]
NOTES_PER_COL = (len(NOTE_LINES) + 1) // 2
for i, line in enumerate(NOTE_LINES):
    # Same center-justify-clips-long-text-off-the-page bug as section_text
    # above, same fix. Two columns, not one: a single column at the
    # previous 250mm start / 4.0mm spacing would need 30 lines * 3.2mm =
    # 96mm+ to fit everything below the new MCU/temp-sensor/stepper
    # circuitry (which itself now occupies roughly y=175..320) - that
    # genuinely doesn't fit inside A2's remaining ~100mm before the page's
    # 420mm bottom edge with any real safety margin, confirmed by actually
    # computing the single-column endpoint (447.8mm - 27.8mm PAST the
    # page) before catching it here, same mistake this project's own A3
    # NOTES overflow already taught it to check for rather than assume.
    col, row = divmod(i, NOTES_PER_COL)
    x = 30 + col * 280
    y = 345 + row * 3.2
    texts.append(SchText(text=line, position=Position(x, y, 0),
                         effects=Effects(font=Font(height=1.6, width=1.6),
                                          justify=Justify(horizontally="left"))))

# ---------------------------------------------------------------------------
sch.libSymbols = [entry[0] for entry in lib_symbols.values()]
sch.graphicalItems = wires
sch.labels = labels
sch.texts = texts
sch.noConnects = no_connects

OUT_SCH = r"C:\Users\root\Project\thermo-pcb\Thermo.kicad_sch"
os.makedirs(os.path.dirname(OUT_SCH), exist_ok=True)
sch.to_file(OUT_SCH)
print("Wrote", OUT_SCH)

# The schematic embeds every f"{LIB}:*" symbol inline (sch.libSymbols above),
# which is enough for KiCad to open/render/net-list this file on its own -
# but a real project also needs a sym-lib-table entry pointing the nickname
# at an actual library FILE, or KiCad's "Add Symbol" browser (and kicad-cli's
# own ERC, run standalone) can't resolve where it lives at all ("lib_symbol_
# issues", 70 hits before this fix - one per placed symbol, since every part
# in this design is custom). Fix: export the same Symbol objects already
# embedded in the schematic to a real, standalone {LIB}.kicad_sym via
# kiutils' SymbolLib, and register it in sym-lib-table - same pattern this
# project already uses for footprints (fp-lib-table + .pretty dirs).
from kiutils.symbol import SymbolLib
HERE = os.path.dirname(OUT_SCH)
SYM_LIB_FILE = os.path.join(HERE, f"{LIB}.kicad_sym")
symlib = SymbolLib(symbols=[entry[0] for entry in lib_symbols.values()])
symlib.to_file(SYM_LIB_FILE)
print("Wrote", SYM_LIB_FILE)

SYM_LIB_TABLE = os.path.join(HERE, "sym-lib-table")
with open(SYM_LIB_TABLE, "w", encoding="utf-8") as f:
    f.write(
        '(sym_lib_table\n'
        '\t(version 7)\n'
        f'\t(lib (name "{LIB}") (type "KiCad") (uri "${{KIPRJMOD}}/{LIB}.kicad_sym") '
        '(options "") (descr "Thermo project-local symbol library - '
        'regenerated by build_schematic.py, do not hand-edit"))\n'
        ')\n'
    )
print("Wrote", SYM_LIB_TABLE)

# --- validation: syntax round-trip + geometry ------------------------------
from kiutils.utils import sexpr
rep = Schematic.from_sexpr(sexpr.parse_sexp(open(OUT_SCH, encoding="utf-8").read()))
print(f"Round-trip OK: {len(rep.schematicSymbols)} symbols, "
      f"{len(rep.libSymbols)} lib symbols, {len(rep.labels)} labels, "
      f"{len(rep.graphicalItems)} wires")


def on_segment(p, a, b, tol=0.01):
    (px, py), (ax, ay), (bx, by) = p, a, b
    if abs(ax - bx) < tol:   # vertical
        return abs(px - ax) < tol and min(ay, by) - tol <= py <= max(ay, by) + tol
    if abs(ay - by) < tol:   # horizontal
        return abs(py - ay) < tol and min(ax, bx) - tol <= px <= max(ax, bx) + tol
    return False


segs = [((w.points[0].X, w.points[0].Y), (w.points[1].X, w.points[1].Y))
        for w in rep.graphicalItems]
bad = [l.text for l in rep.labels
       if not any(on_segment((l.position.X, l.position.Y), a, b) for a, b in segs)]
assert not bad, f"labels not on any wire: {bad}"

ends = {p for s in segs for p in s}
nc_ends = {(round(nc.position.X, 2), round(nc.position.Y, 2)) for nc in rep.noConnects}
lib = {s.libId: s for s in rep.libSymbols}
orphans = []
for inst in rep.schematicSymbols:
    for pin in lib[inst.libId].pins:
        pos = (round(inst.position.X + pin.position.X, 2),
               round(inst.position.Y - pin.position.Y, 2))
        # A pin terminated by a no-connect marker (either because its own
        # electrical type is no_connect, or because it's a real pin
        # deliberately left unused via a ('nc',) conn override) is not an
        # orphan.
        if pos in nc_ends:
            continue
        if pos not in ends and not pin.hide:
            orphans.append(f"{inst.properties[0].value}.{pin.number}")
assert not orphans, f"pins with no wire: {orphans}"
print("Geometry OK: every label sits on a wire, every visible pin touches a wire end")

# A GND pwr connection on an L/R-side pin adds an extra riser wire one PITCH
# further in the same direction, so its power symbol can land exactly on a
# neighboring pin's own stub endpoint if that pin uses a matching stub length
# - silently shorting that pin's real net onto GND (found the hard way via
# kicad-cli netlist diff: an entire net vanished, swallowed into GND). Check
# every coordinate that carries a label or a power-symbol pin maps to exactly
# one net name.
coord_net = {}
collisions = []
for l in rep.labels:
    key = (round(l.position.X, 2), round(l.position.Y, 2))
    if key in coord_net and coord_net[key] != l.text:
        collisions.append((key, coord_net[key], l.text))
    coord_net[key] = l.text
for inst in rep.schematicSymbols:
    if not inst.libId.startswith(f"{LIB}:PWR_"):
        continue
    net = inst.properties[1].value  # power symbol's Value IS its net name
    key = (round(inst.position.X, 2), round(inst.position.Y, 2))
    if key in coord_net and coord_net[key] != net:
        collisions.append((key, coord_net[key], net))
    coord_net[key] = net
assert not collisions, (
    f"two different nets land on the same coordinate (a GND riser probably "
    f"collided with a neighboring pin's stub - give one of them a different "
    f"stub length): {collisions}")
print("Net-collision check OK: no two different nets share a coordinate")

# --- upgrade to KiCad's current native format -------------------------------
# kiutils writes the older v6-era schema (version 20211014, generator "kiutils",
# unquoted uuids, no generator_version) - real KiCad 10 uses a newer dated
# schema (as of writing: 20260306, generator "eeschema", generator_version
# "10.0", quoted uuids). KiCad opens the older format fine but warns
# "created by an older version... converted when saved", and that warning
# reappears every time this script regenerates the file, undoing a manual
# save-to-upgrade in the GUI. Fix at the source: shell out to KiCad's own
# `sch upgrade` (not hand-replicate the schema - confirmed identical netlist
# before/after, see verification history) so the delivered file is always
# current-format already.
import shutil, subprocess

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

kicad_cli = find_kicad_cli()
if kicad_cli:
    result = subprocess.run([kicad_cli, "sch", "upgrade", OUT_SCH],
                            capture_output=True, text=True)
    if result.returncode == 0:
        print("Upgraded to current KiCad format:", result.stdout.strip())
    else:
        print("WARNING: kicad-cli sch upgrade failed, file left in kiutils' "
              "format (KiCad will still open it, just with the old-format "
              "warning):", result.stderr.strip())
else:
    print("NOTE: kicad-cli not found - file left in kiutils' format. KiCad "
          "will open it fine but show an 'older version' warning until you "
          "save it once from the GUI (or install KiCad here and rerun).")
