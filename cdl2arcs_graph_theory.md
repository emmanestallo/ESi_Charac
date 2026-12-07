# How cdl2arcs works: a graph-theory walkthrough

This document explains, step by step and in graph terms, how `cdl2arcs.py` turns a
transistor netlist into **pin-to-pin functionality** (logic function, timing arcs,
constraints), and how `cdl2arcs_gui.py` builds the **net traces** written to
`net_traces/`.

Every example in this document comes from running the real tool on two small cells
(netlists in [Appendix A](#appendix-a-example-netlists)). The outputs quoted are the
tool's own output, not hand-written.

| Example | Cell | What it shows |
|---|---|---|
| **EX1** | Two NAND2 gates in series: `n1 = !(A & B)`, `Y = !(n1 & C)` | Combinational path: stages, truth table, Boolean minimisation, unateness, `when` conditions |
| **EX2** | Transmission-gate D latch, transparent while `EN = 1`, active-low clear `RB` | Sequential path: feedback loops, state exploration, clock / async / latch detection, constraints |

> **Figures.** Schematics, cubes and layouts are SVG images in the folder
> `cdl2arcs_graph_theory_figs/`; keep it next to this file. Graph diagrams use Mermaid
> (rendered by GitHub, GitLab, Obsidian, Typora, and VS Code with a Mermaid extension).
>
> Schematic conventions: a PMOS has a bubble on its gate; wires are channel
> (source/drain) connections; gate inputs are shown as net labels. In the switch-state
> figures, green = transistor ON, grey = OFF, dashed orange = MAYBE (gate is X). Node
> values: red = 1, blue = 0, purple = X.

---

## Contents

**Part I: pin-to-pin functionality**

1. [The whole pipeline in one picture](#1-the-whole-pipeline-in-one-picture)
2. [Graph 1: the hierarchy tree (flattening)](#2-graph-1-the-hierarchy-tree-flattening)
3. [Graph 2: the switch graph (transistors as labelled edges)](#3-graph-2-the-switch-graph-transistors-as-labelled-edges)
4. [Resistors: graph contraction with union-find](#4-resistors-graph-contraction-with-union-find)
5. [Pin directions: a reachability test](#5-pin-directions-a-reachability-test)
6. [Graph 3: channel-connected blocks (connected components after a vertex cut)](#6-graph-3-channel-connected-blocks)
7. [Graph 4: the stage graph and its strongly connected components](#7-graph-4-the-stage-graph-and-its-sccs)
8. [The fan-in cone: reverse reachability](#8-the-fan-in-cone-reverse-reachability)
9. [Switch-level evaluation: three-valued reachability inside a stage](#9-switch-level-evaluation-three-valued-reachability)
10. [Settling the whole cone: topological order and fixed points](#10-settling-the-whole-cone-topological-order-and-fixed-points)
11. [Graph 5: the Boolean hypercube (truth table and minimisation)](#11-graph-5-the-boolean-hypercube)
12. [Timing arcs as hypercube edges (Boolean difference, unateness, `when`)](#12-timing-arcs-as-hypercube-edges)
13. [Tristate outputs](#13-tristate-outputs)
14. [Combinational or sequential? The decision](#14-combinational-or-sequential-the-decision)
15. [Graph 6: the configuration graph (sequential exploration)](#15-graph-6-the-configuration-graph)
16. [Async pins, clocks, latch vs flop: reading edges of the configuration graph](#16-reading-the-configuration-graph-async-clock-latch-or-flop)
17. [Finding the state bit: a homomorphism onto a 2-state machine](#17-finding-the-state-bit)
18. [Sequential arcs and constraints](#18-sequential-arcs-and-constraints)
19. [Outputs sharing one state element, and mode sweeps](#19-shared-state-elements-and-mode-sweeps)

**Part II: net traces**

20. [Graph 7: the net graph (from stages to nets)](#20-graph-7-the-net-graph)
21. [Building the cone: breadth-first search from the output](#21-building-the-cone-bfs-from-the-output)
22. [Classifying nets](#22-classifying-nets)
23. [Trace section by section](#23-the-trace-file-section-by-section)
24. [The tree view: depth-first search, back edges and reconvergence](#24-the-tree-view-dfs-back-edges-and-reconvergence)
25. [The on-screen Net Graph: layered drawing](#25-the-on-screen-net-graph-layered-drawing)
26. [Coupling edges](#26-coupling-edges)
27. [How the trace files are written](#27-how-the-trace-files-are-written)

[Appendix A: example netlists](#appendix-a-example-netlists) ·
[Appendix B: full EX2 trace](#appendix-b-full-ex2-net-trace) ·
[Appendix C: algorithm summary and cost](#appendix-c-algorithm-summary-and-cost) ·
[Appendix D: where each step lives in the code](#appendix-d-where-each-step-lives-in-the-code)

---

# Part I: pin-to-pin functionality

## 1. The whole pipeline in one picture

```mermaid
flowchart LR
    subgraph STRUCT["1. Structure (once per cell)"]
        direction TB
        A["CDL / Spectre netlist"] --> B["Parse: subcircuits,<br/>devices, PININFO"]
        B --> C["Flatten hierarchy<br/>(DFS on the instance tree)"]
        C --> D["Switch graph<br/>nets = vertices,<br/>transistors = labelled edges"]
        D --> E["Optional: contract resistors<br/>(union-find)"]
        E --> F["Pin directions<br/>(reachability to a supply)"]
        F --> G["Channel-connected blocks<br/>(components after cutting<br/>supplies + inputs)"]
        G --> H["Stage graph + Tarjan SCC<br/>(feedback loops = storage)"]
    end
    subgraph BEHAV["2. Behaviour (per output)"]
        direction TB
        I["Fan-in cone<br/>(reverse reachability)"] --> J["Truth table by switch-level<br/>simulation (3-valued)"]
        J --> K{"Any input vector<br/>leaves the output X?"}
        K -- "no" --> L["Combinational:<br/>Quine-McCluskey,<br/>Boolean difference = arcs"]
        K -- "yes" --> M["Sequential:<br/>BFS over the<br/>configuration graph"]
        M --> N["Async / clock /<br/>latch-vs-flop"]
        N --> O["State bit search"]
        O --> P["ff / latch group, arcs,<br/>constraints"]
        L --> Q["report.txt, arcs.json,<br/>.inst, skeleton.lib"]
        P --> Q
    end
    STRUCT ==> BEHAV
```

Seven different graphs appear along the way. Keeping them apart is the key to the
whole method:

| # | Graph | Vertices | Edges | Used for |
|---|---|---|---|---|
| 1 | Hierarchy tree | subcircuit instances | "instantiates" | flattening, net naming |
| 2 | Switch graph | nets | transistors (source–drain), labelled with gate net and type | everything electrical |
| 3 | Channel-connected blocks | — (a partition of graph 2) | — | grouping transistors into logic stages |
| 4 | Stage graph | stages (CCBs) | "stage A's output drives a gate of stage B" | evaluation order, feedback detection |
| 5 | Boolean hypercube | input vectors | vectors differing in one bit | function minimisation, unateness, arcs |
| 6 | Configuration graph | (input vector, internal state) | one input toggles | sequential behaviour |
| 7 | Net graph | nets on stage boundaries | "net p drives the stage that drives net n" | net traces, GUI Net Graph |

---

## 2. Graph 1: the hierarchy tree (flattening)

`parse_cdl` reads every `.SUBCKT` into a record holding its pins, its `M` devices,
its `X` instances, its resistors and its `*.PININFO`. The `X` lines make a **tree**
(technically a DAG, since one master is reused by several instances; flattening
unrolls it into a tree).

For EX1:

```mermaid
flowchart TD
    EX1["EX1 (top)<br/>pins A B C Y VDD VSS"] -->|"XU1: A B n1 VDD VSS"| U1["NAND2 instance XU1"]
    EX1 -->|"XU2: n1 C Y VDD VSS"| U2["NAND2 instance XU2"]
    U1 --> T1["MP0 MP1 MN0 MN1"]
    U2 --> T2["MP0 MP1 MN0 MN1"]
```

`flatten` does a **depth-first traversal** of this tree. At each instance it builds a
net map from the child's port names to the parent's nets. A net name `n` inside an
instance is renamed by this rule:

```
m(n) = netmap[n]          if n is a port of the child  (connect to parent net)
     = n                  if n is global or a supply    (one net everywhere)
     = prefix + n         otherwise                      (private net: "XU1/x1")
```

Each MOS device becomes a 4-tuple `(type, gate, drain, source)`. Bulk is dropped and so
are `W`, `L`, `m`. The type comes from the model name (`pmos_regex` checked first, then
`nmos_regex`).

Result for EX1 (from the tool):

```
('p', 'A',  'n1',     'VDD')       ← XU1/MP0
('p', 'B',  'n1',     'VDD')       ← XU1/MP1
('n', 'A',  'n1',     'XU1/x1')    ← XU1/MN0
('n', 'B',  'XU1/x1', 'VSS')       ← XU1/MN1
('p', 'n1', 'Y',      'VDD')       ← XU2/MP0
('p', 'C',  'Y',      'VDD')       ← XU2/MP1
('n', 'n1', 'Y',      'XU2/x1')    ← XU2/MN0
('n', 'C',  'XU2/x1', 'VSS')       ← XU2/MN1
```

The NAND2's private stack node `x1` became two different nets, `XU1/x1` and `XU2/x1`.
The port `Y` of `XU1` became the parent net `n1`.

---

## 3. Graph 2: the switch graph (transistors as labelled edges)

This is the central object. Define

- **vertices** = nets,
- **edges** = transistors. Each transistor is an *undirected* edge between its two
  channel terminals (drain and source are interchangeable for a switch), **labelled**
  with its type (`n` / `p`) and its gate net.

The gate is **not** an endpoint of the edge. It is a label that controls whether the
edge conducts. It is a **multigraph**: two transistors can join the same pair of nets.
A transmission gate is exactly that, two parallel edges with complementary gate labels:

![NMOS, PMOS and transmission gate drawn as switch-graph edges](cdl2arcs_graph_theory_figs/switch_edges.svg)

### EX1 switch graph

The flattened EX1 schematic:

![EX1 transistor-level schematic](cdl2arcs_graph_theory_figs/ex1_schematic.svg)

The same circuit as a switch graph:

```mermaid
flowchart LR
    VDD(("VDD"))
    VSS(("VSS"))
    n1(("n1"))
    x1a(("XU1/x1"))
    Y(("Y"))
    x1b(("XU2/x1"))
    VDD ---|"p : A"| n1
    VDD ---|"p : B"| n1
    n1 ---|"n : A"| x1a
    x1a ---|"n : B"| VSS
    VDD ---|"p : n1"| Y
    VDD ---|"p : C"| Y
    Y ---|"n : n1"| x1b
    x1b ---|"n : C"| VSS
```

Notice that `A`, `B`, `C` are **not vertices with edges** here: they only appear as
labels. `n1` appears both as a vertex (it is a channel terminal of the first NAND) and
as a label (it gates the second NAND). That double role is exactly what makes `n1` a
link between two stages (section 7).

---

## 4. Resistors: graph contraction with union-find

By default resistors are skipped, so a resistor's two nets stay separate vertices.
With `"short_resistors": true` each resistor is an **edge contraction**: its two
end-nets are merged into one vertex.

The merge uses a **union-find** (disjoint-set) structure with path halving
([cdl2arcs.py:319](cdl2arcs.py:319)). An edge is *not* contracted when:

| Case | Why it stays open |
|---|---|
| one end is a supply or global | contracting would turn a signal net into VDD/VSS (a pull-up is not a wire) |
| both ends are top-cell pins | both pins must survive as separate vertices |
| value > `short_resistors_max_ohms` | the user asked for it |

When two sets merge, the surviving name is the top-level pin if there is one,
otherwise the less hierarchical name (fewer `/`, then shorter). After all unions,
every transistor endpoint and gate label is rewritten to `find(net)`.

![Resistor contraction before and after](cdl2arcs_graph_theory_figs/resistor_contract.svg)

---

## 5. Pin directions: a reachability test

With `*.PININFO` the direction is read directly. Without it, `drives(pin)`
([cdl2arcs.py:1425](cdl2arcs.py:1425)) runs a **depth-first search in the switch graph**
starting at the pin, with a restricted vertex set:

- it may **pass through** a net only if that net is *not* a pin and drives *no* gate
  (a mid-stack node like `XU1/x1`: it exists only between series transistors);
- it **stops** at nets that drive a gate (logic nodes, storage nodes) or are other pins;
- if it **reaches a supply**, the pin is an output.

![Pin direction inference on EX1 Y and EX2 D](cdl2arcs_graph_theory_figs/direction.svg)

In graph words: a pin is an output iff there is a path from the pin to a supply
whose internal vertices are all "unobservable" stack nodes. That is the shape of a
pull-up or pull-down network. A pin that only touches gates, or only enters through a
pass gate into a logic node, is an input.

---

## 6. Graph 3: channel-connected blocks

A **channel-connected block (CCB)**, also called a *stage* below, is a set of nets that
can exchange charge through transistor channels, plus the transistors between them.
Formally ([cdl2arcs.py:373](cdl2arcs.py:373)):

1. Let `K` = supplies ∪ primary inputs. These are the **cut vertices**: their value is
   imposed from outside, so current through them does not tie two stages together.
2. Delete `K` from the switch graph.
3. The **connected components** of what remains are the CCBs.
4. Each transistor goes to the component containing its non-`K` terminal(s). A
   transistor with *both* ends in `K` is dropped (it cannot change any internal net).

For each CCB the code records:

| Field | Meaning |
|---|---|
| `internal` | its nets (the ones it computes) |
| `sources` | the `K` nets it touches through channels (VDD, VSS, and inputs entering through pass gates) |
| `gate_in` | gate labels of its transistors that are *not* its own internal nets |
| `selfloop` | true if some transistor is gated by one of the block's own internal nets |

The components are found with union-find: for every transistor whose two ends are both
outside `K`, `union(a, b)`.

### EX1: two stages

![EX1 schematic with the two stages shaded](cdl2arcs_graph_theory_figs/ex1_stages.svg)

As a graph:

```mermaid
flowchart LR
    subgraph S0["S0 : internal n1, XU1/x1 ; gate_in A, B"]
        n1(("n1")) ---|"n : A"| x1a(("XU1/x1"))
    end
    subgraph S1["S1 : internal Y, XU2/x1 ; gate_in C, n1"]
        Y(("Y")) ---|"n : n1"| x1b(("XU2/x1"))
    end
    VDD1(("VDD")) -.-|"p : A, p : B"| n1
    x1a -.-|"n : B"| VSS1(("VSS"))
    VDD2(("VDD")) -.-|"p : n1, p : C"| Y
    x1b -.-|"n : C"| VSS2(("VSS"))
```

Dotted edges go to cut vertices. They belong to the block but do not join blocks, because VDD and VSS are cut.

### EX2: four stages, and a surprise

The latch at gate level (see [Appendix A](#appendix-a-example-netlists) for the netlist):

![EX2 gate-level schematic](cdl2arcs_graph_theory_figs/ex2_gate.svg)

The tool's partition:

```
S0: internal=['enb']        sources=['VDD','VSS']        gate_in=['EN']
S1: internal=['fb','m']     sources=['D','VDD','VSS']    gate_in=['EN','enb','qn']
S2: internal=['qn','x1']    sources=['VDD','VSS']        gate_in=['RB','m']
S3: internal=['Q']          sources=['VDD','VSS']        gate_in=['qn']
```

The same partition on the transistor-level schematic:

![EX2 transistor-level schematic coloured by stage](cdl2arcs_graph_theory_figs/ex2_stages.svg)

The surprise is `S1`: the feedback inverter (`fb = !qn`) and *both* transmission gates
end up in **one** block, because TG2 is a channel path between `fb` and `m`. The CCB
does not care that we "drew" an inverter: whatever is channel-connected is evaluated
together. `D` is a *source* of S1, not a member, because it is a primary input (a cut
vertex): its value is injected into the block like a supply.

---

## 7. Graph 4: the stage graph and its SCCs

### Definition

The **stage graph** `H` is a directed graph:

- vertices = CCBs,
- an edge `Ci → Cj` whenever a net internal to `Ci` is a gate label in `Cj` (`i ≠ j`).

So an edge means "the output of stage `i` controls switches in stage `j`". Channel
connections never create edges here (they were already absorbed into the blocks).

```mermaid
flowchart LR
    subgraph EX1["EX1 stage graph (a DAG)"]
        A0["S0 : n1"] -->|"n1"| A1["S1 : Y"]
    end
    subgraph EX2["EX2 stage graph (has a cycle)"]
        B0["S0 : enb"] -->|"enb"| B1["S1 : m, fb"]
        B1 -->|"m"| B2["S2 : qn, x1"]
        B2 -->|"qn"| B1
        B2 -->|"qn"| B3["S3 : Q"]
    end
```

Tool output for EX2: `STAGE EDGES {0: [1], 1: [2], 2: [1, 3], 3: []}`.

### Feedback = strongly connected components

A set of stages that can influence each other in a cycle can hold a value: that is
memory. In graph terms these are the **strongly connected components (SCCs)** of `H`
with more than one vertex, or a single vertex with a self-loop (a keeper whose output
gates its own block).

The tool uses an **iterative Tarjan algorithm** ([cdl2arcs.py:415](cdl2arcs.py:415)).
Tarjan does one DFS, gives each vertex a discovery `index` and a `low` link (the
smallest index reachable through the DFS subtree plus one back edge), and emits a
component whenever `low[v] == index[v]`.

Tarjan on the EX2 stage graph, starting at S0:

| Step | Action | Stack | index / low |
|---|---|---|---|
| 1 | visit S0 | S0 | S0: 0/0 |
| 2 | S0→S1, visit S1 | S0 S1 | S1: 1/1 |
| 3 | S1→S2, visit S2 | S0 S1 S2 | S2: 2/2 |
| 4 | S2→S1: S1 is on the stack (back edge) | | S2.low = min(2, 1) = **1** |
| 5 | S2→S3, visit S3; no successors; low = index → pop **{S3}** | S0 S1 S2 | S3: 3/3 |
| 6 | return to S2; low(S2)=1 ≠ 2, keep | | |
| 7 | return to S1; low(S1)=min(1,1)=1 = index → pop **{S2, S1}** | S0 | |
| 8 | return to S0; low = index → pop **{S0}** | | |

Tarjan emits SCCs in *reverse* topological order; the tool reverses the list. Tool
output: `SCCS (topological) [[0], [2, 1], [3]]`.

### The condensation DAG

Collapsing every SCC to one vertex gives the **condensation**, which is always a DAG.
This is the evaluation schedule used in section 10:

```mermaid
flowchart LR
    G0["group 0<br/>{S0}<br/>plain"] --> G1["group 1<br/>{S1, S2}<br/>FEEDBACK"]
    G1 --> G2["group 2<br/>{S3}<br/>plain"]
    style G1 fill:#ffe9c7,stroke:#d08000
```

The report line `cell EX2: 14 transistors, 4 CCBs, 1 feedback loop(s)` counts these
feedback groups.

---

## 8. The fan-in cone: reverse reachability

For each output the tool only simulates the stages that can affect it. Starting from
the CCB that contains the output net, it does a DFS **against** the stage-graph edges
([cdl2arcs.py:1506](cdl2arcs.py:1506)):

```
stack = [CCB(out)]
for each CCB c popped:
    for each net n in c.gate_in ∪ c.sources:
        if n is a supply: skip
        if n is a primary input: add to cone inputs      (a leaf)
        elif n is internal to some CCB: push that CCB    (keep going upstream)
```

The cone is the set of stages that have a directed path *to* the output's stage in
`H`, i.e. the **ancestors** of the output stage. The leaves found on the way are the
`cone inputs`.

```mermaid
flowchart RL
    Q["S3 : Q"] -.->|"gate qn"| S2["S2 : qn"]
    S2 -.->|"gate m"| S1["S1 : m, fb"]
    S2 -.->|"gate RB"| RB(["RB (input)"])
    S1 -.->|"gate qn (already seen)"| S2
    S1 -.->|"gate enb"| S0["S0 : enb"]
    S1 -.->|"source D"| D(["D (input)"])
    S1 -.->|"gate EN"| EN(["EN (input)"])
    S0 -.->|"gate EN"| EN
```

Then:

- **variables** = cone inputs that are not tied (`static` / `analog` pins are held at
  their value and removed from the function);
- **groups** = the condensation groups that intersect the cone, kept in topological
  order;
- **structural loop** = at least one cone group is a feedback group.

---

## 9. Switch-level evaluation: three-valued reachability

Simulation works one stage at a time. Values are `0`, `1` and `X` (unknown).

### Step 1: classify every edge of the block

For each transistor, look at its gate value:

| Gate value | NMOS edge | PMOS edge |
|---|---|---|
| 1 | **ON** | OFF |
| 0 | OFF | **ON** |
| X | MAYBE | MAYBE |

### Step 2: four reachability sets

Each source net of the block (VDD, VSS, input pins entering through pass gates) is a
seed with its value. Then four graph searches run over the block
([cdl2arcs.py:455](cdl2arcs.py:455)):

| Set | Seeds | Edges allowed | Meaning |
|---|---|---|---|
| `d1` | sources at 1 | ON | **definitely** connected to a 1 |
| `d0` | sources at 0 | ON | **definitely** connected to a 0 |
| `p1` | sources at 1 or X | ON or MAYBE | **possibly** connected to a 1 |
| `p0` | sources at 0 or X | ON or MAYBE | **possibly** connected to a 0 |

A search never continues **through** a source: VDD connected to `D` connected to `m`
does not count as a VDD path to `m`, because `D` is driven from outside and holds its
own value.

### Step 3: the value rule

Checked in this order, for every internal net, with `old` = its previous value:

```mermaid
flowchart TD
    S["internal net n"] --> F{"in p0 or p1?"}
    F -- "neither" --> KEEP["floating: keeps old value<br/>(charge retention)"]
    F -- "yes" --> R1{"in d1 and not in p0?"}
    R1 -- yes --> ONE["1"]
    R1 -- no --> R0{"in d0 and not in p1?"}
    R0 -- yes --> ZERO["0"]
    R0 -- no --> H1{"not in p0 and old = 1?"}
    H1 -- yes --> ONE2["1 (only maybe-connected to 1, already 1)"]
    H1 -- no --> H0{"not in p1 and old = 0?"}
    H0 -- yes --> ZERO2["0"]
    H0 -- no --> XX["X (contention or unknown)"]
```

Two things fall out of this rule for free:

- **Contention** (`n` reachable from both 1 and 0) gives X. Ratioed logic and keepers
  that must lose a fight therefore come out as X, as the README warns.
- **Floating nodes keep their charge.** That is how dynamic storage (C2MOS) and
  tristate outputs are modelled with no special case.

### Worked example: EX1 stage S0 (`n1 = !(A & B)`)

![Switch states of the NAND2 stage for four gate-value cases](cdl2arcs_graph_theory_figs/eval_nand.svg)

**Vector A=1, B=1** (panel 1): `d0 = {XU1/x1, n1}` (VSS reaches both over ON edges), `p1 = ∅` → `n1 = 0`, `XU1/x1 = 0`.

**Vector A=X, B=0** (panel 2): the NMOS `B` edge is OFF, so nothing connects `n1` to VSS even
possibly. PMOS `B` is ON: `n1 ∈ d1`, `n1 ∉ p0` → `n1 = 1`. The unknown `A` does not
matter. Tool: `A=X B=0 C=1 -> n1=1 Y=0`. The stack node `XU1/x1` is only maybe-connected
to `n1` and has no path to VSS, so it stays X.

**Vector A=X, B=1** (panel 3): PMOS `A` is MAYBE, NMOS `A` is MAYBE, NMOS `B` is ON. `n1` is in
both `p1` and `p0` and in neither `d` set → `X`. Tool: `A=X B=1 C=1 -> n1=X Y=X`.

**A floating node** (panel 4). Vector A=1, B=1, C=0 in stage S1: `n1 = 0` and `C = 0` turn both
NMOS off, so `XU2/x1` is in no reach set. Starting from all-X it keeps X. That is the
`X` in this row of the tool's dump; it is harmless because `Y` does not depend on it:

```
idx  A B C  ->  n1  XU1/x1  Y  XU2/x1
 3   1 1 0  ->  0   0       1  X        ← XU2/x1 floats
```

---

## 10. Settling the whole cone: topological order and fixed points

`settle(env, groups)` ([cdl2arcs.py:556](cdl2arcs.py:556)) walks the condensation DAG in
topological order.

**Plain group (one stage, no loop):** evaluate once. One pass is enough because all its
gate inputs come from groups that are earlier in topological order (already final),
and the reachability inside the block is computed globally in one go.

**Feedback group:** values go round the loop, so a single pass is not enough.

```mermaid
flowchart TD
    A["feedback group"] --> B{"fresh start?"}
    B -- yes --> C["set all its internal nets to X"]
    B -- no --> D
    C --> D["relax: re-evaluate every stage of the group<br/>until nothing changes<br/>(at most 8 x size + 16 rounds)"]
    D --> E{"converged?"}
    E -- "no (oscillates, e.g. a ring)" --> F["all nets X"]
    E -- yes --> G{"some feedback net still X?"}
    G -- no --> H["done"]
    G -- yes --> I["try every 0/1 assignment of the X feedback nets<br/>(up to 2^10), relax each"]
    I --> J{"how many self-consistent,<br/>fully known solutions?"}
    J -- "exactly one" --> K["adopt it<br/>(tie cell, loop forced by its inputs)"]
    J -- "two or more" --> L["genuine memory: stays X"]
    J -- none --> L
```

The **feedback nets** are the nets of the group that drive gates inside the same group
(`m` and `qn` in EX2). Relaxation is a **fixed-point iteration**; the assignment search
checks whether the loop has a *unique* fixed point.

### EX2 example

Inputs `D=0, EN=0, RB=1` from all-X: TG1 off, TG2 on, NAND input `RB=1`, so the loop
is `m → qn = !m → fb = !qn → m`. Trying both assignments:

![EX2 hold loop: two consistent solutions with RB=1, one with RB=0](cdl2arcs_graph_theory_figs/latch_loop.svg)

| guess `m` | `qn` | `fb` | back to `m` (via TG2) | consistent? |
|---|---|---|---|---|
| 0 | 1 | 0 | 0 | yes |
| 1 | 0 | 1 | 1 | yes |

Two stable states → memory → `Q = X`. Tool row: `4 [0,0,1] -> m=X fb=X qn=X Q=X`.

Inputs `D=0, EN=0, RB=0`: `RB=0` forces `qn=1` whatever `m` is, so `fb=0`, `m=0`.
Only one solution → `Q = 0`. Tool row: `0 [0,0,0] -> m=0 fb=0 qn=1 Q=0`.

That distinction is exactly what tells the tool, later, that `RB` is a clear.

---

## 11. Graph 5: the Boolean hypercube

### The truth table

For `k` variable inputs, the tool settles the cone for all `2^k` vectors, each from a
fresh all-X state ([cdl2arcs.py:1565](cdl2arcs.py:1565)). Bit `i` of the vector index is
input `i` in pin order. EX1 (A = bit 0, B = bit 1, C = bit 2):

| idx | A | B | C | n1 | **Y** |
|---|---|---|---|---|---|
| 0 | 0 | 0 | 0 | 1 | **1** |
| 1 | 1 | 0 | 0 | 1 | **1** |
| 2 | 0 | 1 | 0 | 1 | **1** |
| 3 | 1 | 1 | 0 | 0 | **1** |
| 4 | 0 | 0 | 1 | 1 | **0** |
| 5 | 1 | 0 | 1 | 1 | **0** |
| 6 | 0 | 1 | 1 | 1 | **0** |
| 7 | 1 | 1 | 1 | 0 | **1** |

### The hypercube Qₖ

The `2^k` vectors are the vertices of the **k-dimensional hypercube** `Qₖ`. Two
vertices are joined when they differ in exactly one bit. Every edge points along one
input's "dimension".

`Q₃` for EX1 (filled vertex = `Y = 1`):

![Input hypercube of EX1](cdl2arcs_graph_theory_figs/cube_values.svg)

### Quine–McCluskey = finding maximal subcubes

A product term (cube) like `!C` is a **subcube** of `Qₖ`: the set of vertices where
`C=0`, here the whole bottom face. The minimisation `qm()`
([cdl2arcs.py:578](cdl2arcs.py:578)) works purely on this geometry:

1. Start with each 1-vertex as a 0-dimensional cube `(value, mask=0)`.
2. **Merge** two cubes with the same mask that differ in exactly one more bit → a cube
   one dimension larger (two adjacent edges become a face, etc.).
3. Repeat. Cubes that never merge further are **prime implicants** (maximal subcubes
   inside the on-set ∪ don't-care set).
4. Choose **essential primes** (the only prime covering some 1-vertex), then cover the
   rest greedily: largest coverage first, ties broken by larger cubes.

For EX1:

| Step | Cubes | Free inputs |
|---|---|---|
| 1. points (the five 1-vertices) | `000`, `100`, `010`, `110`, `111` | — |
| 2. merge pairs that differ in one bit | `000–100`, `010–110` | A |
| | `000–010`, `100–110` | B |
| | `110–111` | C |
| 3. merge edges into faces | `{000, 100, 010, 110}` → **`!C`** (prime) | A, B |
| | `110–111` cannot grow: the edges it would pair with, `010–011` and `100–101`, contain 0-vertices → **`A & B`** (prime) | C |

![Prime implicants as subcubes](cdl2arcs_graph_theory_figs/cube_primes.svg)

Result: `Y = !C | (A & B)`, exactly what the tool reports.

Don't-care vertices (used for tristate states, section 13, and for unseen states in the
sequential tables) are allowed inside cubes but never need covering.

---

## 12. Timing arcs as hypercube edges

### The Boolean difference

An arc `A → Y` exists in a state of the other pins when toggling `A` toggles `Y`. On the
hypercube that is an **edge along dimension A whose two ends have different Y values**.
This is the **Boolean difference** `∂Y/∂A = Y(A=0) ⊕ Y(A=1)`.

For every input `a`, the tool walks all `2^(k-1)` edges of dimension `a`
([cdl2arcs.py:1627](cdl2arcs.py:1627)) and classifies each one:

| `Y(a=0)` | `Y(a=1)` | Edge type | Collected into |
|---|---|---|---|
| 0 | 1 | rising with `a` | **positive_unate** states |
| 1 | 0 | falling with `a` | **negative_unate** states |
| equal | equal | no arc here | — |
| X or Z at either end | | undetermined | counted in a note |

If an input has both kinds of edges it is **non_unate** (an XOR input, a mux select).
The "state" of an edge is the value of the *other* inputs, which becomes the Liberty
`when` condition.

![Boolean difference along A and along C on the EX1 cube](cdl2arcs_graph_theory_figs/cube_diff.svg)

### EX1, dimension A (left–right edges)

| Edge | Other pins (B, C) | Y(A=0) → Y(A=1) | Result |
|---|---|---|---|
| `000 — 100` | B=0, C=0 | 1 → 1 | no arc |
| `010 — 110` | B=1, C=0 | 1 → 1 | no arc |
| `001 — 101` | B=0, C=1 | 0 → 0 | no arc |
| `011 — 111` | B=1, C=1 | 0 → 1 | **positive** (the only sensitising edge) |

→ `A -> Y: positive_unate when B & C`.

### EX1, dimension C (vertical edges)

| Edge | Other pins (A, B) | Y(C=0) → Y(C=1) | Result |
|---|---|---|---|
| `000 — 001` | A=0, B=0 | 1 → 0 | **negative** |
| `100 — 101` | A=1, B=0 | 1 → 0 | **negative** |
| `010 — 011` | A=0, B=1 | 1 → 0 | **negative** |
| `110 — 111` | A=1, B=1 | 1 → 1 | no arc (A & B holds Y at 1) |

→ `C -> Y: negative_unate`, sensitised in 3 states.

### From edges to arcs

By default the tool writes **one arc per sensitising state** (one per edge), with the
full state of the other pins as `when`. With `--merge-when` it first minimises the set
of sensitising states with Quine–McCluskey and writes one arc per cube. For `C`:

| Mode | Arcs `C → Y` written | `when` |
|---|---|---|
| default | 3 | `!A & !B`, `A & !B`, `!A & B` |
| `--merge-when` | 2 | `!B`, `!A` |

The report shows the minimised summary either way:

```
OUTPUT Y
  cone inputs : A, B, C
  function    : Y = !C | (A & B)
       A -> Y: positive_unate  pos when B & C
       B -> Y: positive_unate  pos when A & C
       C -> Y: negative_unate  neg when !B | !A
  state-dependent arcs: 5
```

`5` = 1 (A) + 1 (B) + 3 (C) edges.

---

## 13. Tristate outputs

When a vector leaves the output at X, the tool asks whether the output net is
**floating** rather than fighting: it forces the output to 0, re-evaluates its own
stage, then forces 1 and re-evaluates. If both forced values are kept, nothing drives
the net: it is in the **high-impedance (Z)** state.

- The Z vectors form a set of hypercube vertices; minimised, they give the
  `three_state` condition.
- The pins on which that set depends (non-empty Boolean difference of the Z-indicator)
  get `three_state_enable` / `three_state_disable` arcs.
- Z vertices become **don't-cares** for the function's minimisation.

Example: a tristate inverter (netlist in [Appendix A](#appendix-a-example-netlists)).
With `EN = 0` both outer transistors are off, so `Y` has no path to either supply:

![Tristate inverter driven and floating](cdl2arcs_graph_theory_figs/tristate.svg)

The tool's report for it:

```
OUTPUT Y
  cone inputs : A, EN
  function    : Y = !A
  three_state : !EN   (output floats)
       A -> Y: negative_unate  neg when EN
  state-dependent arcs: 3
```

The 3 arcs are `A → Y` plus `three_state_enable` and `three_state_disable` from `EN`.

---

## 14. Combinational or sequential? The decision

A structural loop (feedback SCC in the cone) is **not** enough to call an output
sequential. The rule is behavioural:

```mermaid
flowchart TD
    A["truth table from all-X starts"] --> B{"X states left<br/>(after removing Z)?"}
    B -- "none" --> C["COMBINATIONAL<br/>(even if the cone has a loop that always resolves,<br/>e.g. a tie cell)"]
    B -- "some" --> D{"variables ≤ max_seq_inputs?"}
    D -- no --> E["report X states, note limit"]
    D -- yes --> F["sequential analysis (sections 15-18)"]
    F --> G{"found flop / latch,<br/>or clocked multistate,<br/>or structural loop?"}
    G -- yes --> H["SEQUENTIAL<br/>(no structural loop → note: dynamic storage)"]
    G -- no --> I["keep combinational result with X notes"]
```

EX2 has 2 X rows out of 8 (`EN=0, RB=1`: the hold state from all-X), so it goes to
sequential analysis.

---

## 15. Graph 6: the configuration graph

### Definition

A **configuration** is a pair `(u, σ)`:

- `u` = the input vector (a vertex of the input hypercube `Qₖ`),
- `σ` = the value (0/1/X) of every internal net in the cone.

The **configuration graph** has:

- **vertices** = configurations,
- **directed edges** labelled with an input `i`: from `(u, σ)` to `(u ⊕ eᵢ, σ')`,
  where `σ'` = settle the cone after flipping input `i`, **starting from `σ`** (not from
  all-X, so floating and looped nets keep their values).

Each vertex has exactly `k` outgoing edges, one per input. It is a deterministic
labelled transition system. Its **projection** onto the inputs is the hypercube: every
configuration edge lies over a hypercube edge. Several configurations can sit over the
same input vertex; that multiplicity *is* the memory.

Changing one input at a time and settling fully in between is the **fundamental-mode**
assumption. It means no zero-delay races between two inputs changing "at once".

### Exploration = breadth-first search

([cdl2arcs.py:752](cdl2arcs.py:752))

```
initial set:
    for every input vector u:  settle from all-X                 (2^k starts)
    for u in {all zeros, all ones}, 8 power-up seeds each:
        set every cone net to 0, to 1, or random, then settle    (catches reset-less state)
BFS:
    pop configuration (u, σ)
    for each input i:
        new = settle(σ with input i flipped)
        if new key (u', values of cone nets) unseen: add it, enqueue it
        record edge (u, σ) --i--> new
stop at max_seq_configs configurations (note in the report if hit)
```

The vertex key is the input vector plus the value of **every** cone net, so two
configurations that differ only in a charge-holding mid-stack node are distinct.

### EX2: 18 configurations, 54 edges

The tool explored 18 configurations (`explored : 18 configurations`). Six of them
differ only in the floating stack node `x1`. Collapsing those (grouping by inputs and
the stored bit `IQ = !qn`) leaves 12 vertices, labelled `D EN RB | IQ`.

**The operating region `RB = 1`** (D and EN edges; RB edges all leave to the clear
region and are omitted):

```mermaid
flowchart LR
    X0["0 0 1 | X<br/>power-up, D=0"]
    X1["1 0 1 | X<br/>power-up, D=1"]
    subgraph TRANSPARENT["EN = 1 : transparent"]
        T0["0 1 1 | 0<br/>Q=0"]
        T1["1 1 1 | 1<br/>Q=1"]
    end
    subgraph HOLD["EN = 0 : holding"]
        H00["0 0 1 | 0"]
        H10["1 0 1 | 0"]
        H01["0 0 1 | 1"]
        H11["1 0 1 | 1"]
    end
    X0 <-->|D| X1
    X0 -->|"EN rises"| T0
    X1 -->|"EN rises"| T1
    T0 <-->|"D: Q follows"| T1
    H00 <-->|"D: no change"| H10
    H01 <-->|"D: no change"| H11
    T0 -->|"EN falls"| H00
    T1 -->|"EN falls"| H11
    H00 -->|"EN rises: Q 0→0"| T0
    H10 -->|"EN rises: Q 0→1"| T1
    H11 -->|"EN rises: Q 1→1"| T1
    H01 -->|"EN rises: Q 1→0"| T0
    style TRANSPARENT fill:#e8f4ff,stroke:#3a7bd5
    style HOLD fill:#f3f3f3,stroke:#888
```

**The clear region `RB = 0`:** four vertices `D EN 0 | 0`, all with `Q = 0`. Every RB
falling edge from the operating region lands here. An RB rising edge goes back with
`IQ = 0`, except at `EN = 1`, where the latch is transparent and loads `D`
(`1 1 0 | 0 → 1 1 1 | 1`).

```mermaid
flowchart LR
    subgraph OP["RB = 1 : 8 vertices above"]
        any["any configuration"]
    end
    subgraph CLR["RB = 0 : clear active"]
        c0["0 0 0 | 0"] <-->|D| c1["1 0 0 | 0"]
        c0 <-->|EN| c2["0 1 0 | 0"]
        c1 <-->|EN| c3["1 1 0 | 0<br/>(m = 1, but qn = 1, Q = 0)"]
        c2 <-->|D| c3
    end
    any -->|"RB falls: Q → 0"| CLR
    CLR -->|"RB rises: IQ = 0 (or D if EN = 1)"| OP
    style CLR fill:#ffecec,stroke:#c33
```

Everything in sections 16–18 is read off this graph.

---

## 16. Reading the configuration graph: async, clock, latch or flop

### 16a. Async pins (clear / preset)

A pin `p` is async with active level `v` when ([cdl2arcs.py:706](cdl2arcs.py:706)):

1. for **every** input vector with `p = v` (settled from all-X), the output has the same
   known value `c`, **and**
2. some **storage loop net** (a feedback net that drives a gate) is at the same known
   value in all those vectors (the state itself is forced, not just the output: this
   separates a real clear from output gating like `GCK = CK & IQ`).

The search is **dominance ordered**: once `p` is accepted, vectors where `p` is active
are skipped when testing the next pin. That lets a preset be detected even when an
overriding clear exists.

A second pass ([cdl2arcs.py:792](cdl2arcs.py:792)) repeats the test over **edges** of
the configuration graph (every `p → v` edge from a known state lands on the same `Q`
and forces some varying storage net), plus a level check (`Q = c` in every reachable
configuration with `p = v`). This catches resets behind an internally generated clock
that all-X simulation cannot see through.

EX2: for all four vectors with `RB = 0`, `Q = 0` and the loop net `qn = 1`. So
`RB` is async, active-low, forces `Q = 0`:

```
async       : RB active-low -> clear (Q=0)
```

### 16b. Clock pins

Only edges where every async pin is inactive at both ends are considered. For each
input `p`, collect events from its edges ([cdl2arcs.py:854](cdl2arcs.py:854)):
direction of `p` (rising/falling), new `Q`, and whether the stored state changed.

`p` is a **clock** when its edges changed the stored state at least once **and**
either

- for one direction of `p`, `Q` moved **both ways** (non-unate: on a rising clock the
  output can go up or down depending on stored data), or
- `Q` only ever moves on **one** direction of `p` (it only acts on one edge).

EX2, edges labelled EN (from the figure above):

| EN edge | Q before → after | |
|---|---|---|
| `1 0 1 \| 0 → 1 1 1 \| 1` | 0 → 1 | rising EN, Q rises |
| `0 0 1 \| 1 → 0 1 1 \| 0` | 1 → 0 | rising EN, Q falls |

Rising EN moves Q both ways → non-unate → **EN is the clock**. `D` fails the test:
rising D only ever raises Q, falling D only ever lowers it (unate), and D acts in both
directions.

If no pin qualifies (clock gates, where the output does not move on the clock edge
itself), a fallback looks for a pin at one level of which **no other pin** can change
the storage: the "opaque level" of a latch.

### 16c. Latch or flop?

Look at the data pins' events that **changed the stored state**. If they all happened
with the clock at one level `L`, the element is transparent at that level → **latch**.
Otherwise it is edge-triggered → **flop**.

EX2: the only data edges that change the state are `0 1 1 | 0 ⟷ 1 1 1 | 1`, at
`EN = 1`. So it is a latch, transparent while `EN = 1`.

```mermaid
flowchart TD
    A["data pin edges that change the state"] --> B{"all at one clock level?"}
    B -- "yes, level L" --> C["latch, enable = clock at L"]
    B -- no --> D["try flop on the active edge"]
    D --> E{"state bit found?"}
    E -- yes --> F["flop"]
    E -- no --> G["try latch at either level"]
    G --> H{"state bit found?"}
    H -- yes --> C
    H -- no --> I["multistate (hidden state: counter, divider)"]
```

---

## 17. Finding the state bit

### The idea in graph terms

We want to prove that the explored configuration graph behaves like **one** stored bit
`IQ`. Pick a candidate net `n` and polarity; it labels every configuration with
`IQ = value(n)` (or its complement). The candidate is accepted if this labelling is a
**homomorphism** from the configuration graph onto the 2-state machine of a flop or
latch ([cdl2arcs.py:949](cdl2arcs.py:949)):

```mermaid
flowchart LR
    subgraph CFG["configuration graph (many vertices)"]
        a1["config"] --> a2["config"]
        a2 --> a3["config"]
        a3 --> a1
    end
    CFG ==>|"label each vertex<br/>with IQ = value of n"| FSM
    subgraph FSM["2-state machine"]
        s0(("IQ=0")) -->|"capture with next_state=1"| s1(("IQ=1"))
        s1 -->|"capture with next_state=0"| s0
    end
```

Three checks (all async inactive):

| # | Check | Graph meaning |
|---|---|---|
| (1) | `IQ` only changes on **capture** edges: flop → active clock edges; latch → edges with the clock at the enable level at one end | the labelling is constant on all other edges |
| (2) | the new `IQ` is a **function**: flop → of (data pins, old `IQ`) over capture edges; latch → of the data pins over configurations at the enable level | the quotient machine is deterministic → `next_state` / `data_in` table |
| (3) | the output `Q` is a **function** of (all pins, `IQ`) over all configurations | the output factors through the label → output function `g` |

The tables in (2) and (3) go through Quine–McCluskey (unseen input combinations are
don't-cares). A candidate whose `g` doesn't mention `IQ` is dropped.

If **no** candidate passes, the configuration graph does not collapse onto 2 states:
the element holds more than one bit (counter, divider) → `multistate`, timing only.

### Candidates and scoring

Candidates are the storage nets (nets of feedback groups) that drive a gate, plus the
output net when it lies inside a feedback group, each in both polarities. Among those
that pass, the lowest score wins:

```
score = ( g is not exactly "IQ",
          net already used by another output,
          length of g,
          number of IQ occurrences in next_state )
```

**Derived candidates (redundant storage, multicore copy).** When no storage net passes
as a flop or a latch, the search runs a second time over *derived* nets. A non-feedback
stage is **pure** when its channel sources are supplies or held constants and each gate
input is a storage net, a net of an earlier pure stage, or a held constant; walking the
condensation DAG in topological order finds them in one pass. A pure net is a logic
function of the storage nets alone. The derived candidates are the pure nets that drive a
gate or are the output, nearest to the storage first. This covers redundant copies behind
a voter: power-up states where the copies disagree fail check (3) for every single copy,
but the voted net passes. The three checks stay the same, so a derived net is accepted
only if the configuration graph collapses onto it exactly as onto a storage net. A cell
that a storage net already fits never reaches the second pass. When a derived net wins,
the report adds the note `IQ is a logic function of several storage nets`.

### EX2: `m` versus `qn`

Both `m` and `qn` are storage nets that drive gates. In configuration
`1 1 0 | ·` (D=1, EN=1, clear active) the tool's dump shows `m = 1`, `qn = 1`, `Q = 0`:

| Candidate | Labels in `D=1 EN=1 RB=0` | Labels in `D=1 EN=1 RB=1` | Output function `g` | Score key 1 |
|---|---|---|---|---|
| `m` | IQ = 1, Q = 0 | IQ = 1, Q = 1 | must mention RB | worse |
| `!qn` | IQ = 0, Q = 0 | IQ = 1, Q = 1 | **`IQ`** exactly | **best** |

`m` still follows `D` while the clear is active (TG1 is on), so it is not the bit that
the clear resets. `qn` is. The tool picks `IQ = !qn`:

```
latch       : enable = EN, data_in = D, clear = !RB
function    : Q = IQ   (IQ = !qn)
```

### Clear or preset?

For each async pin, settle with only that pin active and read `IQ`: forced to 0 →
`clear`, forced to 1 → `preset`. If both kinds exist, the value of `IQ` with both
active gives `clear_preset_var1`.

---

## 18. Sequential arcs and constraints

### Arcs

| Arc | Rule | EX2 |
|---|---|---|
| clock → Q | `rising_edge` / `falling_edge`, `non_unate` (one per active edge). If the clock appears in the output function (clock gate) it becomes combinational arcs from `g` instead. | `EN -> Q rising_edge non_unate` |
| async → Q | `clear` / `preset`; `positive_unate` if active level = forced value, else `negative_unate`. If the pin also appears in `g`, combinational arcs instead. | `RB -> Q clear positive_unate` (active 0, forces 0) |
| data → Q, flop | Boolean difference of the output function `g(pins, IQ)` (section 12 applied to `g`). Conditions on `IQ` become notes, since Liberty `when` can only name pins. | — |
| data → Q, latch | from transparency events in the configuration graph, `when` = state of the other pins | `D -> Q combinational positive_unate when EN & RB` |

### Constraints

The **capture edge** is the clock's active edge for a flop, and the **closing** edge
(opposite of the enable level) for a latch. EX2 is transparent on `EN = 1`, so it
captures on falling EN.

| Constraint | Rule |
|---|---|
| setup / hold (data vs clock) | for each data pin `p` in the `next_state` / `data_in` function: `when` = states of the other variables in which `∂f/∂p ≠ 0`, with `IQ` **existentially quantified** away (the condition holds if it holds for some stored value) |
| recovery / removal (async vs clock) | every async pin, on the capture edge |
| min_pulse_width | the clock, and every async pin |
| multistate cells | no function, so setup/hold are found by an influence test: from up to 400 sampled pre-edge configurations, flip the data pin, apply the edge, compare storage |

EX2 result:

```
con       D vs EN       setup_falling
con       D vs EN       hold_falling
con      RB vs EN       recovery_falling
con      RB vs EN       removal_falling
con      EN vs EN       min_pulse_width
con      RB vs RB       min_pulse_width
```

And the Liberty skeleton:

```
latch (IQ_Q, IQN_Q) {
  enable : "EN";
  data_in : "D";
  clear : "!RB";
}
...
pin (Q) {
  direction : output;
  function : "IQ_Q";
  timing () { related_pin : "EN"; timing_type : rising_edge;  timing_sense : non_unate; }
  timing () { related_pin : "RB"; timing_type : clear;        timing_sense : positive_unate; }
  timing () { related_pin : "D";  timing_type : combinational; timing_sense : positive_unate;
              when : "EN & RB"; }
}
```

---

## 19. Shared state elements and mode sweeps

**Q and QN of one flop.** After all outputs are analysed, outputs whose state bit is
the same net with the same kind and clock are grouped
([cdl2arcs.py:1665](cdl2arcs.py:1665)). The first output owns the `ff` / `latch` group;
the others refer to it as `IQ_<owner>` or, if the polarity is opposite, `IQN_<owner>`.
In graph terms both outputs label the configuration graph with the same (or the
complemented) homomorphism, so they are one state machine.

**Mode sweeps.** A pin with `"values": [...]` creates one run per value, and several
such pins create the **Cartesian product** of their value lists (capped by
`max_modes`). Each run holds those pins static, which removes them from every
hypercube and configuration graph, and the per-mode results are compared in
`<cell>.modes.txt`.

---

# Part II: net traces

The net traces are written by the GUI (`cdl2arcs_gui.py`), one text file per output,
after every successful run or with **Export traces**. They describe the **structure**
of each output's fan-in cone. They reuse the same flattening and the same
channel-connected blocks as the analysis, so the cone in a trace is exactly the cone
that was simulated.

## 20. Graph 7: the net graph

### From stages to nets

The `Model` class ([cdl2arcs_gui.py:329](cdl2arcs_gui.py:329)) rebuilds the CCBs with the
same cut set (supplies ∪ primary inputs) and runs Tarjan on the stage graph to mark
feedback blocks.

The **net graph** is defined by one function, `drivers(n)`
([cdl2arcs_gui.py:444](cdl2arcs_gui.py:444)):

```
drivers(n) = ( gate_in(CCB(n)) ∪ sources(CCB(n)) )  \  supplies  \  {n}
             (empty if n is a primary input, a supply, or has no CCB)
```

- **vertices** = nets,
- **directed edge `p → n`** whenever `p ∈ drivers(n)`: "`p` is on a gate or a channel
  source of the stage that computes `n`".

So an edge combines two kinds of influence: through a **gate** (`m` controls the NAND
that drives `qn`) and through a **channel** (`D` reaches `m` through TG1).

### Twins and hidden nets

Every net of the same CCB has the **same driver set**. In graph terms they are
*twins* (identical in-neighbourhoods). The trace starts from the output and only adds
nets that appear as somebody's driver, so a net that is internal to a stage and drives
nothing outside it **never appears**. In EX2, `fb` (inside S1) and `x1` (inside S2)
are not in the net graph; they show up only in the STAGES section, in the transistor
lists.

```mermaid
flowchart LR
    subgraph stage["stage graph view"]
        s0["S0 : enb"] --> s1["S1 : m, fb"]
        s1 --> s2["S2 : qn, x1"]
        s2 --> s1
        s2 --> s3["S3 : Q"]
    end
    subgraph net["net graph view (what the trace shows)"]
        EN(["EN"]) --> enb
        EN --> m
        D(["D"]) --> m
        enb --> m
        qn --> m
        m --> qn
        RB(["RB"]) --> qn
        qn --> Q
    end
    stage ==> net
```

Two consequences of this definition:

- A loop **inside** one CCB (a keeper gated by its own block) is **not** an edge, because
  `gate_in` only lists gates driven from outside the block and `drivers()` drops `n`
  itself. Such nets are still marked `storage` (section 22); they are just not listed as
  a loop.
- A loop **across** stages (like `m → qn → m`) is a directed cycle in the net graph.

---

## 21. Building the cone: BFS from the output

`cone_graph(root, max_depth)` ([cdl2arcs_gui.py:476](cdl2arcs_gui.py:476)) is a
**breadth-first search on the reversed net graph**, starting at the output:

```
nodes = {root: depth 0}
queue = [root]
while queue:
    n = queue.pop_front()
    if n is a primary input (and not the root): don't expand    ← inputs are leaves
    for p in drivers(n):
        if max_depth and depth(n) ≥ max_depth: mark n truncated; stop
        if p not seen: depth(p) = depth(n) + 1; enqueue p
        add edge p → n   (n.preds gets p, p.succ gets n)
```

Properties:

- **depth(n)** = BFS distance from `n` to the output = the **smallest number of stages**
  between them.
- **Every** edge between cone nets is recorded, not just the BFS-tree edges (an edge is
  added even when `p` was already seen). The stored graph is the full induced cone,
  cycles included.
- The visual graph can use a depth limit (cones over 1500 nets are limited
  automatically). **Trace files always use the full cone** (`max_depth = 0`).

EX2 BFS layers:

```mermaid
flowchart RL
    subgraph L0["depth 0"]
        Q["Q"]
    end
    subgraph L1["depth 1"]
        qn["qn"]
    end
    subgraph L2["depth 2"]
        RB(["RB"])
        m["m"]
    end
    subgraph L3["depth 3"]
        D(["D"])
        EN(["EN"])
        enb["enb"]
    end
    qn --> Q
    RB --> qn
    m --> qn
    D --> m
    EN --> m
    enb --> m
    qn -.->|"edge to a shallower layer = feedback"| m
    EN --> enb
```

`EN` reaches `m` directly (depth 3) and also through `enb`; BFS gives it the shorter
distance.

---

## 22. Classifying nets

`kind(n)` ([cdl2arcs_gui.py:459](cdl2arcs_gui.py:459)):

```mermaid
flowchart TD
    A["net n"] --> B{"top-cell pin?"}
    B -- "yes, output / inout" --> OUT["output"]
    B -- "yes, input" --> C{"role"}
    C -- "detected or tagged clock" --> CLK["clock"]
    C -- "detected or tagged async" --> ASY["async"]
    C -- "static / analog" --> HELD["held"]
    C -- "data" --> IN["input"]
    B -- no --> D{"has a CCB?"}
    D -- no --> UND["undriven (value X)"]
    D -- yes --> E{"CCB in a feedback SCC<br/>of the stage graph?"}
    E -- yes --> STO["storage"]
    E -- no --> INT["internal"]
```

Clock and async roles come from the last analysis run (the detected clocks and async
pins of that output, over all modes), or from your tags.

---

## 23. The trace file, section by section

Real EX1 trace (`net_traces/Y.txt`), with the graph meaning of each section:

```
NET TRACE  Y
cell     : EX1
...
SUMMARY
  nets          : 5                     ← |V| of the cone
  stages        : 2 (8 transistors)     ← distinct CCBs of the non-input nets
  max depth     : 2 stages              ← BFS eccentricity of the output
  inputs (3)    : A [input], B [input], C [input]
  storage nets  : -
  feedback loops: 0                     ← SCCs of size > 1 in the net graph

INPUT PATHS (shortest path from each input to the output)
  A  (2 stages):  A -> n1 -> Y
  B  (2 stages):  B -> n1 -> Y
  C  (1 stage):  C -> Y

NETS (breadth-first from the output)
  depth  net  kind      stage   driven by
  0      Y   output    S1      C, n1
  1      C   input     -       (primary input)
  1      n1  internal  S0      A, B
  2      A   input     -       (primary input)
  2      B   input     -       (primary input)

TREE (...)
  Y
  |-- C  [input]
  `-- n1
      |-- A  [input]
      `-- B  [input]

STAGES (channel-connected transistor groups that drive the nets above)
  S1  drives Y   (4 transistors)
       inputs: C, n1
       PMOS  g=n1  Y <-> VDD
       ...
```

| Section | Graph algorithm | Details |
|---|---|---|
| **SUMMARY: nets** | vertex count of the BFS cone | |
| **SUMMARY: stages** | image of the cone under the map net → CCB | transistor count = sum over those CCBs |
| **SUMMARY: max depth** | maximum BFS distance | the longest *shortest* path, not the longest path |
| **SUMMARY: inputs** | leaves of kind input / clock / async / held | with tie value (`= 1`) or sweep list for held pins |
| **SUMMARY: storage nets** | nets whose CCB is in a feedback SCC of the stage graph | |
| **SUMMARY: UNDRIVEN** | nets with no CCB that are not pins | printed only if any; their value is X |
| **SUMMARY: feedback loops** | Tarjan SCC on the **net** graph (using the `succ` lists), size > 1 | one line per loop |
| **INPUT PATHS** | **BFS shortest-path tree** rooted at the output; follow parent pointers from each input | stage count = path length − 1 |
| **NETS** | BFS discovery order | `driven by` = all predecessors (`preds`), not just the tree parent |
| **TREE** | **DFS tree** with re-visits marked | section 24 |
| **STAGES** | inverse of net → CCB, sorted by the smallest depth among the nets each stage drives | lists `gate_in ∪ sources` minus supplies, and every transistor as `g=<gate>  a <-> b` |

### The shortest-path tree for INPUT PATHS

A second BFS from the output over `preds` records, for each net, the first net that
discovered it (`parent`). Those parent pointers form a **BFS tree**. Each input's path
to the root of that tree is a shortest path:

```mermaid
flowchart RL
    Q["Q"]
    qn["qn"] ==> Q
    RB(["RB"]) ==> qn
    m["m"] ==> qn
    D(["D"]) ==> m
    EN(["EN"]) ==> m
    enb["enb"] ==> m
    EN -.->|"non-tree edge"| enb
    qn -.->|"non-tree edge (feedback)"| m
```

```
INPUT PATHS (shortest path from each input to the output)
  D   (3 stages):  D -> m -> qn -> Q
  EN  (3 stages):  EN -> m -> qn -> Q
  RB  (2 stages):  RB -> qn -> Q
```

---

## 24. The tree view: DFS, back edges and reconvergence

The TREE section prints a **depth-first traversal** from the output along `preds`
([cdl2arcs_gui.py:695](cdl2arcs_gui.py:695)). It uses an explicit stack; children are
pushed in reverse so they print in their natural order. An `expanded` set remembers
nets whose drivers were already printed.

```
visit n:
    if n already expanded and n has drivers:  print "n (see above)"; don't recurse
    else: print n; mark expanded; visit each driver
```

The printed tree is the **DFS spanning tree**. Every `(see above)` marks a
**non-tree edge** into an already expanded net. There are two kinds, and the trace
uses one marker for both:

| Non-tree edge kind | Where the marked net is | Meaning in the circuit |
|---|---|---|
| **back edge** | it is an **ancestor** of the current line (on the path back to the root) | a **feedback loop** |
| **cross / forward edge** | expanded earlier in a different branch | **reconvergent fan-out**: one net feeds the output along two paths |

To tell them apart, look up the indentation: if the marked net appears above *on the
same branch*, it is a loop.

EX2:

```
  Q
  `-- qn  [storage]
      |-- RB  [async]
      `-- m  [storage]
          |-- D  [input]
          |-- EN  [clock]
          |-- enb
          |   `-- EN  [clock]           ← input printed again (no drivers: no marker)
          `-- qn  [storage]  (see above) ← qn is an ancestor of m: BACK EDGE = loop
```

```mermaid
flowchart TB
    Q["Q"] --> qn["qn"]
    qn --> RB(["RB"])
    qn --> m["m"]
    m --> D(["D"])
    m --> EN1(["EN"])
    m --> enb["enb"]
    enb --> EN2(["EN (repeat leaf)"])
    m -.->|"back edge to ancestor"| qn
    style qn fill:#ffe9c7
    style m fill:#ffe9c7
```

Inputs have no drivers, so they are reprinted each time they occur, without a marker.
That keeps every input visible under every stage it feeds.

---

## 25. The on-screen Net Graph: layered drawing

The GUI draws the same cone graph. Its layout ([cdl2arcs_gui.py:773](cdl2arcs_gui.py:773))
follows the classic **layered (Sugiyama-style)** recipe:

```mermaid
flowchart LR
    A["1. Layer assignment<br/>column = BFS depth;<br/>all inputs in one extra<br/>column on the far left"] --> B["2. Crossing reduction<br/>barycentre sweeps,<br/>4 rounds right↔left"]
    B --> C["3. Coordinates<br/>isotonic regression (PAV)<br/>keeps a minimum gap"]
    C --> D["4. Edge routing<br/>Bézier curves; back edges<br/>loop below"]
```

**1. Layers.** Output at column 0 on the right, then depth 1, 2, … to the left. Every
input goes to one shared column beyond the deepest internal net, so all inputs line up
on the left edge. EX2 tool output:

```
layout cols {'Q': 0, 'qn': 1, 'm': 2, 'enb': 3, 'RB': 4, 'D': 4, 'EN': 4}
```

![Layered Net Graph layout of EX2](cdl2arcs_graph_theory_figs/netgraph_layout.svg)

**2. Barycentre sweeps.** Within a column, each net wants to sit at the average height
of its neighbours in the adjacent column (successors when sweeping away from the output,
predecessors when sweeping back). Sorting by that "desired y" reduces edge crossings.

**3. PAV coordinates.** After sorting, nets need positions `y₀ < y₁ < …` with at least
`gap` between neighbours, as close as possible to their desired heights `dᵢ`.
Substituting `zᵢ = yᵢ − i·gap` turns the spacing constraint into "`z` is
non-decreasing", so the best fit (least squares) is an **isotonic regression** of
`dᵢ − i·gap`. That is solved exactly in linear time by **Pool Adjacent Violators**
([cdl2arcs_gui.py:758](cdl2arcs_gui.py:758)): scan left to right, and whenever a block's
mean is above the next one, merge them into one block at their weighted mean.

| Step | Blocks (value × count) | Note |
|---|---|---|
| start: `d − i·gap` | `[5] [3] [4] [9]` | |
| 5 > 3: merge | `[4 ×2] [4] [9]` | weighted mean of 5 and 3 |
| 4 ≤ 4, 4 ≤ 9 | no more violations | |
| result `z` | `4, 4, 4, 9` | `y = z + i·gap`: the first three nets end up evenly spaced at the minimum gap |

**4. Edges.** Normal edges go left → right (Bézier). An edge within one column bulges
to the right. A **back edge** (from a column nearer the output to one further away,
like `qn → m`) is drawn as a loop **below** the nodes, so cycles stand out.

**Selection = transitive closure.** Clicking a net computes two closures by DFS
([cdl2arcs_gui.py:1806](cdl2arcs_gui.py:1806)): the **fan-in** (everything reachable
over `preds`, drawn blue) and the **fan-out** (everything reachable over `succ`, i.e.
its path to the output, drawn yellow). Everything else is dimmed.

---

## 26. Coupling edges

The net graph only has driver → driven edges. Two nets can also be joined
**through transistor channels within one stage**: both ends of a transmission gate,
or two nodes sharing a storage node. The GUI shows these as dashed **coupling edges**
([cdl2arcs_gui.py:508](cdl2arcs_gui.py:508)):

```
for each CCB with ≥ 2 nets in the drawn cone:
    from each such net, DFS over channel edges, staying inside the CCB and
    only passing through nets that are not "signal" nets (not a gate net or pin)
    every other cone net of the same CCB reached this way → coupling pair
```

It is the same restricted-reachability idea as section 5: two visible nets are coupled
if a channel path joins them through invisible nodes only.

Neither example has a coupling edge: in EX1 every stage has one visible net, and in EX2
the only visible net of S1 is `m` (`fb` drives no gate outside S1, so it is not drawn).
A typical case with coupling is a transmission-gate mux whose two internal legs each
drive a gate elsewhere.

---

## 27. How the trace files are written

`write_traces` ([cdl2arcs_gui.py:729](cdl2arcs_gui.py:729)):

1. One file per output, named from the net name with unsafe characters replaced by
   `_`. Names are de-duplicated case-insensitively (`Q.txt`, `Q_2.txt`), which matters
   on macOS and Windows file systems.
2. Each file = `trace_lines()` for that output: header, SUMMARY, ANALYSIS (if a run
   exists), INPUT PATHS, NETS, TREE, STAGES.
3. **ANALYSIS** lists, per mode, the kind (combinational / flop / latch / …), the
   `ff` / `latch` group, function, clocks, async pins, `three_state`, and arc /
   constraint counts. If the settings changed since that run, it says
   `(settings changed since this run)`.
4. `_index.txt` lists every output with its cone size and input count:

```
Net traces for EX2  (2026-11-09 20:38)
netlist: .../ex2.cdl

output   nets  inputs  file
Q           7       3  Q.txt
```

---

# Appendix A: example netlists

**EX1**: `Y = (A & B) | !C`

```spice
* Example 1: two-stage combinational cell, Y = (A & B) | !C
.SUBCKT NAND2 A B Y VDD VSS
MP0 Y A VDD VDD pch W=1u L=0.1u
MP1 Y B VDD VDD pch W=1u L=0.1u
MN0 Y A x1  VSS nch W=1u L=0.1u
MN1 x1 B VSS VSS nch W=1u L=0.1u
.ENDS
.SUBCKT EX1 A B C Y VDD VSS
*.PININFO A:I B:I C:I Y:O VDD:P VSS:G
XU1 A B n1 VDD VSS NAND2
XU2 n1 C Y VDD VSS NAND2
.ENDS
```

**EX2**: transmission-gate D latch, transparent while `EN = 1`, active-low clear `RB`

```spice
.SUBCKT EX2 D EN RB Q VDD VSS
*.PININFO D:I EN:I RB:I Q:O VDD:P VSS:G
* enable inverter
MP0 enb EN VDD VDD pch
MN0 enb EN VSS VSS nch
* input transmission gate D <-> m (on while EN=1)
MN1 m EN D VSS nch
MP1 m enb D VDD pch
* qn = NAND(m, RB)
MP2 qn m  VDD VDD pch
MP3 qn RB VDD VDD pch
MN2 qn m  x1  VSS nch
MN3 x1 RB VSS VSS nch
* feedback inverter fb = !qn
MP4 fb qn VDD VDD pch
MN4 fb qn VSS VSS nch
* feedback transmission gate fb <-> m (on while EN=0)
MN5 m enb fb VSS nch
MP5 m EN  fb VDD pch
* output inverter Q = !qn
MP6 Q qn VDD VDD pch
MN6 Q qn VSS VSS nch
.ENDS
```

**TRI**: tristate inverter, `Y = !A` when `EN = 1`, floating when `EN = 0`

```spice
.SUBCKT TRI A EN Y VDD VSS
*.PININFO A:I EN:I Y:O VDD:P VSS:G
MP0 enb EN VDD VDD pch
MN0 enb EN VSS VSS nch
MP1 p1 enb VDD VDD pch
MP2 Y A p1 VDD pch
MN1 Y A n1 VSS nch
MN2 n1 EN VSS VSS nch
.ENDS
```

Full EX2 report from the tool:

```
cell EX2: 14 transistors, 4 CCBs, 1 feedback loop(s)

OUTPUT Q   [SEQUENTIAL: latch]
  cone inputs : D, EN, RB
  clock       : EN (rising)
  async       : RB active-low -> clear (Q=0)
  latch       : enable = EN, data_in = D, clear = !RB
  function    : Q = IQ   (IQ = !qn)
  explored    : 18 configurations
  arc      EN -> Q        rising_edge    non_unate
  arc      RB -> Q        clear          positive_unate
  arc       D -> Q        combinational  positive_unate  when EN & RB
  con       D vs EN       setup_falling
  con       D vs EN       hold_falling
  con      RB vs EN       recovery_falling
  con      RB vs EN       removal_falling
  con      EN vs EN       min_pulse_width
  con      RB vs RB       min_pulse_width
```

---

# Appendix B: full EX2 net trace

As written by the GUI's trace writer (the analysis section is omitted here because the
traces were generated outside a GUI run):

```
NET TRACE  Q
cell     : EX2

Fan-in cone of the output: every net whose value can reach it, back to the
primary inputs. 'A <- B, C' means B and C are on the transistor gates or
channels of the stage that drives A. Supplies are not listed. Net names are
the flattened netlist names (instance path / net).

SUMMARY
  nets          : 7
  stages        : 4 (14 transistors)
  max depth     : 3 stages
  inputs (3)    : D [input], EN [clock], RB [async]
  storage nets  : m qn
  feedback loops: 1
    loop 1: m qn

INPUT PATHS (shortest path from each input to the output)
  D   (3 stages):  D -> m -> qn -> Q
  EN  (3 stages):  EN -> m -> qn -> Q
  RB  (2 stages):  RB -> qn -> Q

NETS (breadth-first from the output)
  depth  net  kind      stage   driven by
  0      Q    output    S3      qn
  1      qn   storage   S2      RB, m
  2      RB   async     -       (primary input)
  2      m    storage   S1      D, EN, enb, qn
  3      D    input     -       (primary input)
  3      EN   clock     -       (primary input)
  3      enb  internal  S0      EN

TREE (output first; each net's drivers are indented under it;
      '(see above)' = already expanded, which is also how loops show up)
  Q
  `-- qn  [storage]
      |-- RB  [async]
      `-- m  [storage]
          |-- D  [input]
          |-- EN  [clock]
          |-- enb
          |   `-- EN  [clock]
          `-- qn  [storage]  (see above)

STAGES (channel-connected transistor groups that drive the nets above)
  S3  drives Q   (2 transistors)
       inputs: qn
       PMOS  g=qn  Q <-> VDD
       NMOS  g=qn  Q <-> VSS
  S2  drives qn   (4 transistors, feedback loop)
       inputs: RB, m
       PMOS  g=m   qn <-> VDD
       PMOS  g=RB  qn <-> VDD
       NMOS  g=m   qn <-> x1
       NMOS  g=RB  x1 <-> VSS
  S1  drives m   (6 transistors, feedback loop)
       inputs: D, EN, enb, qn
       NMOS  g=EN   m <-> D
       PMOS  g=enb  m <-> D
       PMOS  g=qn   fb <-> VDD
       NMOS  g=qn   fb <-> VSS
       NMOS  g=enb  m <-> fb
       PMOS  g=EN   m <-> fb
  S0  drives enb   (2 transistors)
       inputs: EN
       PMOS  g=EN  enb <-> VDD
       NMOS  g=EN  enb <-> VSS
```

Note `fb` and `x1`: absent from NETS and TREE (internal to a stage, drive nothing
outside it), present in STAGES.

---

# Appendix C: algorithm summary and cost

| Step | Algorithm | Cost |
|---|---|---|
| Flatten | DFS on the instance tree | linear in flat devices |
| Resistor contraction | union-find with path halving | ≈ linear |
| Pin direction | DFS in the switch graph, restricted vertex set | linear per pin |
| CCBs | union-find on channel edges after cutting supplies + inputs | ≈ linear |
| Feedback | iterative Tarjan SCC on the stage graph | O(V + E) |
| Cone | reverse DFS on the stage graph | O(cone) |
| Stage evaluation | 4 graph searches over ON / MAYBE edges | O(transistors in block) |
| Settling | topological walk; fixed-point relaxation; up to 2^10 assignment checks per X loop | per vector |
| Truth table | 2^k settles from all-X | O(2^k · cone) — tie config pins to keep k small |
| Minimisation | Quine–McCluskey (subcube merging) + essential primes + greedy cover | exponential worst case, small k in practice |
| Arcs | Boolean difference = walk the edges of one hypercube dimension | O(k · 2^k) |
| Sequential | BFS over the configuration graph, k edges per vertex | O(configs · k · settle), capped by `max_seq_configs` |
| State bit | for each candidate net × polarity: scan edges and configurations | O(candidates · (edges + configs)) |
| Net trace cone | BFS on the reversed net graph | O(V + E) |
| Trace loops | Tarjan SCC on the net graph | O(V + E) |
| Trace tree | DFS with an expanded set | O(V + E) |
| Graph layout | layering by BFS depth, barycentre sweeps, PAV | O(V log V + E) per sweep |

---

# Appendix D: where each step lives in the code

| Step | Function | Location |
|---|---|---|
| Parse CDL / Spectre | `parse_cdl`, `_logical_lines` | [cdl2arcs.py:193](cdl2arcs.py:193), [cdl2arcs.py:131](cdl2arcs.py:131) |
| Flatten, resistor contraction | `flatten` | [cdl2arcs.py:256](cdl2arcs.py:256) |
| CCBs | `build_ccbs` | [cdl2arcs.py:373](cdl2arcs.py:373) |
| SCC | `tarjan` | [cdl2arcs.py:415](cdl2arcs.py:415) |
| Stage evaluation | `eval_ccb` | [cdl2arcs.py:455](cdl2arcs.py:455) |
| Loop relaxation / unique fixed point | `_relax`, `_resolve_fixed_point` | [cdl2arcs.py:517](cdl2arcs.py:517), [cdl2arcs.py:527](cdl2arcs.py:527) |
| Settling | `settle` | [cdl2arcs.py:556](cdl2arcs.py:556) |
| Quine–McCluskey | `qm` | [cdl2arcs.py:578](cdl2arcs.py:578) |
| Boolean difference with quantification | `depend_cond` | [cdl2arcs.py:638](cdl2arcs.py:638) |
| Sequential analysis | `analyze_sequential` | [cdl2arcs.py:663](cdl2arcs.py:663) |
| State-bit search | `find_state` | [cdl2arcs.py:949](cdl2arcs.py:949) |
| Pin directions, cone, truth table, arcs | `run` | [cdl2arcs.py:1376](cdl2arcs.py:1376) |
| Liberty / SiliconSmart output | `emit_liberty`, `emit_siliconsmart_inst` | [cdl2arcs.py:1866](cdl2arcs.py:1866), [cdl2arcs.py:1794](cdl2arcs.py:1794) |
| Net graph model | `Model`, `drivers`, `kind` | [cdl2arcs_gui.py:329](cdl2arcs_gui.py:329) |
| Cone BFS | `Model.cone_graph` | [cdl2arcs_gui.py:476](cdl2arcs_gui.py:476) |
| Coupling edges | `Model.coupling` | [cdl2arcs_gui.py:508](cdl2arcs_gui.py:508) |
| Trace text | `trace_lines` | [cdl2arcs_gui.py:612](cdl2arcs_gui.py:612) |
| Trace files + index | `write_traces` | [cdl2arcs_gui.py:729](cdl2arcs_gui.py:729) |
| Layout, PAV | `layout_graph`, `_pav` | [cdl2arcs_gui.py:773](cdl2arcs_gui.py:773), [cdl2arcs_gui.py:758](cdl2arcs_gui.py:758) |
