#!/usr/bin/env python3
"""GUI to plot RFDate results (.xlsx / .csv exports): BT ACP, Wi-Fi spectrum mask margin, Tx power,
EVM and Rx PER, one unit alone or several units of the same test compared.

Usage:
    python3 rfdate_plot_gui.py                                   # then "Import RFDate files..."
    python3 rfdate_plot_gui.py unitA_BT2G_Tx.xlsx unitB_BT2G_Tx.xlsx

Pick a config and a view; Save PNG / Save all write beside the imported file, in a folder named like it.
Wi-Fi target powers are kept in wifi_targets.csv (set them in the "Wi-Fi target" box).
The Custom X/Y tab (class App) is no longer shown; its code is kept for later.
Needs rf_plot.py, rf_plot_mpl.py and iqfact_plot_gui.py in the same folder.
"""
import csv
import math
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import matplotlib

matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

try:  # drag and drop of files / folders: optional, pip install tkinterdnd2
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    TkinterDnD = DND_FILES = None

import rf_plot
import rf_plot_mpl
from iqfact_plot_gui import BAD, GRID, INK, INK2, SPEC, parse_log, series_colors

CFG = "cfg-carrier_01-"
FILE_COL = "file"
ROW_ORDER = "(row order)"
ONE_COLOUR = "(one colour)"
AUTO = "(auto)"
CONFIG = "(config)"          # pseudo column: every config setting except the sweep one
CONFIG_COL = "_config"
SWEEP_COLS = (CFG + "backoff-dB", CFG + "analog_gain_index", rf_plot.RX_KEY, CFG + "rx_power_range-dBm")
LIMIT_CHOICES = ("IQfact spec", "RFDate file", "Off")
ALL = "All"
KIND = "_kind"  # "point": one ACP offset or SEM segment; "test": one row per test
NO_JOIN_LIMIT = 400  # do not draw lines through series bigger than this

# Level column -> margin column RFDate wrote for it. Limit = level + margin.
MARGIN_OF = {
    "acp_avg-dBm": "acp_avg_margin-dB", "acp_avg-dBc": "acp_avg_margin-dB",
    "acp_max-dBm": "acp_max_margin-dB", "acp_max-dBc": "acp_max_margin-dB",
    "sem_power_avg-dBm": "sem_margin_avg-dB", "sem_power_max-dBm": "sem_margin_min-dB",
}
MARGIN_COLUMNS = set(MARGIN_OF.values())
SKIP_COLUMNS = {"auto-id", "cfg-active", "Active", "cfg-scenario_name", "meas-carrier", "Error"}


def short(col):
    if col == CONFIG_COL:
        return "config"
    return col[len(CFG):] if col.startswith(CFG) else col


CONFIG_PARTS = ("packet_type", "standard", "bandwidth-MHz", "mcs", "frequency-MHz", "core_type", "fem_pa_mode")


def config_name(r):
    """Short config name: packet or rate, frequency, core type, PA mode, antenna."""
    parts = []
    for k in CONFIG_PARTS:
        v = r.get(CFG + k, "")
        if not v:
            continue
        parts.append({"standard": f"11{v}", "bandwidth-MHz": f"BW{v}", "mcs": f"MCS{v}",
                      "frequency-MHz": f"{v} MHz"}.get(k, v))
    if r.get(CFG + "high_power", "") != "" and r.get(rf_plot.PER_KEY, "") == "" and not r.get(rf_plot.RX_KEY):
        parts.append("ePA" if r[CFG + "high_power"] == "1" else "iPA")
    if r.get("meas-antenna"):
        parts.append(r["meas-antenna"])
    return " · ".join(parts)


def to_float(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def read_rfdate(path):
    """Rows of the RFDate data sheet as dicts, with test-level values copied onto every row.

    A test writes one row per ACP offset or SEM segment plus one summary row (power, EVM, ...).
    Columns that hold a single value for the whole test are filled into all its rows, so that,
    for example, ACP at each offset can be plotted against the test's measured power.
    """
    sheets = rf_plot.xlsx_sheets if path.suffix.lower() == ".xlsx" else rf_plot.csv_sheets
    for rows in sheets(path):
        header = next(iter(rows), None) or []
        if rf_plot.TEST_ID not in header:
            continue
        by_test, order = {}, []
        for row in rows:
            d = dict(zip(header, row))
            tid = d.get(rf_plot.TEST_ID)
            if not tid:
                continue
            if d.get("meas-checker_name") == "rfdate_error_status":
                d["meas-checker_name"] = ""
            by_test.setdefault(tid, []).append(d)
        out, measure_cols = [], set()
        for tid, test_rows in by_test.items():
            single = {}
            for col in header:
                vals = {r.get(col, "") for r in test_rows} - {""}
                if len(vals) == 1:
                    single[col] = vals.pop()
            measured = [r for r in test_rows if any(r.get(k) for k in (rf_plot.BT_KEY, rf_plot.WIFI_KEY))
                        or (r.get(rf_plot.RX_KEY) and r.get(rf_plot.PER_KEY, "") != "")]
            summary = {**single, FILE_COL: path.name, KIND: "test"}
            for r in test_rows:
                if r not in measured:
                    summary.update({k: v for k, v in r.items() if v != ""})
            out.append(summary)
            for r in measured:
                measure_cols.update(k for k, v in r.items() if v != "" and not k.startswith(CFG))
                out.append({**single, **{k: v for k, v in r.items() if v != ""}, FILE_COL: path.name, KIND: "point"})
        cols = [FILE_COL] + [c for c in header if c not in SKIP_COLUMNS]
        return cols, out, measure_cols - set(single_everywhere(by_test, header))
    raise ValueError("no RFDate data sheet (no auto-testconfig_id column)")


def single_everywhere(by_test, header):
    """Columns that never vary inside a test (config, test-level results)."""
    varying = set()
    for rows in by_test.values():
        for col in header:
            if len({r.get(col, "") for r in rows} - {""}) > 1:
                varying.add(col)
    return [c for c in header if c not in varying]


class Scrollable(ttk.Frame):
    def __init__(self, parent, height):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, height=height, highlightthickness=0)
        sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(win, width=e.width))
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")


