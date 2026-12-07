#!/usr/bin/env python3
"""
cdl2arcs_gui.py  -  desktop GUI for cdl2arcs.py (PyQt5, VS Code Dark Modern look).

  python3 cdl2arcs_gui.py                         # open a netlist from the window
  python3 cdl2arcs_gui.py my_cell.cdl [-t TOP] [-o OUTDIR]

Tabs
  Pins       Every pin of the top cell with the direction and role cdl2arcs will
             use. Select one or many rows (Shift / Ctrl / Cmd click, or the filter
             box) and set them to input, output, inout, power or ground, give them
             a role (clock, async, static, analog), and pick the outputs to analyse.
  Net graph  The fan-in cone of one output: every net from the output back to the
             primary inputs that reach it, output on the right, inputs on the left.
             Click a net to see the stage that drives it and to highlight its
             fan-in and its path to the output. Double-click to trace from that net.
  Report     Live log of the last run.
  Options    Transistor model regexes, resistor handling, analysis limits.

All settings live in the window and go straight to cdl2arcs when you press Run.
No config file is read or written; the run writes the usual cdl2arcs outputs.

Needs PyQt5 (pip install PyQt5). cdl2arcs.py must be in the same folder.
"""

import argparse
import html
import json
import math
import os
import re
import signal
import sys
from collections import defaultdict, deque

try:
    from PyQt5 import QtCore, QtGui, QtWidgets
    from PyQt5.QtCore import Qt
except ImportError:
    sys.exit("cdl2arcs_gui.py needs PyQt5:  pip install PyQt5")
try:
    from PyQt5 import QtSvg
except ImportError:                          # SVG export is optional
    QtSvg = None

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cdl2arcs as C2A  # noqa: E402

IS_MAC = sys.platform == "darwin"

# =============================================================================
# Theme: VS Code Dark Modern
# =============================================================================
C = {
    "bg": "#1F1F1F", "side": "#181818", "border": "#2B2B2B", "input": "#313131",
    "input_border": "#3C3C3C", "fg": "#CCCCCC", "fg_hi": "#FFFFFF", "muted": "#9D9D9D",
    "dim": "#6E7681", "faint": "#3A3A3A", "accent": "#0078D4", "accent_hi": "#026EC1",
    "accent_dn": "#005BA4", "btn2": "#313131", "btn2_hi": "#3C3C3C", "select": "#04395E",
    "select_hi": "#264F78", "hover": "#2A2D2E", "link": "#4DAAFC", "error": "#F85149",
    "warn": "#CCA700", "ok": "#2EA043",
}
SYN = {"teal": "#4EC9B0", "purple": "#C586C0", "yellow": "#DCDCAA", "lblue": "#9CDCFE",
       "orange": "#CE9178", "red": "#F48771", "green": "#89D185", "blue": "#569CD6",
       "gray": "#858585", "gold": "#D7BA7D"}

KIND_COLOR = {"input": SYN["teal"], "clock": SYN["purple"], "async": SYN["red"],
              "held": SYN["gray"], "output": SYN["yellow"], "internal": SYN["lblue"],
              "storage": SYN["orange"], "undriven": C["error"]}
KIND_LABEL = {"input": "input pin", "clock": "clock input", "async": "async input (clear / preset)",
              "held": "held input (static / analog)", "output": "output pin",
              "internal": "internal net", "storage": "storage net (in a feedback loop)",
              "undriven": "undriven net (no transistor drives it)"}
INPUT_KINDS = {"input", "clock", "async", "held"}
DIR_COLOR = {"input": SYN["teal"], "output": SYN["yellow"], "inout": SYN["gold"],
             "power": SYN["gray"], "ground": SYN["gray"]}
EDGE_COLOR = {"base": "#5F6B78", "cycle": SYN["orange"], "fanin": C["link"],
              "fanout": SYN["yellow"], "dim": "#2C2C2C", "coup": "#8B6FB5"}
# edge class -> (pen width, dash pattern, arrowhead). The net graph draws its edges and
# the legend its line samples from this table, so the two always look the same.
EDGE_STYLE = {"base": (1.2, None, True), "cycle": (1.2, [5, 3], True),
              "coup": (1.2, [1.5, 2.5], False), "fanin": (2.0, None, True),
              "fanout": (2.0, None, True)}

QSS = """
* { color: %(fg)s; outline: 0; }
QMainWindow, QWidget#page, QScrollArea { background: %(bg)s; }
QWidget#bar, QWidget#sidePanel, QWidget#toolbar, QWidget#legend { background: %(side)s; }
QWidget#bar { border-bottom: 1px solid %(border)s; }
QWidget#toolbar { border-bottom: 1px solid %(border)s; }
QWidget#legend { border-top: 1px solid %(border)s; }
QWidget#sidePanel { border-left: 1px solid %(border)s; }
QLabel { background: transparent; }
QLabel#head { color: %(muted)s; font-size: 11px; font-weight: bold; padding-top: 10px; }
QLabel#muted, QLabel#path { color: %(muted)s; }
QLabel#hint { color: %(muted)s; font-size: 11px; }
QFrame#banner { background: #352A05; border-bottom: 1px solid %(border)s; }
QFrame#banner QLabel { color: %(warn)s; }
QLabel#err { color: %(error)s; }
QPushButton { background: %(btn2)s; color: %(fg)s; border: 1px solid %(btn2)s; border-radius: 2px;
    padding: 4px 12px; min-height: 16px; }
QPushButton:hover { background: %(btn2_hi)s; border-color: %(btn2_hi)s; }
QPushButton:pressed { background: #454545; }
QPushButton:disabled { color: %(dim)s; background: %(side)s; border-color: %(border)s; }
QPushButton#accent { background: %(accent)s; color: #FFFFFF; border-color: %(accent)s; }
QPushButton#accent:hover { background: %(accent_hi)s; border-color: %(accent_hi)s; }
QPushButton#accent:pressed { background: %(accent_dn)s; }
QPushButton#accent:disabled { background: %(side)s; color: %(dim)s; border-color: %(border)s; }
QToolButton { background: transparent; border: 1px solid transparent; border-radius: 3px;
    padding: 3px 7px; color: %(fg)s; }
QToolButton:hover { background: rgba(90, 93, 94, 0.31); }
QToolButton:pressed { background: rgba(90, 93, 94, 0.5); }
QToolButton:disabled { color: %(dim)s; }
QLineEdit, QSpinBox, QComboBox { background: %(input)s; border: 1px solid %(input_border)s;
    border-radius: 2px; padding: 3px 6px; selection-background-color: %(select_hi)s; min-height: 16px; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: %(accent)s; }
QLineEdit:disabled, QComboBox:disabled { color: %(dim)s; }
QComboBox QAbstractItemView { background: %(side)s; border: 1px solid %(input_border)s;
    selection-background-color: %(select)s; padding: 2px; }
QCheckBox { spacing: 6px; background: transparent; }
QCheckBox::indicator { width: 13px; height: 13px; background: %(input)s;
    border: 1px solid %(input_border)s; border-radius: 3px; }
QCheckBox::indicator:checked { background: %(accent)s; border-color: %(accent)s; }
QCheckBox::indicator:hover { border-color: %(accent)s; }
QTabWidget::pane { border: none; background: %(bg)s; }
QTabBar { background: %(side)s; }
QTabBar::tab { background: %(side)s; color: %(muted)s; padding: 7px 18px; border: none;
    border-right: 1px solid %(border)s; border-top: 1px solid %(side)s;
    border-bottom: 1px solid %(border)s; }
QTabBar::tab:selected { background: %(bg)s; color: %(fg_hi)s; border-top: 1px solid %(accent)s;
    border-bottom: 1px solid %(bg)s; }
QTabBar::tab:hover:!selected { color: %(fg)s; }
QTableWidget { background: %(bg)s; border: none; gridline-color: transparent;
    selection-background-color: %(select)s; selection-color: %(fg_hi)s; }
QTableWidget::item { padding: 0 6px; border: none; }
QTableWidget::item:selected { background: %(select)s; }
QHeaderView { background: %(side)s; }
QHeaderView::section { background: %(side)s; color: %(muted)s; border: none;
    border-right: 1px solid %(border)s; border-bottom: 1px solid %(border)s; padding: 4px 6px; }
QTableCornerButton::section { background: %(side)s; border: none; }
QPlainTextEdit, QTextBrowser, QListWidget { background: %(bg)s; border: none;
    selection-background-color: %(select_hi)s; }
QTextBrowser#details { background: %(side)s; }
QListWidget { border: 1px solid %(border)s; }
QListWidget::item:selected { background: %(select)s; }
QGraphicsView { background: %(bg)s; border: none; }
QSplitter::handle { background: %(border)s; }
QSplitter::handle:horizontal { width: 1px; }
QScrollBar:vertical { background: transparent; width: 12px; margin: 0; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 0; }
QScrollBar::handle:vertical { background: rgba(121, 121, 121, 0.4); min-height: 24px; }
QScrollBar::handle:horizontal { background: rgba(121, 121, 121, 0.4); min-width: 24px; }
QScrollBar::handle:hover { background: rgba(100, 100, 100, 0.7); }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QMenu { background: %(side)s; border: 1px solid %(input_border)s; padding: 4px 0; }
QMenu::item { padding: 4px 24px 4px 20px; }
QMenu::item:selected { background: %(select)s; }
QMenu::item:disabled { color: %(dim)s; }
QMenu::separator { height: 1px; background: %(border)s; margin: 4px 8px; }
QToolTip { background: #202020; color: %(fg)s; border: 1px solid #454545; padding: 4px; }
QStatusBar { background: %(side)s; color: %(muted)s; border-top: 1px solid %(border)s; }
QStatusBar[running="true"] { background: %(accent)s; }
QStatusBar[failed="true"] { background: #8B1E1E; }
QStatusBar QLabel { padding: 0 8px; color: %(muted)s; }
QStatusBar[running="true"] QLabel, QStatusBar[failed="true"] QLabel { color: #FFFFFF; }
QStatusBar::item { border: none; }
QFormLayout QLabel { color: %(fg)s; }
""" % C


def mono_font(size_delta=0):
    fams = set(QtGui.QFontDatabase().families())
    for name in ("SF Mono", "Menlo", "Cascadia Code", "Consolas", "JetBrains Mono",
                 "DejaVu Sans Mono", "Liberation Mono", "Courier New"):
        if name in fams:
            f = QtGui.QFont(name)
            break
    else:
        f = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont)
    f.setPointSizeF(max(6.0, (12.0 if IS_MAC else 9.5) + size_delta))
    return f


def blend(c1, c2, a):
    """a of c1 mixed into c2"""
    c1, c2 = QtGui.QColor(c1), QtGui.QColor(c2)
    return QtGui.QColor(int(c1.red() * a + c2.red() * (1 - a)),
                        int(c1.green() * a + c2.green() * (1 - a)),
                        int(c1.blue() * a + c2.blue() * (1 - a)))


def text_width(fm, s):
    try:
        return fm.horizontalAdvance(s)
    except AttributeError:                   # Qt < 5.11
        return fm.width(s)


# =============================================================================
# Icons and symbols. Icons are painted, not typed: a symbol character shows only
# when an installed font has its glyph (minimal Linux installs draw a box instead).
# =============================================================================
SYMBOLS = {"ellipsis": ("…", "..."), "dash": ("—", "-"),     # name -> (character,
           "arrow": ("→", "->"), "lrarrow": ("↔", "<->")}     #          ASCII fallback)
_sym_ok = {}


def sym(name):
    """The typographic character, if both the application font and the monospace
    font have it, else its ASCII fallback. Call after the QApplication exists."""
    ch, ascii_ = SYMBOLS[name]
    if name not in _sym_ok:
        _sym_ok[name] = all(QtGui.QFontMetrics(f).inFontUcs4(ord(ch))
                            for f in (QtWidgets.QApplication.font(), mono_font()))
    return ch if _sym_ok[name] else ascii_


