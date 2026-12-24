#!/usr/bin/env python3
"""GUI to plot results from LitePoint IQfact logs (for example 1DT.txt).

Usage:
    python3 iqfact_plot_gui.py                 # then use "Import logs..."
    python3 iqfact_plot_gui.py 1DT.txt 2DT.txt # open logs straight away

Pick a test, the test steps to include, an item for the Y axis and what goes on the X axis.
The spec printed in the log, "(low, high)", is drawn as dashed lines and values outside it
are circled. A Y entry ending in [n] is a family of items that differ only by one number,
such as ACP_MAX_POWER_DBM_OFFSET_[n]: it is plotted against that number, one line per step.
"""
import csv
import math
import re
import sys
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import matplotlib

matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

# ---------- parsing ----------

RUN_RE = re.compile(r"^=+\s*Run\s+(\d+)\s*=+")
HEAD_RE = re.compile(r"^(\d+)\.(\S+)(.*?)\s*_{4,}\s*$")
ITEM_RE = re.compile(r"^([^\s:][^:]*?)\s*:\s*(.*?)\s*$")
RESULT_RE = re.compile(r"^(\S+)\s*(\S*)\s*\(\s*([^,()]*?)\s*,\s*([^,()]*?)\s*\)\s*(.*)$")
VALUE_UNIT_RE = re.compile(r"^(\S+)\s*(\S*)$")
END_RE = re.compile(r"^\s*-{10,}|^Total Run")
LAST_NUMBER_RE = re.compile(r"(?:(?<=_)-)?\d+(?:\.\d+)?")
FAILED = "[Failed]"


