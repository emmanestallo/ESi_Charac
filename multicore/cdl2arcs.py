#!/usr/bin/env python3
"""
cdl2arcs.py  -  derive pin-to-pin timing arcs and logic functions (combinational
                AND sequential) from a CDL transistor netlist, and emit
                SiliconSmart instance-file content + a Liberty skeleton.

Flow
----
1. Parse + flatten the netlist: CDL/SPICE (.SUBCKT, M/X, '+', *.PININFO) or
   Spectre (subckt/ends, inst (nets) master, '\\' continuation, escaped
   bus names \\<3\\>). Without *.PININFO, directions are inferred.
2. Partition into channel-connected blocks (CCBs): nets joined through
   transistor source/drain, cut at supplies and primary inputs.
3. CCB dependency graph -> feedback loops (SCCs) = state-holding elements.
4. Per output, trace the fan-in cone to primary inputs.
   (multicore build: outputs and sweep modes are analysed in parallel worker
   processes, -j N, default = all available cores; results are identical to
   a one-core run)

   Combinational cone:
     switch-level evaluate every input vector (0/1/X) -> truth table ->
     function (Quine-McCluskey) -> Boolean difference per (input, output):
        Y(A=0)=0, Y(A=1)=1  -> positive_unate arc, when = state of other pins
        Y(A=0)=1, Y(A=1)=0  -> negative_unate arc

   Sequential cone (stateful switch-level simulation, charge retention on
   floating nodes, single-input-change steps = no zero-delay races):
     a. explore all reachable (input vector, internal state) configurations
        from the all-X state and from random power-up seeds
     b. async pins   : pin=v forces Q to a constant from ANY state, every
                       combination of the other pins, and loads the storage
     c. clock pins   : transitions that change the stored state and move Q
                       non-unately, or on one edge only
     d. latch vs flop: a non-clock pin that moves Q while the clock is at a
                       level -> latch (enable level), else edge-triggered
     e. function     : flop  -> next_state(data, IQ) from every clock edge
                       latch -> data_in(data) while enabled
                       Q+ not a function of (inputs, Q) -> hidden state
                       (counter/divider) -> timing-only model
     f. arcs         : clk->Q edge, clear/preset, transparent / gating arcs,
                       setup/hold (with when = Boolean difference of
                       next_state), recovery/removal, min_pulse_width

5. Emit: report (stdout), <cell>.arcs.json, <cell>.inst (SiliconSmart),
   <cell>.skeleton.lib (Liberty, no tables).

Designer input (JSON config, optional)
--------------------------------------
{
  "top": "MYCELL",
  "power":  ["VDD"],  "ground": ["VSS"],      # default: PININFO / name regex
  "outputs": ["CLK_OUT"],                     # restrict analysis
  "pins": {                                   # exact, A[3:0] / A<3:0> ranges, A<*> globs
    "VBIAS":   {"type": "analog", "value": 1},   # excluded; level used for eval
    "TRIM<*>": {"type": "static", "value": 0},   # tied during characterization
    "DIV[3:0]":{"type": "static", "value": "4'b0101"},  # bus code, decoded per bit
    "MODE[1:0]":{"type": "static", "values": [0, 1, 3]},  # one run per mode + comparison
    "CLK":     {"type": "clock", "edge": "rising"},   # optional: overrides detection
    "RSTB":    {"type": "async", "active": 0}         # optional: overrides detection
  },
  "pmos_regex": "pch|pmos|pfet|^p",  "nmos_regex": "nch|nmos|nfet|^n",
  "max_cone_inputs": 16,  "max_seq_inputs": 10,  "max_seq_configs": 50000
}
Clock / async tags are optional: they are detected from the netlist.

Limits: static CMOS, transmission gates, C2MOS and dynamic storage evaluate
correctly. Ratioed, analog and current-mode circuits evaluate to X -> tag
those pins analog/static or characterize them with explicit vectors.
"""

import argparse
import fnmatch
import json
import os
import random
import re
import sys
from collections import defaultdict, deque

X = 2  # unknown logic value
VAL = {0: "0", 1: "1", X: "X"}
EDGE = {1: "rising", 0: "falling"}

# Supply names used when the netlist has no *.PININFO P/G and the config has no
# "power"/"ground" list. Also the usual bulk / well / substrate rail names.
DEFAULT_PWR_RE = re.compile(r"^(?:[adp]?vdd\w*|[adp]?vcc\w*|vpwr\w*|vpp\w*|vnw|vpb|vdd!|vcc!)$", re.I)
DEFAULT_GND_RE = re.compile(r"^(?:[adp]?vss\w*|[adp]?gnd\w*|vgnd\w*|vee\w*|vsub|vbb|vpw|vnb|0|gnd!|vss!)$",
                            re.I)


# =============================================================================
# 1. CDL parsing
# =============================================================================
class Subckt:
    def __init__(self, name, pins):
        self.name, self.pins = name, pins
        self.mos, self.inst, self.pininfo, self.ignored = [], [], {}, 0
        self.res = []                # (name, net_a, net_b, ohms or None)


_OHM_MULT = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3,
             "meg": 1e6, "g": 1e9, "t": 1e12}


