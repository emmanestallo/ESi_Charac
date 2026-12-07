# cdl2arcs

`cdl2arcs.py` reads a transistor-level CDL (or Spectre) netlist and works out,
for every output pin:

- the **logic function** (combinational, or flip-flop / latch with clear and preset)
- the **timing arcs** (pin-to-pin delays with unateness and `when` conditions)
- the **timing constraints** (setup, hold, recovery, removal, min pulse width)

It writes these as a report, a JSON file, a SiliconSmart instance-file draft and
a Liberty skeleton (functions and arcs, no timing tables). Use the functions for
equivalence checking or Verilog/Liberty model review, and the arc list as the
starting point for characterization.

It works by switch-level simulation of the netlist: every transistor is an
on/off switch, and every input combination (and, for sequential cells, every
reachable internal state) is simulated with 0 / 1 / X values.

---

## Requirements

- Python 3.7 or newer (tested on 3.9)
- Standard library only. Nothing to install.
- The GUI (`cdl2arcs_gui.py`) also needs PyQt5: `pip install PyQt5`.

### One-step setup for other users

Anyone who has this folder can set the tool up with one command. It installs a
private Python with PyQt5 in their home folder. It needs no root access and
does not edit `.bashrc` / `.cshrc`. It works from any shell (bash, tcsh).

```bash
bash install.sh
```

Then start the tool with the launchers:

```bash
./run_gui.sh cell.cdl
```

```bash
./run_cli.sh cell.cdl -o out
```

The launchers run the multicore copy and clear the library paths that EDA
setups export, which is what causes the Qt "xcb" plugin error.

| Situation | Command |
|---|---|
| Normal: install in `~/.cdl2arcs` (about 2 GB) | `bash install.sh` |
| Small home quota: install on another disk | `bash install.sh --dir /scratch/$USER/cdl2arcs` |
| One install for the whole team, inside this folder | `bash install.sh --shared` (run once by someone who can write here; nobody else needs to install) |
| Behind a proxy | `export https_proxy=http://proxy:port` first |
| No access to GitHub | download the Miniforge installer elsewhere, then `bash install.sh --installer FILE` |
| Reinstall / check what it would do | `--force` / `--dry-run` |
| Remove | delete the install folder: `rm -rf ~/.cdl2arcs` |

The install downloads Miniforge from GitHub and the packages from
conda-forge, so the machine needs internet access (directly or through a
proxy). Running `install.sh` again when everything works does nothing.

---

## GUI

```bash
python3 cdl2arcs_gui.py                      # open a netlist from the window
python3 cdl2arcs_gui.py my_cell.cdl -t MYTOP -o results/
```

`cdl2arcs_gui.py` must sit next to `cdl2arcs.py`. All settings are made in the
window and passed straight to `cdl2arcs` when you press **Run analysis**
(Ctrl+R). No config file is read or written; the run writes the usual output
files to the output folder. Settings are kept per top cell while the window is
open, but not saved when you close it.

| Tab | What it does |
|---|---|
| **Pins** | Every pin of the top cell with the direction, type and value cdl2arcs will use, and where the direction came from (`PININFO`, `inferred`, `set` by you). Select one or many rows (Shift / Ctrl / Cmd click, or type in the filter box and press Enter to select all matches; `DIV<*>` and `TRIM[3:0]` patterns work). Then: **Direction** input / output / inout / power / ground / auto, **Role** data / clock / async / static / analog with a value, **Analyze** include or exclude outputs. Keys: `I` input, `O` output, `U` auto. Right-click for the same actions. |
| **Net Graph** | Fan-in cone of one output: every net from the output (right) back to the primary inputs (left). An edge A -> B means A drives a gate or channel of the stage that drives B. Click a net to see its driver stage (transistor list), fan-in, fan-out and the inputs that reach it: its fan-in turns blue and its path to the output yellow. Double-click a net to trace from there, **Back** returns. Depth limits how many stages are traced (cones over 1500 nets are limited automatically). Export to PNG or SVG. |
| **Report** | Live log of the run. After a run, the Net Graph shows each output's function, clocks and async pins, per mode. |
| **Options** | Transistor model regexes, resistor handling (`short_resistors`), analysis limits, `--merge-when`, net trace export on/off, and the list of mode sweeps. |

**Net traces.** Trace files are not written automatically. To get one text file
per output in `<output folder>/net_traces/` (plus `_index.txt` listing them),
either:

- switch on **Options → Export net traces after each run** (or start the GUI
  with `--traces`), so every successful run writes them, or