def to_float(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class Result:
    __slots__ = ("value", "unit", "lo", "hi", "failed")

    def __init__(self, value, unit, lo, hi, flagged):
        self.value, self.unit, self.lo, self.hi = value, unit, lo, hi
        self.failed = flagged or (lo is not None and value < lo) or (hi is not None and value > hi)

    def spec_text(self):
        if self.lo is None and self.hi is None:
            return ""
        return f"({'' if self.lo is None else f'{self.lo:g}'}, {'' if self.hi is None else f'{self.hi:g}'})"


class Step:
    """One numbered test step of one run in one log file."""

    def __init__(self, file, run, number, func, params):
        self.file, self.run, self.number, self.func, self.params = file, run, number, func, params
        self.inputs, self.results, self.status = {}, {}, "Passed"

    @property
    def label(self):
        return f"{self.number}. {self.params or self.func}"

    def key(self, multi_file):
        where = f"{self.file} · R{self.run} · " if multi_file else (f"R{self.run} · " if self.run != 1 else "")
        return where + self.label


def parse_log(path):
    steps, run, cur, results_started = [], 1, None, False
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\n")
            m = RUN_RE.match(line)
            if m:
                run, cur = int(m[1]), None
                continue
            m = HEAD_RE.match(line)
            if m:
                cur = Step(path.name, run, int(m[1]), m[2], " ".join(m[3].split()))
                steps.append(cur)
                results_started = False
                continue
            if cur is None:
                continue
            if END_RE.match(line):  # summary section at the end of a run
                cur = None
                continue
            text = line.strip()
            if text == "Skipped":
                cur.status = "Skipped"
                continue
            if text.startswith("Test Time"):
                results_started = True
                continue
            if FAILED in line:
                cur.status = "Failed"
            m = ITEM_RE.match(line)
            if not m or m[1] == "ERROR_MESSAGE":
                continue
            name, rest = m[1], m[2]
            if results_started:
                r = RESULT_RE.match(rest)
                if r and to_float(r[1]) is not None:
                    key, i = name, 2
                    while key in cur.results:
                        key, i = f"{name}#{i}", i + 1
                    cur.results[key] = Result(to_float(r[1]), r[2], to_float(r[3]), to_float(r[4]),
                                              FAILED in r[5])
            elif rest:
                v = VALUE_UNIT_RE.match(rest)
                num = to_float(v[1]) if v else None
                cur.inputs[name] = (num, v[2]) if num is not None else (rest, "")
    return steps


def tech_of(func):
    """Rough BT / WiFi tag from the IQfact test function name."""
    if func.startswith("BT_"):
        return "[BT]"
    if func.startswith(("WIFI_", "TX_", "RX_")):
        return "[WiFi]"
    return ""


def family_of(name):
    """'ACP_MAX_POWER_DBM_OFFSET_-4' -> ('ACP_MAX_POWER_DBM_OFFSET_[n]', -4.0)."""
    matches = list(LAST_NUMBER_RE.finditer(name))
    if not matches:
        return None, None
    m = matches[-1]
    return name[:m.start()] + "[n]" + name[m.end():], float(m[0])


# ---------- look ----------

INK, INK2, GRID, BAD = "#191919", "#666666", "#e6e6e4", "#dc3c3d"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
RAMP = ("#84b9f3", "#0e3d7e")
SPEC = dict(color=INK, lw=1.3, ls=(0, (5, 3)))

matplotlib.rcParams.update({
    "font.size": 9.5, "axes.titlesize": 11, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": GRID,
    "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2, "text.color": INK,
    "axes.grid": True, "grid.color": GRID, "axes.axisbelow": True, "legend.frameon": False,
})


def series_colors(n):
    """Fixed categorical order up to 8 series; past that a light-to-dark blue ramp in order."""
    if n <= len(SERIES):
        return SERIES[:n]
    a, b = ([int(h[i:i + 2], 16) for i in (1, 3, 5)] for h in RAMP)
    return ["#" + "".join(f"{round(x + (y - x) * i / (n - 1)):02x}" for x, y in zip(a, b)) for i in range(n)]


# ---------- app ----------

X_ORDER, X_FILE, X_RUN = "Test step", "File", "Run"
COLOR_NONE, COLOR_FILE, COLOR_RUN, COLOR_FUNC = "(one colour)", "File", "Run", "Test"
IN = "[in] "


class App:
    def __init__(self, root):
        self.root = root
        self.steps, self.files = [], []
        self.funcs, self.shown_steps, self.y_entries = [], [], []
        self.plotted, self.hover = [], []
        root.title("IQfact log plotter")
        root.geometry("1440x900")
        root.minsize(1100, 700)
        self.build()

    # ----- layout -----
    def build(self):
        pane = ttk.PanedWindow(self.root, orient="horizontal")
        pane.pack(fill="both", expand=True)
        left = ttk.Frame(pane, padding=10)
        right = ttk.PanedWindow(pane, orient="vertical")
        pane.add(left, weight=0)
        pane.add(right, weight=1)

        row = ttk.Frame(left)
        row.pack(fill="x")
        ttk.Button(row, text="Import logs...", command=self.import_files).pack(side="left")
        ttk.Button(row, text="Clear", command=self.clear).pack(side="left", padx=6)
        self.files_label = ttk.Label(left, text="No log loaded", foreground=INK2, wraplength=330)
        self.files_label.pack(fill="x", pady=(6, 8))

        self.func_list = self.listbox(left, "1. Test", height=7, mode="extended", on=self.on_funcs)
        steps_box = self.listbox(left, "2. Test steps (all selected by default)", height=9, mode="extended",
                                 on=lambda e: self.refresh_items())
        self.step_list = steps_box

        ttk.Label(left, text="3. Y axis item").pack(anchor="w", pady=(8, 2))
        self.y_filter = tk.StringVar()
        self.y_filter.trace_add("write", lambda *a: self.fill_y())
        ttk.Entry(left, textvariable=self.y_filter).pack(fill="x")
        self.y_list = self.listbox(left, None, height=11, mode="browse", on=lambda e: self.on_y())

        grid = ttk.Frame(left)
        grid.pack(fill="x", pady=(8, 0))
        grid.columnconfigure(1, weight=1)
        ttk.Label(grid, text="4. X axis").grid(row=0, column=0, sticky="w", pady=2)
        self.x_box = ttk.Combobox(grid, state="readonly", width=34)
        self.x_box.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self.x_box.bind("<<ComboboxSelected>>", lambda e: self.redraw())
        ttk.Label(grid, text="Colour by").grid(row=1, column=0, sticky="w", pady=2)
        self.color_box = ttk.Combobox(grid, state="readonly", width=34)
        self.color_box.grid(row=1, column=1, sticky="ew", padx=(8, 0))
        self.color_box.bind("<<ComboboxSelected>>", lambda e: self.redraw())

        opts = ttk.Frame(left)
        opts.pack(fill="x", pady=(6, 0))
        self.show_spec, self.connect = tk.BooleanVar(value=True), tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Show spec", variable=self.show_spec, command=self.redraw).pack(side="left")
        ttk.Checkbutton(opts, text="Join points", variable=self.connect, command=self.redraw).pack(side="left", padx=10)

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
        cols = ("series", "step", "x", "y", "unit", "low", "high", "status")
        heads = ("Series", "Test step", "X", "Y", "Unit", "Low", "High", "Result")
        widths = (180, 300, 110, 90, 60, 70, 70, 80)
        self.table = ttk.Treeview(bottom, columns=cols, show="headings", height=8)
        for c, h, w in zip(cols, heads, widths):
            self.table.heading(c, text=h)
            self.table.column(c, width=w, anchor="w" if c in ("series", "step") else "e", stretch=c == "step")
        self.table.tag_configure("fail", foreground=BAD)
        sb = ttk.Scrollbar(bottom, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=sb.set)
        self.table.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.status = ttk.Label(self.root, text="Import an IQfact log to start.", padding=(10, 3), foreground=INK2)
        self.status.pack(fill="x")
        self.empty("Import an IQfact log to start")

    def listbox(self, parent, title, height, mode, on):
        if title:
            ttk.Label(parent, text=title).pack(anchor="w", pady=(8, 2))
        frame = ttk.Frame(parent)
        frame.pack(fill="x")
        lb = tk.Listbox(frame, height=height, selectmode=mode, exportselection=False, activestyle="none",
                        width=46, font=("Menlo", 11) if sys.platform == "darwin" else ("Consolas", 9))
        sb = ttk.Scrollbar(frame, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="x", expand=True)
        sb.pack(side="left", fill="y")
        lb.bind("<<ListboxSelect>>", on)
        return lb

    # ----- loading -----
    def import_files(self):
        names = filedialog.askopenfilenames(title="Import IQfact logs",
                                            filetypes=[("IQfact logs", "*.txt *.log"), ("All files", "*")])
        self.load([Path(n) for n in names])

    def load(self, paths):
        bad = []
        for p in paths:
            if p in self.files:
                continue
            try:
                steps = parse_log(p)
            except OSError as e:
                bad.append(f"{p.name}: {e.strerror}")
                continue
            if not any(s.results for s in steps):
                bad.append(f"{p.name}: no IQfact results found")
                continue
            self.files.append(p)
            self.steps += steps
        if bad:
            messagebox.showwarning("Some files were not loaded", "\n".join(bad))
        names = ", ".join(p.name for p in self.files)
        self.files_label.config(text=f"{len(self.files)} log(s): {names}" if self.files else "No log loaded")
        self.fill_funcs()

    def clear(self):
        self.steps, self.files = [], []
        self.files_label.config(text="No log loaded")
        self.fill_funcs()

    # ----- selections -----
    def selected(self, lb):
        return [lb.get(i) for i in lb.curselection()]

    def fill_funcs(self):
        keep = {f for f in self.funcs_selected()}
        counts = {}
        for s in self.steps:
            if s.results:
                counts[s.func] = counts.get(s.func, 0) + 1
        self.funcs = list(counts)
        self.func_list.delete(0, "end")
        for f in self.funcs:
            self.func_list.insert("end", f"{tech_of(f):<7}{f}  ({counts[f]})")
        for i, f in enumerate(self.funcs):
            if f in keep:
                self.func_list.selection_set(i)
        if not self.func_list.curselection() and self.funcs:
            self.func_list.selection_set(0)
        self.on_funcs()

    def funcs_selected(self):
        return [self.funcs[i] for i in self.func_list.curselection()] if self.funcs else []

    def on_funcs(self, event=None):
        funcs = set(self.funcs_selected())
        multi = len(self.files) > 1
        self.shown_steps = [s for s in self.steps if s.func in funcs and s.results]
        self.step_list.delete(0, "end")
        for s in self.shown_steps:
            mark = "  ✕ failed" if s.status == "Failed" else ""
            self.step_list.insert("end", s.key(multi) + mark)
        self.step_list.selection_set(0, "end")
        self.refresh_items()

    def steps_selected(self):
        return [self.shown_steps[i] for i in self.step_list.curselection()]

    def refresh_items(self):
        steps = self.steps_selected()
        names = []
        seen = set()
        for s in steps:
            for n in s.results:
                if n not in seen:
                    seen.add(n)
                    names.append(n)
        fams = {}
        for n in names:
            fam, _ = family_of(n)
            if fam:
                fams.setdefault(fam, set()).add(n)
        entries = []
        for n in sorted(names):
            fam, _ = family_of(n)
            if fam and len(fams[fam]) >= 3 and (fam, True) not in entries:
                entries.append((fam, True))
            entries.append((n, False))
        self.y_entries = entries
        self.families = {f: m for f, m in fams.items() if len(m) >= 3}
        self.fill_y()

        inputs = []
        for s in steps:
            for k in s.inputs:
                if IN + k not in inputs:
                    inputs.append(IN + k)
        self.x_choices = [X_ORDER, X_FILE, X_RUN] + sorted(names) + sorted(inputs)
        self.color_choices = [COLOR_NONE, COLOR_FILE, COLOR_RUN, COLOR_FUNC] + sorted(inputs)
        self.color_box["values"] = self.color_choices
        if self.color_box.get() not in self.color_choices:
            self.color_box.set(COLOR_FILE if len(self.files) > 1 else COLOR_NONE)
        self.on_y(redraw=False)
        self.redraw()

    def fill_y(self):
        want = self.y_selected()
        text = self.y_filter.get().strip().lower()
        self.y_shown = [e for e in self.y_entries if text in e[0].lower()]
        self.y_list.delete(0, "end")
        for name, fam in self.y_shown:
            self.y_list.insert("end", f"{name}  ·  {len(self.families[name])} items" if fam else "    " + name)
            if fam:
                self.y_list.itemconfig("end", foreground="#1b64be")
        idx = next((i for i, e in enumerate(self.y_shown) if e == want), None)
        if idx is None and self.y_shown and want is None:
            idx = 0
        if idx is not None:
            self.y_list.selection_set(idx)
            self.y_list.see(idx)
        self._y = self.y_shown[idx] if idx is not None else want

    def y_selected(self):
        sel = self.y_list.curselection()
        if sel and getattr(self, "y_shown", None) and sel[0] < len(self.y_shown):
            return self.y_shown[sel[0]]
        return getattr(self, "_y", None)

    def on_y(self, redraw=True):
        y = self.y_selected()
        self._y = y
        if y and y[1]:
            self.x_box["values"] = ["[n] in the item name"]
            self.x_box.set("[n] in the item name")
            self.x_box.configure(state="disabled")
            self.color_box.configure(state="disabled")
        else:
            self.x_box.configure(state="readonly")
            self.color_box.configure(state="readonly")
            self.x_box["values"] = getattr(self, "x_choices", [X_ORDER])
            if self.x_box.get() not in self.x_box["values"]:
                self.x_box.set(X_ORDER)
        if redraw:
            self.redraw()

    # ----- plotting -----
    def empty(self, msg):
        self.ax.clear()
        self.ax.set_axis_off()
        self.ax.text(0.5, 0.5, msg, ha="center", va="center", color=INK2, transform=self.ax.transAxes)
        self.canvas.draw_idle()
        self.plotted, self.hover = [], []
        self.table.delete(*self.table.get_children())

    def x_value(self, step, choice):
        if choice == X_FILE:
            return step.file
        if choice == X_RUN:
            return step.run
        if choice == X_ORDER:
            return step.key(len(self.files) > 1)
        if choice.startswith(IN):
            return step.inputs.get(choice[len(IN):], (None, ""))[0]
        r = step.results.get(choice)
        return r.value if r else None

    def color_key(self, step, choice):
        if choice == COLOR_FILE:
            return step.file
        if choice == COLOR_RUN:
            return f"Run {step.run}"
        if choice == COLOR_FUNC:
            return step.func
        if choice.startswith(IN):
            v = step.inputs.get(choice[len(IN):], ("–", ""))[0]
            return f"{v:g}" if isinstance(v, float) else str(v)
        return None

    def redraw(self):
        y = self.y_selected()
        steps = self.steps_selected()
        if not self.steps:
            return self.empty("Import an IQfact log to start")
        if not steps or not y:
            return self.empty("Select at least one test step and a Y item")
        self.ax.clear()
        self.ax.set_axis_on()
        self.plotted, self.hover = [], []
        if y[1]:
            self.draw_family(y[0], steps)
        else:
            self.draw_item(y[0], steps)
        self.annot = self.ax.annotate("", xy=(0, 0), xytext=(12, 12), textcoords="offset points", fontsize=9,
                                      bbox=dict(boxstyle="round,pad=0.4", fc="white", ec=INK2), zorder=10)
        self.annot.set_visible(False)
        self.canvas.draw_idle()
        self.fill_table()

    def add_points(self, xs, ys, color, label, rows, line):
        if line and len(xs) > 1 and len(set(xs)) == len(xs):  # repeated X would zigzag
            self.ax.plot(xs, ys, color=color, lw=1.8, zorder=2)
        sc = self.ax.scatter(xs, ys, s=34, color=color, edgecolor="white", linewidth=0.8, zorder=3, label=label)
        self.hover.append((sc, rows))
        self.plotted += rows

    def mark_fails(self, rows, xs, ys):
        bad = [(x, y) for x, y, r in zip(xs, ys, rows) if r["result"].failed]
        if bad:
            self.ax.scatter(*zip(*bad), s=110, facecolor="none", edgecolor=BAD, linewidth=1.6, zorder=4,
                            label=None if self._fail_labelled else "Out of spec")
            self._fail_labelled = True

    def draw_family(self, fam, steps):
        self._fail_labelled = False
        groups = []
        for s in steps:
            pts = sorted((family_of(n)[1], n, r) for n, r in s.results.items() if family_of(n)[0] == fam)
            if pts:
                groups.append((s, pts))
        colors = series_colors(len(groups))
        multi = len(self.files) > 1
        specs = {tuple((p[2].lo, p[2].hi) for p in pts) for _, pts in groups}
        unit = next((p[2].unit for _, pts in groups for p in pts if p[2].unit), "")
        for (s, pts), c in zip(groups, colors):
            xs, ys = [p[0] for p in pts], [p[2].value for p in pts]
            rows = [dict(series=s.key(multi), step=s, x=p[0], y=p[2].value, result=p[2], name=p[1]) for p in pts]
            self.add_points(xs, ys, c, s.key(multi), rows, self.connect.get())
            self.mark_fails(rows, xs, ys)
            if self.show_spec.get() and (len(specs) > 1 or (s, pts) == groups[0]):
                for attr, word in (("lo", "Low spec"), ("hi", "High spec")):
                    lim = [getattr(p[2], attr) for p in pts]
                    if any(v is not None for v in lim):
                        self.ax.plot(xs, [math.nan if v is None else v for v in lim], drawstyle="steps-mid",
                                     label=word if len(specs) == 1 else None,
                                     **{**SPEC, "color": INK if len(specs) == 1 else c})
        self.ax.set_xlabel(f"[n] in {fam}")
        self.ax.set_ylabel(f"{fam} ({unit})" if unit else fam)
        self.ax.set_title(f"{fam}\n{self.subtitle(steps)}")
        self.finish_legend(len(groups))

    def draw_item(self, name, steps):
        self._fail_labelled = False
        xc, cc = self.x_box.get() or X_ORDER, self.color_box.get() or COLOR_NONE
        rows = []
        for s in steps:
            r = s.results.get(name)
            x = self.x_value(s, xc)
            if r is not None and x is not None:
                rows.append(dict(series=self.color_key(s, cc), step=s, x=x, y=r.value, result=r, name=name))
        if not rows:
            return self.empty(f"No step has both {name} and {xc}")
        categorical = any(not isinstance(r["x"], (int, float)) for r in rows)
        if categorical:
            cats = list(dict.fromkeys(str(r["x"]) for r in rows))
            pos = {c: i for i, c in enumerate(cats)}
            for r in rows:
                r["xpos"] = pos[str(r["x"])]
        else:
            for r in rows:
                r["xpos"] = r["x"]
        keys = list(dict.fromkeys(r["series"] for r in rows))
        colors = series_colors(len(keys))
        for k, c in zip(keys, colors):
            grp = sorted((r for r in rows if r["series"] == k), key=lambda r: r["xpos"])
            xs, ys = [r["xpos"] for r in grp], [r["y"] for r in grp]
            self.add_points(xs, ys, c, k, grp, self.connect.get())
            self.mark_fails(grp, xs, ys)
        if self.show_spec.get():
            for attr, word in (("lo", "Low spec"), ("hi", "High spec")):
                vals = [getattr(r["result"], attr) for r in rows]
                set_vals = {v for v in vals if v is not None}
                if len(set_vals) == 1 and None not in vals:
                    v = set_vals.pop()
                    self.ax.axhline(v, label=f"{word} {v:g}", **SPEC)
                elif set_vals:
                    pts = [(r["xpos"], getattr(r["result"], attr)) for r in rows if getattr(r["result"], attr) is not None]
                    self.ax.scatter(*zip(*pts), marker=6 if attr == "hi" else 7, s=60, color=INK, zorder=3,
                                    label=f"{word} (each step)")
        if categorical:
            self.ax.set_xticks(range(len(cats)))
            self.ax.set_xticklabels(cats, rotation=35 if len(cats) > 4 else 0, ha="right" if len(cats) > 4 else "center",
                                    fontsize=8 if len(cats) > 12 else 9)
            self.ax.grid(False, axis="x")
        unit = next((r["result"].unit for r in rows if r["result"].unit), "")
        self.ax.set_xlabel(xc[len(IN):] if xc.startswith(IN) else xc)
        self.ax.set_ylabel(f"{name} ({unit})" if unit else name)
        self.ax.set_title(f"{name}\n{self.subtitle(steps)}")
        self.finish_legend(len(keys) if keys != [None] else 0)

    def subtitle(self, steps):
        funcs = list(dict.fromkeys(s.func for s in steps))
        text = ", ".join(funcs[:3]) + (f" +{len(funcs) - 3}" if len(funcs) > 3 else "")
        return f"{text} · {len(steps)} step(s) · {len(self.files)} log(s)"

    def finish_legend(self, n_series):
        handles, labels = self.ax.get_legend_handles_labels()
        keep = [(h, l) for h, l in zip(handles, labels) if l and not l.startswith("_") and l != "None"]
        if n_series > 12:  # too many to list: keep only spec and failure keys
            keep = [(h, l) for h, l in keep if "spec" in l.lower()]
        if keep:
            self.ax.legend(*zip(*keep), loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8.5)

    def fill_table(self):
        self.table.delete(*self.table.get_children())
        fails = 0
        for r in self.plotted[:5000]:
            res = r["result"]
            fails += res.failed
            x = r["x"]
            self.table.insert("", "end", tags=("fail",) if res.failed else (), values=(
                r["series"] or "", r["step"].key(len(self.files) > 1) + ("" if r["name"] == self._y[0] else f" · {r['name']}"),
                f"{x:g}" if isinstance(x, (int, float)) else x, f"{res.value:g}", res.unit,
                "" if res.lo is None else f"{res.lo:g}", "" if res.hi is None else f"{res.hi:g}",
                "FAIL" if res.failed else "pass"))
        self.status.config(text=f"{len(self.plotted)} points · {fails} out of spec"
                                + ("" if fails else " · all within spec"))

    def on_hover(self, event):
        if event.inaxes != self.ax or not self.hover:
            return
        for sc, rows in self.hover:
            hit, info = sc.contains(event)
            if hit:
                r = rows[info["ind"][0]]
                res = r["result"]
                x = r["x"]
                lines = [r["step"].key(len(self.files) > 1), r["name"],
                         f"{res.value:g} {res.unit}  {res.spec_text()}".rstrip()]
                if not self._y[1]:
                    lines.append(f"X: {x:g}" if isinstance(x, (int, float)) else f"X: {x}")
                if res.failed:
                    lines.append("Out of spec")
                self.annot.xy = sc.get_offsets()[info["ind"][0]]
                self.annot.set_text("\n".join(lines))
                self.annot.set_visible(True)
                self.canvas.draw_idle()
                return
        if self.annot.get_visible():
            self.annot.set_visible(False)
            self.canvas.draw_idle()

    # ----- output -----
    def default_name(self):
        y = (self._y or ("plot", False))[0]
        return re.sub(r"[^\w.-]+", "_", y.replace("[n]", "n")).strip("_")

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
            w.writerow(["file", "run", "step", "test", "params", "item", "series", "x", "value", "unit", "low", "high", "result"])
            for r in self.plotted:
                s, res = r["step"], r["result"]
                w.writerow([s.file, s.run, s.number, s.func, s.params, r["name"], r["series"] or "", r["x"],
                            res.value, res.unit, res.lo, res.hi, "FAIL" if res.failed else "pass"])
        self.status.config(text=f"Saved {path}")


def main():
    root = tk.Tk()
    app = App(root)
    paths = [Path(a) for a in sys.argv[1:]]
    if paths:
        root.after(50, lambda: app.load(paths))
    root.mainloop()


if __name__ == "__main__":
    main()