def parse_ohms(v):
    """'1k', '2.5K', '10meg', '1e3', 'r=1k', 100 -> float ohms; None if not a value"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    t = str(v).strip().lower()
    if "=" in t:
        k_, t = t.split("=", 1)
        if k_.strip() not in ("r", "res", "value"):
            return None
    m_ = re.match(r"^([0-9]*\.?[0-9]+(?:e[+-]?\d+)?)(meg|[fpnumkgt])?(?:ohms?)?$", t.strip())
    if not m_:
        return None
    return float(m_.group(1)) * _OHM_MULT.get(m_.group(2) or "", 1.0)


def _res_value(tokens):
    for t in tokens:
        v = parse_ohms(t)
        if v is not None:
            return v
    return None


_ESC = re.compile(r"\\(.)")
PASSIVES = {"resistor", "capacitor", "inductor", "diode", "vsource", "isource", "vcvs", "vccs",
            "ccvs", "cccs", "port", "mutual_inductor", "switch", "iprobe", "bjt", "res", "cap"}


def _unesc(t):
    return _ESC.sub(r"\1", t)


def _logical_lines(path):
    """Yield (lang, line) with continuations joined and comments removed.
    lang is 'spice' (CDL / SPICE) or 'spectre'; switches on 'simulator lang=',
    and a bare 'subckt' / 'inline subckt' line implies spectre."""
    out, lang, buf = [], "spice", ""
    with open(path, errors="replace") as f:
        raw_lines = f.read().splitlines()
    for raw in raw_lines:
        r = raw.rstrip()
        if r.endswith("\\") and not r.endswith("\\\\"):          # spectre continuation
            buf += r[:-1] + " "
            continue
        s = (buf + r).strip()
        buf = ""
        if not s:
            continue
        low = s.lower()
        if low.startswith("simulator") and "lang" in low:
            lang = "spectre" if "spectre" in low else "spice"
            continue
        if s.upper().startswith("*.PININFO"):
            out.append(("spice", s))
            continue
        if s.startswith("*+") and out and out[-1][1].upper().startswith("*.PININFO"):
            out[-1] = (out[-1][0], out[-1][1] + " " + s[2:].strip())   # PININFO continuation
            continue
        if s.startswith("*") or s.startswith("//"):
            continue
        if re.match(r"^(inline\s+)?subckt\s", low):
            lang = "spectre"
        elif low.startswith(".subckt"):
            lang = "spice"
        if lang == "spectre":
            if "//" in s:
                s = s.split("//", 1)[0].rstrip()
            if s:
                out.append(("spectre", s))
            continue
        if "$" in s:                         # Calibre $X=/$Y=/$[model] annotations
            s = s.split("$", 1)[0].rstrip()
        if s.startswith("+"):
            if out:
                out[-1] = (out[-1][0], out[-1][1] + " " + s[1:].strip())
            continue
        out.append(("spice", s))
    return out


def _spectre_nets(rest):
    """'(a b c) master p=1' or 'a b c master p=1' -> ([nets], master)"""
    m = re.match(r"^\(([^)]*)\)\s*(\S+)", rest)
    if m:
        return [_unesc(x) for x in m.group(1).split()], _unesc(m.group(2))
    t = [x for x in rest.split() if "=" not in x]
    return [_unesc(x) for x in t[:-1]], (_unesc(t[-1]) if t else "")


SPECTRE_SKIP = {"parameters", "include", "ahdl_include", "model", "section", "endsection",
                "library", "endlibrary", "simulatoroptions", "options", "save", "statistics",
                "real", "export", "check", "info", "tran", "dc", "ac", "noise", "pss", "pnoise"}


def parse_cdl(path):
    subckts, glob, cur = {}, set(), None
    for lang, line in _logical_lines(path):
        tok = line.split()
        key = tok[0].upper()
        if lang == "spectre":
            low = tok[0].lower()
            if low == "inline" and len(tok) > 1 and tok[1].lower() == "subckt":
                tok = tok[1:]; low = "subckt"
            if low == "subckt":
                m_ = re.match(r"^(?:inline\s+)?subckt\s+(\S+)\s*(.*)$", line, re.I)
                name = _unesc(m_.group(1))
                ports = re.sub(r"[()]", " ", m_.group(2)).split()
                cur = Subckt(name, [_unesc(x) for x in ports if "=" not in x])
                subckts[name.upper()] = cur
            elif low == "ends":
                cur = None
            elif low == "global":
                glob.update(_unesc(x) for x in tok[1:])
            elif cur is None or low in SPECTRE_SKIP:
                continue
            else:
                nets, master = _spectre_nets(line[len(tok[0]):].strip())
                if master.lower() in ("resistor", "res") and len(nets) >= 2:
                    cur.res.append((_unesc(tok[0]), nets[0], nets[1],
                                    _res_value([x for x in tok if x.lower().startswith("r=")])))
                elif master.lower() in PASSIVES:
                    cur.ignored += 1
                elif master:
                    cur.inst.append((_unesc(tok[0]), nets, master))
            continue
        if key == ".SUBCKT":
            cur = Subckt(tok[1], [t for t in tok[2:] if "=" not in t])
            subckts[tok[1].upper()] = cur
        elif key == ".ENDS":
            cur = None
        elif key == ".GLOBAL":
            glob.update(tok[1:])
        elif key == "*.PININFO":
            if cur is not None:
                for t in tok[1:]:
                    if ":" in t:
                        p, d = t.rsplit(":", 1)
                        cur.pininfo[p] = d.upper()[:1]
        elif cur is None:
            continue
        elif key.startswith("M"):
            if len(tok) >= 6:
                cur.mos.append((tok[0], tok[1], tok[2], tok[3], tok[4], tok[5]))
        elif key.startswith("X"):
            t = [x for x in tok[1:] if "=" not in x and x != "/"]
            if t:
                cur.inst.append((tok[0], t[:-1], t[-1]))
        elif key.startswith("R") and len(tok) >= 3:
            cur.res.append((tok[0], tok[1], tok[2], _res_value(tok[3:])))
        else:
            cur.ignored += 1
    return subckts, glob


# =============================================================================
# 2. Flatten
# =============================================================================
def flatten(subckts, glob, top, is_supply, pmos_re, nmos_re, res_cfg=None):
    """res_cfg: {"short": bool, "max": ohms or None, "regex": compiled or None}.
    With short on, each resistor joins its two nets (a wire), except resistors
    to a supply (pull-up / pull-down), between two pins, or above max."""
    trans, warn, res_list = [], [], []
    res_cfg = res_cfg or {}
    short, rmax, rre = res_cfg.get("short", False), res_cfg.get("max"), res_cfg.get("regex")

    def mostype(model):
        if pmos_re.search(model):
            return "p"
        if nmos_re.search(model):
            return "n"
        return None

    def rec(sc, netmap, prefix):
        def m(n):
            if n in netmap:
                return netmap[n]
            if n in glob or is_supply(n):
                return n
            return prefix + n

        n_ign = sc.ignored + (0 if short else len(sc.res))
        if n_ign:
            hint = ("; set \"short_resistors\": true to treat resistors as wires"
                    if sc.res and not short else "")
            warn.append(f"{sc.name}: ignored {n_ign} non-MOS device line(s) (R/C/D/Q){hint}")
        if short:
            for (rn, a, b, val) in sc.res:
                res_list.append((prefix + rn, m(a), m(b), val))
        for (_, d, g, s, _b, model) in sc.mos:
            t = mostype(model)
            if t is None:
                warn.append(f"{sc.name}: unknown MOS model '{model}' (adjust pmos/nmos regex)")
                continue
            trans.append((t, m(g), m(d), m(s)))
        for (iname, nets, cell) in sc.inst:
            sub = subckts.get(cell.upper())
            if sub is None:
                t = mostype(cell)
                if rre is not None and rre.search(cell) and len(nets) >= 2:
                    if short:                # resistor model used as an instance
                        res_list.append((prefix + iname, m(nets[0]), m(nets[1]), None))
                    else:
                        warn.append(f"{sc.name}: ignored resistor instance(s) of '{cell}'; set "
                                    "\"short_resistors\": true to treat resistors as wires")
                elif t and len(nets) >= 4:     # MOS as instance: (d g s b [..]) model
                    trans.append((t, m(nets[1]), m(nets[0]), m(nets[2])))
                else:
                    hint = ("; if it is a resistor, add it to \"resistor_regex\""
                            if re.search(r"^r|res", cell, re.I) and rre is None else "")
                    warn.append(f"master '{cell}' not in netlist and not a MOS model -> black box "
                                f"(outputs float = X){hint}; first seen in {sc.name}/{iname}")
                continue
            if len(nets) != len(sub.pins):
                warn.append(f"{sc.name}/{iname}: pin count mismatch with '{cell}', skipped")
                continue
            rec(sub, {p: m(n) for p, n in zip(sub.pins, nets)}, prefix + iname + "/")

    t = subckts[top.upper()]
    rec(t, {p: p for p in t.pins}, "")

    if res_list:
        top_pins, parent = set(t.pins), {}

        def find(x):
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        joined, kept = 0, defaultdict(list)
        for (rn, a, b, val) in res_list:
            ra, rb = find(a), find(b)
            if ra == rb:
                joined += 1
                continue
            if rmax is not None and val is not None and val > rmax:
                kept["value above short_resistors_max_ohms"].append(rn); continue
            if is_supply(ra) or is_supply(rb) or ra in glob or rb in glob:
                kept["connects to a supply (pull-up / pull-down)"].append(rn); continue
            pa, pb = ra in top_pins, rb in top_pins
            if pa and pb:
                kept["connects two pins"].append(rn); continue
            # surviving name: the pin, else the less hierarchical net
            if pa or (not pb and (ra.count("/"), len(ra), ra) <= (rb.count("/"), len(rb), rb)):
                parent[rb] = ra
            else:
                parent[ra] = rb
            joined += 1
        trans = [(ty, find(g), find(d), find(s_)) for (ty, g, d, s_) in trans]
        nv = sum(1 for r_ in res_list if r_[3] is None)
        warn.append(f"INFO joined {joined} resistor(s) as wires"
                    + (f" ({nv} without a parsed value)" if nv and rmax is not None else ""))
        for why, names in kept.items():
            warn.append(f"kept {len(names)} resistor(s) open, {why}: "
                        f"{' '.join(names[:4])}{' ...' if len(names) > 4 else ''}")
    seen, uw = set(), []
    for w_ in warn:                          # de-duplicate (one line per master / subckt)
        k_ = w_.split(";")[0]
        if k_ not in seen:
            seen.add(k_); uw.append(w_)
    return trans, uw


def flatten_supplies(subckts, glob, top, cfg, pmos_re, nmos_re, res_cfg=None):
    """Decide which nets are supplies, then flatten.
    -> (trans, warns, is_pwr, is_gnd, switched)

    Supplies: config "power"/"ground" lists and *.PININFO P/G; without those,
    the name patterns. A net that only LOOKS like a supply by name but is fed
    from a real supply through a transistor (VDD_SW behind a sleep header) is a
    switched rail: it is kept as an ordinary net, so the switch is analysed."""
    tsc = subckts[top.upper()]
    pwr_set, gnd_set = set(cfg.get("power", [])), set(cfg.get("ground", []))
    for p, d in tsc.pininfo.items():
        if d == "P": pwr_set.add(p)
        if d == "G": gnd_set.add(p)
    sw_p, sw_g = set(), set()
    name_pwr = lambda n: not pwr_set and bool(DEFAULT_PWR_RE.match(n))
    name_gnd = lambda n: not gnd_set and bool(DEFAULT_GND_RE.match(n))
    is_pwr = lambda n: n in pwr_set or (n not in sw_p and name_pwr(n))
    is_gnd = lambda n: n in gnd_set or (n not in sw_g and name_gnd(n))
    is_supply = lambda n: is_pwr(n) or is_gnd(n)
    anchored = set(tsc.pins) | set(glob)     # a pin or .GLOBAL net is a real rail
    trans, warns = flatten(subckts, glob, top, is_supply, pmos_re, nmos_re, res_cfg)
    for _ in range(8):                       # rails switched from switched rails
        new_p, new_g = set(), set()
        for (_, _, a, b) in trans:
            for x, y in ((a, b), (b, a)):
                if x in anchored:
                    continue
                if is_pwr(x) and name_pwr(x) and x not in pwr_set and \
                        ((is_pwr(y) and y in anchored) or y in sw_p):
                    new_p.add(x)
                if is_gnd(x) and name_gnd(x) and x not in gnd_set and \
                        ((is_gnd(y) and y in anchored) or y in sw_g):
                    new_g.add(x)
        if not new_p and not new_g:
            break
        sw_p |= new_p; sw_g |= new_g
        # still one net across the hierarchy (global by name), no longer a supply
        trans, warns = flatten(subckts, set(glob) | sw_p | sw_g, top, is_supply, pmos_re, nmos_re, res_cfg)
    for n in sorted(sw_p | sw_g):
        warns.append(f"INFO {n}: named like a supply but switched from one through a transistor -> "
                     "analysed as an internal net (list it under \"power\"/\"ground\" to force a supply)")
    return trans, warns, is_pwr, is_gnd, sw_p | sw_g


# =============================================================================
# 3. Channel-connected blocks + dependency graph
# =============================================================================
class CCB:
    __slots__ = ("id", "trans", "internal", "sources", "gate_in", "selfloop", "fb")

    def __init__(self, i):
        self.id, self.trans, self.internal = i, [], set()
        self.sources, self.gate_in, self.selfloop = set(), set(), False
        self.fb = None                       # cache for _fb_nets


def build_ccbs(trans, src_nets):
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (_, _, a, b) in trans:
        for n in (a, b):
            if n not in src_nets:
                find(n)
        if a not in src_nets and b not in src_nets:
            parent[find(a)] = find(b)

    groups, net2ccb = {}, {}
    for (t, g, a, b) in trans:
        anchor = a if a not in src_nets else b
        if anchor in src_nets:
            continue
        r = find(anchor)
        c = groups.get(r)
        if c is None:
            c = groups[r] = CCB(len(groups))
        c.trans.append((t, g, a, b))
        for n in (a, b):
            (c.sources if n in src_nets else c.internal).add(n)
    ccbs = list(groups.values())
    for c in ccbs:
        for n in c.internal:
            net2ccb[n] = c
    for c in ccbs:
        for (_, g, _, _) in c.trans:
            if g in c.internal:
                c.selfloop = True
            else:
                c.gate_in.add(g)
    return ccbs, net2ccb


def tarjan(nodes, succ):
    """Iterative Tarjan SCC. Returns SCCs in reverse topological order."""
    index, low, on, st, out, k = {}, {}, set(), [], [], 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = k; k += 1
        st.append(root); on.add(root)
        work = [(root, iter(succ[root]))]
        while work:
            v, it = work[-1]
            pushed = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = k; k += 1
                    st.append(w); on.add(w)
                    work.append((w, iter(succ[w])))
                    pushed = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if pushed:
                continue
            work.pop()
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = st.pop(); on.discard(w); comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out


# =============================================================================
# 4. Switch-level evaluation (3-valued, charge retention on floating nodes)
# =============================================================================
def eval_ccb(c, env):
    on_e, maybe_e = [], []
    for (t, g, a, b) in c.trans:
        gv = env.get(g, X)
        if gv == X:
            maybe_e.append((a, b))
        elif (t == "n") == (gv == 1):
            on_e.append((a, b))
            maybe_e.append((a, b))

    def reach(edges, seeds):
        adj = defaultdict(list)
        for a, b in edges:
            adj[a].append(b); adj[b].append(a)
        seen, stack = set(seeds), list(seeds)
        while stack:
            n = stack.pop()
            for m in adj[n]:
                if m not in seen:
                    seen.add(m)
                    if m in c.internal:      # never propagate *through* a source
                        stack.append(m)
        return seen

    sv = {s: env.get(s, X) for s in c.sources}
    d1 = reach(on_e, [s for s, v in sv.items() if v == 1])
    d0 = reach(on_e, [s for s, v in sv.items() if v == 0])
    p1 = reach(maybe_e, [s for s, v in sv.items() if v in (1, X)])
    p0 = reach(maybe_e, [s for s, v in sv.items() if v in (0, X)])
    changed = False
    for n in c.internal:
        old = env.get(n, X)
        if n not in p0 and n not in p1:
            v = old                          # floating: keeps its charge
        elif n in d1 and n not in p0:
            v = 1
        elif n in d0 and n not in p1:
            v = 0
        elif n not in p0 and old == 1:
            v = 1                            # maybe-connected to 1 only, holding 1
        elif n not in p1 and old == 0:
            v = 0
        else:
            v = X                            # contention or unknown
        if old != v or n not in env:
            env[n] = v
            changed = True
    return changed


def _fb_nets(cl):
    """Nets of a feedback group that drive gates inside the same group.
    Cached on the group's first block, so it can never be mixed up with a
    block of another netlist or another partition that has the same id."""
    cache = cl[0].fb
    if cache is None:
        cache = cl[0].fb = {}
    key_ = tuple(c.id for c in cl)
    if key_ not in cache:
        internal = {n for c in cl for n in c.internal}
        cache[key_] = sorted({g for c in cl for (_, g, _, _) in c.trans if g in internal})
    return cache[key_]


def _relax(cl, env):
    for _ in range(8 * len(cl) + 16):
        ch = False
        for c in cl:
            ch |= eval_ccb(c, env)
        if not ch:
            return True
    return False


def _resolve_fixed_point(cl, env, max_bits=10):
    """Loop still X: try every 0/1 assignment of its X feedback nets. If exactly
    one assignment is self-consistent (tie cell, diode-connected device, loop
    forced by its inputs) use it; two or more = real memory -> stays X.
    Only the loop's own gate nets decide this. Other nets of the group may be
    left floating (an isolated stack node of a NAND/NOR keeps unknown charge):
    that is no second state and must not block the answer."""
    fb = _fb_nets(cl)
    xs = [n for n in fb if env.get(n, X) == X]
    if not xs or len(xs) > max_bits:
        return
    internal = [n for c in cl for n in c.internal]
    found = None
    for a in range(1 << len(xs)):
        e = dict(env)
        for i, n in enumerate(xs):
            e[n] = (a >> i) & 1
        if not _relax(cl, e):
            continue
        if any(e.get(n, X) == X for n in fb):
            continue
        if any(e[n] != (a >> i) & 1 for i, n in enumerate(xs)):
            continue
        sig = tuple(e[n] for n in fb)
        if found is None:
            found = (sig, e)
        elif found[0] != sig:
            return                           # several stable states: memory
    if found is not None:
        for n in internal:
            env[n] = found[1].get(n, X)


def settle(env, groups, fresh=False):
    """groups: [(ccb_list, is_feedback)] in topological order."""
    for cl, fb in groups:
        if not fb:
            eval_ccb(cl[0], env)
            continue
        if fresh:
            for c in cl:
                for n in c.internal:
                    env[n] = X
        if not _relax(cl, env):              # oscillating loop (e.g. ring)
            for c in cl:
                for n in c.internal:
                    env[n] = X
            continue
        if any(env.get(n, X) == X for n in _fb_nets(cl)):
            _resolve_fixed_point(cl, env)


# =============================================================================
# 5. Boolean helpers (Quine-McCluskey + greedy cover)
# =============================================================================
def qm(ones, dcs, nv):
    if not ones:
        return []
    cur = {(m, 0) for m in set(ones) | set(dcs)}
    primes = set()
    while cur:
        nxt, used = set(), set()
        bymask = defaultdict(set)
        for v, mk in cur:
            bymask[mk].add(v)
        for mk, vs in bymask.items():
            for v in vs:
                for b in range(nv):
                    bit = 1 << b
                    if not (mk & bit) and not (v & bit) and (v | bit) in vs:
                        nxt.add((v, mk | bit))
                        used.add((v, mk)); used.add((v | bit, mk))
        primes |= cur - used
        cur = nxt
    left, chosen = set(ones), []
    for m in ones:
        ps = [p for p in primes if covers(p, m)]
        if len(ps) == 1 and ps[0] not in chosen:
            chosen.append(ps[0])
    for p in chosen:
        left -= {m for m in left if covers(p, m)}
    while left:
        best = max(primes, key=lambda p: (sum(covers(p, m) for m in left), bin(p[1]).count("1")))
        chosen.append(best)
        left -= {m for m in left if covers(best, m)}
    return chosen


def covers(p, m):
    return (m & ~p[1]) == (p[0] & ~p[1])


def sop_eval(cubes, m):
    return any(covers(c, m) for c in cubes)


def cube_str(cube, names):
    v, mk = cube
    lits = [(n if (v >> i) & 1 else "!" + n) for i, n in enumerate(names) if not (mk >> i) & 1]
    return " & ".join(lits) if lits else "1"


def sop_str(cubes, names):
    if not cubes:
        return "0"
    terms = [cube_str(c, names) for c in cubes]
    if "1" in terms:
        return "1"
    return " | ".join(f"({t})" if " & " in t and len(terms) > 1 else t for t in terms)


def state_str(m, names):
    return " & ".join(n if (m >> i) & 1 else "!" + n for i, n in enumerate(names))


def depend_cond(cubes, names, p, quantify=()):
    """States of the other variables (minus `quantify`, existentially removed)
    in which f(names) depends on p.  Returns (kept_names, minterm list)."""
    j = names.index(p)
    keep = [n for n in names if n != p and n not in quantify]
    kidx = [names.index(n) for n in keep]
    res = set()
    for m in range(1 << len(names)):
        if (m >> j) & 1:
            continue
        if sop_eval(cubes, m) != sop_eval(cubes, m | (1 << j)):
            res.add(sum(((m >> ki) & 1) << t for t, ki in enumerate(kidx)))
    return keep, sorted(res)


def when_from_states(states, names):
    if not states:
        return None
    s = sop_str(qm(states, [], len(names)), names)
    return "" if s == "1" else s


def tie_hints(tt, var, max_hints=6, max_x=4096, max_func_inputs=12):
    """Pins that, tied to one value, leave no unknown (X) state for an output.
    tt: truth table over `var` (bit i of the index = var[i]) with 0 / 1 / X / "Z".
    -> [{"tie": {pin: 0|1}, "function": str or None, "three_state": str, "inputs_left": n}]

    Nothing is simulated again: tying a pin selects half of the rows that are
    already there. Single pins first; pairs only when no single pin does it."""
    k = len(var)
    xs = [i for i, v in enumerate(tt) if v == X]
    if not xs or not k:
        return []
    ties = []
    all_and = all_or = xs[0]
    for i in xs:
        all_and &= i
        all_or |= i
    for b in range(k):
        if (all_and >> b) & 1:
            ties.append(((b, 0),))           # every X row has this pin at 1
        if not (all_or >> b) & 1:
            ties.append(((b, 1),))           # every X row has this pin at 0
    if not ties and k >= 2 and len(xs) <= max_x:
        seen = {}                            # (p, q) -> which of the 4 value pairs hold an X row
        for i in xs:
            for p_ in range(k):
                bp = ((i >> p_) & 1) * 2
                for q_ in range(p_ + 1, k):
                    key_ = (p_, q_)
                    seen[key_] = seen.get(key_, 0) | (1 << (bp + ((i >> q_) & 1)))
        for (p_, q_), mask in sorted(seen.items()):
            for vp in (0, 1):
                for vq in (0, 1):
                    if not (mask >> (vp * 2 + vq)) & 1:
                        ties.append(((p_, vp), (q_, vq)))
    hints = []
    for tie in ties:
        if len(hints) >= 4 * max_hints:
            break
        fixed = dict(tie)
        rest = [b for b in range(k) if b not in fixed]
        h = {"tie": {var[b]: v for b, v in tie}, "function": None, "inputs_left": len(rest)}
        if len(rest) <= max_func_inputs:
            names = [var[b] for b in rest]
            base = sum(v << b for b, v in fixed.items())
            ones, zs = [], []
            for m in range(1 << len(rest)):
                idx = base
                for j, b in enumerate(rest):
                    idx |= ((m >> j) & 1) << b
                if tt[idx] == 1:
                    ones.append(m)
                elif tt[idx] == "Z":
                    zs.append(m)
            if len(zs) == 1 << len(rest):
                continue                     # the output only floats there: no function
            h["function"] = sop_str(qm(ones, zs, len(rest)), names)
            if zs:
                h["three_state"] = sop_str(qm(zs, [], len(rest)), names)
        hints.append(h)
    hints.sort(key=lambda h: h["function"] in ("0", "1"))    # stable: constants last
    return hints[:max_hints]


def tie_hint_str(out, h):
    tie = " & ".join(f"{p}={v}" for p, v in h["tie"].items())
    if h.get("function") is None:
        return f"clean when {tie} (function not expanded: {h['inputs_left']} inputs left)"
    return f"clean when {tie}: {out} = {h['function']}" + \
        (f", three_state {h['three_state']}" if h.get("three_state") else "")


# =============================================================================
# 6. Sequential analysis
# =============================================================================
def analyze_sequential(out, var, pins, held_env, groups, cone_nets, storage_nets, cfg, prefer=(),
                       out_ccb=None, seen_cands=None):
    k = len(var)
    S = {"kind": None, "clocks": [], "async": {}, "notes": [], "arcs": [],
         "constraints": [], "function": None, "ff": None, "latch": None}
    vbit = {p: i for i, p in enumerate(var)}
    max_cfg = int(cfg.get("max_seq_configs", 50000))
    # Storage nets that can hold the state bit: nets that drive a gate (or the
    # output itself). Mid-stack nodes of series transistors only hold charge and
    # float during reset, so they are not state candidates.
    gate_nets = {g for cl, _ in groups for c in cl for (_, g, _, _) in c.trans}
    state_nets = [n for n in storage_nets if n in gate_nets or n == out] or list(storage_nets)
    loop_nets = [n for n in storage_nets if n in gate_nets] or list(storage_nets)
    # Derived candidates, used only when no single storage net carries the state
    # (redundant copies behind a voter): nets of "pure" blocks, i.e. non-feedback
    # blocks fed only by supplies / held constants on their channels and by
    # storage nets, constants or earlier pure nets on their gates. They are a
    # logic function of the storage alone. Topological order (nearest to the
    # storage first, sorted within a block) keeps the choice deterministic, so
    # Q and QN of one cell settle on the same net.
    const_nets = {n for n, v in held_env.items() if n not in var and v != X}
    pure, cand_set, derived_nets = set(storage_nets), set(state_nets), []
    for cl, fb in groups:                      # topological order
        if fb:
            continue
        c = cl[0]
        if all(s in const_nets for s in c.sources) and \
                all(g in pure or g in const_nets for g in c.gate_in):
            pure |= c.internal
            derived_nets += sorted(n for n in c.internal
                                   if (n in gate_nets or n == out) and n not in cand_set)

    def mk_env(u):
        e = dict(held_env)
        for i, p in enumerate(var):
            e[p] = (u >> i) & 1
        return e

    def key(env, u):
        return (u, tuple(env.get(n, X) for n in cone_nets))

    zmemo = {}

    def q_of(env):
        """output value; X while a tristate output floats (it only holds charge)"""
        v = env.get(out, X)
        if out_ccb is None or v == X:
            return v
        hit = zmemo.get(id(env))
        if hit is not None and hit[0] is env:
            return hit[1]
        hold = []
        for t_ in (0, 1):
            e2 = dict(env); e2[out] = t_
            eval_ccb(out_ccb, e2)
            hold.append(e2[out] == t_)
        r_ = X if all(hold) else v
        zmemo[id(env)] = (env, r_)          # keep env alive so its id is not reused
        return r_

    # ---- a. async detection from the all-X state (dominance-ordered) ----------
    def from_x(u):
        e = mk_env(u)
        settle(e, groups, fresh=True)
        return e

    asy = {}                                  # pin -> (active level, forced Q)
    tagged_async = {p: int(pins[p]["active"]) for p in var
                    if pins[p].get("type") == "async" and "active" in pins[p]}
    tagged_clock = [p for p in var if pins[p].get("type") == "clock"]
    progress = True
    while progress:
        progress = False
        for p in var:
            if p in asy or p in tagged_clock:
                continue
            i = vbit[p]
            for v in (0, 1):
                ok, c, const = True, None, None
                for u in range(1 << k):
                    if ((u >> i) & 1) != v:
                        continue
                    if any(((u >> vbit[a]) & 1) == av for a, (av, _) in asy.items()):
                        continue                    # dominant async held inactive
                    e = from_x(u)
                    q = q_of(e)
                    if q == X or (c is not None and q != c):
                        ok = False
                        break
                    c = q
                    # a real async pin forces the stored state itself to a constant,
                    # not only the output (an output gate such as CK & IQ also
                    # forces Q, but leaves the storage following the data)
                    sv = {n: e.get(n, X) for n in loop_nets}
                    if const is None:
                        const = {n: x for n, x in sv.items() if x != X}
                    else:
                        const = {n: x for n, x in const.items() if sv[n] == x}
                    if not const:
                        ok = False
                        break
                if ok and c is not None:
                    asy[p] = (v, c)
                    progress = True
                    break
    a_inactive = lambda u: all(((u >> vbit[a]) & 1) != av for a, (av, _) in asy.items())

    # ---- b. explore reachable configurations (single-input change) -----------
    configs, edges = {}, []
    queue = deque()
    rng = random.Random(1)

    def push(env, u):
        kk = key(env, u)
        if kk not in configs:
            if len(configs) >= max_cfg:
                return kk
            configs[kk] = env
            queue.append(kk)
        return kk

    for u in range(1 << k):
        push(from_x(u), u)
    for u in {0, (1 << k) - 1}:
        for s in range(8):                    # power-up seeds for reset-less state
            e = mk_env(u)
            for n in cone_nets:
                e[n] = 0 if s == 0 else 1 if s == 1 else rng.randint(0, 1)
            settle(e, groups)
            push(e, u)
    truncated = False
    while queue:
        kf = queue.popleft()
        env, u = configs[kf], kf[0]
        for i in range(k):
            u2 = u ^ (1 << i)
            e2 = dict(env)
            e2[var[i]] = (u2 >> i) & 1
            settle(e2, groups)
            k2 = push(e2, u2)
            if k2 not in configs:
                truncated = True
                continue
            edges.append((kf, i, k2))
    if truncated:
        S["notes"].append(f"exploration capped at {max_cfg} configurations (raise max_seq_configs)")

    # ---- b2. async pins the all-X start cannot show ---------------------------
    # From all-X, an internally generated clock (e.g. behind a clock gate) is X
    # and 3-valued simulation cannot see that a reset still wins. Check instead
    # from every reachable known state: switching p to v forces Q to one value
    # and some storage net to a constant, and Q stays there while p is held.
    seen_v = defaultdict(set)
    for e in configs.values():
        for n in loop_nets:
            seen_v[n].add(e.get(n, X))
    varying = [n for n in loop_nets if {0, 1} <= seen_v[n]]
    progress = True
    while progress:
        progress = False
        for p in var:
            if p in asy or p in tagged_clock:
                continue
            j = vbit[p]
            for v in (0, 1):
                ok, c, const = True, None, None
                for kf, i, kt in edges:
                    if i != j or ((kt[0] >> j) & 1) != v:
                        continue
                    if not (a_inactive(kf[0]) and a_inactive(kt[0])) or q_of(configs[kf]) == X:
                        continue
                    q = q_of(configs[kt])
                    if q == X or (c is not None and q != c):
                        ok = False; break
                    c = q
                    sv = {n: configs[kt].get(n, X) for n in varying}
                    const = ({n: x for n, x in sv.items() if x != X} if const is None
                             else {n: x for n, x in const.items() if sv[n] == x})
                    if not const:
                        ok = False; break
                if not ok or c is None:
                    continue
                # level-sensitive: Q == c in EVERY known state with p active. A clock
                # edge that loads a constant (D tied high) also forces Q, but Q can
                # be changed again (by a clear) while the clock stays at that level.
                for kk, e in configs.items():
                    if ((kk[0] >> j) & 1) != v or not a_inactive(kk[0]):
                        continue
                    if q_of(e) not in (c, X):
                        ok = False; break
                if ok:
                    asy[p] = (v, c)
                    progress = True
                    break

    for p, v in tagged_async.items():
        if p not in asy:
            S["notes"].append(f"{p} tagged async but not detected as forcing {out}; using tag")
            asy[p] = (v, X)
        elif asy[p][0] != v:
            S["notes"].append(f"{p}: tag says active={v}, detected active={asy[p][0]}; using tag")
            asy[p] = (v, asy[p][1])
    S["async"] = {p: {"active": v, "forces": VAL[c]} for p, (v, c) in asy.items()}
    a_inactive = lambda u: all(((u >> vbit[a]) & 1) != av for a, (av, _) in asy.items())

    def stor(kk):
        e = configs[kk]
        return tuple(e.get(n, X) for n in storage_nets)

    # ---- c. classify pin transitions -----------------------------------------
    ev = defaultdict(list)       # pin -> [(pdir, qdir, other_u, state_changed)]
    nochg = defaultdict(set)     # pin -> other_u where transition left Q unchanged (known)
    stor_chg = defaultdict(int)
    for kf, i, kt in edges:
        p = var[i]
        if p in asy:
            continue
        uf, ut = kf[0], kt[0]
        if not (a_inactive(uf) and a_inactive(ut)):
            continue
        sc = stor(kf) != stor(kt) and X not in stor(kt)
        if sc:
            stor_chg[p] += 1
        qf, qt = q_of(configs[kf]), q_of(configs[kt])
        if X in (qf, qt):
            continue
        pdir = (ut >> i) & 1
        if qf == qt:
            nochg[p].add((pdir, uf & ~(1 << i)))
            continue
        ev[p].append((pdir, qt, uf & ~(1 << i), sc))

    clocks = {}
    for p in var:
        if p in asy or not ev[p]:
            continue
        pd = {e[0] for e in ev[p]}
        nonunate = any(len({e[1] for e in ev[p] if e[0] == d}) > 1 for d in pd)
        if (nonunate or len(pd) == 1) and stor_chg[p] > 0:
            clocks[p] = sorted(pd, reverse=True)
    if not clocks and not tagged_clock:
        # Fallback for cells whose output does not move on the clock edge itself
        # (clock gates: GCK = CK & latched EN). A clock/enable pin makes the
        # storage opaque at one level: at that level no other pin can change it.
        lstor = lambda kk: [configs[kk].get(n, X) for n in loop_nets]
        for p in var:
            if p in asy:
                continue
            j, moves = vbit[p], {0: False, 1: False}
            for kf, i, kt in edges:
                if i == j or not (a_inactive(kf[0]) and a_inactive(kt[0])):
                    continue
                if any(x != y and X not in (x, y) for x, y in zip(lstor(kf), lstor(kt))):
                    moves[(kf[0] >> j) & 1] = True
            if moves[0] != moves[1] and stor_chg[p] > 0:
                clocks[p] = [0 if not moves[0] else 1]     # edge into the opaque level
    for p in tagged_clock:
        if p not in clocks:
            S["notes"].append(f"{p} tagged clock but no clock behaviour detected on {out}")
        e = pins[p].get("edge")
        clocks[p] = [1 if e == "rising" else 0] if e in ("rising", "falling") else clocks.get(p, [1])
    if tagged_clock:
        for p in list(clocks):
            if p not in tagged_clock:
                S["notes"].append(f"{p} also behaves like a clock (gated clock?) - tag overrides")
                del clocks[p]
    S["clocks"] = [{"pin": p, "edges": [EDGE[d] for d in ds]} for p, ds in clocks.items()]
    if not clocks:
        S["kind"] = "unknown"
        S["notes"].append("no clock found: output holds state but no input loads it "
                          "(check ties/tags, or a reset-only element)")
    clk = max(clocks, key=lambda p: len(ev[p])) if clocks else None
    if len(clocks) > 1:
        S["notes"].append(f"multiple clock-like pins {list(clocks)}; function extracted w.r.t. {clk}")

    # transparent (latch) detection: non-clock pin moving Q while clock at a level
    data_pins = [p for p in var if p not in asy and p not in clocks]
    lat_level = None
    if clk:
        ci = vbit[clk]
        for p in data_pins:
            trans_ev = [e for e in ev[p] if e[3]]
            if trans_ev:
                lv = {(e[2] >> ci) & 1 for e in trans_ev}
                if len(lv) == 1:
                    lat_level = lv.pop()
                    break

    # ---- d. function extraction: search storage nodes for the state bit -------
    # A storage net n (either polarity) is the state variable IQ if
    #   (1) it only moves on the capture event (flop: active clock edge;
    #       latch: while the enable is at its level),
    #   (2) its new value is a function of (data pins[, IQ]),
    #   (3) the output is a function of (data pins, IQ).
    # The candidate with the simplest output function wins. If no storage net
    # passes as a flop or latch, the derived nets (see above) get the same tests.
    names_d = data_pins
    nd = len(names_d)
    dbits = lambda u: sum(((u >> vbit[p]) & 1) << t for t, p in enumerate(names_d))
    # the output function may also use the clock pins (clock gate: GCK = CK & IQ)
    names_g = list(var)                        # incl. async pins: they may also gate Q
    n_act = lambda u: sum(((u >> vbit[a]) & 1) == av for a, (av, _) in asy.items())
    ng = len(names_g)
    gbits = lambda u: sum(((u >> vbit[p]) & 1) << t for t, p in enumerate(names_g))

    def find_state(kind, ci, lvl, cands):
        """kind: 'flop' (edge ci->lvl), 'latch' (transparent at ci==lvl) or
        'sr' (no clock: only async pins move the state). cands: nets to try."""
        best = None
        for n in cands:
            for pol in (0, 1):
                nv = lambda e: X if e.get(n, X) == X else e[n] ^ pol
                bad = False
                for kf, i, kt in edges:                                   # (1)
                    if not (a_inactive(kf[0]) and a_inactive(kt[0])):
                        continue
                    a_, b_ = nv(configs[kf]), nv(configs[kt])
                    if X in (a_, b_) or a_ == b_:
                        continue
                    if kind == "sr":
                        bad = True; break
                    if kind == "flop":
                        if not (i == ci and ((kt[0] >> ci) & 1) == lvl):
                            bad = True; break
                    elif ((kf[0] >> ci) & 1) != lvl and ((kt[0] >> ci) & 1) != lvl:
                        bad = True; break
                if bad:
                    continue
                tab = {}                                                   # (2)
                if kind == "flop":
                    for kf, i, kt in edges:
                        if i != ci or ((kt[0] >> ci) & 1) != lvl:
                            continue
                        if not (a_inactive(kf[0]) and a_inactive(kt[0])):
                            continue
                        a_, b_ = nv(configs[kf]), nv(configs[kt])
                        if X in (a_, b_):
                            continue
                        m = dbits(kf[0]) | (a_ << nd)
                        if tab.setdefault(m, b_) != b_:
                            bad = True; break
                elif kind == "latch":
                    for kk, e in configs.items():
                        if ((kk[0] >> ci) & 1) != lvl or not a_inactive(kk[0]):
                            continue
                        b_ = nv(e)
                        if b_ == X:
                            continue
                        if tab.setdefault(dbits(kk[0]), b_) != b_:
                            bad = True; break
                if bad or (not tab and kind != "sr"):
                    continue
                gt = {}                                                    # (3)
                for kk, e in configs.items():
                    if n_act(kk[0]) > 1:       # several async active: clear_preset_var
                        continue
                    s_, q = nv(e), q_of(e)
                    if X in (s_, q):
                        continue
                    m = gbits(kk[0]) | (s_ << ng)
                    if gt.setdefault(m, q) != q:
                        bad = True; break
                if bad or not gt:
                    continue
                gn = names_g + ["IQ"]
                g_cubes = qm([m for m, q in gt.items() if q == 1],
                             [m for m in range(1 << (ng + 1)) if m not in gt], ng + 1)
                g_str = sop_str(g_cubes, gn)
                if not re.search(r"\bIQ\b", g_str):
                    continue                  # output does not depend on this node
                if kind == "sr":
                    tn, t_cubes = [], []
                else:
                    tn = names_d + (["IQ"] if kind == "flop" else [])
                    t_cubes = qm([m for m, q in tab.items() if q == 1],
                                 [m for m in range(1 << len(tn)) if m not in tab], len(tn))
                if seen_cands is not None:     # nets where 'prefer' can break a tie
                    seen_cands.add(n)
                score = (g_str != "IQ", n not in prefer, len(g_str),
                         sop_str(t_cubes, tn).count("IQ"))
                if best is None or score < best[0]:
                    best = (score, n, pol, t_cubes, tn, g_cubes, gn, g_str)
        return best

    def fit_clocked(cands, ci, act, lat_level):
        """flop, else latch, over the candidate nets; fills S on success.
        Returns (find_state result or None, latch level)."""
        if lat_level is None:
            st = find_state("flop", ci, act, cands)
            if st:
                S["kind"] = "flop"
                S["ff"] = {"next_state": sop_str(st[3], st[4]),
                           "clocked_on": clk if act == 1 else "!" + clk}
                return st, lat_level
        # latch: level seen moving Q, else try the transparent level first
        for lv in ([lat_level] if lat_level is not None else [1 - act, act]):
            st = find_state("latch", ci, lv, cands)
            if st:
                S["kind"] = "latch"
                S["latch"] = {"enable": clk if lv == 1 else "!" + clk,
                              "data_in": sop_str(st[3], st[4])}
                clocks[clk] = [lv]                 # opening edge
                S["clocks"] = [{"pin": p, "edges": [EDGE[d] for d in ds]}
                               for p, ds in clocks.items()]
                return st, lv
        return None, lat_level

    st = None
    if clk:
        ci = vbit[clk]
        act = clocks[clk][0]
        st, lat_level = fit_clocked(state_nets, ci, act, lat_level)
        derived = False
        if st is None and derived_nets:
            # no single storage net carries the state: the same three tests on
            # nets that combine several storage nets (redundant / voted copies)
            st, lat_level = fit_clocked(derived_nets, ci, act, lat_level)
            derived = st is not None
        if st is None:
            lat_level = None
            S["kind"] = "multistate"
        else:
            S["state_node"] = ("!" if st[2] else "") + st[1]
            S["function"] = st[7]
            S["_cubes"], S["_names"] = st[3], st[4]
            if derived:
                S["notes"].append(f"IQ is a logic function of several storage nets "
                                  f"({S['state_node']}), e.g. redundant flops behind a voter: "
                                  "the model describes the combined bit")
    elif asy:
        # no clock, state set only by async pins (SR latch)
        st = find_state("sr", None, None, state_nets)
        if st:
            S["kind"] = "latch"
            S["latch"] = {}
            S["state_node"] = ("!" if st[2] else "") + st[1]
            S["function"] = st[7]
            S["notes"] = [n_ for n_ in S["notes"] if not n_.startswith("no clock found")]
            S["notes"].append("set/reset latch: no clock, state written only by the async pins")

    # async -> clear / preset expressions, classified by the forced value of IQ
    grp = S["ff"] or S["latch"]
    if grp is not None:
        sn, pol = st[1], st[2]
        iqv = lambda e: X if e.get(sn, X) == X else e[sn] ^ pol
        expr = lambda p: p if asy[p][0] == 1 else "!" + p
        clr, pre = [], []
        for p, (v, c) in asy.items():
            u = sum((((v if a == p else 1 - asy[a][0]) << vbit[a]) for a in asy))
            fv = iqv(from_x(u))
            if fv == X:                       # all-X start inconclusive: use known states
                vals = {iqv(configs[kt]) for kf, i, kt in edges
                        if i == vbit[p] and ((kt[0] >> vbit[p]) & 1) == v
                        and q_of(configs[kf]) != X
                        and all(((kt[0] >> vbit[a]) & 1) != asy[a][0] for a in asy if a != p)}
                vals.discard(X)
                if len(vals) == 1:
                    fv = vals.pop()
            (clr if fv == 0 else pre if fv == 1 else S["notes"].append(
                f"{p}: could not resolve forced IQ value") or []).append(p)
        if clr:
            grp["clear"] = " | ".join(expr(p) for p in clr)
        if pre:
            grp["preset"] = " | ".join(expr(p) for p in pre)
        if clr and pre:
            u = sum((asy[p][0] << vbit[p]) for p in clr + pre)
            e_ = from_x(u)
            # value of IQ while clear and preset are both active: when the output
            # is IQ itself use the pin value (that is what Liberty will predict)
            v1 = q_of(e_) if S["function"] == "IQ" else iqv(e_)
            grp["clear_preset_var1"] = {0: "L", 1: "H"}.get(v1, "X")
            S["_both_q"] = q_of(e_)

    # ---- e. arcs --------------------------------------------------------------
    arcs, cons = S["arcs"], S["constraints"]

    def g_arcs(p):
        """combinational arcs p -> out from the output function g(pins, IQ)"""
        g_cubes, gn = st[5], st[6]
        keep, all_sts = depend_cond(g_cubes, gn, p)
        if not all_sts:
            return False
        j = gn.index(p)
        kidx = [gn.index(n) for n in keep]
        pos, neg = set(), set()
        for m in range(1 << len(gn)):
            if (m >> j) & 1:
                continue
            y0, y1 = sop_eval(g_cubes, m), sop_eval(g_cubes, m | (1 << j))
            if y0 != y1:
                mm = sum(((m >> ki) & 1) << t for t, ki in enumerate(kidx))
                (pos if y1 else neg).add(mm)
        for sense, sts in (("positive_unate", pos), ("negative_unate", neg)):
            if not sts:
                continue
            cond_iq = when_from_states(sorted(sts), keep)
            on_iq = bool(re.search(r"\bIQ\b", cond_iq or ""))
            kp = [n for n in keep if n != "IQ"]
            proj = sorted({sum(((m >> keep.index(n)) & 1) << t for t, n in enumerate(kp)) for m in sts})
            w = when_from_states(proj, kp) or ""
            arcs.append({"related_pin": p, "pin": out, "timing_type": "combinational",
                         "timing_sense": sense, "when": w,
                         **({"note": f"sensitized when {cond_iq}"} if on_iq else {})})
            if on_iq:
                S["notes"].append(f"{p}->{out} is sensitized when {cond_iq} (internal state; "
                                  "Liberty 'when' can only name pins)")
        return True

    for c, ds in clocks.items():
        # clock that also appears in the output function (clock gate): the
        # output follows the clock combinationally -> combinational arc
        if st is not None and c in st[6] and g_arcs(c):
            continue
        for d in ds:
            arcs.append({"related_pin": c, "pin": out, "timing_type": f"{EDGE[d]}_edge",
                         "timing_sense": "non_unate", "when": ""})
    for p, (v, c) in asy.items():
        if st is not None and p in st[6] and g_arcs(p):
            S["notes"].append(f"{p} also gates {out} directly (it is in the output function): "
                              "arc modelled as combinational")
            continue
        tt = "clear" if c == 0 else "preset" if c == 1 else "clear/preset"
        arcs.append({"related_pin": p, "pin": out, "timing_type": tt,
                     "timing_sense": "positive_unate" if v == c else "negative_unate", "when": ""})
    others_of = lambda p: [q for q in var if q != p]
    for p in data_pins:
        if st is not None and S["kind"] == "flop":
            # output logic after the flop: arcs from the output function g(pins, IQ)
            g_arcs(p)
            continue
        if not ev[p]:                          # latch transparency / unknown: from events
            continue
        oth = others_of(p)
        def om(u):
            return sum(((u >> vbit[q]) & 1) << t for t, q in enumerate(oth))
        pos = sorted({om(e[2]) for e in ev[p] if e[0] == e[1]})
        neg = sorted({om(e[2]) for e in ev[p] if e[0] != e[1]})
        state_dep = any(o in {x[1] for x in nochg[p]} for o in {e[2] for e in ev[p]})
        for sense, sts in (("positive_unate", pos), ("negative_unate", neg)):
            for m in sts:
                arcs.append({"related_pin": p, "pin": out, "timing_type": "combinational",
                             "timing_sense": sense, "when": state_str(m, oth),
                             **({"note": "also depends on internal state"} if state_dep else {})})
        if state_dep:
            S["notes"].append(f"{p}->{out} arc also depends on internal state "
                              "(Liberty 'when' can only name pins)")


    if clk:
        cap = clocks[clk][0] if S["kind"] != "latch" else 1 - lat_level   # capture edge
        cap_s = EDGE[cap]
        if S.get("_cubes") is not None:
            names = S["_names"]
            for p in data_pins:
                keep, sts = depend_cond(S["_cubes"], names, p, quantify=("IQ",))
                if not sts:
                    continue
                w = when_from_states(sts, keep)
                for t in ("setup", "hold"):
                    cons.append({"pin": p, "related_pin": clk, "timing_type": f"{t}_{cap_s}",
                                 "when": w or ""})
        else:                                 # multistate: find pins that steer the state
            ci = vbit[clk]
            act = clocks[clk][0]
            infl = set()
            pre = [kk for kk in configs if ((kk[0] >> ci) & 1) != act and a_inactive(kk[0])]
            rng.shuffle(pre)
            for kk in pre[:400]:
                base = dict(configs[kk])
                e0 = dict(base); e0[clk] = act; settle(e0, groups)
                for p in data_pins:
                    if p in infl:
                        continue
                    e1 = dict(base); e1[p] = 1 - base[p]; settle(e1, groups)
                    e1[clk] = act; settle(e1, groups)
                    s0 = [e0.get(n, X) for n in storage_nets]
                    s1 = [e1.get(n, X) for n in storage_nets]
                    if X not in s0 and X not in s1 and s0 != s1:
                        infl.add(p)
            for p in data_pins:
                if p in infl:
                    for t in ("setup", "hold"):
                        cons.append({"pin": p, "related_pin": clk, "timing_type": f"{t}_{cap_s}",
                                     "when": ""})
            S["notes"].append("hidden state (counter/divider): Q+ is not a function of inputs and Q "
                              "-> timing-only model (no function), verify reset state/mode")
        for p in asy:
            for t in ("recovery", "removal"):
                cons.append({"pin": p, "related_pin": clk, "timing_type": f"{t}_{cap_s}", "when": "",
                             **({"note": "latch: verify reference edge"} if S["kind"] == "latch" else {})})
        cons.append({"pin": clk, "related_pin": clk, "timing_type": "min_pulse_width", "when": ""})
    for p in asy:
        cons.append({"pin": p, "related_pin": p, "timing_type": "min_pulse_width", "when": ""})

    if clk and S["kind"] in ("flop", "latch"):     # the tagged clock did turn out to be one
        S["notes"] = [n_ for n_ in S["notes"]
                      if n_ != f"{clk} tagged clock but no clock behaviour detected on {out}"]
    S.pop("_cubes", None); S.pop("_names", None)
    S["configs_explored"] = len(configs)
    return S



# =============================================================================
# Pin-name patterns:  exact, bus ranges  A<3:0> / A[3:0] / A<0:3>,  globs  A<*>
# Bus brackets are interchangeable: A[2] in the config matches A<2> in the CDL.
# =============================================================================
_RANGE = re.compile(r"^(.*?)[<\[](\d+):(\d+)[>\]](.*)$")


def _norm_bus(name):
    return re.sub(r"\[(\d+)\]", r"<\1>", name)


def expand_pattern(pat):
    m = _RANGE.match(pat)
    if not m:
        return [pat]
    base, a, b, rest = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
    step = 1 if b >= a else -1
    out = []
    for i in range(a, b + step, step):
        out += expand_pattern(f"{base}<{i}>{rest}")
    return out


def pin_match(pin, pat):
    pn = _norm_bus(pin)
    for p in expand_pattern(pat):
        p = _norm_bus(p)
        if pn == p:
            return True
        if "*" in p or "?" in p:
            if fnmatch.fnmatchcase(pn, p.replace("[", "[[]")):
                return True
    return False

# =============================================================================
# Main
# =============================================================================
def parse_value(v):
    """int, '0b0101', '0x5', "4'b0101", "4'h5", "4'd5" -> int"""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    t = str(v).strip().lower().replace("_", "")
    m = re.match(r"^\d*'([bhdo])([0-9a-f]+)$", t)
    if m:
        return int(m.group(2), {"b": 2, "h": 16, "d": 10, "o": 8}[m.group(1)])
    return int(t, 0)


def bit_value(pat, pin, value):
    """Value of one pin when `pat` (e.g. DIV[3:0]) is assigned `value`."""
    m = _RANGE.match(pat)
    idx = re.search(r"[<\[](\d+)[>\]]\s*$", pin)
    if value in (0, 1) and not m:
        return value
    if idx is None:
        raise SystemExit(f"config '{pat}': value {value} is a bus code but pin '{pin}' has no bit index")
    lsb = min(int(m.group(2)), int(m.group(3))) if m else 0
    width = abs(int(m.group(2)) - int(m.group(3))) + 1 if m else None
    if width is not None and value >= (1 << width):
        raise SystemExit(f"config '{pat}': value {value} does not fit in {width} bits")
    return (value >> (int(idx.group(1)) - lsb)) & 1


def expand_modes(cfg):
    """'values': [...] on any pin pattern -> list of (label, cfg) per combination."""
    import itertools
    multi = [(pat, a) for pat, a in cfg.get("pins", {}).items() if "values" in a]
    if not multi:
        return [("", cfg)]
    combos = list(itertools.product(*[[parse_value(v) for v in a["values"]] for _, a in multi]))
    if len(combos) > int(cfg.get("max_modes", 64)):
        raise SystemExit(f"{len(combos)} modes > max_modes={cfg.get('max_modes', 64)}")
    out = []
    for combo in combos:
        c = json.loads(json.dumps(cfg))
        lbl = []
        for (pat, a), v in zip(multi, combo):
            c["pins"][pat] = {k: x for k, x in a.items() if k != "values"}
            c["pins"][pat]["value"] = v
            c["pins"][pat].setdefault("type", "static")
            lbl.append(f"{re.sub(r'[^A-Za-z0-9]+', '', pat.split('[')[0].split('<')[0])}={v}")
        out.append(("_".join(lbl), c))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cdl")
    ap.add_argument("-c", "--config", help="JSON designer config")
    ap.add_argument("-t", "--top", help="top subckt (default: config 'top' or last uninstantiated subckt)")
    ap.add_argument("-o", "--outdir", default="cdl2arcs_out")
    ap.add_argument("--merge-when", action="store_true",
                    help="combinational: one arc per minimised cube instead of per full state")
    ap.add_argument("-j", "--jobs", type=int, default=0,
                    help="CPU cores to use (default 0 = all available, 1 = no worker processes)")
    args = ap.parse_args()

    cfg = {}
    if args.config:
        with open(args.config) as f:
            cfg = json.load(f)

    try:
        run_modes(args, expand_modes(cfg), args.outdir, args.jobs)
    except KeyboardInterrupt:
        sys.exit("interrupted")


def describe(r):
    S = r.get("seq")
    if S:
        g = S["ff"] or S["latch"]
        core = ", ".join(f"{k}={v}" for k, v in g.items()) if g else "timing-only"
        return f"{S['kind']}: {core}; out={S['function'] or '-'}"
    return r["function"] or f"(no function, {r['x_states']} X states)"


def write_mode_summary(top, summary, outdir):
    L = [f"Mode comparison for {top}", ""]
    outs = list(summary[0][1].keys())
    for out in outs:
        L.append(f"OUTPUT {out}")
        descs = [(lbl, describe(res[out]), len(res[out]["arcs"]) + len(res[out].get("constraints", [])))
                 for lbl, res in summary]
        same = len({d for _, d, _ in descs}) == 1
        for lbl, d, n in descs:
            L.append(f"  {lbl:<24} {d}   [{n} arcs+constraints]")
        L.append("  -> identical in all modes" if same else "  -> DIFFERS between modes")
        L.append("")
    txt = "\n".join(L)
    print(txt)
    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, f"{top}.modes.txt"), "w") as f:
        f.write(txt + "\n")
    print(f"wrote {top}.modes.txt and mode_*/ -> {outdir}")


# =============================================================================
# Parallel helpers (multicore build)
# =============================================================================
# Python runs one thread of Python code at a time, so the work goes to forked
# worker processes. Fork shares the parsed netlist with the workers for free
# (nothing is copied up front); only each worker's result is sent back.
# Without fork (Windows) everything runs on one core.
_WORK = None            # per-output analysis function, inherited by forked workers
_MODE_JOB = None        # (args, outdir, jobs per mode), inherited by forked workers


def available_cores():
    try:
        return len(os.sched_getaffinity(0))   # respects LSF/SLURM/taskset limits
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def resolve_jobs(jobs):
    """jobs <= 0 or None -> all available cores"""
    return available_cores() if not jobs or jobs <= 0 else int(jobs)


_ACTIVE = []            # worker pools this process has running


def _kill_workers(pool):
    for p in list((getattr(pool, "_processes", None) or {}).values()):
        try:
            p.terminate()                   # SIGTERM: the worker ends its own workers first
        except Exception:
            pass


def _on_term(signum=None, frame=None):
    """End this process and every worker below it (kill, lost parent)."""
    for pool in list(_ACTIVE):
        _kill_workers(pool)
    os._exit(143)


def exit_with_parent(parent=None, interval=2.0):
    """End this process, and its workers, if its parent process goes away.
    Without this, workers of a killed run would keep computing on their own."""
    import signal
    parent = parent or os.getppid()

    def check(signum, frame):
        if os.getppid() != parent:
            _on_term()
    try:
        signal.signal(signal.SIGALRM, check)
        signal.setitimer(signal.ITIMER_REAL, interval, interval)
    except (AttributeError, ValueError, OSError):
        pass                                 # no timers here (Windows / not the main thread)


def _worker_init(parent):
    import signal
    del _ACTIVE[:]                           # the parent's pools are not this worker's
    signal.signal(signal.SIGINT, signal.SIG_IGN)   # Ctrl-C: the top process ends the workers
    signal.signal(signal.SIGTERM, _on_term)
    exit_with_parent(parent)


def _fork_pool(workers):
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    if workers < 2 or "fork" not in mp.get_all_start_methods() or mp.current_process().daemon:
        return None
    return ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("fork"),
                               initializer=_worker_init, initargs=(os.getpid(),))


class _guard:
    """While a pool runs: on an error or Ctrl-C end its workers at once instead
    of waiting for queued work, and make `kill` of this process end them too."""
    def __init__(self, pool):
        self.pool, self.old = pool, self

    def __enter__(self):
        import signal
        _ACTIVE.append(self.pool)
        try:
            self.old = signal.signal(signal.SIGTERM, _on_term)
        except ValueError:                   # not the main thread
            pass
        return self

    def __exit__(self, etype, exc, tb):
        import signal
        if etype is not None:
            _kill_workers(self.pool)
        _ACTIVE.remove(self.pool)
        if self.old is not self and self.old is not None:
            signal.signal(signal.SIGTERM, self.old)
        return False


def _pool_errors():
    from concurrent.futures.process import BrokenProcessPool
    import pickle
    return (BrokenProcessPool, OSError, pickle.PicklingError)


def _work_output(out):
    cands = set()
    return out, _WORK(out, (), cands), cands


def _analyze_parallel(analyze, outputs, jobs):
    """{out: (result, candidate state nets)}, or None if workers are unavailable"""
    global _WORK
    pool = _fork_pool(min(jobs, len(outputs)))
    if pool is None:
        return None
    _WORK = analyze
    try:
        with pool, _guard(pool):
            return {o: (r, c) for o, r, c in pool.map(_work_output, outputs)}
    except _pool_errors() as e:
        print(f"WARN parallel workers failed ({e.__class__.__name__}: {e}); running on one core",
              file=sys.stderr)
        return None
    finally:
        _WORK = None


def _work_mode(label, c):
    import contextlib
    import io
    args, outdir, jobs = _MODE_JOB
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        top, res = run(args, c, os.path.join(outdir, f"mode_{label}"), jobs)
    return buf.getvalue(), top, res


def run_modes(args, modes, outdir, jobs=0):
    """Run every mode (one, or a sweep) and write the mode summary.
    Modes run in parallel; cores left over go to the outputs inside each mode."""
    global _MODE_JOB
    jobs = resolve_jobs(jobs)
    if len(modes) == 1:
        return run(args, modes[0][1], outdir, jobs)

    def header(label):
        print("=" * 78)
        print(f"MODE {label}")
        print("=" * 78)

    workers = min(jobs, len(modes))
    pool = _fork_pool(workers)
    summary, top = [], None
    if pool is not None:
        _MODE_JOB = (args, outdir, max(1, jobs // workers))
        print(f"running {len(modes)} modes on {workers} cores "
              f"({_MODE_JOB[2]} core(s) per mode for its outputs)", flush=True)
        try:
            with pool, _guard(pool):
                futs = [pool.submit(_work_mode, label, c) for label, c in modes]
                for (label, _), f in zip(modes, futs):     # print in mode order
                    text, top, res = f.result()
                    header(label)
                    sys.stdout.write(text)
                    print(flush=True)
                    summary.append((label, res))
        except _pool_errors() as e:
            print(f"WARN parallel workers failed ({e.__class__.__name__}: {e}); "
                  "running the modes one by one", flush=True)
            summary = []
        finally:
            _MODE_JOB = None
    if not summary:
        for label, c in modes:
            header(label)
            top, res = run(args, c, os.path.join(outdir, f"mode_{label}"), jobs)
            summary.append((label, res))
            print(flush=True)
    write_mode_summary(top, summary, outdir)
    return top, summary


def run(args, cfg, outdir, jobs=1):
    subckts, glob = parse_cdl(args.cdl)
    if not subckts:
        sys.exit("no .SUBCKT found")
    top = args.top or cfg.get("top")
    if not top:
        used = {c.upper() for s in subckts.values() for (_, _, c) in s.inst}
        cands = [s.name for s in subckts.values() if s.name.upper() not in used]
        top = cands[-1] if cands else list(subckts.values())[-1].name
    if top.upper() not in subckts:
        sys.exit(f"top '{top}' not found")
    tsc = subckts[top.upper()]

    pmos_re = re.compile(cfg.get("pmos_regex", r"pch|pmos|pfet|^p"), re.I)
    nmos_re = re.compile(cfg.get("nmos_regex", r"nch|nmos|nfet|^n"), re.I)
    rmax = cfg.get("short_resistors_max_ohms")
    res_cfg = {"short": bool(cfg.get("short_resistors", False)),
               "max": parse_ohms(rmax) if rmax is not None else None,
               "regex": re.compile(cfg["resistor_regex"], re.I) if cfg.get("resistor_regex") else None}
    if rmax is not None and res_cfg["max"] is None:
        sys.exit(f"short_resistors_max_ohms: cannot read value '{rmax}'")
    trans, warns, is_pwr, is_gnd, _ = flatten_supplies(subckts, glob, top, cfg, pmos_re, nmos_re, res_cfg)
    is_supply = lambda n: is_pwr(n) or is_gnd(n)

    # ---- pin attributes ------------------------------------------------------
    pin_cfg = cfg.get("pins", {})
    unmatched = set(pin_cfg)

    def attr(pin):
        for pat, a in pin_cfg.items():
            if pin_match(pin, pat):
                unmatched.discard(pat)
                return pat, a
        return None, {}

    on_gate = {g for (_, g, _, _) in trans}
    on_chan = {n for (_, _, a, b) in trans for n in (a, b)}
    chan_adj = defaultdict(set)              # used for direction guessing only
    for (t_, g_, a_, b_) in trans:
        if (t_ == "n" and is_gnd(g_)) or (t_ == "p" and is_pwr(g_)):
            continue                         # gate tied off (ESD clamp, dummy): never conducts
        chan_adj[a_].add(b_); chan_adj[b_].add(a_)
    top_pins = set(tsc.pins)

    def drives(pin):
        """Output if the pin reaches a supply through a pull-up/pull-down stack
        (intermediate nets drive no gate and are not pins). A pin that only
        enters through a transmission gate into a storage/logic node is an input."""
        seen, st = {pin}, [pin]
        while st:
            n = st.pop()
            for m_ in chan_adj[n]:
                if m_ in seen:
                    continue
                if is_supply(m_):
                    return True
                seen.add(m_)
                if m_ not in top_pins and m_ not in on_gate:
                    st.append(m_)
        return False
    pins = {}
    for p in tsc.pins:
        if is_supply(p):
            pins[p] = {"dir": "power" if is_pwr(p) else "ground"}
            continue
        d = {"I": "input", "O": "output", "B": "inout"}.get(tsc.pininfo.get(p, ""), None)
        pat, a = attr(p)
        if "dir" in a:
            d = a["dir"]
        inferred = d is None
        if d is None:
            d = "output" if drives(p) else "input"
        pins[p] = {"dir": d, "type": a.get("type", "data"), "inferred": inferred}
        if "value" in a:
            pins[p]["value"] = bit_value(pat, p, parse_value(a["value"]))
        for kk in ("edge", "active"):
            if kk in a:
                pins[p][kk] = a[kk]
    inputs = [p for p, a in pins.items() if a["dir"] == "input"]
    outputs = [p for p, a in pins.items() if a["dir"] in ("output", "inout")]
    if cfg.get("outputs"):
        outputs = [p for p in outputs if any(pin_match(p, q) for q in cfg["outputs"])]

    supplies = {n for n in on_gate | on_chan | set(tsc.pins) if is_supply(n)}

    def partition(cut):
        """stages, feedback loops and evaluation order, with the pins in `cut`
        as ideal sources (the channel graph is cut there)"""
        ccbs, net2ccb = build_ccbs(trans, supplies | cut)
        succ = {c.id: set() for c in ccbs}
        for c in ccbs:
            for g in c.gate_in:
                if g in net2ccb and net2ccb[g] is not c:
                    succ[net2ccb[g].id].add(c.id)
        sccs = list(reversed(tarjan([c.id for c in ccbs], succ)))
        comp_of, fb_comps = {}, set()
        for i, comp in enumerate(sccs):
            for cid in comp:
                comp_of[cid] = i
            if len(comp) > 1 or ccbs[comp[0]].selfloop:
                fb_comps.add(i)
        return ccbs, net2ccb, sccs, comp_of, fb_comps, cut

    # A bidirectional pin is driven from outside whenever its own driver is off,
    # so it is an input for every other output, and a driven net only for its
    # own function: one partition with all inout pins cut, plus one per inout
    # output where that pin alone is left to its driver.
    inouts = [p for p, a in pins.items() if a["dir"] == "inout"]
    parts = {None: partition(set(inputs) | set(inouts))}
    for p in inouts:
        if p in outputs:
            parts[p] = partition(set(inputs) | (set(inouts) - {p}))
    ccbs, net2ccb, sccs, comp_of, fb_comps, _ = parts[None]
    base_env = {n: (1 if is_pwr(n) else 0) for n in supplies}

    results, report = {}, []
    chosen_state = set()        # state nets already used by an output (Q/QN share one)
    W = report.append
    W(f"cell {top}: {len(trans)} transistors, {len(ccbs)} CCBs, {len(fb_comps)} feedback loop(s)")
    for w in warns:
        W("  " + w if w.startswith("INFO ") else "  WARN " + w)
    for pat in sorted(unmatched):
        W(f"  WARN config pin pattern '{pat}' matched no pin")
    if inouts:
        W(f"  INFO bidirectional pin(s) {' '.join(inouts)}: an input for the other outputs, "
          "a driven net for their own function")
    inf = [(p, a["dir"]) for p, a in pins.items() if a.get("inferred")]
    if inf:
        W("  WARN no *.PININFO: directions inferred -> check, override with \"dir\" in config")
        for dname in ("input", "output"):
            ps = [p for p, d_ in inf if d_ == dname]
            if ps:
                W(f"       {dname}s: {' '.join(ps)}")
    max_k = int(cfg.get("max_cone_inputs", 16))
    max_ks = int(cfg.get("max_seq_inputs", 10))

    def analyze(out, prefer, cands=None):
        """analyse one output. prefer: state nets already used by earlier
        outputs; cands (a set) collects the nets where prefer can matter."""
        r = {"cone_inputs": [], "variables": [], "held": {}, "sequential": False,
             "function": None, "x_states": 0, "arcs": [], "summary": {}, "notes": []}
        ccbs, net2ccb, sccs, comp_of, fb_comps, cut = parts.get(out, parts[None])
        if out not in net2ccb:
            r["notes"].append("output not driven by any transistor channel (passthrough / unconnected)")
            return r
        seen_c, cone_pi, stack = set(), set(), [net2ccb[out]]
        while stack:
            c = stack.pop()
            if c.id in seen_c:
                continue
            seen_c.add(c.id)
            for n in c.gate_in | c.sources:
                if n in supplies:
                    continue
                if n in cut:
                    cone_pi.add(n)
                elif n in net2ccb:
                    stack.append(net2ccb[n])
        r["sequential"] = any(comp_of[cid] in fb_comps for cid in seen_c)
        r["cone_inputs"] = sorted(cone_pi, key=tsc.pins.index)
        var = [p for p in r["cone_inputs"] if pins[p]["type"] not in ("analog", "static")]
        for p in r["cone_inputs"]:
            if pins[p]["type"] in ("analog", "static"):
                r["held"][p] = VAL[pins[p].get("value", X)]
        r["variables"] = var
        k = len(var)
        groups = []
        for i, comp in enumerate(sccs):
            if any(cid in seen_c for cid in comp):
                groups.append(([ccbs[cid] for cid in comp], i in fb_comps))
        held_env = dict(base_env)
        for p in r["cone_inputs"]:
            if p not in var:
                held_env[p] = pins[p].get("value", X)
        r["loops"] = [{"nets": _fb_nets(cl)[:6] + (["..."] if len(_fb_nets(cl)) > 6 else []),
                       "transistors": sum(len(c.trans) for c in cl)} for cl, fb in groups if fb]

        def x_probe():
            """one input vector + the cone nets that are X there (for the report)"""
            for idx in range(1 << k):
                e = dict(held_env)
                for i, p_ in enumerate(var):
                    e[p_] = (idx >> i) & 1
                settle(e, groups, fresh=True)
                if e.get(out, X) == X:
                    xn = sorted(n for cl, _ in groups for c in cl for n in c.internal if e.get(n, X) == X)
                    return {"vector": state_str(idx, var) if var else "(no variable inputs)",
                            "x_nets": xn[:10] + (["..."] if len(xn) > 10 else [])}
            return None

        # Behavioural classification: evaluate as combinational first. Loops that
        # resolve to a single value (tie cells, forced loops) stay combinational;
        # only states that keep X (memory) send the output to sequential analysis.
        structural_loop = r["sequential"]
        r["sequential"] = False
        cone_nets = sorted({n for cl, _ in groups for c in cl for n in c.internal})
        storage = sorted({n for cl, fb in groups if fb for c in cl for n in c.internal}) or cone_nets

        # ------------------------- combinational ------------------------------
        if k > max_k:
            r["notes"].append(f"{k} variable cone inputs > max_cone_inputs={max_k}; tag config buses as static")
            return r
        tt, floating = [], []
        oc = net2ccb[out]
        for idx in range(1 << k):
            env = dict(held_env)
            for i, p in enumerate(var):
                env[p] = (idx >> i) & 1
            settle(env, groups, fresh=True)
            tt.append(env.get(out, X))
            if tt[-1] == X:                    # is the output net itself floating?
                hold = []
                for v in (0, 1):
                    e2 = dict(env); e2[out] = v
                    eval_ccb(oc, e2)
                    hold.append(e2[out] == v)
                if all(hold):
                    floating.append(idx)
        ones = [i for i, v in enumerate(tt) if v == 1]
        r["x_states"] = sum(v == X for v in tt)
        if floating:
            r["three_state"] = sop_str(qm(floating, [], k), var)
            tri_pins = [p for p in var if depend_cond(qm(floating, [], k), var, p)[1]]
            for i in floating:
                tt[i] = "Z"
            r["x_states"] -= len(floating)
            dcs = floating
            if r["x_states"] == 0:
                r["function"] = sop_str(qm(ones, dcs, k), var)
            for p in tri_pins:
                for t in ("three_state_enable", "three_state_disable"):
                    r["arcs"].append({"related_pin": p, "pin": out, "timing_type": t,
                                      "timing_sense": "non_unate", "when": ""})
        def holds_charge():
            """Is any X state memory? Then the output keeps a definite value once
            the nets start from one (a floating node keeps its charge).
            Contention, or a pin held unknown, gives X from every start: that is
            not storage and must not be fitted with a latch."""
            for idx in range(1 << k):
                if tt[idx] != X:
                    continue
                for init in (0, 1):
                    e = dict(held_env)
                    for i, p_ in enumerate(var):
                        e[p_] = (idx >> i) & 1
                    for n in cone_nets:
                        e[n] = init
                    settle(e, groups)
                    if e.get(out, X) != X:
                        return True
            return False

        if r["x_states"] and k <= max_ks and (structural_loop or holds_charge()):
            # X states remain: storage (static loop or dynamic charge)
            S = analyze_sequential(out, var, pins, held_env, groups, cone_nets, storage, cfg,
                                   prefer=prefer, out_ccb=oc if floating else None, seen_cands=cands)
            if S["kind"] in ("flop", "latch") or (S["kind"] == "multistate" and S["clocks"]) \
                    or structural_loop:
                if not structural_loop:
                    S["notes"].insert(0, "dynamic storage (no feedback loop): state held as charge - "
                                         "retention depends on leakage / min frequency")
                tri_arcs = [a for a in r["arcs"] if a["timing_type"].startswith("three_state")]
                if r.get("three_state") and S.get("state_node", "").lstrip("!") == out:
                    # the output net is the storage node itself (dynamic C2MOS
                    # output): it floats to hold the state, it is not a tristate
                    r.pop("three_state")
                    tri_arcs = []
                r.update(sequential=True, seq=S, function=S["function"], arcs=S["arcs"] + tri_arcs,
                         constraints=S["constraints"], x_states=0)
                r["notes"] += S["notes"]
                if S["kind"] in ("unknown", "multistate"):
                    r["x_probe"] = x_probe()
                return r
        elif r["x_states"] and structural_loop:
            r["notes"].append(f"{k} variable inputs > max_seq_inputs={max_ks}: sequential analysis skipped")
        if r["x_states"]:
            r["x_probe"] = x_probe()
        if r["x_states"] == 0:
            if not floating:
                r["function"] = sop_str(qm(ones, [], k), var)
        else:
            r["notes"].append(f"{r['x_states']} of {1 << k} states evaluate to X "
                              "(floating/tristate, contention, or analog pin without a 'value')")
            # which pin, tied to one value, would leave a clean function (a
            # suggestion only: nothing is tied here). Not for a cone with a
            # feedback loop: there X is stored state, and "tie the reset" is no fix.
            hints = [] if structural_loop else tie_hints(tt, var)
            if hints:
                r["tie_hints"] = hints
            for j, h in enumerate(hints):
                r["notes"].append(tie_hint_str(out, h) +
                                  ("   (not applied: set the pin static with this value to use it)"
                                   if j == 0 else ""))
        for i, a in enumerate(var):
            others = var[:i] + var[i + 1:]
            pos, neg, xs = [], [], 0
            for idx in range(1 << k):
                if (idx >> i) & 1:
                    continue
                y0, y1 = tt[idx], tt[idx | (1 << i)]
                m = (idx & ((1 << i) - 1)) | ((idx >> (i + 1)) << i)
                if X in (y0, y1) or "Z" in (y0, y1):
                    xs += 1 if X in (y0, y1) else 0
                elif (y0, y1) == (0, 1):
                    pos.append(m)
                elif (y0, y1) == (1, 0):
                    neg.append(m)
            if not pos and not neg:
                if xs:
                    r["notes"].append(f"{a}->{out}: undetermined (X in {xs} states)")
                continue
            sense = "non_unate" if pos and neg else ("positive_unate" if pos else "negative_unate")
            r["summary"][a] = {
                "default_sense": sense,
                "positive_when": sop_str(qm(pos, [], len(others)), others) if pos else None,
                "negative_when": sop_str(qm(neg, [], len(others)), others) if neg else None,
            }
            for s_name, states in (("positive_unate", pos), ("negative_unate", neg)):
                if not states:
                    continue
                if not others:
                    whens = [""]
                elif args.merge_when:
                    whens = [cube_str(c, others) for c in qm(states, [], len(others))]
                    whens = ["" if w == "1" else w for w in whens]
                else:
                    whens = [state_str(m, others) for m in states]
                for w in whens:
                    r["arcs"].append({"related_pin": a, "pin": out, "timing_type": "combinational",
                                      "timing_sense": s_name, "when": w})
        return r

    # Outputs are independent except for one tie-break: a flop/latch output
    # prefers a state net already used by an earlier output (Q / QN share one).
    # Workers run with no preference and report the nets where it could matter;
    # an output is re-run here, in order, only if those overlap an earlier choice.
    pre = _analyze_parallel(analyze, outputs, jobs) if jobs > 1 and len(outputs) > 1 else None
    if pre is None and jobs > 1 and len(outputs) > 1:
        W("  INFO parallel analysis not available here: ran on one core")
    rerun = []
    for out in outputs:
        if pre is not None:
            r, cands = pre[out]
            if cands & chosen_state:
                r = analyze(out, set(chosen_state))
                rerun.append(out)
        else:
            r = analyze(out, chosen_state)
        results[out] = r
        S = r.get("seq")
        if S and S.get("state_node"):
            chosen_state.add(S["state_node"].lstrip("!"))
    if pre is not None:
        W(f"  INFO analysed {len(outputs)} outputs on {min(jobs, len(outputs))} cores"
          + (f" ({len(rerun)} re-run in order: {' '.join(rerun)})" if rerun else ""))

    # ---- outputs that share one state element (Q / QN of the same flop) ------
    # Same storage net = same physical state bit: describe it once (Liberty
    # ff/latch group of the first output) and express the others with IQ / IQN.
    owner_of = {}
    for out, r in results.items():
        S = r.get("seq")
        if not S or not S.get("state_node") or not (S["ff"] is not None or S["latch"] is not None):
            continue
        net, pol = S["state_node"].lstrip("!"), S["state_node"].startswith("!")
        g = S["ff"] if S["ff"] is not None else S["latch"]
        key_ = (net, S["kind"], g.get("clocked_on", g.get("enable")))
        if key_ not in owner_of:
            owner_of[key_] = (out, pol)
            S["iq"] = f"IQ_{out}"
            continue
        own, opol = owner_of[key_]
        inv = pol != opol
        S["shared_with"], S["iq"] = own, ("IQN_" if inv else "IQ_") + own
        oS = results[own]["seq"]
        og = oS["ff"] if oS["ff"] is not None else oS["latch"]
        if inv and S["function"] == "IQ" and "clear_preset_var1" in og and "_both_q" in S:
            og["clear_preset_var2"] = {0: "L", 1: "H"}.get(S["_both_q"], "X")
        r["notes"].append(f"shares its state element with {own}: {out} = "
                          f"{lib_function(out, S)}")
    for r in results.values():
        if r.get("seq"):
            r["seq"].pop("_both_q", None)

    all_var = [p for p in inputs if pins[p]["type"] not in ("analog", "static")]
    leak = [state_str(m, all_var) for m in range(1 << len(all_var))] if len(all_var) <= 10 else []

    # ---- report --------------------------------------------------------------
    for out, r in results.items():
        S = r.get("seq")
        W("")
        W(f"OUTPUT {out}" + (f"   [SEQUENTIAL: {S['kind']}]" if S else ""))
        W(f"  cone inputs : {', '.join(r['cone_inputs']) or '-'}")
        if r["held"]:
            W(f"  held        : {', '.join(f'{p}={v}' for p, v in r['held'].items())}")
        if S:
            for c in S["clocks"]:
                W(f"  clock       : {c['pin']} ({'/'.join(c['edges'])})")
            for p, a in S["async"].items():
                kind = {"0": "clear", "1": "preset"}.get(a["forces"], "?")
                W(f"  async       : {p} active-{'high' if a['active'] else 'low'} -> {kind} ({out}={a['forces']})")
            g = S["ff"] or S["latch"]
            if g:
                W(f"  {'ff' if S['ff'] else 'latch':<11} : " + ", ".join(f"{k_} = {v}" for k_, v in g.items()))
                W(f"  function    : {out} = {S['function']}   (IQ = {S.get('state_node')})")
            W(f"  explored    : {S['configs_explored']} configurations")
        elif r["function"]:
            W(f"  function    : {out} = {r['function']}")
        if r.get("x_probe") or (S and S["kind"] in ("unknown", "multistate")) or r["x_states"]:
            for lp in r.get("loops", []):
                W(f"  loop        : {lp['transistors']} transistors, feedback nets {' '.join(lp['nets'])}")
            xp = r.get("x_probe")
            if xp:
                W(f"  X example   : at {xp['vector']}: X nets {' '.join(xp['x_nets'])}")
        if r.get("three_state"):
            W(f"  three_state : {r['three_state']}   (output floats)")
        for a, s in r["summary"].items():
            parts = []
            for lbl, kk in (("pos", "positive_when"), ("neg", "negative_when")):
                if s[kk]:
                    parts.append(f"{lbl} always" if s[kk] == "1" else f"{lbl} when {s[kk]}")
            W(f"  {a:>6} -> {out}: {s['default_sense']:<15} " + "; ".join(parts))
        for a in r["arcs"]:
            if S:
                w = f"  when {a['when']}" if a["when"] else ""
                W(f"  arc  {a['related_pin']:>6} -> {out:<8} {a['timing_type']:<14} {a['timing_sense']}{w}")
        if not S:
            W(f"  state-dependent arcs: {len(r['arcs'])}")
        for c in r.get("constraints", []):
            w = f"  when {c['when']}" if c["when"] else ""
            W(f"  con  {c['pin']:>6} vs {c['related_pin']:<8} {c['timing_type']}{w}")
        for n in r["notes"]:
            W("  NOTE " + n)
    print("\n".join(report))

    os.makedirs(outdir, exist_ok=True)
    with open(os.path.join(outdir, f"{top}.arcs.json"), "w") as f:
        json.dump({"cell": top, "pins": pins, "outputs": results, "leakage_states": leak}, f, indent=2)
    with open(os.path.join(outdir, f"{top}.inst"), "w") as f:
        f.write(emit_siliconsmart_inst(top, tsc.pins, pins, results, leak))
    with open(os.path.join(outdir, f"{top}.skeleton.lib"), "w") as f:
        f.write(emit_liberty(top, tsc.pins, pins, results))
    with open(os.path.join(outdir, "report.txt"), "w") as f:
        f.write("\n".join(report) + "\n")
    print(f"\nwrote {top}.arcs.json, {top}.inst, {top}.skeleton.lib, report.txt -> {outdir}")
    return top, results


# =============================================================================
# 7. Emitters
# =============================================================================
# SiliconSmart: command names follow the .inst convention (pinlist / add_pin /
# add_fixed_value / add_flop / add_latch / add_function). Syntax varies between
# releases: diff against a .inst that `import` generated for one of your cells
# and adjust these templates. The forms below follow such a reference file:
#   add_pin clk vdd_lvl -clock
#   add_fixed_value ddr_en 1
#   add_latch Qoe Qoen !clk oe                 <Q> <QN> <enable> <data_in>
#   add_flop  Qf Qfn !clk dout_f               <Q> <QN> <clock> <next_state>
#   add_function PAD {(!clk&Qf)|(clk&Qr)} -hi_z {!(Qoe)}
# "!clk" = falling-edge flop / latch transparent while clk = 0. Expressions
# that are not a single (optionally inverted) name are wrapped in braces.
INST_PINLIST = "pinlist {{{pins}}}"
INST_ADD_PIN = "add_pin {pin} default -{dir}"
INST_ADD_PIN_CLOCK = "add_pin {pin} default -clock"
INST_FIXED_VALUE = "add_fixed_value {pin} {value}"
INST_ADD_FUNC = "add_function {pin} {func}"
INST_HI_Z = " -hi_z {cond}"
INST_ADD_FLOP = "add_flop {q} {qn} {clock} {data}"
INST_ADD_LATCH = "add_latch {q} {qn} {enable} {data}"
# Clear / preset: a reference line from a user confirms the preset form
#   add_flop IQ IQN CLK D -preset {!SB}
#   add_function Q IQ
# -clear and the clear_preset_var options are NOT confirmed yet. Check them
# against an import-generated .inst of a flop with a clear before relying on them.
INST_CLEAR = " -clear {expr}"
INST_PRESET = " -preset {expr}"
INST_CLEAR_PRESET_VAR = " -{var} {value}"

_TCL_BARE = re.compile(r"!?[A-Za-z_][A-Za-z0-9_]*\Z")
# characters that make a name more than one plain Tcl word
_TCL_SPECIAL = re.compile(r'[\[\]$\\;"{}\s]')


def tcl_word(name):
    """Pin name as a single Tcl word: unchanged unless it holds a Tcl-special
    character or starts with '#', then wrapped in braces (D[0] -> {D[0]}).
    Names that braces cannot hold (unbalanced braces, a trailing backslash)
    get every special character backslash-escaped instead."""
    if not _TCL_SPECIAL.search(name) and not name.startswith("#"):
        return name
    depth, ok = 0, not re.search(r"(?<!\\)(\\\\)*\\\Z", name)
    for ch in re.sub(r"\\.", "", name):
        depth += {"{": 1, "}": -1}.get(ch, 0)
        ok = ok and depth >= 0
    if ok and depth == 0:
        return "{" + name + "}"
    return re.sub(r'([\[\]$\\;"{}\s#])', r"\\\1", name)


def inst_state_names(pinorder, results):
    """.inst names of the state variables: {owner output: (q, qn)}.
    IQ_<out> / IQN_<out> with every run of characters outside [A-Za-z0-9_]
    turned into one '_' (Q<0> and Q[0] -> IQ_Q_0), so they are plain Tcl
    words. Unique in the file and never equal to a pin name: on a collision
    both get the first free suffix _2, _3, ... (outputs in report order)."""
    used, names = set(pinorder), {}
    for out, r in results.items():
        S = r.get("seq")
        if not S or S.get("shared_with") or (S["ff"] is None and S["latch"] is None):
            continue
        q0, qn0 = (re.sub(r"[^A-Za-z0-9_]+", "_", f"{p}_{out}").rstrip("_")
                   for p in ("IQ", "IQN"))
        q, qn, k = q0, qn0, 1
        while q in used or qn in used:
            k += 1
            q, qn = f"{q0}_{k}", f"{qn0}_{k}"
        used.update((q, qn))
        names[out] = (q, qn)
    return names


def tcl_expr(e):
    """Boolean expression as a .inst argument: spaces removed, braces unless it
    is a single (optionally inverted) plain name. Braces also keep bus names
    such as D[3] from being read as Tcl command substitution."""
    e = re.sub(r"\s+", "", str(e))
    return e if _TCL_BARE.match(e) else "{" + e + "}"


def _inst_iq(expr, name):
    """expression with the state bit IQ renamed to its .inst name"""
    return re.sub(r"\bIQ\b", lambda m: name, expr)


def _inst_state_line(S, q, qn):
    """add_flop / add_latch line for the state element (.inst names q, qn), or
    None when the group lacks the clock/enable or data (e.g. a set/reset latch)."""
    if S["ff"]:
        g = S["ff"]
        if "clocked_on" not in g or "next_state" not in g:
            return None
        line = INST_ADD_FLOP.format(q=q, qn=qn, clock=tcl_expr(g["clocked_on"]),
                                    data=tcl_expr(_inst_iq(g["next_state"], q)))
    else:
        g = S["latch"]
        if not g or "enable" not in g or "data_in" not in g:
            return None
        line = INST_ADD_LATCH.format(q=q, qn=qn, enable=tcl_expr(g["enable"]),
                                     data=tcl_expr(_inst_iq(g["data_in"], q)))
    if g.get("clear"):
        line += INST_CLEAR.format(expr=tcl_expr(_inst_iq(g["clear"], q)))
    if g.get("preset"):
        line += INST_PRESET.format(expr=tcl_expr(_inst_iq(g["preset"], q)))
    for var in ("clear_preset_var1", "clear_preset_var2"):
        if var in g:
            line += INST_CLEAR_PRESET_VAR.format(var=var, value=g[var])
    return line


def _inst_function_line(out, func, r):
    line = INST_ADD_FUNC.format(pin=tcl_word(out), func=tcl_expr(func))
    if r.get("three_state"):
        line += INST_HI_Z.format(cond=tcl_expr(r["three_state"]))
    return line


def iqname(expr, out):
    return re.sub(r"\bIQ\b", "IQ_" + out, expr)


def lib_function(out, S):
    """output function with IQ renamed to the Liberty state variable it uses
    (IQ_<out>, or IQ_/IQN_<owner> when it shares another output's flop)"""
    return re.sub(r"\bIQ\b", S.get("iq", "IQ_" + out), S["function"])


def _inst_seq_function(out, S, names):
    """output function with IQ renamed to the .inst state variable it uses:
    the owner's q, or its qn when the output is the inverted bit (S["iq"])"""
    q, qn = names[S.get("shared_with", out)]
    return _inst_iq(S["function"], qn if S.get("iq", "").startswith("IQN_") else q)


def _seq_group_lines(out, S, indent=""):
    g, L = S["ff"] or S["latch"], []
    if not g or S.get("shared_with"):
        return L
    iq = f"IQ_{out}"
    L.append(f"{indent}{'ff' if S['ff'] else 'latch'} ({iq}, IQN_{out}) {{")
    for k_, v in g.items():
        if k_ in ("clear_preset_var1", "clear_preset_var2"):
            L.append(f"{indent}  {k_} : {v};")
        else:
            v = iqname(v, out)
            L.append(f'{indent}  {k_} : "{v}";')
    L.append(f"{indent}}}")
    return L


def emit_siliconsmart_inst(cell, pinorder, pins, results, leak):
    L = []
    w = L.append
    w(f"# SiliconSmart instance file for {cell}")
    w("# generated by cdl2arcs.py from the CDL netlist - REVIEW before use")
    w("")
    sig = [p for p in pinorder if pins[p]["dir"] not in ("power", "ground")]
    w(INST_PINLIST.format(pins=" ".join(sig)))
    w("")
    clk_pins = {c["pin"] for r in results.values() if r.get("seq") for c in r["seq"]["clocks"]}
    asy_pins = {p for r in results.values() if r.get("seq") for p in r["seq"]["async"]}
    fixed = []
    for p in sig:
        a = pins[p]
        if p in clk_pins and a["dir"] == "input":
            line = INST_ADD_PIN_CLOCK.format(pin=tcl_word(p))
        else:
            line = INST_ADD_PIN.format(pin=tcl_word(p), dir=a["dir"])
        tag = []
        if p in asy_pins:
            tag.append("async")
        elif p not in clk_pins and a.get("type") not in (None, "data"):
            tag.append(a["type"])
        if "value" in a:
            if str(a["value"]) in ("0", "1"):
                fixed.append(INST_FIXED_VALUE.format(pin=tcl_word(p), value=a["value"]))
            else:
                tag.append(f"tie={a['value']}")
        w(line + (f"    ;# {' '.join(tag)}" if tag else ""))
    if fixed:
        w("")
        for ln in fixed:
            w(ln)
    w("")
    names = inst_state_names(pinorder, results)
    for out, r in results.items():
        S = r.get("seq")
        if S:
            if S.get("shared_with"):
                w(f"# {out}: same {S['kind']} as {S['shared_with']}")
                w(_inst_function_line(out, _inst_seq_function(out, S, names), r))
            elif S["ff"] or S["latch"]:
                st = _inst_state_line(S, *names[out])
                if st:
                    w(f"# {out}: {S['kind']} (state {names[out][0]} = {S.get('state_node')})")
                    w(st)
                    w(_inst_function_line(out, _inst_seq_function(out, S, names), r))
                else:
                    w(f"# {out}: {S['kind']} without clock/enable or data - no add_flop/add_latch form;")
                    w("#   state element in Liberty syntax:")
                    for ln in _seq_group_lines(out, S, "#   "):
                        w(ln)
                    w('#   %s function : "%s"' % (out, lib_function(out, S)))
            else:
                w(f"# {out}: {S['kind']} sequential (hidden state) - timing-only, no function")
        elif r["function"]:
            w(_inst_function_line(out, r["function"], r))
        else:
            w(f"# {out}: no clean Boolean function ({r['x_states']} X states) - use explicit vectors")
            for h in r.get("tie_hints", []):
                w(f"#   {tie_hint_str(out, h)}")
    w("")
    w("# " + "=" * 74)
    w("# Arc list. Combinational: one entry per sensitizing state of the other")
    w("# related pins. Held pins must be tied as listed during simulation.")
    w("# " + "=" * 74)
    for out, r in results.items():
        if r["held"]:
            w(f"# {out}: held {', '.join(f'{p}={v}' for p, v in r['held'].items())}")
        for a in r["arcs"]:
            when = f'  when "{a["when"]}"' if a["when"] else ""
            note = f"   ({a['note']})" if a.get("note") else ""
            w(f"#   {a['related_pin']:>8} -> {a['pin']:<8} {a['timing_type']:<14} "
              f"{a['timing_sense']:<15}{when}{note}")
        for c in r.get("constraints", []):
            when = f'  when "{c["when"]}"' if c["when"] else ""
            w(f"#   {c['pin']:>8} vs {c['related_pin']:<8} {c['timing_type']:<14}{when}")
    if leak:
        w("#")
        if len(leak) <= 16:
            w("# leakage states:")
            for s in leak:
                w(f'#   when "{s}"')
        else:
            w(f"# leakage states: {len(leak)} (full list in {cell}.arcs.json)")
    return "\n".join(L) + "\n"


def emit_liberty(cell, pinorder, pins, results):
    """Liberty skeleton: pins, functions, ff/latch groups, timing groups. No tables."""
    L = [f"/* Liberty skeleton for {cell} generated by cdl2arcs.py - arcs only, no tables. */",
         f"cell ({cell}) {{"]
    w = L.append
    clk_pins = {c["pin"] for r in results.values() if r.get("seq") for c in r["seq"]["clocks"]}
    cons_by_pin = defaultdict(list)
    for r in results.values():
        for c in r.get("constraints", []):
            cons_by_pin[c["pin"]].append(c)
    for out, r in results.items():
        if r.get("seq"):
            for ln in _seq_group_lines(out, r["seq"], "  "):
                w(ln)
    for p in pinorder:
        a = pins[p]
        if a["dir"] in ("power", "ground"):
            w(f"  pg_pin ({p}) {{ pg_type : primary_{'power' if a['dir'] == 'power' else 'ground'}; }}")
            continue
        w(f"  pin ({p}) {{")
        w(f"    direction : {a['dir']};")
        if p in clk_pins:
            w("    clock : true;")
        r = results.get(p)
        if r:
            if r.get("seq") and r["function"]:
                w('    function : "%s";' % lib_function(p, r["seq"]))
            elif r["function"]:
                w(f'    function : "{r["function"]}";')
            if r.get("three_state"):
                w(f'    three_state : "{r["three_state"]}";')
            for arc in r["arcs"]:
                w("    timing () {")
                w(f'      related_pin : "{arc["related_pin"]}";')
                w(f"      timing_type : {arc['timing_type']};")
                w(f"      timing_sense : {arc['timing_sense']};")
                if arc["when"]:
                    w(f'      when : "{arc["when"]}";')
                w("    }")
        seen_c = set()
        for c in cons_by_pin.get(p, []):
            kc = (c["related_pin"], c["timing_type"], c["when"])
            if kc in seen_c:
                continue
            seen_c.add(kc)
            w("    timing () {")
            w(f'      related_pin : "{c["related_pin"]}";')
            w(f"      timing_type : {c['timing_type']};")
            if c["when"]:
                w(f'      when : "{c["when"]}";')
            w("    }")
        w("  }")
    w("}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()