class App:
    def __init__(self, root, parent=None, own_import=True):
        self.root, self.parent, self.own_import = root, parent or root, own_import
        self.files, self.rows, self.columns, self.point_cols = [], [], [], set()
        self.numeric, self.filters, self.log_specs = set(), {}, []
        self.plotted, self.hover = [], []
        self.busy = False
        self.build()

    # ----- layout -----
    def build(self):
        pane = ttk.PanedWindow(self.parent, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left = ttk.Frame(pane, padding=10)
        right = ttk.PanedWindow(pane, orient="vertical")
        pane.add(left, weight=0)
        pane.add(right, weight=1)

        if self.own_import:
            row = ttk.Frame(left)
            row.pack(fill="x")
            ttk.Button(row, text="Import RFDate files...", command=self.import_files).pack(side="left")
            ttk.Button(row, text="Clear", command=self.clear).pack(side="left", padx=6)
        self.files_label = ttk.Label(left, text="No file loaded", foreground=INK2, wraplength=340)
        self.files_label.pack(fill="x", pady=(6, 4))

        ttk.Label(left, text="1. Filter rows").pack(anchor="w", pady=(6, 2))
        self.filter_box = Scrollable(left, height=230)
        self.filter_box.pack(fill="x")

        grid = ttk.Frame(left)
        grid.pack(fill="x", pady=(10, 0))
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text="2. X axis").grid(row=0, column=0, sticky="w", pady=2)
        self.x_box = ttk.Combobox(grid, state="readonly", width=32)
        self.x_box.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(grid, text="Colour by").grid(row=1, column=0, sticky="w", pady=2)
        self.color_box = ttk.Combobox(grid, state="readonly", width=32)
        self.color_box.grid(row=1, column=1, sticky="ew", padx=(8, 0))
        for box in (self.x_box, self.color_box):
            box.bind("<<ComboboxSelected>>", lambda e: self.redraw())

        ttk.Label(left, text="3. Y axis (type to search)").pack(anchor="w", pady=(10, 2))
        self.y_filter = tk.StringVar()
        self.y_filter.trace_add("write", lambda *a: self.fill_y())
        ttk.Entry(left, textvariable=self.y_filter).pack(fill="x")
        frame = ttk.Frame(left)
        frame.pack(fill="x")
        self.y_list = tk.Listbox(frame, height=9, exportselection=False, activestyle="none", width=44)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.y_list.yview)
        self.y_list.configure(yscrollcommand=sb.set)
        self.y_list.pack(side="left", fill="x", expand=True)
        sb.pack(side="left", fill="y")
        self.y_list.bind("<<ListboxSelect>>", lambda e: self.redraw())

        opts = ttk.Frame(left)
        opts.pack(fill="x", pady=(6, 0))
        self.connect = tk.BooleanVar(value=True)
        ttk.Label(opts, text="Limit").pack(side="left")
        self.limit_box = ttk.Combobox(opts, state="readonly", width=13, values=LIMIT_CHOICES)
        self.limit_box.set(LIMIT_CHOICES[0])
        self.limit_box.pack(side="left", padx=(6, 10))
        self.limit_box.bind("<<ComboboxSelected>>", lambda e: self.redraw())
        ttk.Checkbutton(opts, text="Join points", variable=self.connect, command=self.redraw).pack(side="left")

        spec = ttk.LabelFrame(left, text="4. Reference spec (optional)", padding=8)
        spec.pack(fill="x", pady=(10, 0))
        row = ttk.Frame(spec)
        row.pack(fill="x")
        ttk.Button(row, text="Load IQfact log...", command=self.load_log).pack(side="left")
        ttk.Button(row, text="Clear spec", command=self.clear_spec).pack(side="left", padx=6)
        self.spec_search = tk.StringVar()
        self.spec_search.trace_add("write", lambda *a: self.fill_specs())
        ttk.Entry(spec, textvariable=self.spec_search).pack(fill="x", pady=(6, 0))
        self.spec_list = tk.Listbox(spec, height=5, exportselection=False, activestyle="none", width=44)
        self.spec_list.pack(fill="x")
        self.spec_list.bind("<<ListboxSelect>>", lambda e: self.pick_spec())
        row = ttk.Frame(spec)
        row.pack(fill="x", pady=(6, 0))
        self.spec_lo, self.spec_hi, self.spec_name = tk.StringVar(), tk.StringVar(), tk.StringVar()
        ttk.Label(row, text="Low").pack(side="left")
        ttk.Entry(row, textvariable=self.spec_lo, width=8).pack(side="left", padx=(4, 10))
        ttk.Label(row, text="High").pack(side="left")
        ttk.Entry(row, textvariable=self.spec_hi, width=8).pack(side="left", padx=(4, 10))
        ttk.Button(row, text="Apply", command=self.redraw).pack(side="left")

        row = ttk.Frame(left)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Save PNG...", command=self.save_png).pack(side="left")
        ttk.Button(row, text="Export CSV...", command=self.export_csv).pack(side="left", padx=6)

        top = ttk.Frame(right)
        right.add(top, weight=3)
        self.fig = Figure(figsize=(9, 5.6), dpi=100, layout="constrained")
        self.ax = self.fig.add_subplot()
        self.canvas = FigureCanvasTkAgg(self.fig, master=top)
        NavigationToolbar2Tk(self.canvas, top).update()
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.canvas.mpl_connect("motion_notify_event", self.on_hover)

        bottom = ttk.Frame(right, padding=(0, 4, 6, 4))
        right.add(bottom, weight=1)
        cols = ("series", "test", "x", "y", "limit", "margin", "result")
        heads = ("Series", "Test (config id)", "X", "Y", "Limit", "Margin", "Result")
        self.table = ttk.Treeview(bottom, columns=cols, show="headings", height=8)
        for c, h in zip(cols, heads):
            self.table.heading(c, text=h)
            self.table.column(c, width=320 if c == "test" else 110, anchor="w" if c in ("series", "test") else "e",
                              stretch=c == "test")
        self.table.tag_configure("fail", foreground=BAD)
        sb = ttk.Scrollbar(bottom, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=sb.set)
        self.table.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.status = ttk.Label(self.parent, text="Import RFDate files to start.", padding=(10, 3), foreground=INK2)
        self.status.pack(fill="x")
        self.empty("Import RFDate files to start")

    # ----- data -----
    def import_files(self):
        # Start in the last folder used, else beside the app (where the reference data is kept).
        used = getattr(self, "paths", None)
        start = Path(used[-1]).parent if used else rf_plot.app_dir()
        names = filedialog.askopenfilenames(title="Import RFDate files", initialdir=str(start),
                                            filetypes=[("RFDate export", "*.xlsx *.csv"), ("All files", "*")])
        self.load([Path(n) for n in names])

    def load(self, paths):
        bad = []
        for p in paths:
            if p in self.files:
                continue
            self.status.config(text=f"Reading {p.name}...")
            self.root.update_idletasks()
            try:
                cols, rows, point_cols = read_rfdate(p)
            except (OSError, ValueError, KeyError) as e:
                bad.append(f"{p.name}: {e}")
                continue
            self.files.append(p)
            self.rows += rows
            self.point_cols |= point_cols
            self.columns += [c for c in cols if c not in self.columns]
        if bad:
            messagebox.showwarning("Some files were not loaded", "\n".join(bad))
        self.analyse()

    def clear(self):
        self.files, self.rows, self.columns, self.point_cols = [], [], [], set()
        self.analyse()

    def analyse(self):
        self.files_label.config(text=", ".join(p.name for p in self.files) + f"  ({len(self.rows)} rows)"
                                if self.files else "No file loaded")
        values = {c: set() for c in self.columns}
        for r in self.rows:
            for c in self.columns:
                v = r.get(c, "")
                if v != "" and len(values[c]) < 200:
                    values[c].add(v)
        self.values = values
        self.numeric = {c for c, vs in values.items()
                        if vs and all(to_float(v) is not None for v in vs - {"--"})}
        keys = [c for c in self.columns if (c == FILE_COL or c.startswith((CFG, "meas-")) or c == "Target_Power")
                and 1 < len(values[c]) < 200 and c not in MARGIN_COLUMNS]
        self.build_filters(keys)
        # One name per config: every setting that varies, except the swept one (backoff, gain, Rx level).
        for r in self.rows:
            r[CONFIG_COL] = config_name(r)
        self.x_box["values"] = [AUTO, ROW_ORDER] + [short(c) for c in self.columns if values[c]]
        if self.x_box.get() not in self.x_box["values"]:
            self.x_box.set(AUTO)
        self.color_box["values"] = [AUTO, ONE_COLOUR, CONFIG] + [short(c) for c in keys]
        if self.color_box.get() not in self.color_box["values"]:
            self.color_box.set(AUTO)
        self.y_cols = [c for c in self.columns if c in self.numeric and not c.startswith(CFG)
                       and c not in (rf_plot.TEST_ID, "auto-row_index")]
        self.fill_y()
        self.redraw()

    def col(self, shown):
        """Display name -> column name."""
        if shown == CONFIG:
            return CONFIG_COL
        return next((c for c in self.columns if short(c) == shown), shown)

    def auto_axes(self, y):
        """(x column or None for row order, colour column or None) that suit Y."""
        if not hasattr(self, "_with_y") or self._with_y[0] != (y, len(self.rows)):
            cols = set()
            for r in self.rows:
                if r.get(y, "") != "":
                    cols.update(k for k, v in r.items() if v != "")
            self._with_y = ((y, len(self.rows)), cols)
        has = lambda c: c in self._with_y[1]  # a column that has data next to Y
        if y in self.point_cols:  # one value per ACP offset, SEM segment or Rx level
            for x in (rf_plot.BT_KEY, rf_plot.WIFI_KEY, rf_plot.RX_KEY):
                if has(x):
                    colour = next((c for c in SWEEP_COLS[:2] if has(c)), CONFIG_COL)
                    return x, (CONFIG_COL if x == rf_plot.RX_KEY else colour)
        for x in SWEEP_COLS[:2]:
            if has(x):
                return x, CONFIG_COL
        return None, CONFIG_COL

    def limit_of(self, r, y, yv):
        """(limit, margin, judged) for one row under the chosen limit source."""
        src = self.limit_box.get()
        if src == "Off":
            return None, None, True
        tgt, pw = to_float(r.get("Target_Power")), to_float(r.get("power_aver-dBm"))
        judged = tgt is None or pw is None or pw <= tgt + rf_plot.POWER_TOL
        if y == rf_plot.PER_KEY:
            return None, None, True  # Rx: see the Rx chart in the first tab for the spec line
        if src == "RFDate file":
            mcol = MARGIN_OF.get(y)
            if mcol:
                margin = to_float(r.get(mcol))
                return (None if margin is None else yv + margin), margin, judged
            if y in MARGIN_COLUMNS:
                return 0.0, yv, judged
            return None, None, True
        # IQfact spec: BT ACP per packet type (other items: use the reference spec box below)
        if not y.startswith("acp_") or y in MARGIN_COLUMNS:
            return None, None, True
        rule = rf_plot.bt_acp_rule(r.get(CFG + "packet_type"), to_float(r.get(rf_plot.BT_KEY)))
        reading = "max" if "_max" in y else "avg"
        dbm, dbc = to_float(r.get(f"acp_{reading}-dBm")), to_float(r.get(f"acp_{reading}-dBc"))
        if rule is None or dbm is None or dbc is None:
            return None, None, True
        ref = dbm - dbc
        lim = rule[1] if rule[0] == "dBm" else rule[1] + ref
        if y.endswith("-dBc"):
            lim -= ref
        return round(lim, 2), round(lim - yv, 2), judged

    def sort_values(self, col):
        vs = list(self.values[col])
        return sorted(vs, key=lambda v: (to_float(v) is None, to_float(v) or 0, v))

    def build_filters(self, keys):
        old = {k: v.get() for k, v in self.filters.items()}
        for w in self.filter_box.inner.winfo_children():
            w.destroy()
        self.filters = {}
        self.filter_box.inner.columnconfigure(1, weight=1)
        for i, c in enumerate(keys):
            ttk.Label(self.filter_box.inner, text=short(c)).grid(row=i, column=0, sticky="w", pady=1)
            box = ttk.Combobox(self.filter_box.inner, state="readonly", width=24,
                               values=[ALL] + self.sort_values(c))
            box.set(old.get(c) if old.get(c) in box["values"] else ALL)
            box.grid(row=i, column=1, sticky="ew", padx=(8, 4), pady=1)
            box.bind("<<ComboboxSelected>>", lambda e: self.redraw())
            self.filters[c] = box

    def fill_y(self):
        want = self.y_selected()
        text = self.y_filter.get().strip().lower()
        self.y_shown = [c for c in getattr(self, "y_cols", []) if text in c.lower()]
        self.y_list.delete(0, "end")
        for c in self.y_shown:
            self.y_list.insert("end", c)
            if c in MARGIN_OF:
                self.y_list.itemconfig("end", foreground="#1b64be")
        if want in self.y_shown:
            i = self.y_shown.index(want)
        else:
            first_choice = ("power_aver-dBm", rf_plot.PER_KEY, *MARGIN_OF)
            i = next((self.y_shown.index(c) for c in first_choice if c in self.y_shown), 0 if self.y_shown else None)
        if i is not None:
            self.y_list.selection_set(i)
            self.y_list.see(i)
        self._y = self.y_shown[i] if i is not None else None

    def x_col(self):
        shown = self.x_box.get() or AUTO
        if shown == AUTO:
            return self.auto_axes(getattr(self, "_y", None))[0]
        return None if shown == ROW_ORDER else self.col(shown)

    def colour_col(self):
        shown = self.color_box.get() or AUTO
        if shown == AUTO:
            return self.auto_axes(getattr(self, "_y", None))[1]
        return None if shown == ONE_COLOUR else self.col(shown)

    def y_selected(self):
        sel = self.y_list.curselection()
        if sel and sel[0] < len(getattr(self, "y_shown", [])):
            return self.y_shown[sel[0]]
        return getattr(self, "_y", None)

    # ----- IQfact spec -----
    def load_log(self):
        name = filedialog.askopenfilename(title="IQfact log with the spec",
                                          filetypes=[("IQfact logs", "*.txt *.log"), ("All files", "*")])
        if name:
            self.read_log(Path(name))

    def read_log(self, path):
        specs = {}
        for s in parse_log(path):
            for item, r in s.results.items():
                if r.lo is None and r.hi is None:
                    continue
                key = (item, r.lo, r.hi, r.unit)
                specs.setdefault(key, []).append(s.label)
        self.log_specs = [(k, v) for k, v in specs.items()]
        self.log_name = path.name
        self.fill_specs()
        self.status.config(text=f"{path.name}: {len(self.log_specs)} distinct specs")

    def fill_specs(self):
        text = self.spec_search.get().strip().lower()
        self.spec_shown = [(k, v) for k, v in self.log_specs
                           if text in k[0].lower() or any(text in s.lower() for s in v)]
        self.spec_list.delete(0, "end")
        for (item, lo, hi, unit), steps in self.spec_shown:
            lim = f"({'' if lo is None else f'{lo:g}'}, {'' if hi is None else f'{hi:g}'}) {unit}".rstrip()
            where = steps[0] + (f" +{len(steps) - 1}" if len(steps) > 1 else "")
            self.spec_list.insert("end", f"{item}  {lim}  · {where}")

    def pick_spec(self):
        sel = self.spec_list.curselection()
        if not sel:
            return
        (item, lo, hi, unit), _ = self.spec_shown[sel[0]]
        self.spec_lo.set("" if lo is None else f"{lo:g}")
        self.spec_hi.set("" if hi is None else f"{hi:g}")
        self.spec_name.set(item)
        self.redraw()

    def clear_spec(self):
        self.spec_lo.set("")
        self.spec_hi.set("")
        self.spec_name.set("")
        self.spec_list.selection_clear(0, "end")
        self.redraw()

    # ----- plotting -----
    def empty(self, msg):
        self.ax.clear()
        self.ax.set_axis_off()
        self.ax.text(0.5, 0.5, msg, ha="center", va="center", color=INK2, transform=self.ax.transAxes)
        self.canvas.draw_idle()
        self.plotted, self.hover = [], []
        self.table.delete(*self.table.get_children())

    def filtered(self):
        """Rows passing the filters: per-point rows when Y or X varies inside a test, else one per test."""
        want = {c: b.get() for c, b in self.filters.items() if b.get() not in ("", ALL)}
        xcol = self.x_col()
        kind = "point" if ({self._y, xcol} | set(want)) & self.point_cols else "test"
        return [r for r in self.rows if r[KIND] == kind and all(r.get(c, "") == v for c, v in want.items())], want

    def redraw(self):
        if not self.rows:
            return self.empty("Import RFDate files to start")
        y = self.y_selected()
        self._y = y
        if not y:
            return self.empty("Pick a Y column")
        rows, want = self.filtered()
        xcol = self.x_col()
        xc = ROW_ORDER if xcol is None else short(xcol)
        ccol = self.colour_col()

        pts = []
        for i, r in enumerate(rows):
            yv = to_float(r.get(y))
            xv = i if xcol is None else r.get(xcol, "")
            if yv is None or xv == "":
                continue
            limit, margin, judged = self.limit_of(r, y, yv)
            pts.append(dict(row=r, x=xv, y=yv, margin=margin, limit=limit, judged=judged,
                            series=r.get(ccol, "") if ccol else ""))
        if not pts:
            return self.empty(f"No row with both {short(y)} and {xc} for these filters")

        self.ax.clear()
        self.ax.set_axis_on()
        self.plotted, self.hover = pts, []
        numeric_x = xcol is None or xcol in self.numeric
        if numeric_x:
            for p in pts:
                p["xpos"] = p["x"] if xcol is None else to_float(p["x"])
            pts[:] = [p for p in pts if p["xpos"] is not None]
        else:
            cats = sorted({p["x"] for p in pts})
            pos = {c: i for i, c in enumerate(cats)}
            for p in pts:
                p["xpos"] = pos[p["x"]]

        keys = list(dict.fromkeys(p["series"] for p in pts))
        if ccol in self.numeric:
            keys.sort(key=lambda k: to_float(k) if to_float(k) is not None else math.inf)
        if ccol == CONFIG_COL:  # categories: fixed palette, then the same hues dashed
            pal = rf_plot_mpl.SERIES
            colors = {k: pal[i % len(pal)] for i, k in enumerate(keys)}
            styles = {k: "-" if i < len(pal) else (0, (4, 2)) for i, k in enumerate(keys)}
        else:
            colors = dict(zip(keys, series_colors(len(keys))))
            styles = {}
        fail_labelled = info_labelled = False
        limit_series = []
        for k in keys:
            grp = sorted((p for p in pts if p["series"] == k), key=lambda p: p["xpos"])
            xs, ys = [p["xpos"] for p in grp], [p["y"] for p in grp]
            distinct = len(set(xs)) == len(xs)
            if self.connect.get() and distinct and 1 < len(xs) <= NO_JOIN_LIMIT:
                self.ax.plot(xs, ys, color=colors[k], lw=1.8, zorder=2, ls=styles.get(k, "-"),
                             label=k if ccol == CONFIG_COL else None)
            label = None if ccol == CONFIG_COL and self.connect.get() and distinct and len(xs) > 1 else (
                (k if ccol == CONFIG_COL else f"{short(ccol)} = {k}") if ccol else None)
            sc = self.ax.scatter(xs, ys, s=30 if len(pts) < 600 else 12, color=colors[k], edgecolor="white",
                                 linewidth=0.6, zorder=3, label=label)
            self.hover.append((sc, grp))
            bad = [(p["xpos"], p["y"]) for p in grp if p["margin"] is not None and p["margin"] < 0 and p["judged"]]
            info = [(p["xpos"], p["y"]) for p in grp if p["margin"] is not None and p["margin"] < 0 and not p["judged"]]
            if bad:
                self.ax.scatter(*zip(*bad), s=95, facecolor="none", edgecolor=BAD, linewidth=1.4, zorder=4,
                                label=None if fail_labelled else f"Over the limit ({self.limit_box.get()})")
                fail_labelled = True
            if info:
                self.ax.scatter(*zip(*info), s=80, facecolor="none", edgecolor="#9a9a9a", linewidth=1.1, zorder=4,
                                label=None if info_labelled else "Over, but above target + 1.5 dB (not judged)")
                info_labelled = True
            if any(p["limit"] is not None for p in grp):
                limit_series.append((k, grp, distinct))
        self.draw_limits(limit_series, colors)
        self.draw_reference()

        if not numeric_x:
            self.ax.set_xticks(range(len(cats)))
            rot = len(cats) > 6
            self.ax.set_xticklabels(cats, rotation=35 if rot else 0, ha="right" if rot else "center")
            self.ax.grid(False, axis="x")
        self.ax.set_xlabel(xc)
        self.ax.set_ylabel(short(y))
        where = ", ".join(f"{short(c)}={v}" for c, v in want.items()) or "all rows"
        n_cfg = len({p["row"].get(CONFIG_COL, "") for p in pts})
        hint = ""
        if n_cfg > 1 and ccol != CONFIG_COL and (y in self.point_cols):
            hint = f"   ({n_cfg} configs mixed: pick protocol / frequency / antenna in 1. Filter rows)"
        self.ax.set_title(f"{short(y)} vs {xc}\n{where}{hint}", fontsize=10.5)
        handles, labels = self.ax.get_legend_handles_labels()
        if labels:
            is_series = lambda l: (l in colors) if ccol == CONFIG_COL else bool(ccol) and l.startswith(f"{short(ccol)} =")
            keep = sorted(zip(handles, labels), key=lambda hl: not is_series(hl[1]))  # series first
            if len(keys) > (24 if ccol == CONFIG_COL else 14):
                keep = [(h, l) for h, l in keep if not is_series(l)]
                if ccol:
                    self.ax.text(1.01, 1.0, f"Colour: {short(ccol)}\n{keys[0]} (light) to {keys[-1]} (dark)",
                                 transform=self.ax.transAxes, fontsize=8.5, va="top", color=INK2)
            if keep:
                self.ax.legend(*zip(*keep), loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8.5)
        self.annot = self.ax.annotate("", xy=(0, 0), xytext=(12, 12), textcoords="offset points", fontsize=9,
                                      bbox=dict(boxstyle="round,pad=0.4", fc="white", ec=INK2), zorder=10)
        self.annot.set_in_layout(False)  # a tooltip must not make the layout shrink the plot
        self.annot.set_visible(False)
        self.canvas.draw_idle()
        self.fill_table()

    def draw_limits(self, series, colors):
        """RFDate's own limit: one stepped line where every row at an X shares the limit,
        short bars at each point where it differs (limits set in dBc move with power)."""
        pts = [p for _, grp, _ in series for p in grp if p["limit"] is not None]
        if not pts:
            return
        at = {}
        for p in pts:
            at.setdefault(p["xpos"], []).append(p["limit"])
        # Limits recovered as level + margin carry the margin's 0.1 dB rounding; within 0.3 dB is one limit.
        shared = {x: sorted(v)[len(v) // 2] for x, v in at.items() if max(v) - min(v) <= 0.3}
        xs = sorted(at)
        line = [shared.get(x, math.nan) for x in xs]
        labelled = False
        if any(not math.isnan(v) for v in line):
            self.ax.plot(xs, line, drawstyle="steps-mid" if len(xs) < 80 else "default",
                         label=f"Limit ({self.limit_box.get()})", **SPEC)
            labelled = True
        varied = [(p["xpos"], p["limit"]) for p in pts if p["xpos"] not in shared]
        # Limits in dBc move with power: a short bar per point, only while there are few enough to read.
        if varied and len(varied) <= 150:
            self.ax.scatter(*zip(*varied), marker="_", s=110, color=INK, linewidth=1.4, zorder=3,
                            label="Limit, per point (dBc rules)" if labelled else f"Limit ({self.limit_box.get()})")

    def draw_reference(self):
        lo, hi = to_float(self.spec_lo.get()), to_float(self.spec_hi.get())
        name = self.spec_name.get() or "Spec"
        for v, word in ((lo, "low"), (hi, "high")):
            if v is not None:
                self.ax.axhline(v, color="#6a4ce2", lw=1.5, ls=(0, (2, 2)), label=f"{name} {word} {v:g}")

    def fill_table(self):
        self.table.delete(*self.table.get_children())
        fails = sum(p["margin"] is not None and p["margin"] < 0 and p["judged"] for p in self.plotted)
        above = sum(p["margin"] is not None and p["margin"] < 0 and not p["judged"] for p in self.plotted)
        for p in self.plotted[:4000]:
            r, bad = p["row"], p["margin"] is not None and p["margin"] < 0 and p["judged"]
            over_above = p["margin"] is not None and p["margin"] < 0 and not p["judged"]
            x = p["x"]
            self.table.insert("", "end", tags=("fail",) if bad else (), values=(
                p["series"], self.describe(r), x if isinstance(x, str) else f"{x:g}", f"{p['y']:g}",
                "" if p["limit"] is None else f"{p['limit']:.2f}", "" if p["margin"] is None else f"{p['margin']:+.2f}",
                "" if p["margin"] is None else ("OVER" if bad else "above target" if over_above else "ok")))
        extra = f" · table shows the first 4000" if len(self.plotted) > 4000 else ""
        msg = f"{len(self.plotted)} points"
        if any(p["margin"] is not None for p in self.plotted):
            msg += f" · {fails} over the limit ({self.limit_box.get()})"
            if above:
                msg += f" · {above} more over it above target + 1.5 dB (not judged)"
        self.status.config(text=msg + extra)

    def describe(self, r):
        keys = ("protocol", "packet_type", "standard", "bandwidth-MHz", "mcs", "frequency-MHz", "backoff-dB",
                "analog_gain_index", "core_type")
        parts = [f"{k.split('-')[0]} {r[CFG + k]}" for k in keys if r.get(CFG + k)]
        ant = r.get("meas-antenna")
        return f"{r.get(rf_plot.TEST_ID, '')}: " + " · ".join(parts + ([ant] if ant else []))

    def on_hover(self, event):
        if event.inaxes != self.ax or not self.hover:
            return
        for sc, grp in self.hover:
            hit, info = sc.contains(event)
            if hit:
                p = grp[info["ind"][0]]
                lines = [self.describe(p["row"]), f"{short(self._y)} = {p['y']:g}"]
                if p["margin"] is not None:
                    lines.append(f"limit {p['limit']:.2f}, margin {p['margin']:+.2f}")
                x = p["x"]
                lines.append(f"X = {x}" if isinstance(x, str) else f"X = {x:g}")
                if p["row"].get(rf_plot.WIFI_KEY):
                    lines.append(p["row"][rf_plot.WIFI_KEY])
                self.annot.xy = sc.get_offsets()[info["ind"][0]]
                self.annot.set_text("\n".join(lines))
                # Open towards the middle so the box stays inside the plot.
                bb = self.ax.get_window_extent()
                right = event.x > bb.x0 + bb.width * 0.55
                upper = event.y > bb.y0 + bb.height * 0.55
                self.annot.set_position((-12 if right else 12, -12 if upper else 12))
                self.annot.set_ha("right" if right else "left")
                self.annot.set_va("top" if upper else "bottom")
                self.annot.set_visible(True)
                self.canvas.draw_idle()
                return
        if self.annot.get_visible():
            self.annot.set_visible(False)
            self.canvas.draw_idle()

    # ----- output -----
    def default_name(self):
        rows, want = self.filtered()
        parts = [short(self._y or "plot"), "vs", self.x_box.get()] + list(want.values())
        return re.sub(r"[^\w.-]+", "_", "_".join(parts)).strip("_")

    def save_png(self):
        path = filedialog.asksaveasfilename(defaultextension=".png", initialfile=self.default_name() + ".png",
                                            filetypes=[("PNG image", "*.png"), ("PDF", "*.pdf"), ("SVG", "*.svg")])
        if path:
            self.annot.set_visible(False)
            self.fig.savefig(path, dpi=150, facecolor="white")
            self.status.config(text=f"Saved {path}")

    def export_csv(self):
        if not self.plotted:
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile=self.default_name() + ".csv",
                                            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["file", rf_plot.TEST_ID, "series", "x", self._y, "limit", "margin"])
            for p in self.plotted:
                w.writerow([p["row"].get(FILE_COL), p["row"].get(rf_plot.TEST_ID), p["series"], p["x"], p["y"],
                            p["limit"], p["margin"]])
        self.status.config(text=f"Saved {path}")


class PresetView:
    """The ready-made views: one config's power sweep and margin trend, or a single test."""

    SWEEP, ONE, TX, ALL_SWEEP = "Power sweep", "One power", "Tx power", "Tx sweep, all"

    def __init__(self, root, parent):
        self.root, self.sections, self.where = root, [], {}
        pane = ttk.PanedWindow(parent, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left = ttk.Frame(pane, padding=10)
        right = ttk.Frame(pane)
        pane.add(left, weight=0)
        pane.add(right, weight=1)
        self.right, self._toast, self._toast_job, self._worker = right, None, None, None

        grid = ttk.Frame(left)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text="File").grid(row=0, column=0, sticky="w", pady=2)
        self.file_box = ttk.Combobox(grid, state="readonly", width=30)
        self.file_box.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self.file_box.bind("<<ComboboxSelected>>", lambda e: self.fill_configs())
        ttk.Label(grid, text="Reading").grid(row=1, column=0, sticky="w", pady=2)
        self.reading = ttk.Combobox(grid, state="readonly", width=30, values=("Average", "Worst packet"))
        self.reading.set("Average")
        self.reading.grid(row=1, column=1, sticky="ew", padx=(8, 0))
        self.reading.bind("<<ComboboxSelected>>", lambda e: self.fill_configs())
        ttk.Label(grid, text="Band").grid(row=2, column=0, sticky="w", pady=2)
        self.band = ttk.Combobox(grid, state="readonly", width=30)
        self.band.grid(row=2, column=1, sticky="ew", padx=(8, 0))
        self.band.bind("<<ComboboxSelected>>", lambda e: (self.view.set(self.ALL_SWEEP), self.redraw()))
        ttk.Label(grid, text="BT ACP spec").grid(row=4, column=0, sticky="w", pady=2)
        self.acp_spec = ttk.Combobox(grid, state="readonly", width=30,
                                     values=("IQfact log (per packet type)", "RFDate file"))
        self.acp_spec.set("IQfact log (per packet type)")
        self.acp_spec.grid(row=4, column=1, sticky="ew", padx=(8, 0))
        self.acp_spec.bind("<<ComboboxSelected>>", lambda e: self.apply_spec())
        self.target_label = ttk.Label(grid, text="Wi-Fi target")
        self.target_label.grid(row=5, column=0, sticky="w", pady=2)
        cell = ttk.Frame(grid)
        cell.grid(row=5, column=1, sticky="ew", padx=(8, 0))
        self.target_var = tk.StringVar()
        self.target_entry = ttk.Entry(cell, textvariable=self.target_var, width=8)
        self.target_entry.pack(side="left")
        self.target_entry.bind("<Return>", lambda e: self.set_target())
        ttk.Label(cell, text="dBm").pack(side="left", padx=(4, 8))
        ttk.Button(cell, text="Set", width=5, command=self.set_target).pack(side="left")
        self.target_rate = ttk.Label(cell, text="", foreground=INK2)
        self.target_rate.pack(side="left", padx=(8, 0))
        ttk.Label(grid, text="Sweep of").grid(row=3, column=0, sticky="w", pady=2)
        self.metric = ttk.Combobox(grid, state="readonly", width=30, values=("Tx power", "EVM", "SEM margin (Wi-Fi)"))
        self.metric.set("Tx power")
        self.metric.grid(row=3, column=1, sticky="ew", padx=(8, 0))
        self.metric.bind("<<ComboboxSelected>>", lambda e: (
            self.view.set(self.ALL_SWEEP) if self.metric.get().startswith("SEM") else
            self.view.set(self.TX) if self.view.get() not in (self.TX, self.ALL_SWEEP) else None, self.redraw()))

        ttk.Label(left, text="Config (fails at target power / tests; ✕ = fail)").pack(anchor="w", pady=(10, 2))
        frame = ttk.Frame(left)
        frame.pack(fill="both", expand=True)
        self.config_list = tk.Listbox(frame, height=22, exportselection=False, activestyle="none", width=50)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.config_list.yview)
        self.config_list.configure(yscrollcommand=sb.set)
        self.config_list.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.config_list.bind("<<ListboxSelect>>", lambda e: self.on_config())

        ttk.Label(left, text="View").pack(anchor="w", pady=(10, 2))
        self.view = tk.StringVar(value=self.SWEEP)
        row = ttk.Frame(left)
        row.pack(fill="x")
        for i, v in enumerate((self.SWEEP, self.ONE, self.TX, self.ALL_SWEEP)):
            ttk.Radiobutton(row, text=v, value=v, variable=self.view, command=self.redraw).grid(
                row=i // 2, column=i % 2, sticky="w", padx=(0, 12))
        self.test_label = ttk.Label(left, text="", foreground=INK2)
        self.test_label.pack(anchor="w", pady=(8, 0))
        self.test_scale = ttk.Scale(left, from_=0, to=0, command=self.on_scale)
        self.test_scale.pack(fill="x")

        row = ttk.Frame(left)
        row.pack(fill="x", pady=(14, 0))
        self.save_btn = ttk.Button(row, text="Save PNG", command=self.save_png)
        self.save_btn.pack(side="left")
        self.save_all_btn = ttk.Button(row, text="Save all", command=self.save_all)
        self.save_all_btn.pack(side="left", padx=6)
        self.status = ttk.Label(left, text="", foreground=INK2, wraplength=360)
        self.status.pack(fill="x", pady=(8, 0))

        self.fig = Figure(figsize=(10, 7.5), dpi=100, layout="constrained")
        self.canvas = FigureCanvasTkAgg(self.fig, master=right)
        NavigationToolbar2Tk(self.canvas, right).update()
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.message("Import RFDate files to start")

    def k(self):
        return "max" if self.reading.get() == "Worst packet" else "avg"

    def metric_key(self):
        """'power', 'evm' or 'sem' from the Sweep of box."""
        m = self.metric.get()
        return "evm" if m == "EVM" else "sem" if m.startswith("SEM") else "power"

    def message(self, text):
        self.fig.clear()
        self.fig.text(0.5, 0.5, text, ha="center", va="center", color=INK2)
        self.canvas.draw_idle()

    def apply_spec(self):
        rf_plot.use_acp_spec(self.sections, "file" if self.acp_spec.get() == "RFDate file" else "iqfact")
        self.fill_configs()

    def load(self, paths):
        self.sections = rf_plot.load(paths) if paths else []
        self.where = {Path(p).name: Path(p).resolve().parent for p in paths}  # charts are saved beside the file
        rf_plot.use_acp_spec(self.sections, "file" if self.acp_spec.get() == "RFDate file" else "iqfact")
        self.file_box["values"] = [s["file"] for s in self.sections]
        if self.sections:
            if self.file_box.get() not in self.file_box["values"]:
                self.file_box.set(self.sections[0]["file"])
            self.fill_configs()
        else:
            self.file_box.set("")
            self.config_list.delete(0, "end")
            self.message("Import RFDate files to start")

    def section(self):
        return next((s for s in self.sections if s["file"] == self.file_box.get()), None)

    def fill_configs(self):
        sec, keep = self.section(), self.config_list.curselection()
        if not sec:
            return
        self.config_list.delete(0, "end")
        if sec["kind"] == "rx":  # Rx file: list the blocks with their sensitivity margin, one chart for all
            for b in sec["blocks"]:
                if b["margin"] is None:
                    text = "  (quick check, no spec)"
                else:
                    text = f"  spec {b['spec']:g} dBm, margin {b['margin']:+.1f} dB"
                bad = bool(b["fails"])
                self.config_list.insert("end", f"{'✕' if bad else ' '} {' · '.join(b['pv'])}{text}")
                if bad:
                    self.config_list.itemconfig("end", foreground=BAD)
            self.show_target()
            self.redraw()
            return
        for g in sec["groups"]:
            over = sum(rf_plot_mpl.failed(t, self.k()) for t in g["tests"])
            above = sum(not t.get("judged", True) and (rf_plot_mpl.score(t, self.k()) or 0) < 0 for t in g["tests"])
            no_target = sec["kind"] == "wifi" and g["tests"][0].get("target") is None
            note = (f", {above} over, no target set" if no_target else f", {above} over above target") if above else \
                (", no target set" if no_target else "")
            self.config_list.insert("end", f"{'✕' if over else ' '} {g['name']}   ({over}/{len(g['tests'])}{note})")
            if over:
                self.config_list.itemconfig("end", foreground=BAD)
        i = keep[0] if keep and keep[0] < len(sec["groups"]) else 0
        self.config_list.selection_set(i)
        self.config_list.see(i)
        self.on_config()

    def group(self):
        sec, sel = self.section(), self.config_list.curselection()
        if not sec or sec["kind"] == "rx" or not sel or sel[0] >= len(sec["groups"]):
            return sec, None
        return sec, sec["groups"][sel[0]]

    def tests(self):
        _, g = self.group()
        return sorted((t for t in g["tests"] if t["power"] is not None), key=lambda t: t["power"]) if g else []

    def on_config(self):
        ts = self.tests()
        sec = self.section()
        bt = sec is not None and sec["kind"] == "bt"
        start = len(ts) - 1
        if ts and ts[0].get("target") is not None:  # open at the target power
            start = min(range(len(ts)), key=lambda j: abs(ts[j]["power"] - ts[j]["target"]))
        self._quiet = True  # setting the slider here is not the user picking a test
        self.test_scale.configure(to=max(len(ts) - 1, 0))
        self.test_scale.set(start)
        self._quiet = False
        if self.view.get() == self.SWEEP:
            self.view.set(self.ONE)  # BT ACP / Wi-Fi mask margin: one chart per power
        self.show_target()
        self.redraw()

    def target_key(self):
        """(band, rate, PA mode) of the chosen Wi-Fi config: the row of wifi_targets.csv it uses."""
        sec, g = self.group()
        if not g or sec["kind"] != "wifi":
            return None
        t = g["tests"][0]
        return t["band"], t["pv"][1], t["pv"][0]

    def show_target(self):
        key = self.target_key()
        state = "normal" if key else "disabled"
        self.target_entry.configure(state=state)
        if not key:
            self.target_var.set("")
            self.target_rate.config(text="(Wi-Fi configs only)")
            return
        tgt = self.target_of(key)
        self.target_var.set("" if tgt is None else f"{tgt:g}")
        self.target_rate.config(text=f"for {' '.join(key)}" + ("" if tgt is not None else ": not set, not judged"))

    @staticmethod
    def target_of(key):
        table = rf_plot.read_wifi_targets()
        v = table.get(key)
        return v if v is not None else table.get(key[:2] + ("",))

    def set_target(self):
        """Save the target of the chosen rate in wifi_targets.csv and judge every loaded Wi-Fi file again."""
        key = self.target_key()
        if not key:
            return
        text = self.target_var.get().strip()
        try:
            value = float(text) if text else None
        except ValueError:
            self.toast("Not a number", f"Wi-Fi target: {text!r}", None, error=True)
            return
        table = rf_plot.read_wifi_targets()
        table[key] = value
        table.pop(key[:2] + ("",), None) if value is None else None
        rf_plot.write_wifi_targets(table)
        rf_plot.apply_wifi_targets(self.sections)
        self.fill_configs()
        what = "cleared" if value is None else f"{value:g} dBm"
        self.toast(f"Target {what} for {' '.join(key)}", str(rf_plot.WIFI_TARGETS), rf_plot.WIFI_TARGETS.parent)

    def same_test(self):
        """The chosen file and every loaded unit of the same test, in load order (steady colours)."""
        sig = rf_plot_mpl.test_signature(self.section())
        return [s for s in self.sections if rf_plot_mpl.test_signature(s) == sig]

    def acp_units(self, name):
        """[(label, tests)] of config `name` in the chosen file and every loaded unit of the same test."""
        return [(Path(s["file"]).stem, next((g["tests"] for g in s["groups"] if g["name"] == name), []))
                for s in self.same_test()]

    def on_scale(self, value):
        i = round(float(value))
        if not getattr(self, "_quiet", False) and getattr(self, "_shown", None) != i:
            self.view.set(self.ONE)
            self.redraw()

    def redraw(self):
        sec, g = self.group()
        if sec and sec["kind"] == "rx":
            files = [(Path(s["file"]).stem, s["blocks"]) for s in self.same_test()]
            rf_plot_mpl.rx_figure(files, fig=self.fig, title=rf_plot_mpl.rx_title(sec["blocks"]))
            self.test_label.config(text="Rx file: PER sweep of every block (other units of the same test overlaid)")
            self.canvas.draw_idle()
            return
        if not g:
            return
        ts = self.tests()
        i = min(round(float(self.test_scale.get())), len(ts) - 1)
        self._shown = i
        if ts:
            t = ts[i]
            if sec["kind"] == "bt":
                tgt = f" (target {t['target']:g})" if t.get("target") is not None else ""
                self.test_label.config(text=f"Power {i + 1}/{len(ts)}: {t['power']:.2f} dBm{tgt}, "
                                            f"{rf_plot_mpl.verdict(t, self.k())}")
            else:
                evm = f"EVM {t['evm']:.1f} dB (limit {t['evm_limit']:g}), " if t.get("role") == "evm" and \
                    t.get("evm") is not None and t.get("evm_limit") is not None else ""
                self.test_label.config(text=f"Test {i + 1}/{len(ts)}: gain index {t['sweep']:g}, "
                                            f"{t['power']:.2f} dBm, {evm}{rf_plot_mpl.verdict(t, self.k())}")
        # Wi-Fi high-order rates (MCS >= 3) are judged on EVM: their per-power view is EVM against power.
        evm_rate = sec["kind"] == "wifi" and bool(ts) and ts[0].get("role") == "evm"
        if sec["kind"] == "wifi" and ts and not evm_rate and self.view.get() == self.TX and self.metric.get() == "EVM":
            self.message(f"{ts[0]['tx']} is judged on the spectrum mask (MCS 0-{rf_plot.WIFI_MASK_MAX_MCS}):\n"
                         "pick One power for its SEM margin. EVM is plotted for MCS 3 and up.")
            return
        if self.view.get() == self.ALL_SWEEP:
            files = self.unit_files()
            bands = rf_plot_mpl.bands(files)
            self.band["values"] = bands + ["All"]
            if self.band.get() not in self.band["values"]:
                self.band.set(bands[0] if bands else "All")
            band = None if self.band.get() == "All" else self.band.get()
            metric = self.metric_key()
            if metric == "sem" and sec["kind"] != "wifi":
                self.message("SEM margin is a Wi-Fi chart: pick Tx power or EVM for BT.")
                return
            if metric in ("evm", "sem"):
                role = metric
                files = [(lab, [t for t in tests if t.get("role", "evm") == role or sec["kind"] == "bt"])
                         for lab, tests in files]
                # rate x antenna grid against measured power, like the saved Overall
                units = self.same_test()
                band = band or next((b for b in bands if any(t["band"] == b for _, ts in files for t in ts)), None)
                if band:
                    self.band.set(band)  # one band per grid
                if not rf_plot_mpl.evm_overall_figure(sec["kind"], units, [Path(s["file"]).stem for s in units],
                                                      band, fig=self.fig, resize=False, metric=metric, k=self.k()):
                    what = "mask-judged (MCS0) rate" if metric == "sem" else "EVM data"
                    self.message(f"No {what} in {band}" + (" (BR 1DH5 has no DEVM)." if sec["kind"] == "bt" else "."))
                    return
            else:
                rf_plot_mpl.sweep_figure(sec["kind"], files, fig=self.fig, band=band, metric=metric)
        elif ts and ((self.view.get() == self.TX and self.metric.get() == "EVM") or
                     (evm_rate and self.view.get() in (self.ONE, self.SWEEP))):
            tx, packet = ts[0]["tx"], ts[0].get("packet") if sec["kind"] == "bt" else None
            units = [(Path(s["file"]).stem, [t for t in rf_plot_mpl.tx_groups([s]).get((sec["kind"], tx), [])
                                             if packet is None or t.get("packet") == packet])
                     for s in self.same_test()]
            name = f"{packet} · {tx}" if packet else tx
            if not rf_plot_mpl.evm_power_figure(sec["kind"], name, units, fig=self.fig):
                self.message(f"No EVM for {name}: BR (1DH5) is GFSK, it has no DEVM\n"
                             "(RFDate measures its modulation as Δf1 / Δf2 and frequency drift instead)")
                return
        elif self.view.get() == self.TX and ts:
            tx = ts[0]["tx"]
            same = rf_plot_mpl.tx_groups([sec])[(sec["kind"], tx)]
            rf_plot_mpl.tx_power_figure(sec["kind"], tx, same, fig=self.fig)
        elif self.view.get() == self.ONE and ts and sec["kind"] == "bt":
            units = self.acp_units(g["name"])
            steps = rf_plot_mpl.acp_steps(units)
            j = next((n for n, st in enumerate(steps) if any(t is ts[i] for _, t in st)), 0)
            rf_plot_mpl.acp_power_figure(g["name"], steps[j], self.k(), fig=self.fig,
                                         ylim=rf_plot_mpl.acp_ylim(units, self.k()), index=(j + 1, len(steps)))
        elif self.view.get() == self.ONE and ts:  # Wi-Fi: mask margin at this gain index, a line per frequency
            t = ts[i]
            units = rf_plot_mpl.sem_units(self.same_test(), t["tx"], t["pv"][0])
            steps = rf_plot_mpl.sem_steps(units)
            j = next((n for n, (gi, _) in enumerate(steps) if gi == t["sweep"]), 0)
            rf_plot_mpl.sem_margin_figure(f"{t['tx']} · {t['pv'][0]}", steps[j][0], steps[j][1], self.k(),
                                          fig=self.fig, ylim=rf_plot_mpl.sem_ylim(units, self.k()),
                                          index=(j + 1, len(steps)))
        else:
            rf_plot_mpl.config_figure(sec["kind"], g["name"], g["tests"], self.k(), fig=self.fig)
        self.canvas.draw_idle()

    def unit_files(self):
        """The chosen file and every other loaded file of the same test (same configs): one line per unit."""
        sec = self.section()
        names = {g["name"] for g in sec["groups"]}
        return [(Path(s["file"]).stem, [t for gr in s["groups"] for t in gr["tests"]]) for s in self.sections
                if s["kind"] == sec["kind"] and {g["name"] for g in s["groups"]} == names]

    def master(self, secs=None):
        """Folder the charts of a test go to: beside the (first) imported file, named like the file
        (<A>_vs_<B> when several units of the same test are loaded)."""
        secs = secs or self.same_test()
        name = rf_plot_mpl.master_name([Path(s["file"]).stem for s in secs])
        return self.where.get(secs[0]["file"], Path.cwd()) / name

    def tree_path(self):
        """Where the chart on screen goes: the same place Save all puts it."""
        sec, g = self.group()
        master = self.master()
        if sec["kind"] == "rx":
            return master / rf_plot_mpl.FOLDERS["rx"] / f"{master.name}_RxPER_sweep.png"
        what = "BT" if sec["kind"] == "bt" else "WiFi"
        folder = lambda key: master / f"{what} {rf_plot_mpl.FOLDERS[key]}"
        metric = self.metric_key()
        view, ts = self.view.get(), self.tests()
        if view == self.ALL_SWEEP:
            overall = metric in ("evm", "sem")
            return folder(metric) / f"{'Overall' if overall else 'Overview'}_{self.band.get()}.png"
        if view == self.TX:
            metric = "power" if metric == "sem" else metric  # (SEM margin has only the overall chart)
            tx = rf_plot_mpl.slug(ts[0]["tx"])
            if metric == "evm" and sec["kind"] == "bt":
                return folder(metric) / rf_plot_mpl.slug(ts[0]["packet"]) / f"{tx}.png"
            if metric == "evm" or len(self.same_test()) == 1:
                return folder(metric) / f"{tx}.png"
            return folder(metric) / f"{tx}_{rf_plot_mpl.slug(Path(sec['file']).stem)}.png"
        if ts and sec["kind"] == "wifi" and ts[0].get("role") == "evm" and view in (self.ONE, self.SWEEP):
            return folder("evm") / f"{rf_plot_mpl.slug(ts[0]['tx'])}.png"
        if view == self.ONE and ts:
            t = ts[self._shown]
            pa, ant, third, freq = t["pv"]
            if sec["kind"] == "bt":
                steps = rf_plot_mpl.acp_steps(self.acp_units(g["name"]))
                j = next((n for n, st in enumerate(steps) if any(u is t for _, u in st)), 0)
                p = next(u["power"] for _, u in steps[j] if u is not None)
                return (folder("acp") / rf_plot_mpl.slug(third) /
                        f"{freq}MHz_{rf_plot_mpl.slug(ant)}_{pa}_{j + 1:02d}_{p:.1f}dBm.png")
            steps = rf_plot_mpl.sem_steps(rf_plot_mpl.sem_units(self.same_test(), t["tx"], pa))
            j = next((n for n, (gi, _) in enumerate(steps) if gi == t["sweep"]), 0)
            every = [u["power"] for _, us in steps[j][1] for u in us]
            return (folder("sem") / rf_plot_mpl.slug(t["pv"][1]) /
                    f"{rf_plot_mpl.slug(t['pv'][2])}_{pa}_{j + 1:02d}_GI{t['sweep']:g}_{sum(every) / len(every):.1f}dBm.png")
        key = "acp" if sec["kind"] == "bt" else "sem"
        return folder(key) / "sweep" / f"{rf_plot_mpl.slug(g['name'])}_{self.k()}.png"

    def save_png(self):
        """Save the chart on screen beside the imported file, no dialog."""
        sec, g = self.group()
        if not g and not (sec and sec["kind"] == "rx"):
            return
        path = self.tree_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fig.savefig(path, dpi=150, facecolor="white")
        self.status.config(text=f"Saved {path}")
        self.toast("Saved successfully", str(path), path.parent)

    def save_all(self):
        """Every chart of every loaded file, beside each file: <file name>/<BT ACP/1DH5, WiFi SEM/<rate>, ...>/*.png
        (several units of the same test: one <A>_vs_<B> folder comparing them). No dialog.
        Runs in a worker thread so the window stays responsive; the worker only reports through a queue."""
        if not self.sections or self._worker:
            return
        by_test = {}
        for s in self.sections:
            by_test.setdefault(rf_plot_mpl.test_signature(s), []).append(s)
        jobs = [(secs, self.master(secs)) for secs in by_test.values()]
        k, q = self.k(), queue.Queue()

        def work():
            saved = []
            try:
                for secs, master in jobs:
                    saved += rf_plot_mpl.save_tree(secs, master.parent, k, progress=lambda m: q.put(("name", m)),
                                                   tick=lambda n, before=len(saved): q.put(("n", before + n)))
                q.put(("done", saved))
            except Exception as e:  # report in the window, never die silently
                q.put(("error", f"{type(e).__name__}: {e}"))

        # The ACP spec choice rewrites the limits the worker is reading: hold it until the save is done.
        for w in (self.save_all_btn, self.acp_spec, self.reading):
            w.configure(state="disabled")
        self.status.config(text="Saving...")
        self._worker = threading.Thread(target=work, daemon=True)
        self._worker.start()
        self._poll(q, [m for _, m in jobs], "")

    def _poll(self, q, masters, name):
        try:
            while True:
                what, value = q.get_nowait()
                if what == "name":
                    name = value
                elif what == "n":
                    self.status.config(text=f"Saving {name}... {value} files")
                else:
                    self._worker = None
                    self.save_all_btn.configure(state="normal")
                    self.acp_spec.configure(state="readonly")
                    self.reading.configure(state="readonly")
                    if what == "error":
                        self.status.config(text=f"Save failed: {value}")
                        self.toast("Save failed", value, None, error=True)
                    else:
                        where = "\n".join(str(m) for m in masters)
                        self.status.config(text=f"Saved {len(value)} PNG files in:\n{where}")
                        self.toast(f"Saved successfully: {len(value)} PNG files", where,
                                   masters[0] if len(masters) == 1 else masters[0].parent)
                    return
        except queue.Empty:
            pass
        self.root.after(100, self._poll, q, masters, name)

    def toast(self, title, detail, folder, error=False):
        """A note over the top right of the chart for 10 s, with Open folder and Dismiss."""
        self.hide_toast()
        bg, edge = ("#fdecec", BAD) if error else ("#e8f6ee", "#2e8b57")
        box = tk.Frame(self.right, bg=bg, highlightbackground=edge, highlightthickness=1, padx=12, pady=8)
        tk.Label(box, text=("✕ " if error else "✓ ") + title, bg=bg, fg=edge,
                 font=("TkDefaultFont", 13, "bold")).pack(anchor="w")
        tk.Label(box, text=detail, bg=bg, fg=INK2, justify="left", wraplength=520).pack(anchor="w", pady=(2, 6))
        row = tk.Frame(box, bg=bg)
        row.pack(anchor="e")
        if folder is not None:
            ttk.Button(row, text="Open folder", command=lambda: (self.open_folder(folder), self.hide_toast())).pack(side="left")
        ttk.Button(row, text="Dismiss", command=self.hide_toast).pack(side="left", padx=(6, 0))
        box.place(relx=1.0, rely=0.0, x=-16, y=16, anchor="ne")
        box.lift()
        self._toast = box
        self._toast_job = self.root.after(10000, self.hide_toast)

    def hide_toast(self):
        if self._toast_job:
            self.root.after_cancel(self._toast_job)
            self._toast_job = None
        if self._toast:
            self._toast.destroy()
            self._toast = None

    @staticmethod
    def open_folder(folder):
        folder = str(folder)
        if sys.platform == "darwin":
            subprocess.Popen(["open", folder])
        elif os.name == "nt":
            os.startfile(folder)
        else:
            subprocess.Popen(["xdg-open", folder])


class Main:
    """File import above the ACP / spectrum mask view. (The Custom X/Y tab, class App, is no longer shown.)"""

    def __init__(self, root):
        self.root, self.paths = root, []
        root.title("RFDate plotter")
        root.geometry("1460x940")
        root.minsize(1150, 720)
        bar = ttk.Frame(root, padding=(10, 8, 10, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="Import RFDate files...", command=self.import_files).pack(side="left")
        ttk.Button(bar, text="Clear", command=lambda: self.load([], replace=True)).pack(side="left", padx=6)
        self.hint = "Drop .xlsx / .csv files or folders anywhere here" if TkinterDnD else \
            "No file loaded (pip install tkinterdnd2 to drag and drop files)"
        self.label = ttk.Label(bar, text=self.hint, foreground=INK2)
        self.label.pack(side="left", padx=10)
        body = ttk.Frame(root)
        body.pack(fill="both", expand=True, pady=(6, 0))
        self.preset = PresetView(root, body)
        if TkinterDnD:
            self.drop_targets(root)

    def drop_targets(self, widget):
        """Every widget takes a drop, so files can land anywhere in the window."""
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self.on_drop)
        except (tk.TclError, AttributeError):
            pass
        for child in widget.winfo_children():
            self.drop_targets(child)

    def on_drop(self, event):
        self.load(rfdate_files(self.root.tk.splitlist(event.data)))
        return event.action

    def import_files(self):
        # Start in the last folder used, else beside the app (where the reference data is kept).
        used = getattr(self, "paths", None)
        start = Path(used[-1]).parent if used else rf_plot.app_dir()
        names = filedialog.askopenfilenames(title="Import RFDate files", initialdir=str(start),
                                            filetypes=[("RFDate export", "*.xlsx *.csv"), ("All files", "*")])
        self.load([Path(n) for n in names])

    def load(self, paths, replace=False):
        keep = [] if replace else self.paths
        paths = keep + [p for p in paths if p not in keep]
        self.label.config(text="Reading...")
        self.root.update_idletasks()
        self.preset.load(paths)
        loaded = {s["file"] for s in self.preset.sections}
        skipped = [p.name for p in paths if p.name not in loaded]
        self.paths = [p for p in paths if p.name in loaded]  # only files that loaded
        if skipped:
            self.preset.toast("Not loaded", "No RFDate Tx / Rx results in: " + ", ".join(skipped), None, error=True)
        self.label.config(text=summary(self.paths) or self.hint)


def rfdate_files(items):
    """Files dropped or given: .xlsx / .csv as they are, folders searched (sub-folders too)."""
    out = []
    for item in map(Path, items):
        found = sorted(p for p in item.rglob("*") if p.is_file()) if item.is_dir() else [item]
        out += [p for p in found if p.suffix.lower() in (".xlsx", ".csv") and not p.name.startswith(("~$", "."))]
    return list(dict.fromkeys(out))


def summary(paths, show=4):
    names = [p.name for p in paths]
    return ", ".join(names) if len(names) <= show else f"{len(names)} files: " + ", ".join(names[:show]) + ", ..."


def main():
    root = TkinterDnD.Tk() if TkinterDnD else tk.Tk()
    app = Main(root)
    paths = rfdate_files(sys.argv[1:])
    if paths:
        root.after(50, lambda: app.load(paths))
    root.mainloop()


if __name__ == "__main__":
    main()
