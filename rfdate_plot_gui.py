#!/usr/bin/env python3
"""GUI to plot RFDate results (.xlsx / .csv exports): BT ACP, Wi-Fi spectrum mask margin, Tx power,
EVM and Rx PER, one unit alone or several units of the same test compared.

Usage:
    python3 rfdate_plot_gui.py                                   # then "Import RFDate files..."
    python3 rfdate_plot_gui.py unitA_BT2G_Tx.xlsx unitB_BT2G_Tx.xlsx

Pick a config and a view; Save PNG / Save all write beside the imported file, in a folder named like it.
Wi-Fi target powers are kept in wifi_targets.csv beside the app (edit it, then import the files again).
Identify failure rings the points over the limit; off, the charts are plain.
Needs rf_plot.py and rf_plot_mpl.py in the same folder.
"""
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, ttk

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

INK2, BAD = rf_plot_mpl.INK2, "#dc3c3d"
matplotlib.rcParams.update({"font.size": 9.5, "axes.titlesize": 11})  # a little smaller in the window


class PresetView:
    """The ready-made views: one config's power sweep and margin trend, or a single test."""

    ONE, TX, ALL_SWEEP = "One power", "Tx power", "Tx sweep, all"
    # The Chart box: label -> (view, metric). One box picks both.
    CHARTS = {
        "One power: ACP / SEM margin": (ONE, "Tx power"),
        "Tx power vs target": (TX, "Tx power"),
        "EVM vs power": (TX, "EVM"),
        "Overview: Tx power": (ALL_SWEEP, "Tx power"),
        "Overview: EVM": (ALL_SWEEP, "EVM"),
        "Overview: SEM margin (Wi-Fi)": (ALL_SWEEP, "SEM margin (Wi-Fi)"),
        "Overview: Freq offset": (ALL_SWEEP, "Freq offset"),
    }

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
        ttk.Label(grid, text="Chart").grid(row=1, column=0, sticky="w", pady=2)
        self.chart = ttk.Combobox(grid, state="readonly", width=30, values=list(self.CHARTS))
        self.chart.grid(row=1, column=1, sticky="ew", padx=(8, 0))
        self.chart.bind("<<ComboboxSelected>>", lambda e: self.pick_chart())
        self.view, self.metric = tk.StringVar(value=self.ONE), tk.StringVar(value="Tx power")
        ttk.Label(grid, text="Reading").grid(row=3, column=0, sticky="w", pady=2)
        self.reading = ttk.Combobox(grid, state="readonly", width=30, values=("Average", "Worst packet"))
        self.reading.set("Average")
        self.reading.grid(row=3, column=1, sticky="ew", padx=(8, 0))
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
        # Identify failure: ring the points over the limit (on screen and in Save PNG / Save all).
        self.identify = tk.BooleanVar(value=rf_plot_mpl.MARK_FAILS)
        self.identify_btn = ttk.Checkbutton(grid, text="Identify failure", variable=self.identify,
                                            command=self.toggle_identify)
        self.identify_btn.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 2))

        ttk.Label(left, text="Config (fails at target power / tests; ✕ = fail)").pack(anchor="w", pady=(10, 2))
        frame = ttk.Frame(left)
        frame.pack(fill="both", expand=True)
        self.config_list = tk.Listbox(frame, height=22, exportselection=False, activestyle="none", width=50)
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.config_list.yview)
        self.config_list.configure(yscrollcommand=sb.set)
        self.config_list.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        # A config clicked in a band overview: show that config (reloads keep the chart as it is).
        self.config_list.bind("<<ListboxSelect>>", lambda e: (
            self.view.set(self.ONE) if self.view.get() == self.ALL_SWEEP else None, self.on_config()))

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
        """'power', 'evm', 'sem' or 'fo' from the Chart box."""
        m = self.metric.get()
        return "evm" if m == "EVM" else "sem" if m.startswith("SEM") else "fo" if m == "Freq offset" else "power"

    def pick_chart(self):
        self.view.set(self.CHARTS[self.chart.get()][0])
        self.metric.set(self.CHARTS[self.chart.get()][1])
        self.redraw()

    def fit_charts(self, kind):
        """Only the charts the file has: BT has no SEM margin, an Rx file has its one PER chart."""
        if kind == "rx":
            self.chart.configure(values=[], state="disabled")
            return
        self.chart.configure(values=[c for c, (_, m) in self.CHARTS.items()
                                                if kind == "wifi" or not m.startswith("SEM")], state="readonly")
        if kind == "bt" and self.metric.get().startswith("SEM"):
            self.metric.set("Tx power")

    def show_chart(self):
        """The Chart box follows the view (the slider and the Band box switch it too)."""
        if str(self.chart.cget("state")) == "disabled":
            self.chart.set("Rx PER sweep")
            return
        view, metric = self.view.get(), self.metric.get()
        if view == self.ONE:
            metric = "Tx power"
        elif view == self.TX and metric != "EVM":
            metric = "Tx power"
        self.metric.set(metric)
        self.chart.set(next(lab for lab, vm in self.CHARTS.items() if vm == (view, metric)))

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

    def drop(self, names):
        """Forget the loaded files named (Remove...): the other files stay as they are."""
        self.sections = [s for s in self.sections if s["file"] not in names]
        for n in names:
            self.where.pop(n, None)
        self.file_box["values"] = [s["file"] for s in self.sections]
        if not self.sections:
            self.file_box.set("")
            self.config_list.delete(0, "end")
            self.message("Import RFDate files to start")
            return
        if self.file_box.get() not in self.file_box["values"]:
            self.file_box.set(self.sections[0]["file"])
        self.fill_configs()

    def section(self):
        return next((s for s in self.sections if s["file"] == self.file_box.get()), None)

    def fill_configs(self):
        sec, keep = self.section(), self.config_list.curselection()
        if not sec:
            return
        self.fit_charts(sec["kind"])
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
        start = len(ts) - 1
        if ts and ts[0].get("target") is not None:  # open at the target power
            start = min(range(len(ts)), key=lambda j: abs(ts[j]["power"] - ts[j]["target"]))
        self._quiet = True  # setting the slider here is not the user picking a test
        self.test_scale.configure(to=max(len(ts) - 1, 0))
        self.test_scale.set(start)
        self._quiet = False
        self.redraw()

    def toggle_identify(self):
        rf_plot_mpl.MARK_FAILS = self.identify.get()
        self.redraw()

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
        self.show_chart()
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
            if metric in ("evm", "sem"):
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
                if not rf_plot_mpl.sweep_figure(sec["kind"], files, fig=self.fig, band=band, metric=metric):
                    self.message(f"No {'frequency offset' if metric == 'fo' else 'Tx power'} data"
                                 + (f" in {band}." if band else "."))
                    return
        elif ts and ((self.view.get() == self.TX and self.metric.get() == "EVM") or
                     (evm_rate and self.view.get() == self.ONE)):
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
            self.message(f"No test with a measured power in {g['name']}")
            return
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
        if ts and sec["kind"] == "wifi" and ts[0].get("role") == "evm" and view == self.ONE:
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
        return None

    def save_png(self):
        """Save the chart on screen beside the imported file, no dialog."""
        sec, g = self.group()
        if not g and not (sec and sec["kind"] == "rx"):
            return
        path = self.tree_path()
        if path is None:
            return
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

        # The ACP spec choice rewrites the limits the worker is reading, and Identify failure is read by
        # every chart it draws: hold them until the save is done.
        for w in (self.save_all_btn, self.acp_spec, self.reading, self.identify_btn):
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
                    self.identify_btn.configure(state="normal")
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
    """File import above the ACP / spectrum mask view."""

    def __init__(self, root):
        self.root, self.paths = root, []
        root.title("RFDate plotter")
        root.geometry("1460x940")
        root.minsize(1150, 720)
        bar = ttk.Frame(root, padding=(10, 8, 10, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="Import RFDate files...", command=self.import_files).pack(side="left")
        ttk.Button(bar, text="Remove...", command=self.remove_dialog).pack(side="left", padx=(6, 0))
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


    def remove_dialog(self):
        """Pick loaded files to take out (a wrong import), several at once. The files on disk stay."""
        if not self.paths:
            return
        if self.preset._worker:
            self.preset.toast("Saving", "Wait for Save all to finish, then remove files.", None, error=True)
            return
        win = tk.Toplevel(self.root)
        win.title("Remove loaded files")
        win.transient(self.root)
        ttk.Label(win, text="Select the files to remove (Cmd/Shift-click for several):",
                  padding=(10, 10, 10, 4)).pack(anchor="w")
        frame = ttk.Frame(win, padding=(10, 0))
        frame.pack(fill="both", expand=True)
        box = tk.Listbox(frame, selectmode="extended", width=70, height=min(max(len(self.paths), 6), 20),
                         activestyle="none", exportselection=False)
        sb = ttk.Scrollbar(frame, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=sb.set)
        box.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        what = {"bt": "BT Tx", "wifi": "Wi-Fi Tx", "rx": "Rx"}
        kinds = {s["file"]: what.get(s["kind"], "") for s in self.preset.sections}
        for p in self.paths:
            box.insert("end", f"{p.name}    ({kinds.get(p.name, '')}, folder {p.parent.name})")
        current = self.preset.file_box.get()
        for i, p in enumerate(self.paths):  # the file on screen, ready to go
            if p.name == current:
                box.selection_set(i)
                box.see(i)

        def remove(_=None):
            gone = {self.paths[i] for i in box.curselection()}
            if gone:
                win.destroy()
                self.remove(gone)

        row = ttk.Frame(win, padding=10)
        row.pack(fill="x")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(row, text="Remove selected", command=remove).pack(side="right", padx=6)
        box.bind("<Delete>", remove)
        box.bind("<BackSpace>", remove)
        box.bind("<Double-Button-1>", remove)
        win.bind("<Escape>", lambda e: win.destroy())
        box.focus_set()

    def remove(self, gone):
        """Take files out of the loaded set without reading the others again."""
        self.paths = [p for p in self.paths if p not in gone]
        self.preset.drop({p.name for p in gone})
        self.label.config(text=summary(self.paths) or self.hint)
        self.preset.status.config(text="Removed " + ", ".join(sorted(p.name for p in gone)))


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