- press **Export traces** in the Net Graph tab, which writes them at any time,
  also without a run (they then have no analysis section).

Each file has:

- a summary: nets, stages, inputs with their roles and tie values, storage nets,
  feedback loops, undriven nets
- the analysis result for that output (function, ff / latch, clocks, async),
  per mode
- a table of every net in the cone with its depth, kind, driving stage and the
  nets that drive it
- the transistors of every stage, with gate and channel nets

The files list nets and stages only. They have no path drawings; use the Net
Graph tab to see how a signal travels.

Traces always cover the full cone, whatever depth limit is set in the graph view.

Values in the Role box: `0`, `1`, a bus code spread over the selected bus bits
(`8'h80`, `0x5`, `0b0101`), or a list (`1,2,4,8`) for a mode sweep: one run per
value, compared in `<cell>.modes.txt`. A sweep needs one pin or contiguous bits
of one bus selected.

Pins marked `P` / `G` in `*.PININFO` stay supplies; edit the netlist to change
them. The graph view: drag to pan, scroll wheel or pinch to zoom, trackpad
scroll pans, `F` fits, `Esc` clears the selection.

---

## Quick start

```bash
python3 cdl2arcs.py my_cell.cdl
```

This analyses the last top-level subcircuit in the file and writes results to
`./cdl2arcs_out/`. The report is also printed to the terminal.

Typical run with a top cell, a config file and an output folder:

```bash
python3 cdl2arcs.py CLKDIV_TOP.cdl -c cfg.json -t CLKDIV_TOP -o results/
```

### Command-line options

| Option | Meaning |
|---|---|
| `cdl` | Netlist file (CDL/SPICE or Spectre). Required. |
| `-c`, `--config FILE` | JSON config file (see below). Optional. |
| `-t`, `--top NAME` | Subcircuit to analyse. Default: `top` from the config, otherwise the last subcircuit that no other subcircuit instantiates. |
| `-o`, `--outdir DIR` | Output folder. Default: `cdl2arcs_out`. |
| `--merge-when` | Combinational arcs: write one arc per minimised condition (for example `when "A2 & !B"`) instead of one arc per full state of the other pins. Gives fewer arcs. |

---

## Output files

Written to the output folder:

| File | Contents |
|---|---|
| `report.txt` | Human-readable summary per output: function, clocks, async pins, arcs, constraints, warnings and notes. Read this first. |
| `<cell>.arcs.json` | Everything in machine-readable form: pins, per-output function, arcs, constraints, leakage states. |
| `<cell>.skeleton.lib` | Liberty skeleton: `pin` groups with `function`, `ff` / `latch` groups, `three_state`, and `timing()` groups with `related_pin`, `timing_type`, `timing_sense`, `when`. No delay tables. |
| `<cell>.inst` | SiliconSmart instance-file draft: pin list, `add_function` for combinational outputs, `add_flop` / `add_latch` lines for flip-flops and latches, and the arc list as comments. |

If the config uses `"values"` on any pin (several modes), each mode gets its own
folder `mode_<label>/`, and `<cell>.modes.txt` in the output folder compares
the modes and says per output whether they are identical or differ.

> **SiliconSmart syntax:** the `.inst` command templates (`pinlist`, `add_pin`,
> `add_function`) are at the top of the emitter section in `cdl2arcs.py`
> (`INST_PINLIST`, `INST_ADD_PIN`, `INST_ADD_FUNC`). Syntax differs between
> releases. Compare against a `.inst` that SiliconSmart `import` generated for
> one of your cells and adjust these three lines once.

---

## Reading the report

Example for a flip-flop with active-low clear:

```
OUTPUT Q   [SEQUENTIAL: flop]
  cone inputs : D, CK, RB
  clock       : CK (rising)
  async       : RB active-low -> clear (Q=0)
  ff          : next_state = D, clocked_on = CK, clear = !RB
  function    : Q = IQ   (IQ = !s1)
  arc      CK -> Q        rising_edge    non_unate
  arc      RB -> Q        clear          positive_unate
  con       D vs CK       setup_rising
  con       D vs CK       hold_rising
  con      RB vs CK       recovery_rising
  con      RB vs CK       removal_rising
  con      CK vs CK       min_pulse_width
  con      RB vs RB       min_pulse_width
```

- `IQ` is the stored state bit. `(IQ = !s1)` names the internal net (and
  polarity) that holds it, so you can find it in the netlist.
- In the Liberty file the state variables are named `IQ_<output>` /
  `IQN_<output>`. When two outputs come from the same flip-flop (Q and QN),
  there is one `ff` group and the second output uses it, for example
  `QN: function : "IQN_Q"`.