def paint_icon(p, kind, s, color):
    """Draw icon kind in the square (0, 0, s, s)."""
    col = QtGui.QColor(color)
    P = QtCore.QPointF
    stroke = QtGui.QPen(col, max(1.2, s * 0.1), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    if kind in ("run", "back"):              # triangle, corners rounded by the pen
        x0, x1 = (0.27, 0.80) if kind == "run" else (0.73, 0.20)
        p.setPen(QtGui.QPen(col, s * 0.08, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(col)
        p.drawPolygon(QtGui.QPolygonF([P(x0 * s, 0.2 * s), P(x1 * s, 0.5 * s), P(x0 * s, 0.8 * s)]))
    elif kind in ("zoom_in", "zoom_out"):
        p.setPen(stroke)
        p.drawLine(P(0.22 * s, 0.5 * s), P(0.78 * s, 0.5 * s))
        if kind == "zoom_in":
            p.drawLine(P(0.5 * s, 0.22 * s), P(0.5 * s, 0.78 * s))
    elif kind == "reload":                   # clockwise arc, arrowhead at the upper right
        r, end = 0.29 * s, 40.0
        box = QtCore.QRectF(0.5 * s - r, 0.5 * s - r, 2 * r, 2 * r)
        path = QtGui.QPainterPath()
        path.arcMoveTo(box, end + 285.0)
        path.arcTo(box, end + 285.0, -285.0)
        p.setPen(stroke)
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        e, a = path.currentPosition(), 0.2 * s
        sn, cs = math.sin(math.radians(end)), math.cos(math.radians(end))
        u, n = P(sn, cs), P(cs, -sn)         # direction of travel, outward normal
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawPolygon(QtGui.QPolygonF([e + u * a, e + n * a, e - n * a]))
    elif kind == "warning":                  # filled triangle, the "!" cut out of it
        p.setPen(QtGui.QPen(col, s * 0.1, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(col)
        p.drawPolygon(QtGui.QPolygonF([P(0.5 * s, 0.1 * s), P(0.93 * s, 0.86 * s), P(0.07 * s, 0.86 * s)]))
        p.setCompositionMode(QtGui.QPainter.CompositionMode_Clear)
        p.setPen(QtGui.QPen(col, s * 0.11, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(P(0.5 * s, 0.38 * s), P(0.5 * s, 0.58 * s))
        p.setPen(Qt.NoPen)
        p.drawEllipse(P(0.5 * s, 0.72 * s), s * 0.06, s * 0.06)


def icon_pixmap(kind, size, color, dpr=1.0):
    pm = QtGui.QPixmap(int(round(size * dpr)), int(round(size * dpr)))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.Antialiasing)
    paint_icon(p, kind, float(size), color)
    p.end()
    return pm


def make_icon(kind, size, color=None):
    """QIcon of a painted symbol, size x size, with a muted Disabled mode and
    pixmaps for every screen scale so it stays sharp on high-DPI screens."""
    icon = QtGui.QIcon()
    ratios = {1.0, 2.0} | {sc.devicePixelRatio() for sc in QtWidgets.QApplication.screens()}
    for mode, col in ((QtGui.QIcon.Normal, color or C["fg"]), (QtGui.QIcon.Disabled, C["dim"])):
        for dpr in sorted(ratios):
            icon.addPixmap(icon_pixmap(kind, size, col, dpr), mode)
    return icon


def set_icon(b, kind, color=None):
    """Give button b the painted icon kind, as tall as a line of its text."""
    s = b.fontMetrics().height()
    b.setIcon(make_icon(kind, s, color))
    b.setIconSize(QtCore.QSize(s, s))


# =============================================================================
# Netlist model (mirrors the pin / supply / stage logic of cdl2arcs.run)
# =============================================================================
PWR_RE, GND_RE = C2A.DEFAULT_PWR_RE, C2A.DEFAULT_GND_RE
BUS_RE = re.compile(r"^(.*?)([<\[])(\d+)([>\]])$")
TYPES = ["data", "clock", "async", "static", "analog"]
DEFAULT_OPTS = {"pmos_regex": r"pch|pmos|pfet|^p", "nmos_regex": r"nch|nmos|nfet|^n",
                "max_cone_inputs": 16, "max_seq_inputs": 10, "max_seq_configs": 50000,
                "max_modes": 64, "short_resistors": False, "short_resistors_max_ohms": "",
                "resistor_regex": ""}


class SettingsError(Exception):
    pass


class Design:
    """A parsed netlist. Flattening is cached per supply set / options."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        try:
            self.subckts, self.glob = C2A.parse_cdl(self.path)
        except SystemExit as e:
            raise SettingsError(str(e.code))
        if not self.subckts:
            raise SettingsError("no subcircuit (.SUBCKT / subckt) found in this file")
        used = {c.upper() for s in self.subckts.values() for (_, _, c) in s.inst}
        self.names = [s.name for s in self.subckts.values()]
        self.tops = [n for n in self.names if n.upper() not in used]
        self.default_top = self.tops[-1] if self.tops else self.names[-1]
        nets = set(self.glob)
        for s in self.subckts.values():
            nets.update(s.pins)
            for mos in s.mos:
                nets.update(mos[1:5])
            for (_, ns, _) in s.inst:
                nets.update(ns)
            for r in s.res:
                nets.update(r[1:3])
        self.all_nets = nets
        self._flat = {}

    def has(self, top):
        return bool(top) and top.upper() in self.subckts

    def switched_rails(self, top, opts):
        """Nets named like a supply that cdl2arcs keeps as internal nets, because
        a transistor switches them from a real supply (when supplies go by name)."""
        tsc = self.subckts[top.upper()]
        cfg = {"pmos_regex": opts.get("pmos_regex") or DEFAULT_OPTS["pmos_regex"],
               "nmos_regex": opts.get("nmos_regex") or DEFAULT_OPTS["nmos_regex"]}
        try:
            return self.flat(top, cfg, {q for q, d in tsc.pininfo.items() if d == "P"},
                             {q for q, d in tsc.pininfo.items() if d == "G"})[4]
        except SettingsError:
            return set()

    def flat(self, top, cfg, pwr, gnd):
        """-> (trans, warns, is_pwr, is_gnd, switched rails), as cdl2arcs decides them"""
        key = json.dumps([top.upper(), sorted(pwr), sorted(gnd), cfg.get("pmos_regex"),
                          cfg.get("nmos_regex"), cfg.get("short_resistors", False),
                          cfg.get("short_resistors_max_ohms"), cfg.get("resistor_regex")])
        hit = self._flat.get(key)
        if hit is not None:
            return hit
        try:
            pmos = re.compile(cfg.get("pmos_regex") or DEFAULT_OPTS["pmos_regex"], re.I)
            nmos = re.compile(cfg.get("nmos_regex") or DEFAULT_OPTS["nmos_regex"], re.I)
            rre = re.compile(cfg["resistor_regex"], re.I) if cfg.get("resistor_regex") else None
        except re.error as e:
            raise SettingsError(f"bad regular expression: {e}")
        rraw = cfg.get("short_resistors_max_ohms")
        rmax = C2A.parse_ohms(rraw) if rraw not in (None, "") else None
        if rraw not in (None, "") and rmax is None:
            raise SettingsError(f"resistor limit: cannot read value '{rraw}'")
        res_cfg = {"short": bool(cfg.get("short_resistors", False)), "max": rmax, "regex": rre}
        hit = C2A.flatten_supplies(self.subckts, self.glob, top, cfg, pmos, nmos, res_cfg)
        if len(self._flat) > 8:
            self._flat.clear()
        self._flat[key] = hit
        return hit


class Settings:
    """Everything the user set for one top cell. to_cfg() turns it into the
    dict cdl2arcs.run() takes (same keys as its JSON config)."""

    def __init__(self, top, opts):
        self.top = top
        self.pin = {}            # pin -> {"dir", "type", "value", "edge", "active"}
        self.sweeps = {}         # cfg key (e.g. DIV<3:0>) -> {"pins": [...], "values": [...]}
        self.excluded = set()    # outputs not analysed
        self.opts = opts         # shared between tops

    def copy(self):
        s = Settings(self.top, self.opts)
        s.pin = json.loads(json.dumps(self.pin))
        s.sweeps = json.loads(json.dumps(self.sweeps))
        s.excluded = set(self.excluded)
        return s

    def restore(self, other):
        self.pin, self.sweeps, self.excluded = other.pin, other.sweeps, other.excluded

    def sweep_of(self, pin):
        for key, sw in self.sweeps.items():
            if pin in sw["pins"]:
                return key
        return None

    def to_cfg(self, design):
        cfg = {"top": self.top}
        tsc = design.subckts[self.top.upper()]
        dirs = {p: o["dir"] for p, o in self.pin.items() if o.get("dir")}
        # Explicit supply lists only when the user changed a supply. Start from what
        # cdl2arcs would pick by itself (PININFO, else the name patterns).
        is_def_sup = lambda n: bool(PWR_RE.match(n) or GND_RE.match(n))
        if any(d in ("power", "ground") for d in dirs.values()) or \
                any(is_def_sup(p) for p in dirs):
            for kind, rx, letter in (("power", PWR_RE, "P"), ("ground", GND_RE, "G")):
                has_pi = any(d == letter for d in tsc.pininfo.values())
                base = set() if has_pi else {n for n in design.all_nets if rx.match(n)}
                base -= design.switched_rails(self.top, self.opts)
                base -= {p for p, d in dirs.items() if d != kind}
                base |= {p for p, d in dirs.items() if d == kind}
                cfg[kind] = sorted(base)
        pins = {}
        for p, o in self.pin.items():
            e = {k: v for k, v in o.items() if k != "dir" or v in ("input", "output", "inout")}
            if e:
                pins[p] = e
        for key, sw in self.sweeps.items():
            pins[key] = {"type": "static", "values": list(sw["values"])}
        if pins:
            cfg["pins"] = pins
        o = self.opts
        cfg["pmos_regex"] = o["pmos_regex"] or DEFAULT_OPTS["pmos_regex"]
        cfg["nmos_regex"] = o["nmos_regex"] or DEFAULT_OPTS["nmos_regex"]
        for k in ("max_cone_inputs", "max_seq_inputs", "max_seq_configs", "max_modes"):
            cfg[k] = int(o[k])
        if o["short_resistors"]:
            cfg["short_resistors"] = True
            if str(o["short_resistors_max_ohms"]).strip():
                cfg["short_resistors_max_ohms"] = str(o["short_resistors_max_ohms"]).strip()
        if str(o["resistor_regex"]).strip():
            cfg["resistor_regex"] = str(o["resistor_regex"]).strip()
        return cfg


class Model:
    """Pins, supplies and channel-connected stages for one (design, settings)."""

    def __init__(self, design, settings):
        self.design, self.settings = design, settings
        self.top = settings.top
        tsc = self.tsc = design.subckts[self.top.upper()]
        cfg = self.cfg = settings.to_cfg(design)
        pwr, gnd = set(cfg.get("power", [])), set(cfg.get("ground", []))
        for p, d in tsc.pininfo.items():
            if d == "P":
                pwr.add(p)
            if d == "G":
                gnd.add(p)
        self.trans, self.warns, is_pwr, is_gnd, self.switched = design.flat(self.top, cfg, pwr, gnd)
        is_supply = lambda n: is_pwr(n) or is_gnd(n)

        pin_cfg = cfg.get("pins", {})

        def attr(pin):
            for pat, a in pin_cfg.items():
                if C2A.pin_match(pin, pat):
                    return pat, a
            return None, {}

        on_gate = {g for (_, g, _, _) in self.trans}
        chan_adj = defaultdict(set)
        for (_, _, a_, b_) in self.trans:
            chan_adj[a_].add(b_)
            chan_adj[b_].add(a_)
        top_pins = set(tsc.pins)
        drv_adj = defaultdict(set)           # without devices whose gate is tied off
        for (t_, g_, a_, b_) in self.trans:
            if (t_ == "n" and is_gnd(g_)) or (t_ == "p" and is_pwr(g_)):
                continue
            drv_adj[a_].add(b_)
            drv_adj[b_].add(a_)

        def drives(pin):                     # same rule as cdl2arcs.run
            seen, st = {pin}, [pin]
            while st:
                n = st.pop()
                for m_ in drv_adj[n]:
                    if m_ in seen:
                        continue
                    if is_supply(m_):
                        return True
                    seen.add(m_)
                    if m_ not in top_pins and m_ not in on_gate:
                        st.append(m_)
            return False

        self.pins = {}
        for p in tsc.pins:
            user = settings.pin.get(p, {})
            if is_supply(p):
                pi = tsc.pininfo.get(p) in ("P", "G")
                src = "PININFO" if pi else ("set" if user.get("dir") in ("power", "ground") else "name")
                self.pins[p] = {"dir": "power" if is_pwr(p) else "ground", "src": src,
                                "type": "", "analyze": False}
                continue
            d = {"I": "input", "O": "output", "B": "inout"}.get(tsc.pininfo.get(p, ""))
            src = "PININFO" if d else ""
            pat, a = attr(p)
            if "dir" in a:
                d, src = a["dir"], "set"
            if d is None:
                d, src = ("output" if drives(p) else "input"), "inferred"
            info = {"dir": d, "src": src, "type": a.get("type", "data"), "analyze": False}
            if "value" in a:
                try:
                    info["value"] = C2A.bit_value(pat, p, C2A.parse_value(a["value"]))
                except (SystemExit, ValueError) as e:
                    raise SettingsError(f"pin {p}: {e}")
            if "values" in a:
                info["sweep"] = list(a["values"])
            for k in ("edge", "active"):
                if k in a:
                    info[k] = a[k]
            self.pins[p] = info
        self.pin_index = {p: i for i, p in enumerate(tsc.pins)}
        self.inputs = [p for p, a in self.pins.items() if a["dir"] == "input"]
        self.inout_set = {p for p, a in self.pins.items() if a["dir"] == "inout"}
        self.input_set = set(self.inputs) | self.inout_set      # graph leaves (see select)
        self.outputs = [p for p, a in self.pins.items() if a["dir"] in ("output", "inout")]
        for p in self.outputs:
            self.pins[p]["analyze"] = p not in settings.excluded
        self.analyzed = [p for p in self.outputs if self.pins[p]["analyze"]]
        if len(self.analyzed) != len(self.outputs):
            cfg["outputs"] = list(self.analyzed)
        self.supplies = {n for n in on_gate | set(chan_adj) | top_pins if is_supply(n)}
        self.on_gate, self.chan_adj = on_gate, chan_adj
        self.sig = (on_gate | top_pins) - self.supplies
        self._ccb = False
        self._parts, self._active = {}, None

    # ---- stages --------------------------------------------------------------
    def select(self, root=None):
        """Activate the stages for tracing `root`. A bidirectional pin is an
        input for every other output (the channel graph is cut there) and a
        driven net only when it is the root itself: same rule as cdl2arcs.run."""
        key = root if root in self.inout_set else None
        if self._ccb and self._active == key:
            return
        part = self._parts.get(key)
        if part is None:
            cut = set(self.inputs) | (self.inout_set - {key})
            ccbs, net2ccb = C2A.build_ccbs(self.trans, self.supplies | cut)
            succ = {c.id: set() for c in ccbs}
            for c in ccbs:
                for g in c.gate_in:
                    if g in net2ccb and net2ccb[g] is not c:
                        succ[net2ccb[g].id].add(c.id)
            fb = set()
            for comp in C2A.tarjan([c.id for c in ccbs], succ):
                if len(comp) > 1 or ccbs[comp[0]].selfloop:
                    fb.update(comp)
            part = self._parts[key] = (ccbs, net2ccb, fb, cut)
        self.ccbs, self.net2ccb, self.fb, self.input_set = part
        self._active, self._ccb = key, True

    def ensure_ccbs(self):
        if not self._ccb:
            self.select(None)

    def driven(self, out):
        """is `out` driven by a transistor channel (stages for that output active)"""
        self.select(out)
        return out in self.net2ccb

    def known(self, n):
        return n in self.pins or n in self.on_gate or n in self.chan_adj

    def order_key(self, n):
        if n in self.pin_index:
            return (0, self.pin_index[n], 0, n)
        return (1, 0, n.count("/"), n)

    def drivers(self, n):
        """Nets that drive net n: every net on a gate in its stage (also nets of
        the stage itself, e.g. pass-transistor logic) and its channel sources."""
        if n in self.input_set or n in self.supplies:
            return []
        c = self.net2ccb.get(n)
        if c is None:
            return []
        ds = ({g for (_, g, _, _) in c.trans} | c.sources) - self.supplies
        ds.discard(n)
        return sorted(ds, key=self.order_key)

    def is_held(self, n):
        a = self.pins.get(n)
        return bool(a) and a["dir"] == "input" and a["type"] in ("static", "analog")

    def kind(self, n, clocks=(), asyncs=()):
        a = self.pins.get(n)
        if a:
            if a["dir"] == "input" or (a["dir"] == "inout" and n in self.input_set):
                if n in clocks or a["type"] == "clock":
                    return "clock"
                if n in asyncs or a["type"] == "async":
                    return "async"
                if a["type"] in ("static", "analog"):
                    return "held"
                return "input"
            return "output"
        c = self.net2ccb.get(n)
        if c is None:
            return "undriven"
        return "storage" if c.id in self.fb else "internal"

    def cone_graph(self, root, max_depth=0, show_held=True):
        """Fan-in cone of root as a net graph. Edge p -> n: p drives n's stage."""
        self.select(root)
        nodes = {}

        def make(n, d):
            nodes[n] = {"depth": d, "preds": [], "succ": [], "truncated": 0, "hidden": []}

        make(root, 0)
        q = deque([root])
        while q:
            n = q.popleft()
            info = nodes[n]
            if n in self.input_set and n != root:
                continue
            drv = self.drivers(n)
            if not drv:
                continue
            if max_depth and info["depth"] >= max_depth:
                info["truncated"] = len(drv)
                continue
            for p in drv:
                if not show_held and self.is_held(p):
                    info["hidden"].append(p)
                    continue
                if p not in nodes:
                    make(p, info["depth"] + 1)
                    q.append(p)
                info["preds"].append(p)
                nodes[p]["succ"].append(n)
        return {"root": root, "nodes": nodes}

    def coupling(self, nodes):
        """Pairs of graph nets joined through transistor channels of one stage
        (transmission gates, shared storage nodes)."""
        by_ccb = defaultdict(list)
        for n in nodes:
            c = self.net2ccb.get(n)
            if c is not None and n not in self.input_set:
                by_ccb[c.id].append(n)
        pairs = set()
        for cid, ns in by_ccb.items():
            if len(ns) < 2:
                continue
            c, targets = self.ccbs[cid], set(ns)
            for n in ns:
                seen, st = {n}, [n]
                while st:
                    x = st.pop()
                    for y in self.chan_adj[x]:
                        if y in seen or y not in c.internal:
                            continue
                        seen.add(y)
                        if y in targets:
                            pairs.add(tuple(sorted((n, y))))
                        elif y not in self.sig:
                            st.append(y)
        return sorted(pairs)


def bus_parts(pin):
    m = BUS_RE.match(pin)
    return (m.group(1), int(m.group(3)), m.group(2), m.group(4)) if m else None


def bus_bits(pins, v):
    """value per pin; a code > 1 is spread over the selected bits of each bus"""
    if v in (0, 1):
        return {p: v for p in pins}
    groups = defaultdict(list)
    for p in pins:
        bp = bus_parts(p)
        if bp is None:
            raise SettingsError(f"{v} is a bus code but {p} has no bit index. "
                                "Select the bus bits, or use 0 / 1.")
        groups[bp[0]].append((bp[1], p))
    out = {}
    for base, lst in groups.items():
        lsb, msb = min(i for i, _ in lst), max(i for i, _ in lst)
        if v >= 1 << (msb - lsb + 1):
            raise SettingsError(f"{v} does not fit in {base}<{msb}:{lsb}>")
        for i, p in lst:
            out[p] = (v >> (i - lsb)) & 1
    return out


def sweep_key(pins, values):
    """cfg key for a mode sweep over pins (one pin, or contiguous bits of one bus)"""
    if len(pins) == 1 and bus_parts(pins[0]) is None:
        if any(v not in (0, 1) for v in values):
            raise SettingsError(f"{pins[0]} is a single bit: sweep values must be 0 or 1")
        return pins[0]
    parts = [bus_parts(p) for p in pins]
    if any(bp is None for bp in parts) or len({bp[0] for bp in parts}) != 1:
        raise SettingsError("A sweep (list of values) needs the bits of one bus selected, "
                            "or a single pin.")
    idx = sorted(bp[1] for bp in parts)
    if idx != list(range(idx[0], idx[-1] + 1)):
        raise SettingsError("A sweep needs contiguous bus bits (e.g. all of DIV<3:0>).")
    base, ob, cb = parts[0][0], parts[0][2], parts[0][3]
    width = idx[-1] - idx[0] + 1
    for v in values:
        if v >= 1 << width:
            raise SettingsError(f"{v} does not fit in {width} bits")
    return f"{base}{ob}{idx[-1]}:{idx[0]}{cb}"


# =============================================================================
# Net trace text files (one per output, written to <outdir>/net_traces/)
# =============================================================================
TRACE_DIR = "net_traces"


def trace_filename(net, taken):
    base = re.sub(r"[^\w.-]+", "_", net).strip("_") or "net"
    name, k = base, 2
    while name.lower() in taken:
        name, k = f"{base}_{k}", k + 1
    taken.add(name.lower())
    return name + ".txt"


def _pin_note(m, n):
    a = m.pins.get(n)
    if not a or a["dir"] != "input":
        return ""
    if "sweep" in a:
        key = m.settings.sweep_of(n) or n
        return f", sweep {key} = " + ",".join(str(v) for v in a["sweep"])
    if "value" in a:
        return f" = {a['value']}"
    if a["type"] in ("static", "analog"):
        return " = X"
    return ""


def trace_lines(m, out, clocks=(), asyncs=(), analysis=None, stamp=""):
    """Plain-text fan-in trace of one output: summary, the nets of the cone and
    the transistors of each stage. No path drawings: the Net Graph tab shows those."""
    G = m.cone_graph(out, 0, True)
    nodes = G["nodes"]
    kind = {n: m.kind(n, clocks, asyncs) for n in nodes}
    L = []
    W = L.append
    W(f"NET TRACE  {out}")
    W(f"cell     : {m.top}")
    W(f"netlist  : {m.design.path}")
    if stamp:
        W(f"written  : {stamp}")
    W("")
    W("Fan-in cone of the output: every net whose value can reach it, back to the")
    W("primary inputs. NETS lists them; 'driven by' names the nets on the transistor")
    W("gates or channels of the stage that drives each one. STAGES lists the")
    W("transistors. Supplies are not listed. Net names are the flattened netlist")
    W("names (instance path / net).")
    W("")
    if out not in m.net2ccb:
        W("This output is not driven by any transistor channel (passthrough or unconnected).")
        return L

    ins = sorted((n for n in nodes if kind[n] in INPUT_KINDS and n != out), key=m.order_key)
    succ = {n: i["succ"] for n, i in nodes.items()}
    loops = [sorted(c, key=m.order_key) for c in C2A.tarjan(list(nodes), succ) if len(c) > 1]
    stages = {}
    for n in nodes:
        c = m.net2ccb.get(n) if n not in m.input_set else None
        if c is not None:
            stages.setdefault(c.id, [c, []])[1].append(n)
    W("SUMMARY")
    W(f"  nets          : {len(nodes)}")
    W(f"  stages        : {len(stages)} ({sum(len(c.trans) for c, _ in stages.values())} transistors)")
    W(f"  max depth     : {max(i['depth'] for i in nodes.values())} stages")
    W(f"  inputs ({len(ins)})    : " + (", ".join(f"{n} [{kind[n]}{_pin_note(m, n)}]" for n in ins) or "-"))
    stor = sorted((n for n in nodes if kind[n] == "storage"), key=m.order_key)
    W(f"  storage nets  : {' '.join(stor) or '-'}")
    und = sorted((n for n in nodes if kind[n] == "undriven"), key=m.order_key)
    if und:
        W(f"  UNDRIVEN nets : {' '.join(und)}   (nothing drives them: value is X)")
    W(f"  feedback loops: {len(loops)}")
    for i, lp in enumerate(loops, 1):
        W(f"    loop {i}: {' '.join(lp)}")
    if analysis:
        W("")
        W("ANALYSIS (from the last run)")
        for ln in analysis:
            W("  " + ln)

    W("")
    W("NETS (depth = stages away from the output)")
    wn = max(len(n) for n in nodes)
    W(f"  {'depth':<5}  {'net':<{wn}}  {'kind':<8}  {'stage':<6}  driven by")
    for n, i in nodes.items():
        c = m.net2ccb.get(n) if n not in m.input_set else None
        st = f"S{c.id}" if c is not None else "-"
        drv = ", ".join(i["preds"]) if i["preds"] else ("(primary input)" if kind[n] in INPUT_KINDS else "-")
        W(f"  {i['depth']:<5}  {n:<{wn}}  {kind[n]:<8}  {st:<6}  {drv}")

    W("")
    W("STAGES (channel-connected transistor groups that drive the nets above)")
    order = sorted(stages.values(), key=lambda cv: (min(nodes[n]["depth"] for n in cv[1]), cv[0].id))
    for c, ns in order:
        ns = sorted(ns, key=m.order_key)
        fb = ", feedback loop" if c.id in m.fb else ""
        W(f"  S{c.id}  drives {', '.join(ns)}   ({len(c.trans)} transistor{'s' if len(c.trans) != 1 else ''}{fb})")
        W(f"       inputs: {', '.join(sorted((c.gate_in | c.sources) - m.supplies, key=m.order_key)) or '-'}")
        gw = max(len(g) for (_, g, _, _) in c.trans)
        for (t, g, a, b) in c.trans:
            W(f"       {'PMOS' if t == 'p' else 'NMOS'}  g={g:<{gw}}  {a} <-> {b}")
    return L


def write_traces(m, folder, outputs, roles=None, analysis=None):
    """Write <folder>/<output>.txt for each output plus _index.txt. Returns paths."""
    import datetime
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    taken, rows, paths = {"_index"}, [], []
    shown = m._active if m._ccb else None       # stages of the graph on screen
    for out in outputs:
        clocks, asyncs = roles(out) if roles else ((), ())
        lines = trace_lines(m, out, clocks, asyncs, analysis(out) if analysis else None, stamp)
        fn = trace_filename(out, taken)
        p = os.path.join(folder, fn)
        with open(p, "w") as f:
            f.write("\n".join(lines) + "\n")
        paths.append(p)
        G = m.cone_graph(out, 0, True) if m.driven(out) else {"nodes": {out: None}}
        n_in = sum(1 for n in G["nodes"] if n in m.input_set and n != out)
        rows.append((out, len(G["nodes"]), n_in, fn))
    m.select(shown)                             # back to the stages of the graph on screen
    w = max([len(r[0]) for r in rows] + [6])
    idx = [f"Net traces for {m.top}  ({stamp})", f"netlist: {m.design.path}", "",
           f"{'output':<{w}}  {'nets':>5}  {'inputs':>6}  file"]
    idx += [f"{o:<{w}}  {n:>5}  {i:>6}  {fn}" for o, n, i, fn in rows]
    with open(os.path.join(folder, "_index.txt"), "w") as f:
        f.write("\n".join(idx) + "\n")
    return paths


# =============================================================================
# Graph layout (layered, output on the right, inputs on the left)
# =============================================================================
def _pav(vals):
    """isotonic regression (pool adjacent violators): nondecreasing fit"""
    blocks = []
    for v in vals:
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            m2, c2 = blocks.pop()
            m1, c1 = blocks.pop()
            blocks.append([(m1 * c1 + m2 * c2) / (c1 + c2), c1 + c2])
    out = []
    for m, c in blocks:
        out += [m] * c
    return out


def layout_graph(G, widths, H=26.0, vgap=14.0, hgap=90.0):
    nodes, root = G["nodes"], G["root"]
    is_in = {n: i["kind"] in INPUT_KINDS and n != root for n, i in nodes.items()}
    in_col = max([i["depth"] for n, i in nodes.items() if not is_in[n]] + [0]) + 1
    col = {n: (in_col if is_in[n] else i["depth"]) for n, i in nodes.items()}
    cols = defaultdict(list)
    for n in nodes:
        cols[col[n]].append(n)
    ks = sorted(cols)
    gap = H + vgap
    up = {n: [s for s in nodes[n]["succ"] if col[s] < col[n]] for n in nodes}
    dn = {n: [p for p in nodes[n]["preds"] if col[p] > col[n]] for n in nodes}
    y = {}
    for k in ks:
        lst = cols[k]
        for i, n in enumerate(lst):
            y[n] = (i - (len(lst) - 1) / 2.0) * gap

    def sweep(order, nbr):
        for k in order:
            lst = cols[k]
            des = {n: (sum(y[m] for m in nbr[n]) / len(nbr[n]) if nbr[n] else y[n]) for n in lst}
            lst.sort(key=lambda n: (des[n], y[n]))
            fit = _pav([des[n] - i * gap for i, n in enumerate(lst)])
            for i, n in enumerate(lst):
                y[n] = fit[i] + i * gap

    sweep(ks[1:], up)
    for _ in range(4):
        sweep(ks[-2::-1], dn)
        sweep(ks[1:], up)
    colw = {k: max(widths[n] for n in cols[k]) for k in ks}
    xs, prev = {}, None
    for k in ks:
        xs[k] = 0.0 if prev is None else xs[prev] - colw[prev] / 2 - colw[k] / 2 - hgap
        prev = k
    return {"x": {n: xs[col[n]] for n in nodes}, "y": y, "col": col, "w": widths, "h": H}


def edge_points(L, p, n):
    """cubic Bezier (p0, c1, c2, p1) for edge p -> n"""
    X, Y, W, H, col = L["x"], L["y"], L["w"], L["h"], L["col"]
    if col[p] > col[n]:                                  # forward: left to right
        x1, x2 = X[p] + W[p] / 2, X[n] - W[n] / 2
        dx = max(30.0, (x2 - x1) * 0.5)
        return [(x1, Y[p]), (x1 + dx, Y[p]), (x2 - dx, Y[n]), (x2, Y[n])]
    if col[p] == col[n]:                                 # same column: bulge right
        a, b = X[p] + W[p] / 2, X[n] + W[n] / 2
        bulge = 36 + abs(Y[p] - Y[n]) * 0.15
        return [(a, Y[p]), (a + bulge, Y[p]), (b + bulge, Y[n]), (b, Y[n])]
    yb = max(Y[p], Y[n]) + H / 2 + 40                    # back edge: loop below
    return [(X[p], Y[p] + H / 2), (X[p], yb), (X[n], yb), (X[n], Y[n] + H / 2)]


def coupling_points(L, a, b):
    X, Y, W = L["x"], L["y"], L["w"]
    xa, xb = X[a] - W[a] / 2, X[b] - W[b] / 2
    bulge = 28 + abs(Y[a] - Y[b]) * 0.2
    return [(xa, Y[a]), (xa - bulge, Y[a]), (xb - bulge, Y[b]), (xb, Y[b])]


def arrow_points(pts, size=8.0, half=3.5):
    (x2, y2) = pts[-1]
    for (x1, y1) in (pts[-2], pts[-3], pts[0]):
        dx, dy = x2 - x1, y2 - y1
        d = (dx * dx + dy * dy) ** 0.5
        if d > 1e-6:
            break
    else:
        return None
    ux, uy = dx / d, dy / d
    bx, by = x2 - ux * size, y2 - uy * size
    return [(x2, y2), (bx - uy * half, by + ux * half), (bx + uy * half, by - ux * half)]


# =============================================================================
# Graph items
# =============================================================================
class EdgeItem(QtWidgets.QGraphicsItem):
    def __init__(self, pts, cls):
        super().__init__()
        self.base_width, self.dash, arrow = EDGE_STYLE[cls]
        self.base = EDGE_COLOR[cls]
        self.path = QtGui.QPainterPath(QtCore.QPointF(*pts[0]))
        self.path.cubicTo(QtCore.QPointF(*pts[1]), QtCore.QPointF(*pts[2]), QtCore.QPointF(*pts[3]))
        ap = arrow_points(pts) if arrow else None
        self.arrow = QtGui.QPolygonF([QtCore.QPointF(*q) for q in ap]) if ap else None
        r = self.path.boundingRect()
        if self.arrow is not None:
            r = r.united(self.arrow.boundingRect())
        self._rect = r.adjusted(-4, -4, 4, 4)
        self.set_style(self.base)

    def set_style(self, color, width=None, z=0.0):
        self.color = QtGui.QColor(color)
        self.width = self.base_width if width is None else width
        self.setZValue(z)
        self.update()

    def boundingRect(self):
        return self._rect

    def paint(self, p, opt, widget=None):
        pen = QtGui.QPen(self.color, self.width)
        pen.setCosmetic(True)
        if self.dash:
            pen.setDashPattern(self.dash)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(self.path)
        if self.arrow is not None:
            p.setPen(Qt.NoPen)
            p.setBrush(self.color)
            p.drawPolygon(self.arrow)


class NodeItem(QtWidgets.QGraphicsPathItem):
    def __init__(self, net, kind, rect, label, font, root=False, truncated=False):
        path = QtGui.QPainterPath()
        path.addRoundedRect(rect, 5, 5)
        super().__init__(path)
        self.net, self.kind, self.root, self.truncated = net, kind, root, truncated
        self.text = QtWidgets.QGraphicsSimpleTextItem(label, self)
        self.text.setFont(font)
        br = self.text.boundingRect()
        self.text.setPos(rect.center().x() - br.width() / 2, rect.center().y() - br.height() / 2)
        self.setZValue(2)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.PointingHandCursor)
        self.set_state("normal")

    def set_state(self, state):
        col = QtGui.QColor(KIND_COLOR[self.kind])
        if state == "dim":
            pen, brush, tc = QtGui.QPen(QtGui.QColor("#3A3A3A"), 1.0), QtGui.QColor(C["bg"]), "#555555"
        elif state == "sel":
            pen, brush, tc = QtGui.QPen(QtGui.QColor(C["link"]), 2.4), QtGui.QColor(C["select"]), C["fg_hi"]
        else:
            pen = QtGui.QPen(col, 2.2 if self.root else 1.3)
            brush, tc = blend(col, C["bg"], 0.24 if self.root else 0.12), col
        if self.truncated and state != "sel":
            pen.setStyle(Qt.DashLine)
        self.setPen(pen)
        self.setBrush(brush)
        self.text.setBrush(QtGui.QColor(tc))


class GraphView(QtWidgets.QGraphicsView):
    nodeClicked = QtCore.pyqtSignal(object)
    nodeDoubleClicked = QtCore.pyqtSignal(object)

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(QtGui.QPainter.Antialiasing | QtGui.QPainter.TextAntialiasing)
        self.setDragMode(QtWidgets.QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QtWidgets.QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QtWidgets.QGraphicsView.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportUpdateMode(QtWidgets.QGraphicsView.SmartViewportUpdate)
        self._press = None
        self.viewport().grabGesture(Qt.PinchGesture)

    def node_at(self, pos):
        it = self.itemAt(pos)
        while it is not None and not isinstance(it, NodeItem):
            it = it.parentItem()
        return it

    def mousePressEvent(self, e):
        self._press = e.pos()
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        super().mouseReleaseEvent(e)
        if e.button() == Qt.LeftButton and self._press is not None and \
                (e.pos() - self._press).manhattanLength() < 4:
            it = self.node_at(e.pos())
            self.nodeClicked.emit(it.net if it else None)
        self._press = None

    def mouseDoubleClickEvent(self, e):
        it = self.node_at(e.pos())
        if it is not None:
            self.nodeDoubleClicked.emit(it.net)

    def zoom_by(self, f):
        cur = self.transform().m11()
        f = max(0.04 / cur, min(4.0 / cur, f))
        self.scale(f, f)

    def wheelEvent(self, e):
        # mouse wheel (or Ctrl/Cmd + trackpad scroll) zooms; plain trackpad scroll pans
        if e.pixelDelta().isNull() or e.modifiers() & (Qt.ControlModifier | Qt.MetaModifier):
            self.zoom_by(1.0015 ** e.angleDelta().y())
        else:
            d = e.pixelDelta()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - d.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - d.y())

    def viewportEvent(self, e):
        if e.type() == QtCore.QEvent.NativeGesture and e.gestureType() == Qt.ZoomNativeGesture:
            self.zoom_by(1.0 + e.value())
            return True
        if e.type() == QtCore.QEvent.Gesture:
            g = e.gesture(Qt.PinchGesture)
            if g is not None:
                self.zoom_by(g.scaleFactor())
                return True
        return super().viewportEvent(e)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom_by(1.25)
        elif e.key() == Qt.Key_Minus:
            self.zoom_by(0.8)
        else:
            super().keyPressEvent(e)


# =============================================================================
# Small widgets
# =============================================================================
def head(text):
    lb = QtWidgets.QLabel(text.upper())
    lb.setObjectName("head")
    return lb


def hint(text):
    lb = QtWidgets.QLabel(text)
    lb.setObjectName("hint")
    lb.setWordWrap(True)
    return lb


def button(text, slot=None, name=None, tip=None, icon=None):
    b = QtWidgets.QPushButton(text)
    if name:
        b.setObjectName(name)
    if icon:
        set_icon(b, icon, C["fg_hi"] if name == "accent" else C["fg"])
    if slot:
        b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    return b


def tool(text, slot=None, tip=None, icon=None):
    """Tool button; with an icon and no text it shows only the icon."""
    b = QtWidgets.QToolButton()
    b.setText(text)
    if icon:
        set_icon(b, icon)
        if text:
            b.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    if slot:
        b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    return b


class ReportHighlighter(QtGui.QSyntaxHighlighter):
    def __init__(self, doc):
        super().__init__(doc)

        def fmt(color, bold=False, italic=False):
            f = QtGui.QTextCharFormat()
            f.setForeground(QtGui.QColor(color))
            if bold:
                f.setFontWeight(QtGui.QFont.Bold)
            f.setFontItalic(italic)
            return f
        self.rules = [
            (re.compile(r"^\$ "), fmt(C["dim"])),
            (re.compile(r"^OUTPUT "), fmt(SYN["yellow"], bold=True)),
            (re.compile(r"^(MODE |={10,})"), fmt(C["link"], bold=True)),
            (re.compile(r"^cell "), fmt(C["fg_hi"], bold=True)),
            (re.compile(r"^\s*WARN"), fmt(C["warn"])),
            (re.compile(r"^\s*(NOTE|INFO)"), fmt(C["muted"], italic=True)),
            (re.compile(r"^\s*arc\s"), fmt(SYN["teal"])),
            (re.compile(r"^\s*con\s"), fmt(SYN["purple"])),
            (re.compile(r"^\s*(function|ff|latch|clock|async|three_state)\s*:"), fmt(SYN["lblue"])),
            (re.compile(r"^\s*\S+\s+->\s+\S+:"), fmt(SYN["lblue"])),
            (re.compile(r"^wrote |^finished"), fmt(SYN["green"])),
            (re.compile(r"^(ERROR|Traceback|\s+File |\w*Error)"), fmt(C["error"])),
            (re.compile(r"^  -> DIFFERS"), fmt(C["warn"], bold=True)),
        ]

    def highlightBlock(self, text):
        for rx, f in self.rules:
            if rx.match(text):
                self.setFormat(0, len(text), f)
                return


# =============================================================================
# Pins page
# =============================================================================
class PinsPage(QtWidgets.QWidget):
    COLS = ["Pin", "Direction", "Source", "Type", "Value", "Clock / async", "Analyze"]

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self.mono = mono_font()
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ---- left: filter + table
        left = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(0)
        self.banner = QtWidgets.QFrame()
        self.banner.setObjectName("banner")
        bl = QtWidgets.QHBoxLayout(self.banner)
        bl.setContentsMargins(10, 5, 10, 5)
        bl.setSpacing(6)
        self.banner_text = QtWidgets.QLabel()
        self.banner_text.setWordWrap(True)
        s = self.banner_text.fontMetrics().height()
        warn_icon = QtWidgets.QLabel()
        warn_icon.setPixmap(make_icon("warning", s, C["warn"]).pixmap(s, s))
        bl.addWidget(warn_icon, 0, Qt.AlignTop)
        bl.addWidget(self.banner_text, 1)
        self.banner.hide()
        lv.addWidget(self.banner)
        tb = QtWidgets.QWidget()
        tb.setObjectName("toolbar")
        th = QtWidgets.QHBoxLayout(tb)
        th.setContentsMargins(10, 6, 10, 6)
        self.filter = QtWidgets.QLineEdit()
        self.filter.setPlaceholderText("Filter pins: text, or a pattern like DIV<*> or TRIM[3:0]")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.select_visible)
        th.addWidget(self.filter, 1)
        th.addSpacing(8)
        th.addWidget(QtWidgets.QLabel("Select"))
        th.addWidget(tool("All", self.select_visible, "Select every visible pin (Enter in the filter box)"))
        th.addWidget(tool("Inputs", lambda: self.select_where(lambda a: a["dir"] == "input")))
        th.addWidget(tool("Outputs", lambda: self.select_where(lambda a: a["dir"] in ("output", "inout"))))
        th.addWidget(tool("None", lambda: self.table.clearSelection()))
        lv.addWidget(tb)

        t = self.table = QtWidgets.QTableWidget(0, len(self.COLS))
        t.setHorizontalHeaderLabels(self.COLS)
        t.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        t.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        t.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        t.setShowGrid(False)
        t.setWordWrap(False)
        t.verticalHeader().hide()
        t.verticalHeader().setDefaultSectionSize(24)
        hh = t.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for i, w in enumerate([200, 90, 90, 80, 150, 120, 70]):
            t.setColumnWidth(i, w)
        hh.setStretchLastSection(True)
        t.itemSelectionChanged.connect(self.on_selection)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self.context_menu)
        t.doubleClicked.connect(self.on_double)
        lv.addWidget(t, 1)
        for key, d in (("I", "input"), ("O", "output"), ("U", "auto")):
            sc = QtWidgets.QShortcut(QtGui.QKeySequence(key), t)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(lambda d=d: self.set_dir(d))
        lay.addWidget(left, 1)

        # ---- right: actions on the selection
        side = QtWidgets.QWidget()
        side.setObjectName("sidePanel")
        side.setFixedWidth(290)
        sv = QtWidgets.QVBoxLayout(side)
        sv.setContentsMargins(14, 6, 14, 12)
        sv.setSpacing(6)
        sv.addWidget(head("Selection"))
        self.sel_label = QtWidgets.QLabel("No pins selected")
        self.sel_label.setWordWrap(True)
        sv.addWidget(self.sel_label)

        sv.addWidget(head("Direction"))
        g = QtWidgets.QGridLayout()
        g.setSpacing(6)
        self.dir_buttons = []
        for i, (txt, d, tip) in enumerate([
                ("Input", "input", "Set as input (I)"), ("Output", "output", "Set as output (O)"),
                ("Inout", "inout", "Set as bidirectional; analysed like an output"),
                ("Auto", "auto", "Back to PININFO / inferred direction (U)"),
                ("Power", "power", "Treat as a power supply"),
                ("Ground", "ground", "Treat as a ground supply")]):
            b = button(txt, lambda _=False, d=d: self.set_dir(d), tip=tip)
            g.addWidget(b, i // 2, i % 2)
            self.dir_buttons.append(b)
        sv.addLayout(g)

        sv.addWidget(head("Role (inputs)"))
        form = QtWidgets.QFormLayout()
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.type_cb = QtWidgets.QComboBox()
        self.type_cb.addItems(TYPES)
        self.type_cb.currentTextChanged.connect(self.on_type)
        form.addRow("Type", self.type_cb)
        self.opt_label = QtWidgets.QLabel("Value")
        self.opt_stack = QtWidgets.QStackedWidget()
        self.opt_none = QtWidgets.QLabel("-")
        self.opt_none.setObjectName("muted")
        self.value_ed = QtWidgets.QLineEdit()
        self.value_ed.setPlaceholderText("0, 1, 8'h80, or 1,2,4,8")
        self.value_ed.returnPressed.connect(self.apply_role)
        self.edge_cb = QtWidgets.QComboBox()
        self.edge_cb.addItems(["rising", "falling"])
        self.active_cb = QtWidgets.QComboBox()
        self.active_cb.addItems(["0  (active-low)", "1  (active-high)"])
        for w in (self.opt_none, self.value_ed, self.edge_cb, self.active_cb):
            self.opt_stack.addWidget(w)
        form.addRow(self.opt_label, self.opt_stack)
        sv.addLayout(form)
        self.role_btn = button("Apply role", self.apply_role, name="accent")
        sv.addWidget(self.role_btn)
        sv.addWidget(hint("static: held at the value, removed from functions and arcs. "
                          "analog: bias pin held at the value. A bus code like 8'h80 is "
                          "spread over the selected bus bits. A list like 1,2,4,8 runs one "
                          "analysis per value (modes) and compares them."))

        sv.addWidget(head("Analyze (outputs)"))
        ah = QtWidgets.QHBoxLayout()
        ah.setSpacing(6)
        self.inc_btn = button("Include", lambda: self.set_analyze(True))
        self.exc_btn = button("Exclude", lambda: self.set_analyze(False))
        ah.addWidget(self.inc_btn)
        ah.addWidget(self.exc_btn)
        sv.addLayout(ah)
        self.graph_btn = button("Show net graph", self.show_graph,
                                tip="Open the fan-in graph of the selected pin")
        sv.addWidget(self.graph_btn)
        sv.addStretch(1)
        sv.addWidget(hint("Shift / Ctrl / Cmd click to select several pins. Keys: I input, "
                          "O output, U auto. Right-click for the same actions."))
        lay.addWidget(side)
        self.on_type("data")
        self.on_selection()

    # ---- table ---------------------------------------------------------------
    def refresh(self):
        m = self.win.model
        keep = set(self.selected_pins())
        t = self.table
        t.blockSignals(True)
        t.clearContents()
        t.setRowCount(0)
        if m is None:
            t.blockSignals(False)
            self.banner.hide()
            self.on_selection()
            return
        t.setRowCount(len(m.pins))
        green, muted = QtGui.QColor(SYN["green"]), QtGui.QColor(C["muted"])
        for r, (p, a) in enumerate(m.pins.items()):
            d = a["dir"]
            sup = d in ("power", "ground")
            if "sweep" in a:
                val = "sweep " + ", ".join(str(v) for v in a["sweep"])
            elif "value" in a:
                val = str(a["value"])
            elif a.get("type") in ("static", "analog"):
                val = "X (no value)"
            else:
                val = ""
            timing = (f"edge {a['edge']}" if "edge" in a else
                      f"active {a['active']}" if "active" in a else "")
            an = ("yes" if a["analyze"] else "no") if d in ("output", "inout") else ""
            cells = [p, d, a["src"], "" if sup else a["type"], val, timing, an]
            for c, txt in enumerate(cells):
                it = QtWidgets.QTableWidgetItem(txt)
                it.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                if txt and c in (0, 4, 5):
                    it.setToolTip(txt)
                if c == 0:
                    it.setFont(self.mono)
                    it.setData(Qt.UserRole, p)
                    it.setForeground(QtGui.QColor(C["muted"] if sup else C["fg_hi"]))
                elif c == 1:
                    it.setForeground(QtGui.QColor(DIR_COLOR.get(d, C["fg"])))
                elif c == 2:
                    it.setForeground(QtGui.QColor(C["link"]) if txt == "set" else muted)
                elif c == 3 and txt not in ("data", ""):
                    it.setForeground(QtGui.QColor(KIND_COLOR.get(
                        {"static": "held", "analog": "held"}.get(txt, txt), C["fg"])))
                elif c == 6:
                    it.setForeground(green if txt == "yes" else muted)
                t.setItem(r, c, it)
        sel = QtCore.QItemSelection()
        for r in range(t.rowCount()):
            if t.item(r, 0).data(Qt.UserRole) in keep:
                sel.select(t.model().index(r, 0), t.model().index(r, len(self.COLS) - 1))
        t.selectionModel().select(sel, QtCore.QItemSelectionModel.Select)
        t.blockSignals(False)
        self.apply_filter()
        if m.warns:
            self.banner_text.setText(f"{len(m.warns)} netlist warning(s): " + m.warns[0]
                                     + ("   (hover for all)" if len(m.warns) > 1 else ""))
            self.banner.setToolTip("\n".join(m.warns))
            self.banner.show()
        else:
            self.banner.hide()
        self.on_selection()

    def apply_filter(self):
        f = self.filter.text().strip()
        t = self.table
        glob = any(ch in f for ch in "*?[<:")
        for r in range(t.rowCount()):
            p = t.item(r, 0).data(Qt.UserRole)
            if not f:
                hide = False
            elif glob:
                try:
                    hide = not C2A.pin_match(p, f)
                except Exception:
                    hide = f.lower() not in p.lower()
            else:
                hide = f.lower() not in p.lower()
            t.setRowHidden(r, hide)

    def select_where(self, pred):
        m = self.win.model
        if not m:
            return
        t = self.table
        t.clearSelection()
        sel = QtCore.QItemSelection()
        for r in range(t.rowCount()):
            p = t.item(r, 0).data(Qt.UserRole)
            if not t.isRowHidden(r) and pred(m.pins[p]):
                sel.select(t.model().index(r, 0), t.model().index(r, len(self.COLS) - 1))
        t.selectionModel().select(sel, QtCore.QItemSelectionModel.Select)
        t.setFocus()

    def select_visible(self):
        self.select_where(lambda a: True)

    def selected_pins(self):
        t = self.table
        rows = sorted({i.row() for i in t.selectionModel().selectedRows()}) if t.selectionModel() else []
        return [t.item(r, 0).data(Qt.UserRole) for r in rows if t.item(r, 0)]

    def on_selection(self):
        pins = self.selected_pins()
        m = self.win.model
        n = len(pins)
        if n == 0:
            self.sel_label.setText("No pins selected")
        else:
            names = ", ".join(pins[:6]) + (f" and {n - 6} more" if n > 6 else "")
            self.sel_label.setText(f"<b>{n}</b> pin{'s' if n != 1 else ''}: {html.escape(names)}")
        for w in self.dir_buttons + [self.role_btn, self.inc_btn, self.exc_btn, self.type_cb]:
            w.setEnabled(n > 0)
        self.graph_btn.setEnabled(n == 1)
        if n and m:
            a = m.pins[pins[0]]
            if a.get("type") in TYPES:
                self.type_cb.blockSignals(True)
                self.type_cb.setCurrentText(a["type"])
                self.type_cb.blockSignals(False)
                self.on_type(a["type"])
            if "sweep" in a:
                self.value_ed.setText(", ".join(str(v) for v in a["sweep"]))
            elif "value" in a and n == 1:
                self.value_ed.setText(str(a["value"]))
            if "edge" in a:
                self.edge_cb.setCurrentText(a["edge"])
            if "active" in a:
                self.active_cb.setCurrentIndex(1 if int(a["active"]) else 0)

    def on_type(self, typ):
        page = {"static": 1, "analog": 1, "clock": 2, "async": 3}.get(typ, 0)
        self.opt_stack.setCurrentIndex(page)
        self.opt_label.setText({1: "Value", 2: "Edge", 3: "Active"}.get(page, "Option"))

    def on_double(self, idx):
        p = self.table.item(idx.row(), 0).data(Qt.UserRole)
        self.win.show_graph(p)

    def show_graph(self):
        pins = self.selected_pins()
        if len(pins) == 1:
            self.win.show_graph(pins[0])

    def context_menu(self, pos):
        pins = self.selected_pins()
        if not pins:
            return
        menu = QtWidgets.QMenu(self)
        for txt, d in (("Set as Input", "input"), ("Set as Output", "output"),
                       ("Set as Inout", "inout"), ("Auto direction", "auto"),
                       ("Set as Power", "power"), ("Set as Ground", "ground")):
            menu.addAction(txt, lambda d=d: self.set_dir(d))
        menu.addSeparator()
        sub = menu.addMenu("Type")
        for typ in ("data", "clock", "async"):
            sub.addAction(typ, lambda typ=typ: self.quick_type(typ))
        sub.addAction("static / analog...", lambda: (self.type_cb.setCurrentText("static"),
                                                     self.value_ed.setFocus()))
        menu.addSeparator()
        menu.addAction("Include in analysis", lambda: self.set_analyze(True))
        menu.addAction("Exclude from analysis", lambda: self.set_analyze(False))
        if len(pins) == 1:
            menu.addSeparator()
            menu.addAction("Show net graph", lambda: self.win.show_graph(pins[0]))
        menu.exec_(self.table.viewport().mapToGlobal(pos))

    def quick_type(self, typ):
        self.type_cb.setCurrentText(typ)
        self.apply_role()

    # ---- actions -------------------------------------------------------------
    def set_dir(self, d):
        pins = self.selected_pins()
        if pins:
            self.win.edit(lambda s, m: self._set_dir(s, m, pins, d),
                          check=None if d == "auto" else (pins, d))

    @staticmethod
    def _set_dir(s, m, pins, d):
        notes = []
        for p in pins:
            pi = m.tsc.pininfo.get(p, "")
            if pi in ("P", "G") and d != {"P": "power", "G": "ground"}[pi]:
                notes.append(f"{p}: *.PININFO marks it as {'power' if pi == 'P' else 'ground'} "
                             "(edit the netlist to change that)")
                continue
            key = s.sweep_of(p)
            if key and d not in ("input", "auto"):
                del s.sweeps[key]
                notes.append(f"removed the mode sweep on {key}")
            o = s.pin.setdefault(p, {})
            if d == "auto":
                o.pop("dir", None)
            else:
                o["dir"] = d
            if d in ("power", "ground"):
                for k in ("type", "value", "edge", "active"):
                    o.pop(k, None)
            if not o:
                del s.pin[p]
            if d in ("output", "inout"):
                s.excluded.discard(p)
        return notes

    def apply_role(self):
        pins = self.selected_pins()
        if not pins:
            return
        typ = self.type_cb.currentText()
        text = self.value_ed.text().strip()
        edge = self.edge_cb.currentText()
        active = self.active_cb.currentIndex()
        self.win.edit(lambda s, m: self._set_role(s, m, pins, typ, text, edge, active))

    @staticmethod
    def _set_role(s, m, pins, typ, text, edge, active):
        notes = []
        pins = [p for p in pins if m.pins[p]["dir"] not in ("power", "ground")]
        if not pins:
            raise SettingsError("Roles apply to signal pins, not supplies.")
        values, bits = None, None
        if typ in ("static", "analog"):
            parts = [x for x in re.split(r"[,\s]+", text) if x]
            try:
                nums = [C2A.parse_value(x) for x in parts]
            except ValueError:
                raise SettingsError(f"Cannot read value '{text}'. Use 0, 1, 0b0101, 0x5, 8'h80, "
                                    "or a list like 1,2,4,8.")
            if len(nums) > 1:
                if typ != "static":
                    raise SettingsError("A list of values (mode sweep) is for static pins.")
                values = nums
            elif nums:
                bits = bus_bits(pins, nums[0])
            elif typ == "static":
                raise SettingsError("A static pin needs a value (0, 1, a bus code, or a list).")
        for key in {s.sweep_of(p) for p in pins} - {None}:
            del s.sweeps[key]
            if values is None:
                notes.append(f"removed the mode sweep on {key}")
        for p in pins:
            o = s.pin.setdefault(p, {})
            for k in ("type", "value", "edge", "active"):
                o.pop(k, None)
            if values is None and typ != "data":
                o["type"] = typ
                if bits is not None:
                    o["value"] = bits[p]
                if typ == "clock":
                    o["edge"] = edge
                if typ == "async":
                    o["active"] = active
            if not o:
                del s.pin[p]
        if values is not None:
            key = sweep_key(pins, values)
            s.sweeps[key] = {"pins": list(pins), "values": values}
            n_modes = 1
            for sw in s.sweeps.values():
                n_modes *= len(sw["values"])
            notes.append(f"{key}: {len(values)} modes ({n_modes} runs in total)")
        return notes

    def set_analyze(self, on):
        pins = self.selected_pins()
        if pins:
            self.win.edit(lambda s, m: self._set_analyze(s, m, pins, on))

    @staticmethod
    def _set_analyze(s, m, pins, on):
        outs = [p for p in pins if p in m.outputs]
        if not outs:
            raise SettingsError("Analyze applies to outputs and inouts; none are selected.")
        for p in outs:
            if on:
                s.excluded.discard(p)
            else:
                s.excluded.add(p)
        skipped = len(pins) - len(outs)
        return [f"{skipped} input / supply pin(s) skipped"] if skipped else []


# =============================================================================
# Net graph page
# =============================================================================
class GraphPage(QtWidgets.QWidget):
    NODE_LIMIT = 1500

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self.gfont = mono_font(-1)
        self.root = None
        self.history = []
        self.sel = None
        self.G = None
        self.dirty = True
        self.links = []
        self.find_hits, self.find_pos = [], -1

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        tb = QtWidgets.QWidget()
        tb.setObjectName("toolbar")
        th = QtWidgets.QHBoxLayout(tb)
        th.setContentsMargins(10, 6, 10, 6)
        th.setSpacing(6)
        th.addWidget(QtWidgets.QLabel("Output"))
        self.root_cb = QtWidgets.QComboBox()
        self.root_cb.setEditable(True)
        self.root_cb.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.root_cb.setMinimumWidth(200)
        self.root_cb.setToolTip("Pick an output, or type any net name and press Enter")
        self.root_cb.activated.connect(lambda i: self.set_root(self.root_cb.itemText(i)))
        self.root_cb.lineEdit().returnPressed.connect(lambda: self.set_root(self.root_cb.currentText()))
        th.addWidget(self.root_cb)
        self.back_btn = tool("Back", self.go_back, "Back to the previous root net", icon="back")
        th.addWidget(self.back_btn)
        th.addSpacing(10)
        th.addWidget(QtWidgets.QLabel("Depth"))
        self.depth = QtWidgets.QSpinBox()
        self.depth.setRange(0, 999)
        self.depth.setSpecialValueText("All")
        self.depth.setButtonSymbols(QtWidgets.QAbstractSpinBox.UpDownArrows)
        self.depth.setToolTip("Stages to trace back from the root (All = up to the inputs)")
        self.depth.valueChanged.connect(lambda _: self.redraw(keep_sel=True))
        th.addWidget(self.depth)
        self.held_cb = QtWidgets.QCheckBox("Held inputs")
        self.held_cb.setChecked(True)
        self.held_cb.setToolTip("Show static / analog inputs")
        self.held_cb.toggled.connect(lambda _: self.redraw(keep_sel=True))
        th.addWidget(self.held_cb)
        self.coup_cb = QtWidgets.QCheckBox("Channel links")
        self.coup_cb.setChecked(True)
        self.coup_cb.setToolTip("Dotted links between nets joined through transistor channels "
                                "of the same stage (transmission gates, storage nodes)")
        self.coup_cb.toggled.connect(lambda _: self.redraw(keep_sel=True))
        th.addWidget(self.coup_cb)
        th.addSpacing(10)
        self.find_ed = QtWidgets.QLineEdit()
        self.find_ed.setPlaceholderText("Find net")
        self.find_ed.setClearButtonEnabled(True)
        self.find_ed.setMaximumWidth(180)
        self.find_ed.returnPressed.connect(self.find_next)
        self.find_ed.textChanged.connect(lambda _: setattr(self, "find_hits", []))
        th.addWidget(self.find_ed)
        th.addStretch(1)
        self.info = QtWidgets.QLabel("")
        self.info.setObjectName("muted")
        th.addWidget(self.info)
        th.addSpacing(6)
        th.addWidget(tool("Fit", self.fit, "Fit the graph in the view (F)"))
        th.addWidget(tool("", lambda: self.view.zoom_by(0.8), "Zoom out (-)", icon="zoom_out"))
        th.addWidget(tool("", lambda: self.view.zoom_by(1.25), "Zoom in (+)", icon="zoom_in"))
        th.addWidget(tool("Export" + sym("ellipsis"), self.export, "Save the graph as PNG or SVG"))
        th.addWidget(tool("Export traces", lambda: self.win.export_traces(),
                          "Write a text trace of every output's cone to <output folder>/net_traces/"))
        lay.addWidget(tb)

        split = QtWidgets.QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        self.scene = QtWidgets.QGraphicsScene(self)
        self.view = GraphView(self.scene)
        self.view.nodeClicked.connect(self.select)
        self.view.nodeDoubleClicked.connect(self.set_root)
        split.addWidget(self.view)
        self.details = QtWidgets.QTextBrowser()
        self.details.setObjectName("details")
        self.details.setOpenLinks(False)
        self.details.anchorClicked.connect(self.on_link)
        self.details.document().setDefaultStyleSheet(
            "a { color: %s; text-decoration: none; }"
            ".h { color: %s; font-weight: bold; }"
            ".sec { color: %s; font-weight: bold; }"
            ".mut { color: %s; }"
            ".mono { font-family: '%s'; }" % (C["link"], C["fg_hi"], C["muted"], C["muted"],
                                               self.gfont.family()))
        self.details.setMinimumWidth(240)
        self.details.document().setDocumentMargin(12)
        split.addWidget(self.details)
        split.setStretchFactor(0, 1)
        split.setSizes([900, 340])
        lay.addWidget(split, 1)

        legend = QtWidgets.QWidget()
        legend.setObjectName("legend")
        lh = QtWidgets.QHBoxLayout(legend)
        lh.setContentsMargins(12, 4, 12, 4)
        lh.setSpacing(0)
        self._legend(lh)
        lh.addStretch(1)
        lay.addWidget(legend)
        for key, fn in (("F", self.fit), ("Escape", lambda: self.select(None))):
            sc = QtWidgets.QShortcut(QtGui.QKeySequence(key), self.view)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(fn)
        self._placeholder("Open a netlist to see its nets.")

    def _legend(self, lay):
        """Legend row: a painted square per net kind and a line sample per edge class.
        EdgeItem draws the samples, so they match the edges of the graph."""
        def text(t):
            lb = QtWidgets.QLabel(t)
            lb.setObjectName("hint")
            lb.ensurePolished()
            return lb

        h = text("").fontMetrics().height()
        dpr = self.devicePixelRatioF()

        def add(w, draw, label):
            pm = QtGui.QPixmap(int(round(w * dpr)), int(round(h * dpr)))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.transparent)
            p = QtGui.QPainter(pm)
            p.setRenderHint(QtGui.QPainter.Antialiasing)
            draw(p, w)
            p.end()
            pic = QtWidgets.QLabel()
            pic.setPixmap(pm)
            if lay.count():
                lay.addSpacing(10)
            lay.addWidget(pic)
            lay.addSpacing(4)
            lay.addWidget(text(label))

        def chip(color):
            def draw(p, w):
                p.setPen(Qt.NoPen)
                p.setBrush(QtGui.QColor(color))
                p.drawRoundedRect(QtCore.QRectF(0, (h - w) / 2.0, w, w), 1.5, 1.5)
            return draw

        def line(cls):
            def draw(p, w):
                y = h / 2.0
                EdgeItem([(1, y), (w / 3.0, y), (2 * w / 3.0, y), (w - 1, y)], cls).paint(p, None)
            return draw

        for k, lbl in (("output", "Output"), ("internal", "Internal"), ("storage", "Storage (loop)"),
                       ("input", "Input"), ("clock", "Clock"), ("async", "Async"),
                       ("held", "Held"), ("undriven", "Undriven")):
            add(max(6, round(h * 0.55)), chip(KIND_COLOR[k]), lbl)
        for cls, lbl in (("cycle", "feedback"), ("coup", "channel link"),
                         ("fanin", "fan-in of selection"), ("fanout", "path to output")):
            add(round(h * 2.2), line(cls), lbl)
        lay.addSpacing(10)
        lay.addWidget(text("<span style='color:%s'>dashed box</span> = depth limit" % C["muted"]))

    # ---- roots ---------------------------------------------------------------
    def model_changed(self):
        m = self.win.model
        self.root_cb.blockSignals(True)
        self.root_cb.clear()
        if m:
            self.root_cb.addItems(m.outputs)
            comp = QtWidgets.QCompleter(sorted(m.sig | set(m.pins), key=m.order_key), self.root_cb)
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setFilterMode(Qt.MatchContains)
            self.root_cb.setCompleter(comp)
        self.root_cb.blockSignals(False)
        if m and (self.root is None or not m.known(self.root)):
            self.root = (m.analyzed or m.outputs or [None])[0]
            self.history = []
            self.sel = None
        if not m:
            self.root = None
        self.root_cb.setEditText(self.root or "")
        self.dirty = True
        if self.isVisible():
            self.redraw(keep_sel=True)

    def set_root(self, net):
        net = (net or "").strip()
        m = self.win.model
        if not net or m is None:
            return
        if not m.known(net):
            low = {n.lower(): n for n in m.sig | set(m.pins)}
            if net.lower() in low:
                net = low[net.lower()]
            else:
                self.win.status(f"No net named '{net}' in {m.top}", error=True)
                self.root_cb.setEditText(self.root or "")
                return
        if self.root and net != self.root:
            self.history.append(self.root)
        self.root = net
        self.sel = None
        self.root_cb.setEditText(net)
        self.redraw()

    def go_back(self):
        if self.history:
            self.root = self.history.pop()
            self.sel = None
            self.root_cb.setEditText(self.root)
            self.redraw()

    # ---- drawing -------------------------------------------------------------
    def _placeholder(self, text):
        self.scene.clear()
        self.nodes, self.edges, self.coups = {}, [], []
        it = self.scene.addSimpleText(text, self.gfont)
        it.setBrush(QtGui.QColor(C["muted"]))
        self.scene.setSceneRect(it.boundingRect().adjusted(-200, -200, 200, 200))
        self.details.setHtml("")
        self.info.setText("")
        self.back_btn.setEnabled(False)

    def showEvent(self, e):
        super().showEvent(e)
        if self.dirty:
            QtCore.QTimer.singleShot(0, lambda: self.redraw(keep_sel=True))

    def redraw(self, keep_sel=False):
        self.dirty = False
        m = self.win.model
        if m is None:
            self._placeholder("Open a netlist to see its nets.")
            return
        if not self.root:
            self._placeholder("This cell has no outputs. Set a pin as output in the Pins tab,\n"
                              "or type a net name in the Output box.")
            return
        QtWidgets.QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self._redraw(m, keep_sel)
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()

    def _redraw(self, m, keep_sel):
        depth = self.depth.value()
        G = m.cone_graph(self.root, depth, self.held_cb.isChecked())
        note = ""
        if depth == 0 and len(G["nodes"]) > self.NODE_LIMIT:
            hist = defaultdict(int)
            for i in G["nodes"].values():
                hist[i["depth"]] += 1
            tot, auto = 0, 1
            for d in sorted(hist):
                tot += hist[d]
                if tot > self.NODE_LIMIT:
                    break
                auto = max(1, d)
            note = f"  (cone has {len(G['nodes'])} nets: depth limited to {auto})"
            self.depth.blockSignals(True)
            self.depth.setValue(auto)
            self.depth.blockSignals(False)
            G = m.cone_graph(self.root, auto, self.held_cb.isChecked())
        clocks, asyncs = self.win.detected_roles(self.root)
        nodes = G["nodes"]
        for n, i in nodes.items():
            i["kind"] = m.kind(n, clocks, asyncs)
        G["coupling"] = m.coupling(nodes) if self.coup_cb.isChecked() else []
        succ = {n: i["succ"] for n, i in nodes.items()}
        cyc = {}
        for k, comp in enumerate(C2A.tarjan(list(nodes), succ)):
            if len(comp) > 1:
                for n in comp:
                    cyc[n] = k
        G["cycle"] = cyc
        fm = QtGui.QFontMetricsF(self.gfont)
        labels = {n: n + (" " + sym("ellipsis") if i["truncated"] else "") for n, i in nodes.items()}
        widths = {n: text_width(fm, labels[n]) + 22 for n in nodes}
        L = layout_graph(G, widths, H=max(24.0, fm.height() + 10))
        self.G, self.L = G, L

        self.scene.clear()
        self.nodes, self.edges, self.coups = {}, [], []
        for n, i in nodes.items():
            for p in i["preds"]:
                is_cyc = p in cyc and cyc.get(n) == cyc[p]
                e = EdgeItem(edge_points(L, p, n), "cycle" if is_cyc else "base")
                self.scene.addItem(e)
                self.edges.append((e, p, n))
        for a, b in G["coupling"]:
            e = EdgeItem(coupling_points(L, a, b), "coup")
            self.scene.addItem(e)
            self.coups.append((e, a, b))
        H = L["h"]
        for n, i in nodes.items():
            rect = QtCore.QRectF(L["x"][n] - widths[n] / 2, L["y"][n] - H / 2, widths[n], H)
            f = QtGui.QFont(self.gfont)
            if n == self.root:
                f.setBold(True)
            it = NodeItem(n, i["kind"], rect, labels[n], f, root=(n == self.root),
                          truncated=bool(i["truncated"]))
            it.setToolTip(self._tooltip(n))
            self.scene.addItem(it)
            self.nodes[n] = it
        r = self.scene.itemsBoundingRect()
        self.scene.setSceneRect(r.adjusted(-3000, -3000, 3000, 3000))
        n_in = sum(1 for i in nodes.values() if i["kind"] in INPUT_KINDS)
        n_st = sum(1 for i in nodes.values() if i["kind"] == "storage")
        n_e = sum(len(i["preds"]) for i in nodes.values())
        self.info.setText(f"{len(nodes)} nets · {n_e} edges · {n_in} inputs"
                          + (f" · {n_st} storage" if n_st else "") + note)
        self.back_btn.setEnabled(bool(self.history))
        self.fit()
        if keep_sel and self.sel in self.nodes:
            self.select(self.sel)
        else:
            self.select(None)

    def _tooltip(self, n):
        i = self.G["nodes"][n]
        k = i["kind"]
        s = (f"<b style='font-family:{self.gfont.family()}'>{html.escape(n)}</b><br>"
             f"<span style='color:{KIND_COLOR[k]}'>{KIND_LABEL[k]}</span>")
        s += f"<br>{i['depth']} stage(s) from {html.escape(self.root)}" if n != self.root else "<br>root"
        if i["truncated"]:
            s += f"<br>{i['truncated']} driver net(s) beyond the depth limit"
        return s

    def fit(self):
        if not self.nodes:
            return
        r = QtCore.QRectF()
        for it in self.nodes.values():
            r = r.united(it.sceneBoundingRect())
        for e, _, _ in self.edges + self.coups:
            r = r.united(e.sceneBoundingRect())
        self.view.fitInView(r.adjusted(-30, -30, 30, 30), Qt.KeepAspectRatio)
        s = self.view.transform().m11()
        if s > 1.3:
            self.view.scale(1.3 / s, 1.3 / s)
        self.view.centerOn(r.center())

    # ---- selection -----------------------------------------------------------
    def _closure(self, start, key):
        nodes, seen, st = self.G["nodes"], set(), [start]
        while st:
            x = st.pop()
            for y in nodes[x][key]:
                if y not in seen:
                    seen.add(y)
                    st.append(y)
        seen.discard(start)
        return seen

    def select(self, n):
        if not self.nodes:
            return
        if n not in self.nodes:
            n = None
        self.sel = n
        if n is None:
            for it in self.nodes.values():
                it.set_state("normal")
            for e, _, _ in self.edges + self.coups:
                e.set_style(e.base)
            self.details.setHtml(self._overview_html())
            return
        up, down = self._closure(n, "preds"), self._closure(n, "succ")
        for m_, it in self.nodes.items():
            it.set_state("sel" if m_ == n else "normal" if (m_ in up or m_ in down) else "dim")
        upn, downn = up | {n}, down | {n}
        for e, p, q in self.edges:
            if q in upn and p in up:
                e.set_style(EDGE_COLOR["fanin"], EDGE_STYLE["fanin"][0], 1.0)
            elif p in downn and q in down:
                e.set_style(EDGE_COLOR["fanout"], EDGE_STYLE["fanout"][0], 1.0)
            else:
                e.set_style(EDGE_COLOR["dim"])
        for e, a, b in self.coups:
            e.set_style(e.base if n in (a, b) else EDGE_COLOR["dim"], 1.4 if n in (a, b) else None)
        self.details.setHtml(self._node_html(n, up, down))

    def find_next(self):
        q = self.find_ed.text().strip().lower()
        if not q or not self.nodes:
            return
        if not self.find_hits:
            self.find_hits = [n for n in self.nodes if q in n.lower()]
            self.find_pos = -1
        if not self.find_hits:
            self.win.status(f"No net matching '{q}' in this graph", error=True)
            return
        self.find_pos = (self.find_pos + 1) % len(self.find_hits)
        n = self.find_hits[self.find_pos]
        self.select(n)
        self.view.centerOn(self.nodes[n])
        self.win.status(f"Match {self.find_pos + 1} of {len(self.find_hits)}: {n}")

    # ---- details panel -------------------------------------------------------
    def _link(self, n, action="n"):
        self.links.append(n)
        k = self.G["nodes"][n]["kind"] if self.G and n in self.G["nodes"] else None
        color = KIND_COLOR.get(k, C["link"])
        return (f"<a href='{action}:{len(self.links) - 1}' style='color:{color}'>"
                f"<span class='mono'>{html.escape(n)}</span></a>")

    def _links(self, nets, limit=60):
        nets = list(nets)
        s = ", ".join(self._link(x) for x in nets[:limit])
        if len(nets) > limit:
            s += f" <span class='mut'>and {len(nets) - limit} more</span>"
        return s or "<span class='mut'>none</span>"

    def _sec(self, title):
        return f"<p style='margin-top:14px; margin-bottom:3px'><span class='sec'>{title.upper()}</span></p>"

    def _overview_html(self):
        self.links = []
        m, G, root = self.win.model, self.G, self.root
        nodes = G["nodes"]
        k = nodes[root]["kind"]
        h = (f"<p><span class='h mono' style='font-size:15px'>{html.escape(root)}</span><br>"
             f"<span style='color:{KIND_COLOR[k]}'>{KIND_LABEL[k]}</span></p>")
        h += self.win.analysis_html(root)
        ins = sorted((n for n, i in nodes.items() if i["kind"] in INPUT_KINDS and n != root),
                     key=m.order_key)
        hidden = sorted({p for i in nodes.values() for p in i["hidden"]}, key=m.order_key)
        h += self._sec(f"Inputs in this cone ({len(ins)})") + f"<p>{self._links(ins)}</p>"
        if hidden:
            h += f"<p class='mut'>Hidden held inputs: {html.escape(', '.join(hidden))}</p>"
        stor = sorted((n for n, i in nodes.items() if i["kind"] == "storage"), key=m.order_key)
        if stor:
            h += self._sec(f"Storage nets ({len(stor)})") + f"<p>{self._links(stor)}</p>"
        und = [n for n, i in nodes.items() if i["kind"] == "undriven"]
        if und:
            h += (self._sec("Undriven nets") + f"<p>{self._links(und)}</p>"
                  "<p class='mut'>Nothing in the netlist drives these (black box, missing "
                  "subcircuit, or a resistor left open). Their value is X.</p>")
        trunc = [n for n, i in nodes.items() if i["truncated"]]
        if trunc:
            h += (self._sec("Cut by the depth limit") + f"<p>{self._links(trunc)}</p>")
        h += self._sec("How to use") + (
            "<p class='mut'>Click a net to see the stage that drives it. Its fan-in turns blue "
            "and its path to the output turns yellow. Double-click a net to trace from there; "
            "Back returns. Drag to pan, scroll or pinch to zoom, F to fit.</p>")
        return h

    def _node_html(self, n, up, down):
        self.links = []
        m, nodes = self.win.model, self.G["nodes"]
        i = nodes[n]
        k = i["kind"]
        h = (f"<p><span class='h mono' style='font-size:15px'>{html.escape(n)}</span><br>"
             f"<span style='color:{KIND_COLOR[k]}'>{KIND_LABEL[k]}</span>")
        if n != self.root:
            h += f"<span class='mut'> · {i['depth']} stage(s) from {html.escape(self.root)}</span>"
        h += "</p>"
        a = m.pins.get(n)
        if a and a["dir"] == "input":
            bits = [a["type"]]
            if "value" in a:
                bits.append(f"value {a['value']}")
            if "sweep" in a:
                bits.append("sweep " + ", ".join(map(str, a["sweep"])))
            if "edge" in a:
                bits.append(f"edge {a['edge']}")
            h += f"<p class='mut'>Pin settings: {html.escape(', '.join(bits))}</p>"
        h += f"<p><a href='t:{len(self.links)}'>» Trace the graph from this net</a></p>"
        self.links.append(n)
        c = m.net2ccb.get(n) if n not in m.input_set else None
        if c is not None:
            loop = " · <span style='color:%s'>in a feedback loop</span>" % SYN["orange"] \
                if c.id in m.fb else ""
            h += self._sec(f"Driven by stage S{c.id}") + \
                f"<p class='mut'>{len(c.trans)} transistor(s){loop}</p>"
            rows = []
            for (t, g, d_, s_) in c.trans[:40]:
                col = SYN["blue"] if t == "p" else SYN["green"]
                rows.append(f"<tr><td style='color:{col}; padding-right:8px'>{'PMOS' if t == 'p' else 'NMOS'}</td>"
                            f"<td class='mono' style='padding-right:8px'>g={html.escape(g)}</td>"
                            f"<td class='mono mut'>{html.escape(d_)} {html.escape(sym('lrarrow'))} {html.escape(s_)}</td></tr>")
            h += "<table cellspacing='0' cellpadding='1'>" + "".join(rows) + "</table>"
            if len(c.trans) > 40:
                h += f"<p class='mut'>and {len(c.trans) - 40} more</p>"
        h += self._sec(f"Fan-in: nets driving it ({len(i['preds'])})") + f"<p>{self._links(i['preds'])}</p>"
        if i["hidden"]:
            h += f"<p class='mut'>Hidden held inputs: {html.escape(', '.join(i['hidden']))}</p>"
        if i["truncated"]:
            drv = m.drivers(n)
            h += (self._sec(f"Beyond the depth limit ({len(drv)})") + "<p>"
                  + ", ".join(f"<a href='t:{self._push(x)}'><span class='mono'>{html.escape(x)}</span></a>"
                              for x in drv[:40])
                  + "</p><p class='mut'>Click one to trace the graph from it.</p>")
        h += self._sec(f"Fan-out: nets it drives here ({len(i['succ'])})") + f"<p>{self._links(i['succ'])}</p>"
        coup = [b if a_ == n else a_ for a_, b in self.G["coupling"] if n in (a_, b)]
        if coup:
            h += self._sec("Channel-linked nets (same stage)") + f"<p>{self._links(coup)}</p>"
        ins = sorted((x for x in up if nodes[x]["kind"] in INPUT_KINDS), key=m.order_key)
        h += self._sec(f"Primary inputs reaching it ({len(ins)})") + f"<p>{self._links(ins)}</p>"
        h += f"<p class='mut'>{len(up)} net(s) upstream · {len(down)} net(s) between it and the root</p>"
        return h

    def _push(self, n):
        self.links.append(n)
        return len(self.links) - 1

    def on_link(self, url):
        s = url.toString()
        act, _, idx = s.partition(":")
        try:
            n = self.links[int(idx)]
        except (ValueError, IndexError):
            return
        if act == "t" or n not in self.nodes:
            self.set_root(n)
        else:
            self.select(n)
            self.view.centerOn(self.nodes[n])

    # ---- export --------------------------------------------------------------
    def export(self):
        if not self.nodes:
            return
        filters = "PNG image (*.png)" + (";;SVG drawing (*.svg)" if QtSvg else "")
        name = re.sub(r"[^\w.-]+", "_", self.root)
        path, flt = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export net graph", os.path.join(self.win.outdir() or os.getcwd(), f"{name}_cone.png"),
            filters)
        if not path:
            return
        r = self.scene.itemsBoundingRect().adjusted(-30, -30, 30, 30)
        if path.lower().endswith(".svg") or "svg" in flt.lower():
            if not path.lower().endswith(".svg"):
                path += ".svg"
            gen = QtSvg.QSvgGenerator()
            gen.setFileName(path)
            gen.setSize(QtCore.QSize(int(r.width()), int(r.height())))
            gen.setViewBox(QtCore.QRectF(0, 0, r.width(), r.height()))
            gen.setTitle(f"{self.root} fan-in cone")
            p = QtGui.QPainter(gen)
            p.fillRect(QtCore.QRectF(0, 0, r.width(), r.height()), QtGui.QColor(C["bg"]))
            self.scene.render(p, QtCore.QRectF(0, 0, r.width(), r.height()), r)
            p.end()
        else:
            if not path.lower().endswith(".png"):
                path += ".png"
            scale = max(0.25, min(2.0, 12000.0 / max(r.width(), r.height())))
            img = QtGui.QImage(int(r.width() * scale), int(r.height() * scale), QtGui.QImage.Format_ARGB32)
            img.fill(QtGui.QColor(C["bg"]))
            p = QtGui.QPainter(img)
            p.setRenderHints(QtGui.QPainter.Antialiasing | QtGui.QPainter.TextAntialiasing)
            self.scene.render(p, QtCore.QRectF(0, 0, img.width(), img.height()), r)
            p.end()
            img.save(path)
        self.win.status(f"Saved {path}")


# =============================================================================
# Options page
# =============================================================================
class OptionsPage(QtWidgets.QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        page = QtWidgets.QVBoxLayout(self)
        page.setContentsMargins(0, 0, 0, 0)
        scroll = QtWidgets.QScrollArea()          # scrolls instead of squeezing rows on short windows
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        inner = QtWidgets.QWidget()
        inner.setObjectName("page")
        scroll.setWidget(inner)
        page.addWidget(scroll)
        outer = QtWidgets.QVBoxLayout(inner)
        outer.setContentsMargins(24, 12, 24, 16)
        box = QtWidgets.QWidget()
        box.setMaximumWidth(720)
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        def form():
            f = QtWidgets.QFormLayout()
            f.setSpacing(8)
            f.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            f.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
            return f

        self.w = {}
        v.addWidget(head("Transistor models"))
        f = form()
        for key, lbl in (("pmos_regex", "PMOS model regex"), ("nmos_regex", "NMOS model regex")):
            e = QtWidgets.QLineEdit()
            e.editingFinished.connect(self.commit)
            self.w[key] = e
            f.addRow(lbl, e)
        v.addLayout(f)
        v.addWidget(hint("Case-insensitive regexes on the transistor model name. PMOS is checked first."))

        v.addWidget(head("Resistors"))
        f = form()
        self.w["short_resistors"] = QtWidgets.QCheckBox("Treat resistors as wires (short_resistors)")
        self.w["short_resistors"].toggled.connect(lambda _: self.commit())
        f.addRow("", self.w["short_resistors"])
        for key, lbl, ph in (("short_resistors_max_ohms", "Keep open above", "e.g. 10k (optional)"),
                             ("resistor_regex", "Resistor model regex", "e.g. ^rppoly|^rnpoly (optional)")):
            e = QtWidgets.QLineEdit()
            e.setPlaceholderText(ph)
            e.editingFinished.connect(self.commit)
            self.w[key] = e
            f.addRow(lbl, e)
        v.addLayout(f)
        v.addWidget(hint("Resistors are ignored by default, which cuts a signal path through a "
                         "series resistor (ESD resistor in a pad input). Joining them as wires "
                         "fixes that. Resistors to a supply or between two pins stay open."))

        v.addWidget(head("Analysis limits"))
        f = form()
        for key, lbl, mx in (("max_cone_inputs", "Max inputs per output (truth table)", 24),
                             ("max_seq_inputs", "Max inputs per output (sequential)", 20),
                             ("max_seq_configs", "Max internal states explored", 10000000),
                             ("max_modes", "Max mode combinations", 4096)):
            sb = QtWidgets.QSpinBox()
            sb.setRange(1, mx)
            sb.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
            sb.setMaximumWidth(120)
            sb.editingFinished.connect(self.commit)
            self.w[key] = sb
            f.addRow(lbl, sb)
        self.merge = QtWidgets.QCheckBox("Merge when-conditions (--merge-when)")
        self.merge.toggled.connect(lambda on: setattr(self.win, "merge_when", on))
        f.addRow("", self.merge)
        v.addLayout(f)
        v.addWidget(hint("Merge when-conditions: one combinational arc per minimised condition "
                         "instead of one per full state of the other pins (fewer arcs). "
                         "Cost grows as 2^inputs per output. Tie configuration and test pins as "
                         "static (Pins tab) to keep cones small."))

        v.addWidget(head("CPU cores"))
        f = form()
        self.jobs = QtWidgets.QSpinBox()
        ncore = C2A.available_cores()
        self.jobs.setRange(0, max(256, ncore))
        self.jobs.setSpecialValueText(f"All ({ncore})")
        self.jobs.setMaximumWidth(120)
        self.jobs.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
        self.jobs.valueChanged.connect(lambda n: setattr(self.win, "jobs", n))
        f.addRow("Cores to use (-j)", self.jobs)
        v.addLayout(f)
        v.addWidget(hint("Outputs and sweep modes are analysed in separate worker processes, one per "
                         "core. Results are the same as on one core. 1 = no worker processes. "
                         "On a shared machine, set a limit."))

        v.addWidget(head("Net traces"))
        f = form()
        self.traces = QtWidgets.QCheckBox("Export net traces after each run")
        self.traces.toggled.connect(lambda on: setattr(self.win, "auto_traces", on))
        f.addRow("", self.traces)
        v.addLayout(f)
        v.addWidget(hint("Off: a run writes no trace files. On: every successful run writes one text "
                         "file per output to <output folder>/net_traces/. The Export traces button "
                         "in the Net Graph tab writes them at any time, whatever this setting is."))

        v.addWidget(head("Mode sweeps"))
        self.sweeps = QtWidgets.QListWidget()
        self.sweeps.setMaximumHeight(110)
        v.addWidget(self.sweeps)
        sh = QtWidgets.QHBoxLayout()
        sh.addWidget(button("Remove sweep", self.remove_sweep))
        sh.addStretch(1)
        v.addLayout(sh)
        v.addWidget(hint("Create a sweep in the Pins tab: select a bus, type static, value "
                         "1,2,4,8. Each combination of sweeps is one run."))
        self.err = QtWidgets.QLabel("")
        self.err.setObjectName("err")
        self.err.setWordWrap(True)
        v.addWidget(self.err)
        v.addStretch(1)
        outer.addWidget(box, 0, Qt.AlignLeft)
        self._box = box
        self.load()

    def _fit(self):
        """Give the form its real height. With wrapped hint texts Qt works out
        the minimum height for unwrapped lines, and would squeeze the rows into
        each other instead of scrolling."""
        lay = self._box.layout()
        w = self._box.width()
        h = lay.totalHeightForWidth(w) if lay.hasHeightForWidth() else lay.totalSizeHint().height()
        if h > 0 and h != self._box.minimumHeight():
            self._box.setMinimumHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def showEvent(self, e):
        super().showEvent(e)
        QtCore.QTimer.singleShot(0, self._fit)

    def load(self):
        o = self.win.opts
        for key, w in self.w.items():
            w.blockSignals(True)
            if isinstance(w, QtWidgets.QCheckBox):
                w.setChecked(bool(o[key]))
            elif isinstance(w, QtWidgets.QSpinBox):
                w.setValue(int(o[key]))
            else:
                w.setText(str(o[key]))
            w.blockSignals(False)
        self.merge.setChecked(self.win.merge_when)
        self.traces.blockSignals(True)
        self.traces.setChecked(self.win.auto_traces)
        self.traces.blockSignals(False)
        QtCore.QTimer.singleShot(0, self._fit)
        self.jobs.blockSignals(True)
        self.jobs.setValue(self.win.jobs)
        self.jobs.blockSignals(False)
        self.refresh_sweeps()

    def refresh_sweeps(self):
        self.sweeps.clear()
        s = self.win.settings
        if s:
            for key, sw in s.sweeps.items():
                it = QtWidgets.QListWidgetItem(f"{key} = {', '.join(str(x) for x in sw['values'])}")
                it.setData(Qt.UserRole, key)
                self.sweeps.addItem(it)
        if not self.sweeps.count():
            it = QtWidgets.QListWidgetItem("No sweeps: one run with the values set in the Pins tab.")
            it.setFlags(Qt.NoItemFlags)
            self.sweeps.addItem(it)

    def remove_sweep(self):
        it = self.sweeps.currentItem()
        key = it.data(Qt.UserRole) if it else None
        if key:
            self.win.edit(lambda s, m: (s.sweeps.pop(key, None), [])[1])

    def commit(self):
        o = self.win.opts
        old = dict(o)
        for key, w in self.w.items():
            if isinstance(w, QtWidgets.QCheckBox):
                o[key] = w.isChecked()
            elif isinstance(w, QtWidgets.QSpinBox):
                o[key] = w.value()
            else:
                o[key] = w.text().strip()
        if o == old:
            return
        try:
            self.win.rebuild()
            self.err.setText("")
        except SettingsError as e:
            o.update(old)
            self.err.setText(str(e))
            self.load()
            try:
                self.win.rebuild()
            except SettingsError:
                pass


# =============================================================================
# Main window
# =============================================================================
DRIVER = r"""
import argparse, json, os, sys, traceback
sys.path.insert(0, sys.argv[1])
import cdl2arcs as m
if hasattr(os, "setpgrp"):
    os.setpgrp()            # own process group: Stop ends the worker processes too
m.exit_with_parent()        # the GUI went away: end the run and its workers
job = json.loads(sys.stdin.read())
args = argparse.Namespace(cdl=job["cdl"], config=None, top=job["top"], outdir=job["outdir"],
                          merge_when=job["merge_when"])
try:
    m.run_modes(args, m.expand_modes(job["cfg"]), args.outdir, job.get("jobs", 0))
except SystemExit as e:
    if e.code not in (None, 0):
        print("ERROR: %s" % e.code); sys.exit(1)
except Exception:
    traceback.print_exc(file=sys.stdout); sys.exit(1)
"""


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, args):
        super().__init__()
        self.design = None
        self.model = None
        self.settings = None
        self.per_top = {}
        self.opts = dict(DEFAULT_OPTS)
        self.merge_when = False
        self.auto_traces = bool(getattr(args, "traces", False))    # write net traces after a run
        self.jobs = max(0, getattr(args, "jobs", 0) or 0)   # CPU cores per run, 0 = all
        self.results = []           # [(mode label, arcs.json dict)]
        self.results_cfg = None
        self.proc = None
        self.setWindowTitle("cdl2arcs")
        self.resize(1440, 880)

        central = QtWidgets.QWidget()
        central.setObjectName("page")
        cv = QtWidgets.QVBoxLayout(central)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        bar = QtWidgets.QWidget()
        bar.setObjectName("bar")
        bh = QtWidgets.QHBoxLayout(bar)
        bh.setContentsMargins(10, 7, 10, 7)
        bh.setSpacing(8)
        bh.addWidget(button("Open netlist" + sym("ellipsis"), self.open_dialog, tip="Open a CDL / SPICE / Spectre netlist (Ctrl+O)"))
        self.reload_btn = tool("", self.reload, "Reload the netlist from disk, keep your settings (F5)",
                               icon="reload")
        bh.addWidget(self.reload_btn)
        self.path_lb = QtWidgets.QLabel("No netlist open")
        self.path_lb.setObjectName("path")
        self.path_lb.setMinimumWidth(80)
        self.path_lb.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        bh.addWidget(self.path_lb, 1)
        bh.addWidget(QtWidgets.QLabel("Top"))
        self.top_cb = QtWidgets.QComboBox()
        self.top_cb.setMinimumWidth(160)
        self.top_cb.setToolTip("Subcircuit to analyse")
        self.top_cb.activated.connect(lambda i: self.set_top(self.top_cb.itemText(i)))
        bh.addWidget(self.top_cb)
        bh.addSpacing(6)
        bh.addWidget(QtWidgets.QLabel("Output folder"))
        self.out_ed = QtWidgets.QLineEdit()
        self.out_ed.setMinimumWidth(220)
        bh.addWidget(self.out_ed)
        bh.addWidget(tool(sym("ellipsis"), self.browse_out, "Choose the output folder"))
        bh.addSpacing(6)
        self.run_btn = button("Run analysis", self.run, name="accent", tip="Run cdl2arcs (Ctrl+R)", icon="run")
        bh.addWidget(self.run_btn)
        self.stop_btn = button("Stop", self.stop)
        self.stop_btn.setEnabled(False)
        bh.addWidget(self.stop_btn)
        cv.addWidget(bar)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        self.pins = PinsPage(self)
        self.graph = GraphPage(self)
        self.report = QtWidgets.QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setFont(mono_font())
        self.report.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        self.report.setPlaceholderText("Press Run to analyse. The log of the run appears here.")
        self.hl = ReportHighlighter(self.report.document())
        rep = QtWidgets.QWidget()
        rep.setObjectName("page")
        rv = QtWidgets.QVBoxLayout(rep)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        rtb = QtWidgets.QWidget()
        rtb.setObjectName("toolbar")
        rth = QtWidgets.QHBoxLayout(rtb)
        rth.setContentsMargins(10, 6, 10, 6)
        rth.addWidget(tool("Open output folder", self.open_outdir))
        rth.addWidget(tool("Clear", self.report.clear))
        rth.addStretch(1)
        self.run_info = QtWidgets.QLabel("")
        self.run_info.setObjectName("muted")
        rth.addWidget(self.run_info)
        rv.addWidget(rtb)
        rv.addWidget(self.report, 1)
        self.optpage = OptionsPage(self)
        self.tabs.addTab(self.pins, "Pins")
        self.tabs.addTab(self.graph, "Net Graph")
        self.tabs.addTab(rep, "Report")
        self.tabs.addTab(self.optpage, "Options")
        cv.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.st_left = QtWidgets.QLabel("")
        self.st_right = QtWidgets.QLabel("")
        sb.addWidget(self.st_left, 1)
        sb.addPermanentWidget(self.st_right)

        for seq, fn in (("Ctrl+O", self.open_dialog), ("Ctrl+R", self.run), ("F5", self.reload),
                        ("Ctrl+1", lambda: self.tabs.setCurrentIndex(0)),
                        ("Ctrl+2", lambda: self.tabs.setCurrentIndex(1)),
                        ("Ctrl+3", lambda: self.tabs.setCurrentIndex(2)),
                        ("Ctrl+4", lambda: self.tabs.setCurrentIndex(3)),
                        ("Ctrl+F", self.focus_find)):
            QtWidgets.QShortcut(QtGui.QKeySequence(seq), self, activated=fn)
        self.update_enabled()
        if args.outdir:
            self.out_ed.setText(os.path.abspath(args.outdir))
        if args.netlist:
            QtCore.QTimer.singleShot(0, lambda: self.open_netlist(args.netlist, args.top))

    # ---- status --------------------------------------------------------------
    def status(self, text, error=False, timeout=6000):
        self.st_right.setText(text)
        self.st_right.setStyleSheet(f"color: {C['error']};" if error else "")
        if timeout:
            QtCore.QTimer.singleShot(timeout, lambda t=text: self.st_right.text() == t and self.st_right.setText(""))

    def set_bar_state(self, running=False, failed=False):
        sb = self.statusBar()
        sb.setProperty("running", running)
        sb.setProperty("failed", failed)
        for w in (sb, self.st_left, self.st_right):
            w.style().unpolish(w)
            w.style().polish(w)

    def update_status(self):
        m = self.model
        if not m:
            self.st_left.setText("Open a netlist (Ctrl+O)" if not self.design else "Settings error")
            return
        n_sup = sum(1 for a in m.pins.values() if a["dir"] in ("power", "ground"))
        n_modes = 1
        for sw in self.settings.sweeps.values():
            n_modes *= len(sw["values"])
        self.st_left.setText(
            f"{m.top}  ·  {len(m.trans)} transistors  ·  {len(m.inputs)} inputs  ·  "
            f"{len(m.outputs)} outputs ({len(m.analyzed)} analysed)  ·  {n_sup} supplies"
            + (f"  ·  {n_modes} modes" if n_modes > 1 else ""))

    def update_enabled(self):
        running = self.proc is not None
        self.run_btn.setEnabled(self.model is not None and not running)
        self.stop_btn.setEnabled(running)
        self.reload_btn.setEnabled(self.design is not None and not running)
        self.top_cb.setEnabled(self.design is not None and not running)

    # ---- netlist / top -------------------------------------------------------
    def open_dialog(self):
        start = os.path.dirname(self.design.path) if self.design else os.getcwd()
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Open netlist", start,
            "Netlists (*.cdl *.cir *.sp *.spi *.spice *.net *.scs *.netlist *.ckt);;All files (*)")
        if path:
            self.open_netlist(path)

    def open_netlist(self, path, top=None, keep=False):
        QtWidgets.QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            d = Design(path)
        except (SettingsError, OSError, UnicodeDecodeError) as e:
            QtWidgets.QApplication.restoreOverrideCursor()
            QtWidgets.QMessageBox.critical(self, "Cannot open netlist", f"{path}\n\n{e}")
            return
        QtWidgets.QApplication.restoreOverrideCursor()
        if not keep:
            self.per_top = {}
            self.results = []
        self.design = d
        if top and not d.has(top):
            self.status(f"Top '{top}' not found; using {d.default_top}", error=True)
            top = None
        if keep and self.settings and d.has(self.settings.top):
            top = self.settings.top
        top = d.subckts[(top or d.default_top).upper()].name
        self.top_cb.clear()
        others = [n for n in d.names if n not in d.tops]
        self.top_cb.addItems(d.tops)
        if others:
            self.top_cb.insertSeparator(self.top_cb.count())
            self.top_cb.addItems(others)
        self.path_lb.setText(d.path)
        self.path_lb.setToolTip(d.path)
        if not self.out_ed.text().strip():
            self.out_ed.setText(os.path.join(os.path.dirname(d.path), "cdl2arcs_out"))
        self.set_top(top, force=True)

    def reload(self):
        if self.design and self.proc is None:
            self.open_netlist(self.design.path, keep=True)
            self.status("Reloaded the netlist")

    def set_top(self, top, force=False):
        if not self.design or (not force and self.settings and top == self.settings.top):
            return
        if self.settings:
            self.per_top[self.settings.top.upper()] = self.settings
        self.settings = self.per_top.get(top.upper()) or Settings(top, self.opts)
        self.top_cb.setCurrentText(top)
        self.setWindowTitle(f"cdl2arcs {sym('dash')} {top} {sym('dash')} {os.path.basename(self.design.path)}")
        try:
            self.rebuild()
        except SettingsError as e:
            QtWidgets.QMessageBox.warning(self, "Settings problem", str(e))

    def rebuild(self):
        """Recompute the model from the netlist and settings, refresh all views."""
        if not self.design or not self.settings:
            self.model = None
        else:
            try:
                self.model = Model(self.design, self.settings)
            except SettingsError:
                self.model = None
                self.refresh_views()
                raise
        self.refresh_views()

    def refresh_views(self):
        self.pins.refresh()
        self.graph.model_changed()
        self.optpage.refresh_sweeps()
        self.update_status()
        self.update_enabled()

    def edit(self, fn, check=None):
        """Apply fn(settings, model) -> notes; roll back if the result is invalid."""
        if not self.model:
            return
        backup = self.settings.copy()
        try:
            notes = fn(self.settings, self.model) or []
            self.rebuild()
        except SettingsError as e:
            self.settings.restore(backup)
            try:
                self.rebuild()
            except SettingsError:
                pass
            QtWidgets.QMessageBox.warning(self, "Not changed", str(e))
            return
        if check:
            pins, d = check
            bad = [p for p in pins if self.model.pins[p]["dir"] != d and
                   not any(p in n for n in notes)]
            if bad:
                notes.append(f"still not {d}: {', '.join(bad[:8])}"
                             + (" (cdl2arcs falls back to name matching when no supply is left)"
                                if d not in ("power", "ground") else ""))
        if notes:
            self.status("; ".join(notes), error=any("not" in n or "PININFO" in n for n in notes),
                        timeout=10000)

    # ---- analysis ------------------------------------------------------------
    def outdir(self):
        return self.out_ed.text().strip()

    def browse_out(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Output folder", self.outdir() or os.getcwd())
        if d:
            self.out_ed.setText(d)

    def open_outdir(self):
        d = self.outdir()
        if d and os.path.isdir(d):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(d))
        else:
            self.status("The output folder does not exist yet; run once first", error=True)

    def run(self):
        m = self.model
        if m is None or self.proc is not None:
            return
        if not m.analyzed:
            QtWidgets.QMessageBox.warning(self, "Nothing to analyse",
                                          "No outputs are selected for analysis. Include at least one "
                                          "output in the Pins tab.")
            return
        out = self.outdir()
        if not out:
            out = os.path.join(os.path.dirname(self.design.path), "cdl2arcs_out")
            self.out_ed.setText(out)
        out = os.path.abspath(out)
        try:
            os.makedirs(out, exist_ok=True)
        except OSError as e:
            QtWidgets.QMessageBox.critical(self, "Output folder", str(e))
            return
        cfg = json.loads(json.dumps(m.cfg))
        job = {"cdl": self.design.path, "top": m.top, "outdir": out, "merge_when": self.merge_when,
               "cfg": cfg, "jobs": self.jobs}
        self.report.clear()
        self.report.appendPlainText(
            f"$ cdl2arcs {os.path.basename(self.design.path)} -t {m.top} -o {out}"
            + (" --merge-when" if self.merge_when else "")
            + f" -j {self.jobs or C2A.available_cores()}   (settings from the GUI)")
        self.report.appendPlainText("")       # program output starts on its own line
        self.run_cfg, self.run_out, self.run_model = cfg, out, m
        self.proc = QtCore.QProcess(self)
        self.proc.setProcessChannelMode(QtCore.QProcess.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._on_output)
        self.proc.finished.connect(self._on_finished)
        self.proc.errorOccurred.connect(self._on_error)
        self._timer = QtCore.QElapsedTimer()
        self._timer.start()
        self.proc.start(sys.executable, ["-u", "-c", DRIVER, HERE])
        self.proc.write(json.dumps(job).encode())
        self.proc.closeWriteChannel()
        self.set_bar_state(running=True)
        self.st_right.setStyleSheet("")
        self.st_right.setText(f"Running cdl2arcs on {m.top}{sym('ellipsis')}")
        self.run_info.setText("running" + sym("ellipsis"))
        self.update_enabled()
        self.tabs.setCurrentIndex(2)

    def _on_output(self):
        if not self.proc:
            return
        data = bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        cur = self.report.textCursor()
        cur.movePosition(QtGui.QTextCursor.End)
        cur.insertText(data.replace("\r\n", "\n"))
        sb = self.report.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.report.horizontalScrollBar().setValue(0)

    def _on_error(self, err):
        if err == QtCore.QProcess.FailedToStart and self.proc:
            self.report.appendPlainText(f"ERROR: could not start {sys.executable}")
            self._finish(False)

    def _on_finished(self, code, status):
        self._on_output()
        ok = status == QtCore.QProcess.NormalExit and code == 0
        stopped = getattr(self, "_stopping", False)
        self._stopping = False
        if stopped:
            self.report.appendPlainText("\nstopped")
        self._finish(ok, None if stopped else code)

    def _finish(self, ok, code=None):
        secs = self._timer.elapsed() / 1000.0
        self.proc = None
        self.set_bar_state(failed=not ok)
        if ok:
            self.load_results()
            tr = self.export_traces(self.run_model, self.run_out, quiet=True) if self.auto_traces else None
            if tr:
                self.report.appendPlainText(f"wrote net traces for {len(tr[1])} output(s) -> {tr[0]}")
            self.report.appendPlainText(f"\nfinished in {secs:.1f} s")
            self.st_right.setText(f"Analysis done in {secs:.1f} s {sym('dash')} results in {self.run_out}")
            self.run_info.setText(f"last run: {secs:.1f} s, {self.run_out}")
        else:
            self.st_right.setText(f"Analysis failed {sym('dash')} see the Report tab"
                                  if code is not None else "Analysis stopped")
            self.run_info.setText("failed" if code is not None else "stopped")
            QtCore.QTimer.singleShot(8000, lambda: self.set_bar_state())
        self.update_enabled()
        self.graph.dirty = True
        if self.graph.isVisible():
            self.graph.redraw(keep_sel=True)

    def kill_run(self):
        """end the run and its worker processes (same process group)"""
        pid = int(self.proc.processId() or 0) if self.proc else 0
        if pid and hasattr(os, "killpg"):
            try:
                if os.getpgid(pid) == pid:      # the driver made its own group
                    os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        if self.proc:
            self.proc.kill()

    def stop(self):
        if self.proc:
            self._stopping = True
            self.kill_run()

    def load_results(self):
        self.results = []
        try:
            modes = C2A.expand_modes(self.run_cfg)
        except SystemExit:
            modes = [("", self.run_cfg)]
        top = self.run_cfg["top"]
        for label, _ in modes:
            p = os.path.join(self.run_out, f"mode_{label}" if label else "", f"{top}.arcs.json")
            try:
                with open(p) as f:
                    self.results.append((label, json.load(f)))
            except (OSError, ValueError):
                pass
        self.results_cfg = json.dumps(self.run_cfg, sort_keys=True)
        self.results_top = top

    def results_for(self, out):
        if not self.results or not self.model or self.results_top.upper() != self.model.top.upper():
            return []
        return [(lbl, d["outputs"][out]) for lbl, d in self.results if out in d.get("outputs", {})]

    def detected_roles(self, out):
        clocks, asyncs = set(), set()
        for _, r in self.results_for(out):
            S = r.get("seq") or {}
            clocks |= {c["pin"] for c in S.get("clocks", [])}
            asyncs |= set(S.get("async", {}))
        return clocks, asyncs

    def export_traces(self, model=None, outdir=None, quiet=False):
        """Write one net-trace text file per output to <outdir>/net_traces/."""
        m = model or self.model
        if m is None:
            return None
        out = outdir or self.outdir()
        if not out:
            out = os.path.join(os.path.dirname(self.design.path), "cdl2arcs_out")
            self.out_ed.setText(out)
        folder = os.path.join(os.path.abspath(out), TRACE_DIR)
        QtWidgets.QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            paths = write_traces(m, folder, m.outputs, roles=self.detected_roles,
                                 analysis=self.analysis_lines)
        except OSError as e:
            self.status(f"Could not write net traces: {e}", error=True)
            return None
        finally:
            QtWidgets.QApplication.restoreOverrideCursor()
        if not quiet:
            self.status(f"Wrote {len(paths)} net trace(s) to {folder}", timeout=10000)
        return folder, paths

    def analysis_lines(self, out):
        """Plain-text analysis summary of one output (for the trace files)."""
        res = self.results_for(out)
        L = []
        if res and json.dumps(self.model.cfg, sort_keys=True) != self.results_cfg:
            L.append("(settings changed since this run)")
        for label, r in res:
            ind = "  " if label else ""
            if label:
                L.append(f"mode {label}:")
            S = r.get("seq")
            if S:
                L.append(f"{ind}kind        : sequential {S.get('kind', '?')}")
                g = S.get("ff") or S.get("latch")
                if g:
                    L.append(f"{ind}{'ff' if S.get('ff') else 'latch':<12}: "
                             + ", ".join(f"{k} = {v}" for k, v in g.items()))
                if S.get("function"):
                    L.append(f"{ind}function    : {out} = {S['function']}")
                for c in S.get("clocks", []):
                    L.append(f"{ind}clock       : {c['pin']} ({'/'.join(c.get('edges', []))})")
                for p, a in S.get("async", {}).items():
                    kind = {"0": "clear", "1": "preset"}.get(str(a.get("forces")), "?")
                    L.append(f"{ind}async       : {p} active-{'high' if a.get('active') else 'low'} -> {kind}")
            else:
                L.append(f"{ind}function    : " + (f"{out} = {r['function']}" if r.get("function")
                                                 else f"none ({r.get('x_states', 0)} X states)"))
            if r.get("three_state"):
                L.append(f"{ind}three_state : {r['three_state']}")
            for h in r.get("tie_hints", []):     # suggestion from cdl2arcs, not applied
                L.append(f"{ind}clean when  : " + C2A.tie_hint_str(out, h)[len("clean when "):])
            L.append(f"{ind}arcs        : {len(r.get('arcs', []))} arcs, "
                     f"{len(r.get('constraints', []))} constraints")
        return L

    def analysis_html(self, out):
        res = self.results_for(out)
        sec = "<p style='margin-top:12px; margin-bottom:3px'><span class='sec'>ANALYSIS</span></p>"
        if not res:
            if self.model and out in self.model.outputs:
                return sec + ("<p class='mut'>Not analysed yet. Press Run (Ctrl+R): the function, "
                              "clocks and async pins of this output appear here.</p>")
            return ""
        h = sec
        if json.dumps(self.model.cfg, sort_keys=True) != self.results_cfg:
            h += "<p style='color:%s'>Settings changed since this run.</p>" % C["warn"]
        e = html.escape
        for label, r in res:
            if label:
                h += f"<p style='margin-top:8px'><b>mode {e(label)}</b></p>"
            S = r.get("seq")
            rows = []
            if S:
                rows.append(("kind", f"<span style='color:{SYN['orange']}'>sequential: {e(S.get('kind', '?'))}</span>"))
                g = S.get("ff") or S.get("latch")
                if g:
                    for k, v in g.items():
                        rows.append((("ff " if S.get("ff") else "latch ") + k, e(str(v))))
                if S.get("function"):
                    rows.append(("function", f"{e(out)} = {e(S['function'])}"))
                for c in S.get("clocks", []):
                    rows.append(("clock", f"{e(c['pin'])} ({e('/'.join(c.get('edges', [])))})"))
                for p, a in S.get("async", {}).items():
                    kind = {"0": "clear", "1": "preset"}.get(str(a.get("forces")), "?")
                    rows.append(("async", f"{e(p)} active-{'high' if a.get('active') else 'low'} "
                                         f"{e(sym('arrow'))} {kind}"))
            else:
                rows.append(("function", f"{e(out)} = {e(r['function'])}" if r.get("function")
                             else f"<span style='color:{C['warn']}'>no function ({r.get('x_states', 0)} X states)</span>"))
            if r.get("three_state"):
                rows.append(("three_state", e(r["three_state"])))
            for h_ in r.get("tie_hints", []):    # suggestion from cdl2arcs, not applied
                rows.append(("clean when", e(C2A.tie_hint_str(out, h_)[len("clean when "):])))
            rows.append(("arcs", f"{len(r.get('arcs', []))} arcs, {len(r.get('constraints', []))} constraints"))
            h += "<table cellspacing='0' cellpadding='1'>" + "".join(
                f"<tr><td class='mut' style='padding-right:10px'>{k}</td><td class='mono'>{v}</td></tr>"
                for k, v in rows) + "</table>"
            if r.get("tie_hints"):
                h += ("<p class='mut' style='margin-top:2px'>clean when: tying the pin(s) to that value "
                      "leaves no unknown state. Not applied: set them static in the Pins tab to use it.</p>")
            for n in [x for x in r.get("notes", []) if not x.startswith("clean when ")][:4]:
                h += f"<p class='mut' style='margin-top:2px'>note: {e(n)}</p>"
        return h

    # ---- misc ----------------------------------------------------------------
    def show_graph(self, net):
        self.tabs.setCurrentWidget(self.graph)
        self.graph.set_root(net)

    def focus_find(self):
        w = self.tabs.currentWidget()
        if w is self.pins:
            self.pins.filter.setFocus()
            self.pins.filter.selectAll()
        elif w is self.graph:
            self.graph.find_ed.setFocus()
            self.graph.find_ed.selectAll()

    def closeEvent(self, e):
        if self.proc:
            self.kill_run()
            self.proc.waitForFinished(2000)
        super().closeEvent(e)


def main():
    ap = argparse.ArgumentParser(description="GUI for cdl2arcs.py")
    ap.add_argument("netlist", nargs="?", help="CDL / SPICE / Spectre netlist to open")
    ap.add_argument("-t", "--top", help="subcircuit to analyse")
    ap.add_argument("-o", "--outdir", help="output folder (default: cdl2arcs_out next to the netlist)")
    ap.add_argument("--traces", action="store_true",
                    help="start with 'Export net traces after each run' switched on")
    ap.add_argument("-j", "--jobs", type=int, default=0, help="CPU cores per run (default 0 = all)")
    args = ap.parse_args()
    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        QtWidgets.QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QtWidgets.QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QtWidgets.QApplication(sys.argv[:1])
    app.setApplicationName("cdl2arcs")
    app.setStyle("Fusion")
    pal = QtGui.QPalette()
    for role, col in ((QtGui.QPalette.Window, C["bg"]), (QtGui.QPalette.WindowText, C["fg"]),
                      (QtGui.QPalette.Base, C["bg"]), (QtGui.QPalette.AlternateBase, C["side"]),
                      (QtGui.QPalette.Text, C["fg"]), (QtGui.QPalette.Button, C["btn2"]),
                      (QtGui.QPalette.ButtonText, C["fg"]), (QtGui.QPalette.Highlight, C["select"]),
                      (QtGui.QPalette.HighlightedText, C["fg_hi"]), (QtGui.QPalette.ToolTipBase, "#202020"),
                      (QtGui.QPalette.ToolTipText, C["fg"]), (QtGui.QPalette.Link, C["link"]),
                      (QtGui.QPalette.PlaceholderText if hasattr(QtGui.QPalette, "PlaceholderText")
                       else QtGui.QPalette.Mid, C["dim"])):
        pal.setColor(role, QtGui.QColor(col))
    app.setPalette(pal)
    app.setStyleSheet(QSS)
    w = MainWindow(args)
    w.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
