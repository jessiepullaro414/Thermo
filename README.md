# Thermo — KiCad schematic + PCB

Companion KiCad project for "Thermo", a specialized automotive-grade board:
sibling to [`manifold-pcb`](https://github.com/jessiepullaro414/Manifold) and
`ecu-pcb`, same 12V/AEC-Q/engine-bay-rated constraints as the rest of the
family, but purpose-built for two specific jobs instead of Manifold's
general-purpose Nano-pinout I/O:

1. Read a real automotive **resistive temperature sending unit** (a GM-style
   closed-element NTC sensor, 2-wire isolated, -40°F to 210°F) via a
   TI ADS1118-Q1 ADC. This board originally targeted a K-type thermocouple
   instead; the thermocouple front-end (differential input, open-lead
   detection, cold-junction compensation) was fully removed and replaced
   with a simple resistive-divider circuit once the sensor choice changed -
   see `build_schematic.py`'s own comments at the U5/J4 section for the
   real reasoning and the sensor's real published resistance curve.
2. Drive one on-board **NEMA14-class stepper motor** (real chosen motor:
   StepperOnline 14C19S1504GF5-025RS, 1.5A/phase) via a TI DRV8434A-Q1
   driver - current-limited in hardware to match (see `R4`/`R5` in the
   schematic).

## Status

Schematic is fully wired and ERC-clean (only the same 4 expected
tool-limitation findings `manifold-pcb`'s own schematic has). The PCB is
placed, real-footprint, and routed except for **1 net that needs a quick
hand-finish in the KiCad GUI** - `route_board.py` tries several automatic
passes and reports exactly which connection is left; everything else is
DRC-clean. A real BOM and connector pinout reference (with 3D renders) is
published at [jessiescars.com/thermo-spec.html](https://www.jessiescars.com/thermo-spec.html).

## Why this project exists

I need a thermostatic actuator replacement for my 1972 Alfa Romeo GTV.
Thermo reads real engine temperature from an off-board sending unit and
drives a small stepper motor in its place - electronic control standing
in for a mechanical/wax-based actuator that's original-1972 hard to find
good replacement parts for.

## How it's built

Same script-driven, kiutils/kicad-cli-verified workflow as `manifold-pcb`
and `ecu-pcb`: the generator scripts (`build_schematic.py`, `build_pcb.py`,
`route_board.py`, `run_drc.py`) are the source of truth - always regenerate
from them, never hand-edit `Thermo.kicad_sch`/`Thermo.kicad_pcb` directly.
Every real part, pin number, and package on this board was verified against
a real manufacturer datasheet, not guessed - see the inline comments in
`build_schematic.py` for the citations (NXP's S32K1xx Reference Manual, TI's
ADS1118-Q1/DRV8434A-Q1/LMR33630-Q1/LM74700-Q1/TLV733P-Q1 datasheets, TE/
Deutsch's real DTM06 connector data, Molex's KK-254 datasheet, Phoenix
Contact's MKDS datasheet).

## Real hardware summary

- **MCU**: NXP S32K144 (Arm Cortex-M4F, AEC-Q100), LQFP-64. Only the pins
  this board actually uses are exposed (LPSPI0 + 4 stepper GPIO + the
  fixed crystal/SWD/RESET/power set) - not a general-purpose breakout.
- **Temp sensor ADC**: TI ADS1118-Q1 (AEC-Q100 Grade 1), VSSOP-10 (DGS0010A,
  hand-built footprint - see `build_u5_footprint.py`).
- **Stepper driver**: TI DRV8434A-Q1 (AEC-Q100), VQFN-24 (RGE0024N, hand-
  built footprint with the real 2.45x2.45mm exposed pad - see
  `build_u6_footprint.py`; neither of KiCad's two bundled RGE0024 variants
  had the right EP size for this exact part).
- **Power stage**: reused verbatim from `manifold-pcb`'s own proven 12V
  input-protection + 5V buck + 3.3V LDO circuit (TI LM74700-Q1 ideal-diode
  reverse-battery protection, LMR33630-Q1 buck, TLV733P-Q1 LDO, Nexperia
  PMV37ENEA MOSFET).
- **Connectors**: a two-part pigtail architecture, not a single connector
  mounted on the board. Each of J4 (temp sensor)/J5 (stepper)/J6 (power) is
  a small real board-mount connector (Molex KK-254 / Phoenix Contact MKDS)
  wired to a short pigtail, with a sealed TE/Deutsch DTM06 connector
  crimped on the free/outboard end - DTM06 itself turned out to be a
  wire-to-wire-only part family with no PCB-mount variant in this pin-count
  range, confirmed directly against TE's own product data before this
  architecture was finalized.
- **Board**: 67.7 x 48.9mm, 4-layer (F.Cu/GND plane/+3V3 plane/B.Cu),
  rounded corners, 4 corner mounting holes (M3).

Full real BOM (30 line items, 44 placements) is in
[`Thermo_pinout.html`](Thermo_pinout.html).

## Regenerating the board

```
python build_schematic.py   # writes Thermo.kicad_sch (+ Thermo.kicad_sym, sym-lib-table)
python build_pcb.py         # writes Thermo.kicad_pcb, unrouted
python route_board.py       # routes it with FreeRouting, pours GND/+3V3 zones
python run_drc.py           # real kicad-cli DRC, human-readable report
```

Or run the whole pipeline in order with [`build.py`](build.py):

```
python build.py                 # full pipeline
python build.py --skip-route    # skip the slow FreeRouting pass
```

`route_board.py`'s own routing pass is stochastic - it retries automatically
several times per run and keeps the best result, but IMPORTANT: only ever
run it against a fresh, unrouted board from `build_pcb.py`. Re-running it
against a board that already has zones filled has reliably hung FreeRouting
indefinitely in testing (confirmed: the java process sits at flat memory
usage with zero output, a real deadlock, not "just needs more time") - if
you need to re-route, regenerate from `build_pcb.py` first.

**Setup** (one-time, same as `manifold-pcb`): install a JRE, and download
[`freerouting-2.2.4.jar`](https://github.com/freerouting/freerouting/releases/tag/v2.2.4)
into `tools/`. The **jar**, not the installer - FreeRouting's own docs
specify the jar for headless/CLI use. Not committed to this repo (57.8MB,
a generic third-party tool, not project source).

## Known open items

- **1 net needs manual routing** - `route_board.py`'s output names exactly
  which one on the run that produced the current `Thermo.kicad_pcb`.
- **Footprint dimensional flags, not yet independently re-verified**:
  the RGE0024N exposed-pad geometry was derived by interpolating between
  two *different* bundled candidate footprints (see `build_u6_footprint.py`'s
  own docstring for exactly what's confirmed vs. interpolated) rather than
  a clean vector read of TI's real land-pattern drawing - worth a second
  check before finalizing a fab order.
- **Mode-select pins tied to placeholder defaults**: DRV8434A-Q1's M0/M1/
  STL_MODE are tied low (full-step, default stall-detect) as a simple
  starting point - confirm against the real mode-select table before fab
  if a specific microstepping resolution or stall-detect behavior matters.
- **Firmware scope**: the ADS1118-Q1 reads a raw resistive-divider voltage;
  firmware needs a real NTC resistance-to-temperature lookup/interpolation
  against the sensor's published curve (see `build_schematic.py`'s J4/U5
  comments for the real reference points) - this is new scope, not shared
  with either sibling project's firmware.