- In the `.inst` the state variables are plain identifiers, for example
  `IQ_Q_0` for output `Q<0>` or `Q[0]`. Pin names with square brackets are
  written in braces there, for example `add_pin {D[0]} default -input`.
- For combinational outputs the report shows the function and, per input, when
  the arc is positive or negative unate:

  ```
  OUTPUT Y
    function    : Y = (!A2 & !B) | (!A1 & !B)
        A1 -> Y: negative_unate  neg when A2 & !B
  ```

### Cell types it recognises

| Report label | Meaning |
|---|---|
| *(no label)* | Combinational. `function` is a Boolean expression of the inputs. |
| `three_state` line | Output floats (Z) under this condition. Adds `three_state_enable/disable` arcs. |
| `SEQUENTIAL: flop` | Edge-triggered: `next_state`, `clocked_on`, optional `clear` / `preset`. Output logic after the flop is included in `function` (for example `Q = EN & IQ`). |
| `SEQUENTIAL: latch` | Level-sensitive: `enable`, `data_in`. Also used for clock-gate cells (`GCK = CK & IQ`, `enable = !CK`) and for set/reset latches (only `clear` / `preset`, no enable). |
| `flop` / `latch` with the `IQ is a logic function of several storage nets` note | A flop or latch whose bit is stored in several redundant copies behind voting logic (for example three or five flops sharing D and CK into a majority gate) is reported as one `flop` / `latch`. The state bit `IQ` is then the voted net. Recognised by the multicore copy, which the launchers run. |
| `SEQUENTIAL: multistate` | Holds more state than one flop/latch bit (counters, dividers with hidden state). Timing arcs and constraints only, **no function**. Check the behaviour in simulation. |
| `SEQUENTIAL: unknown` | Holds state but no input was found that loads it. Usually a missing tie or tag. Check the `X example` line. |
| `dynamic storage` note | State held as charge with no feedback loop (C2MOS and similar). Correct logically, but depends on leakage and a minimum clock frequency. |

### Warnings and notes worth acting on

