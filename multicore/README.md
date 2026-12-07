# cdl2arcs — multicore build

Same tool as the scripts one folder up, with two additions described below
(a newer `.inst` writer and recognition of redundant storage), but a run
uses several CPU cores.
The folder is self-contained: `cdl2arcs_gui.py` here imports the
`cdl2arcs.py` next to it. Results (`.arcs.json`, `.inst`, `.skeleton.lib`,
net traces) are identical to a one-core run (`-j 1`).

The `.inst` writer in this copy is newer than the one in the scripts one
folder up: it also writes `add_flop` / `add_latch` lines, uses plain state
variable names such as `IQ_Q_0`, and writes square-bracket pin names in
braces.

The analysis in this copy also recognises redundant storage: a flop or
latch whose bit is held in several copies behind voting logic (for example
three or five flops into a majority gate) is reported as one flop / latch
with the voted net as `IQ`, where the scripts one folder up report
`multistate`. Apart from this and the `.inst` writer, the output files are
the same.

```bash
python multicore/cdl2arcs.py cell.cdl -c cfg.json -o out -j 8
python multicore/cdl2arcs_gui.py cell.cdl -j 8
```

`-j` / **Options → CPU cores**: number of cores. The default `0` means all
available cores; on LSF/SLURM it counts only the cores the job was given.
`1` runs everything in one process, like the original scripts.

## What runs in parallel

| Level | How |
|---|---|
| Sweep modes | each mode is a full run on its own core; reports print in mode order |
| Outputs | each output's cone is analysed on its own core |

With a sweep, cores are split: 16 cores and 4 modes = 4 modes at once,
4 cores each for their outputs.

Speedup is limited by the slowest output (usually the largest cone), and
small cells gain nothing. Measured on a 16-output test cell on 8 cores:
54 s → 14 s.

## Same results as one core

Only one thing links outputs: when Q and QN come from the same flop, the
second output prefers the state net the first one picked. Workers run
without that preference and record the nets where it could break a tie. If
those overlap a net chosen by an earlier output, that output is analysed
again, in order. The report shows this:

```
INFO analysed 3 outputs on 3 cores (1 re-run in order: LOCK)
```

## Notes

- Workers are forked processes (Linux, macOS). Where fork isn't available
  (Windows) the run falls back to one core and says so in the report.
- Each worker uses memory for its own simulation; memory use grows with `-j`.
- **Stop** in the GUI ends the run and all its workers (they share one process group).
- Ctrl-C, `kill` and `kill -9` of a command-line run end its workers too. A worker whose
  parent process is gone exits by itself within 2 seconds, so nothing keeps running
  after a killed run or a crashed GUI.
- Small GUI fixes in this copy: the Options page scrolls on short windows,
  Stop is reported as "stopped" instead of "failed", and program output
  starts on its own line under the `$ cdl2arcs …` line in the Report tab.