| Message | What to do |
|---|---|
| `WARN no *.PININFO: directions inferred` | Check the listed inputs and outputs. Override a wrong one with `"dir"` in the config. |
| `WARN ... ignored N non-MOS device line(s)` | Resistors, capacitors and diodes are skipped by default, so the two sides of a resistor are separate nets. If a resistor sits in a signal path (ESD series resistor in a pad input buffer), the signal is cut off and everything after it is X. Set `"short_resistors": true` (see [Resistors in signal paths](#resistors-in-signal-paths)). |
| `WARN master '...' not in netlist ... black box` | A subcircuit is missing from the file. Its outputs are X. Include it, or check `pmos_regex` / `nmos_regex` if it is actually a transistor model, or `resistor_regex` if it is a resistor model. |
| `INFO joined N resistor(s) as wires` / `WARN kept N resistor(s) open` | Shown with `short_resistors` on. Lists which resistors were joined, and which were left open and why. |
| `INFO <net>: named like a supply but switched ...` | A net such as `VDD_SW` is fed from a supply through a transistor, so it is analysed as a normal net. To force it to be a supply, list it under `power` / `ground`. |
| `INFO bidirectional pin(s) ...` | These pins are treated as inputs when the other outputs are analysed. |
| `WARN unknown MOS model` | The model name matched neither regex. Set `pmos_regex` / `nmos_regex`. |
| `N of M states evaluate to X` | Contention, floating nodes, or an analog/static pin with no value. The `X example` line shows one input vector and the X nets. |
| `NOTE clean when TM=0: Y = A & B` | A suggestion for an output with X states: tying that pin (or pair of pins) to that value leaves no unknown state, and this would be the function. Nothing is tied automatically. If the pin is a mode pin (test, power-down, bypass, trim), set it to `static` with that value and run again. If it is a real three-state enable or the X points to a circuit problem, leave it. Shown only for outputs without a feedback loop; single pins are tried first, pairs only when no single pin is enough. The same lines are in the `.inst` comments, in `tie_hints` in the JSON, and in the GUI details panel. |
| `> max_cone_inputs` / `> max_seq_inputs` | Too many inputs in this output's cone to simulate. Tag configuration buses and test pins as `static` with a value. |
| `exploration capped at N configurations` | Raise `max_seq_configs`, or tie more pins. |
| `... sensitized when IQ ...` | The arc only exists for one value of the internal state. Liberty `when` can only name pins, so this condition is reported as a note. |
| `IQ is a logic function of several storage nets (...)` | No single storage net holds the bit (redundant copies behind a voter), so `IQ` is a net of the logic that combines them. The model describes the voted bit and is exact in every explored state. Setup and hold are set by the copies that decide the vote, so check them in simulation. |
| `X also gates OUT directly` | Async pin X both presets/clears the state and gates the output after it, so it appears in `function` (e.g. `pwron & IQ`) and its arc is combinational. The `async` line shows the value it forces on the output; the `ff`/`latch` group shows what it forces on the stored bit. These can differ, which is expected here. |

---

## Config file

All keys are optional. Example (`cfg.json` in this folder):

```json
{
  "top": "CLKDIV_TOP",
  "power": ["VDD", "AVDD"], "ground": ["VSS", "AVSS"],
  "outputs": ["CLK_OUT", "LOCK*"],
  "pins": {
    "VBIAS*":    {"type": "analog", "value": 1},
    "VREF":      {"type": "analog", "value": 1},
    "DIV[3:0]":  {"type": "static", "values": [1, 2, 4, 8]},
    "TRIM<7:0>": {"type": "static", "value": "8'h80"},
    "TEST_EN":   {"type": "static", "value": 0},
    "BYPASS":    {"type": "static", "value": 0},
    "CLK_IN":    {"type": "clock",  "edge": "rising"},
    "RSTB":      {"type": "async",  "active": 0},
    "EN":        {"type": "data"}
  },
  "pmos_regex": "pch|pmos|pfet|^p", "nmos_regex": "nch|nmos|nfet|^n",
  "max_cone_inputs": 16, "max_seq_inputs": 10, "max_seq_configs": 50000
}
```

### Top-level keys

| Key | Default | Meaning |
|---|---|---|
| `top` | last uninstantiated subcircuit | Cell to analyse. `-t` on the command line wins. |
| `power`, `ground` | `*.PININFO` `:P` / `:G`, else names like `VDD*`, `AVDD*`, `VCC*`, `VPWR*`, `VPP*` / `VSS*`, `GND*`, `AGND*`, `DGND*`, `VGND*`, `VEE*`, `0`, and the bulk rails `VNW`, `VPB` / `VPW`, `VNB`, `VSUB`, `VBB` | Supply nets. A net that only matches by name but is switched from a real supply through a transistor (`VDD_SW` behind a sleep header) is kept as an ordinary net, so the switch shows up in the function. **Once you list `power`, only the listed names (plus PININFO `P`) count as power; the same for `ground`.** Name matching is then off, so list every supply. |
| `outputs` | all outputs | Only analyse these outputs. Patterns allowed (`LOCK*`). |
| `pins` | – | Per-pin settings, see below. |
| `pmos_regex`, `nmos_regex` | `pch\|pmos\|pfet\|^p`, `nch\|nmos\|nfet\|^n` | Regexes on the transistor model name (case-insensitive). PMOS is checked first. |
| `max_cone_inputs` | 16 | Max variable inputs per output for the truth table (cost is 2^N). |
| `max_seq_inputs` | 10 | Max variable inputs per output for sequential analysis. |
| `max_seq_configs` | 50000 | Max internal states explored per output. |
| `max_modes` | 64 | Max number of mode combinations from `"values"`. |
| `short_resistors` | `false` | Treat resistors as wires joining their two nets. See [Resistors in signal paths](#resistors-in-signal-paths). |
| `short_resistors_max_ohms` | none | With `short_resistors`: keep resistors above this value open. Number or SPICE value (`"10k"`). |
| `resistor_regex` | none | Regex (case-insensitive) on the master name of subcircuit instances that are resistors but are not defined in the netlist, for example PDK resistor models used as `XR0 a b rppoly_2t`. |

### Pin settings

Pin names in `pins` can be exact (`EN`), bus ranges (`DIV[3:0]` or `DIV<3:0>`),
or globs (`TRIM<*>`, `VBIAS*`). `[ ]` and `< >` are interchangeable: `A[2]` in
the config matches `A<2>` in the netlist. The first matching pattern wins.

| Setting | Meaning |
|---|---|
| `"type": "data"` | Normal logic input (the default). |
| `"type": "static"` + `"value"` | Held at a constant during analysis (configuration bits, test enables, trims). Removed from functions and arcs. |
| `"type": "analog"` + `"value"` | Bias or reference pin. Held at the given logic level so the switch-level simulation can run. Without a value it is X. |
| `"values": [...]` | Run once per value (one mode each) and compare the results. Several pins with `values` give every combination. |
| `"type": "clock"` + `"edge": "rising"/"falling"` | Force this pin to be the clock. Optional: clocks are detected automatically. |
| `"type": "async"` + `"active": 0/1` | Force this pin to be an async clear/preset with this active level. Optional: async pins are detected automatically. |
| `"dir": "input"/"output"/"inout"` | Override the pin direction from PININFO or inference. An `inout` pin (PININFO `B`) is an input for every other output (`Y = PAD`) and a driven net for its own function (`PAD = A`, three-state `!EN`). Inference never picks `inout`: set it here or in the GUI. |

`value` formats: `0`, `1`, integers, `"0b0101"`, `"0x5"`, Verilog-style
`"4'b0101"`, `"8'h80"`, `"4'd5"`. On a bus pattern the value is split into bits,
LSB = lowest index (`DIV[3:0]` = 4 gives `DIV<2>=1`, the others 0).

Tagging clocks and async pins is optional. Detected clocks and async pins
appear in the report, and a note says when a tag disagrees with what was detected.

### Resistors in signal paths

By default resistors are ignored, which leaves their two nets unconnected. That
breaks blocks with a resistor in the logic path, typically the ESD series
resistor between a pad pin and its input buffer. A typical symptom is an
output reported as `SEQUENTIAL: unknown` or with X states, with the pad pin
missing from `cone inputs`.

```json
{
  "short_resistors": true,
  "short_resistors_max_ohms": "10k",
  "resistor_regex": "^rppoly|^rnpoly"
}
```

With `short_resistors` on, each resistor joins its two nets into one, **except**:

- a resistor to a supply (pull-up / pull-down): kept open, otherwise the net
  would become a supply;
- a resistor between two pins of the analysed cell: kept open, so both pins stay;
- a resistor above `short_resistors_max_ohms`, when its value can be read.

Resistors whose value can't be read (model-based, sized by W/L) are joined.
Recognised resistors:

- CDL/SPICE lines starting with `R` (`R0 a b 1k`, `R0 a b r=1k`, `R0 a b $[rppoly]`)
- Spectre `resistor` instances (`R0 (a b) resistor r=100`)
- subcircuit instances whose master matches `resistor_regex` and isn't defined in the netlist

Values use SPICE suffixes: `k`, `meg`, `g`, and `m` = milli (so `1M` is 1 mΩ; write `1meg`).
The report lists how many resistors were joined and which were kept open, and why.

---

## Netlist support

**Formats**
- CDL / SPICE: `.SUBCKT` / `.ENDS`, `M` devices (`d g s b model`), `X`
  instances (with or without `/`), `+` continuation lines, `*.PININFO`
  including `*+` continuation lines, `.GLOBAL`. Parameters (`W=`, `L=`, `m=`)
  and Calibre `$` annotations are ignored.
- Spectre: `subckt` / `ends`, `inst (nets) master`, `\` line continuation,
  escaped bus names `\<3\>`, `simulator lang=` switches.
- Hierarchy is flattened. Internal nets are named with their instance path, for
  example `XF/s1`.

**Circuits that evaluate correctly:** static CMOS, transmission gates,
tristate/clocked inverters, C2MOS and other dynamic storage, master-slave flops,
latches, clock gates, set/reset latches, async clear/preset (including both on
the same flop), scan muxes, output gating after a flop.

**Limits**
- Ratioed logic, weak keepers that must lose a fight, sense amplifiers, analog
  and current-mode circuits evaluate to X. Tag those pins `analog`/`static`,
  or characterize those outputs with explicit vectors.
- Transistor sizes are ignored, so there are no drive strengths.
- Capacitors and diodes are ignored. Resistors are ignored unless
  `short_resistors` is on, and then they act as plain wires (no voltage drop).
- Net and pin names are case-sensitive.
- Cost grows as 2^(variable inputs) per output. Tie configuration and test pins
  as `static` to keep cones small.

---

## Suggested workflow

1. Run once with no config. Check `report.txt` for warnings, inferred pin
   directions and X states.
2. Write a config: list all supplies, tie analog/bias pins and configuration
   buses, and use `"values"` for the modes you want to compare.
3. Rerun. For each output check the function, clocks and async pins against
   the design intent or the Verilog model.
4. For verification, use the `function`, `ff` / `latch` and `three_state`
   entries from `<cell>.skeleton.lib`, or from `<cell>.arcs.json`.
5. For characterization, start from the arcs and constraints in `<cell>.inst`
   and the Liberty skeleton, and hold the `static` pins at the listed values.
6. Any output reported as `multistate` or `unknown`, or with X states, needs a
   manual look or explicit simulation vectors.
