#!/usr/bin/env python3
"""Matplotlib plots of RFDate exports (BT ACP, Wi-Fi spectrum mask, Tx power, EVM, Rx PER).

Saves every chart into one master folder per file, named like the file, with a sub-folder per plot type:
    <file>/BT Tx Power, BT EVM, BT ACP/<packet>/ (one chart per power step), WiFi Tx Power, WiFi EVM,
    WiFi SEM/<rate>/ (spectrum mask margin, one chart per gain index), Rx PER.
Several files of the same test (several units) go into one <A>_vs_<B> folder where every chart compares them.

Usage:
    python3 rf_plot_mpl.py                     # every .xlsx / .csv beside this script, into ./plots
    python3 rf_plot_mpl.py a.xlsx b.xlsx -o out
    python3 rf_plot_mpl.py --metric max        # worst packet instead of average
    python3 rf_plot_mpl.py --spec file         # BT ACP limits of the RFDate file instead of the IQfact log

Needs matplotlib, and rf_plot.py in the same folder (file reading and limits).
"""
import argparse
import math
import re
import statistics
import sys
from pathlib import Path

import matplotlib

import matplotlib.pyplot as plt
from matplotlib.cm import ScalarMappable
from matplotlib.colors import LinearSegmentedColormap, Normalize
from matplotlib.patches import Patch
from matplotlib.ticker import MultipleLocator

import rf_plot

INK, INK2, GRID, BLUE, RED = "#191919", "#666666", "#e6e6e4", "#257de0", "#dc3c3d"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
POWER_CMAP = LinearSegmentedColormap.from_list("power", ["#84b9f3", "#257de0", "#0e3d7e"])
READING = {"avg": "average", "max": "worst packet"}
LIMIT = dict(color=INK, lw=1.5, ls=(0, (5, 3)))

plt.rcParams.update({
    "font.size": 10, "axes.titlesize": 12, "axes.titleweight": "bold", "axes.titlelocation": "left",
    "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": GRID,
    "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2, "text.color": INK,
    "axes.grid": True, "axes.grid.axis": "y", "grid.color": GRID, "axes.axisbelow": True,
    "legend.frameon": False, "figure.max_open_warning": 0,
})


def worst(test, k):
    vals = [m for m in test["m"][k]["margin"] if m is not None]
    return min(vals) if vals else None


def failed(test, k):
    """Over the limit at a power where the spec holds (up to target + POWER_TOL), on the spec that
    limits the rate: EVM for Wi-Fi high-order rates, the mask (or ACP) otherwise."""
    w = score(test, k)
    return w is not None and w < 0 and test.get("judged", True)


def evm_margin(test):
    """EVM limit minus EVM (dB or %): positive = pass."""
    e, lim = test.get("evm"), test.get("evm_limit")
    if e is None or lim is None:
        return None
    return round(e - lim if test.get("higher_better") else lim - e, 2)  # (SEM margin seen as an EVM: higher is better)


def score(test, k):
    """Margin on the spec that judges this test."""
    return evm_margin(test) if test.get("role") == "evm" else worst(test, k)


def verdict(test, k):
    w = score(test, k)
    if w is None:
        return "no limit data"
    what = "EVM margin" if test.get("role") == "evm" else "worst margin"
    if test.get("fails_everywhere"):
        return f"FAIL at every power of the sweep (no target set), {what} {w:+.2f} dB"
    if w < 0 and not test.get("judged", True):
        if test.get("target") is None:
            return f"no target power set, not judged, {what} {w:+.2f} dB"
        return f"above target power {test['target']:g} dBm + {rf_plot.POWER_TOL:g} dB, not judged, {what} {w:+.2f} dB"
    return f"{'FAIL' if w < 0 else 'PASS'}, {what} {w:+.2f} dB"


def bt_limit(ax, m, label):
    """Limit as flat 1 MHz steps, broken where the file gives no limit."""
    xs, ys = [], []
    for x, lim in zip(m["x"], m["limit"]):
        xs += [x - 0.5, x + 0.5]
        ys += [float("nan") if lim is None else lim] * 2
    ax.plot(xs, ys, label=label, zorder=4, **LIMIT)


def style_offset_axis(ax, kind):
    ax.set_xlabel("Offset from channel center (MHz)")
    ax.xaxis.set_major_locator(MultipleLocator(2) if kind == "bt" else MultipleLocator(5))


def draw_sweep(ax, kind, tests, k, norm):
    top = tests[-1]
    if kind == "bt":
        for t in tests:
            m = t["m"][k]
            ax.plot(m["x"], [float("nan") if y is None else y for y in m["y"]],
                    color=POWER_CMAP(norm(t["power"])), lw=1.5)
        bt_limit(ax, top["m"][k], f"Limit (at {top['power']:.1f} dBm)")
        ax.set_ylabel("Power in 1 MHz (dBm)")
    else:
        # In dBr one mask fits every power level.
        usable = [t for t in tests if t["m"][k]["ref"] is not None]
        failed = False
        for t in usable:
            m = t["m"][k]
            y = [v - m["ref"] for v in m["y"]]
            ax.scatter(m["x"], y, s=38, color=POWER_CMAP(norm(t["power"])), edgecolor="white",
                       linewidth=0.8, zorder=3)
            bad = [(a, b) for a, b, g in zip(m["x"], y, m["margin"]) if g < 0]
            if bad:
                ax.scatter(*zip(*bad), s=75, facecolor="none", edgecolor=RED, linewidth=1.5, zorder=5,
                           label=None if failed else "Over the limit")
                failed = True
        if usable:
            m = usable[-1]["m"][k]
            ax.plot([p[0] for p in m["mask"]], [p[1] - m["ref"] for p in m["mask"]],
                    label="Mask", zorder=4, **LIMIT)
        ax.set_ylabel("Level relative to mask 0 dBr (dB)")
    ax.margins(y=0.08)
    style_offset_axis(ax, kind)
    ax.legend(loc="upper right")


def draw_trend(ax, tests, k):
    ts = [t for t in tests if worst(t, k) is not None]
    pts = [(t["power"], worst(t, k)) for t in ts]
    ax.axhline(0, label="Limit (0 dB margin)", **LIMIT)
    targets = sorted({t["target"] for t in ts if t.get("target") is not None})
    if len(targets) == 1:  # the spec holds at the target power; past target + tolerance is not judged
        edge = targets[0] + rf_plot.POWER_TOL
        ax.axvspan(edge, max(p[0] for p in pts) + 1, color="#efefed", zorder=0,
                   label=f"Above target {targets[0]:g} dBm + {rf_plot.POWER_TOL:g} dB (not judged)")
        ax.axvline(targets[0], color=INK2, lw=1, ls=":", zorder=1)
    if pts:
        ax.plot(*zip(*pts), color=BLUE, lw=2, zorder=3)
        good = [(t["power"], worst(t, k)) for t in ts if worst(t, k) >= 0]
        bad = [(t["power"], worst(t, k)) for t in ts if failed(t, k)]
        info = [(t["power"], worst(t, k)) for t in ts if worst(t, k) < 0 and not failed(t, k)]
        if good:
            ax.scatter(*zip(*good), s=45, color=BLUE, edgecolor="white", zorder=4, label="Pass")
        if info:
            ax.scatter(*zip(*info), s=45, facecolor="white", edgecolor=INK2, lw=1.4, zorder=4,
                       label="Over the limit above target (not judged)")
        if bad:
            ax.scatter(*zip(*bad), s=50, color=RED, marker="X", edgecolor="white", zorder=4, label="Fail")
    ax.set_xlabel("Measured average power (dBm)")
    ax.set_ylabel("Worst margin (dB)")
    ax.set_title("Worst margin against output power")
    ax.margins(y=0.12)
    ax.legend(loc="best")


def config_figure(kind, name, tests, k, fig=None):
    """Sweep and margin trend for one config. Draws into fig when given (it is cleared)."""
    tests = sorted((t for t in tests if t["power"] is not None), key=lambda t: t["power"])
    if not tests:
        return None
    if fig is None:
        fig = plt.figure(figsize=(12, 9), layout="constrained")
    fig.clear()
    a, b = fig.subplots(2, 1, height_ratios=[1.6, 1])
    norm = Normalize(tests[0]["power"], tests[-1]["power"])
    title = "Bluetooth ACP" if kind == "bt" else "Wi-Fi spectrum mask"
    fig.suptitle(f"{title} · {name}", x=0.01, ha="left", fontsize=14, fontweight="bold")
    draw_sweep(a, kind, tests, k, norm)
    detail = "" if kind == "bt" else ", worst point in each mask segment"
    a.set_title(f"Power sweep, {len(tests)} tests, {READING[k]} reading{detail}")
    fig.colorbar(ScalarMappable(norm, POWER_CMAP), ax=a, label="Average power (dBm)", pad=0.01)
    draw_trend(b, tests, k)
    return fig


def test_figure(kind, name, t, k, fig=None):
    """One test against its limit. Draws into fig when given (it is cleared)."""
    m = t["m"][k]
    if fig is None:
        fig = plt.figure(figsize=(12, 5.5), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    bad = [g is not None and g < 0 for g in m["margin"]]
    colors = [RED if b else BLUE for b in bad]
    if kind == "bt":
        pts = [(x, y, c) for x, y, c in zip(m["x"], m["y"], colors) if y is not None]
        floor = min([p[1] for p in pts] + [v for v in m["limit"] if v is not None]) - 8
        ax.bar([p[0] for p in pts], [p[1] - floor for p in pts], bottom=floor, width=0.7,
               color=[p[2] for p in pts])
        ax.set_ylim(bottom=floor)
        bt_limit(ax, m, "Limit")
        ax.set_ylabel("Power in 1 MHz (dBm)")
        title, sweep, lift = "Bluetooth ACP", "backoff {:g} dB", 2
    else:
        ax.vlines(m["x"], m["y"], m["limit"], color=colors, lw=1)
        ax.scatter(m["x"], m["y"], s=60, color=colors, edgecolor="white", zorder=3,
                   label="Worst point in each mask segment")
        if m["mask"]:
            ax.plot(*zip(*m["mask"]), label=f"Mask (0 dBr = {m['ref']:.1f} dBm)", **LIMIT)
        ax.set_ylabel("Level (dBm)")
        title, sweep, lift = "Wi-Fi spectrum mask", "gain index {:g}", 2.2
    over = [(x, y + lift) for x, y, b in zip(m["x"], m["y"], bad) if b]
    if over:
        ax.scatter(*zip(*over), marker="x", s=35, color=RED, label="Over the limit", zorder=5)
    style_offset_axis(ax, kind)
    parts = [sweep.format(t["sweep"])] if t["sweep"] is not None else []
    if t["power"] is not None:
        parts.append(f"{t['power']:.2f} dBm")
    parts += [f"{READING[k]} reading", verdict(t, k)]
    ax.set_title(f"{title} · {name}\n" + ", ".join(parts))
    ax.legend(loc="upper right")
    return fig


def acp_steps(units):
    """Line up the power steps of one BT config across units.
    units: [(label, tests)] of the same config. Steps are matched on the RFDate setting behind each
    step and ordered from the highest power down. Returns [[(label, test or None), ...], ...]."""
    settings = {}
    for _, tests in units:
        for t in tests:
            if t["power"] is not None:
                settings.setdefault(t["sweep"], []).append(t["power"])
    order = sorted(settings, key=lambda s: -max(settings[s]))
    return [[(label, next((t for t in tests if t["sweep"] == s and t["power"] is not None), None))
             for label, tests in units] for s in order]


def acp_ylim(units, k="avg"):
    """One y range for every step of a config, so flipping through the steps compares like with like."""
    vals = []
    for _, tests in units:
        for t in tests:
            m = t["m"][k]
            vals += [v for v in m["y"] + m["limit"] if v is not None]
    return (min(vals) - 5, max(vals) + 5) if vals else None


def acp_power_figure(name, step, k="avg", fig=None, ylim=None, index=None):
    """BT ACP at one power: ACP in 1 MHz against offset, with the limit.
    step: [(label, test or None)]; one unit is plotted alone, several are overlaid in the same chart.
    Red rings: over the limit where the spec holds. Grey rings: over it, but the power is above
    target + POWER_TOL, where the spec does not apply."""
    if fig is None:
        fig = plt.figure(figsize=(11, 6), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    shown = [(label, t) for label, t in step if t is not None]
    if not shown:
        return None
    many = len(step) > 1
    ref = shown[0][1]["m"][k]
    bt_limit(ax, ref, "Limit")
    if len(step) >= CROWD:
        return _acp_crowd(ax, name, step, shown, k, ylim, index)
    colors = SERIES if many else [BLUE]
    fail_lab = info_lab = False
    for (label, t), color in zip(step, colors):
        if t is None:
            ax.plot([], [], color=color, lw=2, label=f"{label}: no test at this step")
            continue
        m = t["m"][k]
        pts = [(x, y, g) for x, y, g in zip(m["x"], m["y"], m["margin"]) if y is not None]
        w = worst(t, k)
        note = "" if w is None else f", worst margin {w:+.1f} dB"
        if w is not None and w < 0 and not t.get("judged", True):
            note += " (above target, not judged)"
        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=color, lw=2, marker="o", ms=4, zorder=3,
                label=(f"{label}: " if many else "") + f"{t['power']:.1f} dBm{note}")
        bad = [(x, y) for x, y, g in pts if g is not None and g < 0]
        if bad:
            judged = t.get("judged", True)
            ax.scatter(*zip(*bad), s=110, facecolor="none", edgecolor=RED if judged else "#9a9a9a", lw=1.6,
                       zorder=4, label=None if (fail_lab if judged else info_lab) else
                       ("Over the limit" if judged else "Over the limit above target (not judged)"))
            fail_lab, info_lab = (True, info_lab) if judged else (fail_lab, True)
        # A dBc limit follows each unit's own in-band power: draw the others' where they differ.
        if t is not shown[0][1]:
            diff = any(a is not None and b is not None and abs(a - b) > 0.5 for a, b in zip(m["limit"], ref["limit"]))
            if diff:
                xs, ys = [], []
                for x, lim in zip(m["x"], m["limit"]):
                    xs += [x - 0.5, x + 0.5]
                    ys += [math.nan if lim is None else lim] * 2
                ax.plot(xs, ys, color=color, lw=1.2, ls=(0, (3, 2)), zorder=2, label=f"Limit for {label} (dBc rule)")
    style_offset_axis(ax, "bt")
    ax.set_ylabel("ACP in 1 MHz (dBm)")
    if ylim:
        ax.set_ylim(*ylim)
    tgt = next((t["target"] for _, t in shown if t.get("target") is not None), None)
    where = f"step {index[0]}/{index[1]} · " if index else ""
    power = " · ".join(f"{label} {t['power']:.1f} dBm" for label, t in shown) if many else f"{shown[0][1]['power']:.1f} dBm"
    ax.set_title(f"BT ACP · {name}\n{where}power {power}" + (f" · target {tgt:g} dBm" if tgt is not None else ""))
    ax.legend(loc="upper right", fontsize=9)
    return fig


PACKET_ORDER = {"1DH5": 0, "2DH5": 1, "3DH5": 2, "4DH5": 3, "8DH5": 4}
# From this many units on, charts switch to "crowd" mode: passing units in light green, only the units
# over the limit in colour (with their names), so 10-20 units stay readable.
CROWD = 3
CROWD_PASS = "#7cc98c"  # light green: passing units
FAIL_RED = "#d62a24"   # every failing unit is red; several failing units differ by line style


def crowd_line(ax, xs, ys, fails, label=None, style="-", markers=True):
    """Crowd mode: a light green line for a passing unit, a red one (with markers) for a failing unit."""
    if fails:
        ax.plot(xs, ys, color=FAIL_RED, ls=style, lw=2.2, zorder=3, label=label,
                **(dict(marker="o", ms=4.5, mec="white", mew=0.6) if markers else {}))
    else:
        ax.plot(xs, ys, color=CROWD_PASS, lw=1.1, zorder=2)


def crowd_legend(ax, n_ok, what="unit", unjudged=False):
    if n_ok:
        ax.plot([], [], color=CROWD_PASS, lw=1.5, label=f"{n_ok} {what}{'s' * (n_ok > 1)} "
                + ("not failing where judged" if unjudged else "within the limit"))


def unit_fails(t, k):
    w = worst(t, k)
    return t is not None and w is not None and w < 0 and t.get("judged", True)


def _acp_crowd(ax, name, step, shown, k, ylim, index):
    bad_units = [(lab, t) for lab, t in shown if unit_fails(t, k)]
    grey = [(lab, t) for lab, t in shown if not unit_fails(t, k)]
    for lab, t in grey:
        m = t["m"][k]
        pts = [(x, y) for x, y in zip(m["x"], m["y"]) if y is not None]
        crowd_line(ax, *zip(*pts), False)
    crowd_legend(ax, len(grey))
    for (lab, t), style in zip(bad_units, UNIT_STYLES * 5):
        m = t["m"][k]
        pts = [(x, y, g) for x, y, g in zip(m["x"], m["y"], m["margin"]) if y is not None]
        crowd_line(ax, [p[0] for p in pts], [p[1] for p in pts], True, style=style,
                   label=f"{lab}: {t['power']:.1f} dBm, worst margin {worst(t, k):+.1f} dB")
        bad = [(x, y) for x, y, g in pts if g is not None and g < 0]
        ax.scatter(*zip(*bad), s=110, facecolor="none", edgecolor=INK, lw=1.6, zorder=4)
    if bad_units:
        ax.scatter([], [], s=110, facecolor="none", edgecolor=INK, lw=1.6, label="Over the limit")
    style_offset_axis(ax, "bt")
    ax.set_ylabel("ACP in 1 MHz (dBm)")
    if ylim:
        ax.set_ylim(*ylim)
    pw = [t["power"] for _, t in shown]
    tgt = next((t["target"] for _, t in shown if t.get("target") is not None), None)
    where = f"step {index[0]}/{index[1]} · " if index else ""
    ax.set_title(f"BT ACP · {name}\n{where}{len(shown)} units · power {min(pw):.1f} to {max(pw):.1f} dBm"
                 + (f" · target {tgt:g} dBm" if tgt is not None else "")
                 + (f" · {len(bad_units)} over the limit" if bad_units else " · all within the limit"))
    ax.legend(loc="upper right", fontsize=9)
    return ax.figure


def acp_at_target(units):
    """The power step nearest the target (taken on the first unit), with every unit's test at that step."""
    steps = acp_steps(units)
    ref = [(i, t) for i, st in enumerate(steps) for lab, t in st[:1] if t is not None]
    if not ref:
        return None
    tgt = ref[0][1].get("target")
    i = min(ref, key=lambda r: abs(r[1]["power"] - tgt))[0] if tgt is not None else 0
    return steps[i]


def acp_overall_figure(secs, labels, band, k="avg", fig=None):
    """BT ACP overview of one band: a panel per PA mode (rows) and packet type (columns), every antenna's
    ACP at target power in one panel (a colour per antenna), the units overlaid (solid, dashed...)."""
    cells = {}
    for g in secs[0]["groups"]:
        t0 = g["tests"][0]
        if t0.get("band") != band:
            continue
        pa, ant, packet, freq = t0["pv"]
        units = [(lab, next((h["tests"] for h in s["groups"] if h["name"] == g["name"]), []))
                 for lab, s in zip(labels, secs)]
        step = acp_at_target(units)
        if step:
            cells.setdefault((pa, packet), []).append((ant, freq, step))
    if not cells:
        return None
    pas = sorted({c[0] for c in cells}, key=lambda p: PA_ORDER.get(p, 9))
    packets = sorted({c[1] for c in cells}, key=lambda p: PACKET_ORDER.get(p, 9))
    ants = sorted({a for v in cells.values() for a, _, _ in v})
    colors = {a: SERIES[i % len(SERIES)] for i, a in enumerate(ants)}
    if fig is None:
        fig = plt.figure(figsize=(5.2 * len(packets) + 1, 4.2 * len(pas) + 1.4), layout="constrained")
    fig.clear()
    axes = fig.subplots(len(pas), len(packets), sharex=True, sharey=True, squeeze=False)
    many, bad_any = len(secs) > 1, False
    crowd = len(secs) >= CROWD
    bad_styles, used = {}, iter(UNIT_STYLES * 5)
    for r, pa in enumerate(pas):
        for c, packet in enumerate(packets):
            ax = axes[r][c]
            entries = sorted(cells.get((pa, packet), []))
            if not entries:
                ax.set_axis_off()
                continue
            first = next(t for _, t in entries[0][2] if t is not None)
            bt_limit(ax, first["m"][k], None)
            worst_all, tgts = [], set()
            for ant, freq, step in entries:
                for (lab, t), style in zip(step, UNIT_STYLES):
                    if t is None:
                        continue
                    m = t["m"][k]
                    pts = [(x, y, g) for x, y, g in zip(m["x"], m["y"], m["margin"]) if y is not None]
                    if crowd:  # green crowd, a colour per unit over the limit
                        hot = unit_fails(t, k)
                        if hot and lab not in bad_styles:
                            bad_styles[lab] = next(used)
                        crowd_line(ax, [p[0] for p in pts], [p[1] for p in pts], hot,
                                   style=bad_styles.get(lab, "-"), markers=False)
                    else:
                        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=colors[ant], ls=style, lw=1.6, zorder=3)
                    bad = [(x, y) for x, y, g in pts if g is not None and g < 0]
                    if bad and t.get("judged", True):
                        ax.scatter(*zip(*bad), s=60, facecolor="none", edgecolor=INK if crowd else RED, lw=1.4, zorder=4)
                        bad_any = True
                    w = worst(t, k)
                    if w is not None:
                        worst_all.append((w, lab, ant))
                    if t.get("target") is not None:
                        tgts.add(t["target"])
            freqs = "/".join(sorted({f"{f}" for _, f, _ in entries}))
            tg = f" · target {'/'.join(f'{v:g}' for v in sorted(tgts))} dBm" if tgts else ""
            w, lab, ant = min(worst_all)
            ax.set_title(f"{pa} · {packet} · {freqs} MHz{tg}\nworst margin {w:+.1f} dB"
                         + (f" ({lab}, {ant})" if many or w < 0 else f" ({ant})"),
                         fontsize=10, color=RED if w < 0 else INK)
            ax.grid(True, axis="x")
            ax.xaxis.set_major_locator(MultipleLocator(4))
            if r == len(pas) - 1:
                ax.set_xlabel("Offset (MHz)")
            if c == 0:
                ax.set_ylabel("ACP in 1 MHz (dBm)")
    if crowd:
        handles = [plt.Line2D([], [], color=CROWD_PASS, lw=1.5, label="Within the limit (every unit, every antenna)")]
        handles += [plt.Line2D([], [], color=FAIL_RED, ls=st, lw=2, label=f"{lab} (over the limit)")
                    for lab, st in bad_styles.items()]
    else:
        handles = [plt.Line2D([], [], color=colors[a], lw=2, label=a) for a in ants]
    if many and not crowd:
        handles += [plt.Line2D([], [], color=INK2, ls=s, lw=1.6, label=lab) for lab, s in zip(labels, UNIT_STYLES)]
    handles.append(plt.Line2D([], [], label="Limit (IQfact)", **LIMIT))
    if bad_any:
        handles.append(plt.Line2D([], [], ls="", marker="o", ms=8, mfc="none", mec=INK if crowd else RED,
                                  label="Over the limit"))
    fig.legend(handles=handles, loc="outside lower center", ncol=min(len(handles), 6), fontsize=9)
    who = f"{len(labels)} units" if crowd else (" vs ".join(labels) if many else labels[0])
    fig.suptitle(f"BT {band} ACP · Overall at target power · {who}",
                 fontsize=13, fontweight="bold")
    return fig


def sem_steps(units):
    """Line up the gain-index steps of one Wi-Fi rate / antenna across units, highest power first.
    units: [(label, tests of every frequency)]. Returns [(gain index, [(label, [tests at that index])])]."""
    settings = {}
    for _, tests in units:
        for t in tests:
            if t["power"] is not None:
                settings.setdefault(t["sweep"], []).append(t["power"])
    order = sorted(settings, key=lambda s: -sum(settings[s]) / len(settings[s]))
    return [(s, [(label, sorted((t for t in tests if t["sweep"] == s and t["power"] is not None),
                                key=lambda t: t["freq"] or 0)) for label, tests in units]) for s in order]


def sem_ylim(units, k="avg"):
    """One margin range for every step of a rate / antenna, 0 dB always in view."""
    vals = [g for _, tests in units for t in tests for g in t["m"][k]["margin"] if g is not None]
    return (min(vals + [0]) - 2, max(vals + [0]) + 2) if vals else None


def sem_margin_figure(name, setting, step, k="avg", fig=None, ylim=None, index=None):
    """Wi-Fi spectrum mask margin at one gain index: margin of the worst point of each mask area against
    its offset, one line per frequency, 0 dB = the limit. step: [(label, tests)], one unit alone or
    several overlaid (same colour per frequency, solid for the first unit, dashed for the second...)."""
    every = [t for _, ts in step for t in ts]
    if not every:
        return None
    if fig is None:
        fig = plt.figure(figsize=(12, 6.5), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    freqs = sorted({t["freq"] for t in every}, key=lambda f: f or 0)
    colors = {f: SERIES[i % len(SERIES)] for i, f in enumerate(freqs)}
    many = len(step) > 1
    ax.axhline(0, color=INK if len(step) >= CROWD else RED, lw=1.6, ls=(0, (5, 3)), zorder=2, label="Min limit (0 dB)")
    bad, info = [], []
    if len(step) >= CROWD:  # crowd: passing units green, units below the limit red
        n_ok, styles = 0, iter(UNIT_STYLES * 5)
        for label, ts in step:
            hot = any(failed(t, k) for t in ts)
            style = next(styles) if hot else "-"
            n_ok += not hot
            for t in ts:
                m = t["m"][k]
                pts = sorted((x, g) for x, g in zip(m["x"], m["margin"]) if x is not None and g is not None)
                if pts:
                    crowd_line(ax, *zip(*pts), failed(t, k), style=style,
                               label=f"{label} · {t['freq']:g} MHz · {t['power']:.1f} dBm")
                    if failed(t, k):
                        bad.extend((x, g) for x, g in pts if g < 0)
        crowd_legend(ax, n_ok, unjudged=any(not t.get("judged", True) for _, ts in step for t in ts))
        step_iter = []
    else:
        step_iter = step
    for (label, ts), style in zip(step_iter, UNIT_STYLES):
        for t in ts:
            m = t["m"][k]
            pts = sorted((x, g) for x, g in zip(m["x"], m["margin"]) if x is not None and g is not None)
            if not pts:
                continue
            ax.plot(*zip(*pts), color=colors[t["freq"]], ls=style, lw=2, marker="o", ms=7, mec="white", mew=0.8,
                    zorder=3, label=(f"{label} · " if many else "") + f"{t['freq']:g} MHz · {t['power']:.1f} dBm")
            (bad if t.get("judged", True) else info).extend((x, g) for x, g in pts if g < 0)
    if bad:
        ax.scatter(*zip(*bad), s=150, facecolor="none", edgecolor=INK if len(step) >= CROWD else RED, lw=1.8,
                   zorder=4, label="Below the limit")
    if info:
        ax.scatter(*zip(*info), s=150, facecolor="none", edgecolor="#9a9a9a", lw=1.8, zorder=4,
                   label="Below the limit, not judged" + (" (no target set)" if None in {t.get("target") for t in every}
                                                          else f" (above target + {rf_plot.POWER_TOL:g} dB)"))
    ax.set_xlabel("Offset frequency of the worst point in each mask area (MHz)")
    ax.set_ylabel(f"Spec margin (dB), {READING[k]}")
    ax.xaxis.set_major_locator(MultipleLocator(10))
    ax.grid(True, axis="x")
    if ylim:
        ax.set_ylim(*ylim)
    powers = [t["power"] for t in every]
    power = f"{powers[0]:.1f} dBm" if len(powers) == 1 else f"{min(powers):.1f} to {max(powers):.1f} dBm"
    where = f"step {index[0]}/{index[1]} · " if index else ""
    worst_m = min((g for t in every for g in t["m"][k]["margin"] if g is not None), default=None)
    verdict_text = "" if worst_m is None else f" · worst margin {worst_m:+.1f} dB"
    if bad:
        verdict_text += " ✕ FAIL"
    elif info:
        verdict_text += " (not judged)"
    targets = {t.get("target") for t in every}
    tgt = f" · target {next(iter(targets)):g} dBm" if len(targets) == 1 and None not in targets else \
        (" · no target set" if None in targets else "")
    ax.set_title(f"Wi-Fi {every[0].get('band', '')} SEM margin · {name}\n"
                 f"{where}gain index {setting:g} · power {power}{tgt}{verdict_text}")
    n = len(ax.get_legend_handles_labels()[1])
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=min(n, 4), fontsize=9)
    return fig


def sem_units(sections, tx, pa):
    """[(label, tests)] of one Wi-Fi rate / antenna / PA mode in each section, every frequency."""
    return [(Path(s["file"]).stem, [t for t in tx_groups([s]).get(("wifi", tx), []) if t["pv"][0] == pa])
            for s in sections]


def tx_groups(sections):
    """{(kind, tx name): [tests]} across all configs: every frequency of one antenna / mode."""
    out = {}
    for sec in sections:
        for g in sec["groups"]:
            for t in g["tests"]:
                out.setdefault((sec["kind"], t["tx"]), []).append(t)
    return out


def tx_power_figure(kind, name, tests, fig=None):
    """Measured power against target power, or against the swept setting when the file has no
    varying target, with one line per frequency."""
    tests = [t for t in tests if t["power"] is not None]
    if not tests:
        return None
    if fig is None:
        fig = plt.figure(figsize=(12, 6.5), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    lines = {}
    for t in tests:
        lines.setdefault((t["freq"], t["line"]), []).append(t)
    use_target = all(len({t["target"] for t in ts}) > 1 and None not in {t["target"] for t in ts}
                     for ts in lines.values())
    colors = SERIES[:len(lines)] if len(lines) <= len(SERIES) else [POWER_CMAP(i / (len(lines) - 1)) for i in range(len(lines))]
    for ((freq, line), ts), color in zip(sorted(lines.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1])), colors):
        xs = [t["target"] if use_target else t["sweep"] for t in ts]
        pts = sorted((x, t["power"]) for x, t in zip(xs, ts) if x is not None)
        label = f"{freq:g} MHz" + (f" · {line}" if line else "")
        ax.plot(*zip(*pts), "-o", color=color, lw=2, ms=6, mec="white", mew=0.8, label=label)
    if use_target:
        lo = min(t["target"] for t in tests)
        hi = max(t["target"] for t in tests)
        ax.plot([lo, hi], [lo, hi], color=INK2, lw=1, ls=(0, (2, 3)), label="Measured = target")
        ax.set_xlabel("Target power (dBm)")
    elif kind == "bt":
        ax.set_xlabel("Backoff (dB)  (power rises to the right)")
        ax.invert_xaxis()
    else:
        ax.set_xlabel("Analog gain index")
    ax.grid(True, axis="x")
    ax.set_ylabel("Measured average power (dBm)")
    title = "BT Tx power" if kind == "bt" else "Wi-Fi Tx power"
    ax.set_title(f"{title} · {name}")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=min(len(lines) + use_target, 4))
    return fig


UNIT_STYLES = ["-", (0, (5, 2.5)), (0, (1.5, 1.5)), (0, (6, 2, 1.5, 2))]


def evm_units(units):
    """[(label, tests)] keeping the tests with an EVM and a measured power."""
    return [(label, [t for t in tests if t.get("evm") is not None and t["power"] is not None])
            for label, tests in units]


def evm_bad(t):
    """Over the EVM limit where the spec holds (target +- tolerance)."""
    return t.get("judged", True) and (evm_margin(t) or 0) < 0


def evm_draw(ax, kind, units, colors=None, bad_styles=None, labels=True):
    """Draw EVM against power into ax: a line per frequency (colour), the units overlaid (solid,
    dashed...), or from CROWD units on the green crowd with failing units red; the limit, the target and
    the not-judged region above target + tolerance. colors: {freq: colour} to share between panels;
    bad_styles: {unit: line style} of failing units, shared between panels (filled in here).
    Returns what the caller needs for titles and legends."""
    every = [t for _, ts in units for t in ts]
    pa_varies = len({t["pv"][0] for t in every}) > 1
    key = lambda t: (t["freq"] or 0, t["line"], t["pv"][0] if pa_varies else "")
    keys = sorted({key(t) for t in every}, key=lambda k: (PA_ORDER.get(k[2], 9), k[0], k[1]))
    if colors is None:  # a colour per line of this chart
        colors = {k: SERIES[i % len(SERIES)] for i, k in enumerate(keys)}
        ckey = lambda k: k
    else:  # a colour per frequency, shared with other panels
        ckey = lambda k: k[0]
    many = len(units) > 1
    crowd = len(units) >= CROWD
    if bad_styles is None:
        bad_styles = {}
    name_of = lambda k: f"{k[0]:g} MHz" + (f" · {k[1]}" if k[1] else "") + (f" · {k[2]}" if k[2] else "")
    rings, n_ok = [], 0
    for (label, ts), style in zip(units, UNIT_STYLES * 5):
        hot = crowd and any(evm_bad(t) for t in ts)
        if hot and label not in bad_styles:
            bad_styles[label] = UNIT_STYLES[len(bad_styles) % len(UNIT_STYLES)]
        n_ok += crowd and not hot
        for k in keys:
            pts = sorted((t["power"], t["evm"], evm_bad(t)) for t in ts if key(t) == k)
            if not pts:
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            if crowd:
                crowd_line(ax, xs, ys, any(p[2] for p in pts), style=bad_styles.get(label, "-"),
                           label=f"{label} · {name_of(k)}" if labels else None)
            else:
                ax.plot(xs, ys, color=colors[ckey(k)], ls=style, lw=2 if labels else 1.7, marker="o",
                        ms=6 if labels else 4.5, mec="white", mew=0.8,
                        label=((f"{label} · " if many else "") + name_of(k)) if labels else None)
            rings += [(p[0], p[1]) for p in pts if p[2]]
    if crowd and labels:
        crowd_legend(ax, n_ok, unjudged=any(not t.get("judged", True) for t in every))
    if rings:
        ax.scatter(*zip(*rings), s=110 if labels else 70, facecolor="none", edgecolor=INK if crowd else RED,
                   lw=1.6 if labels else 1.3, zorder=4, label="Over the limit" if labels else None)
    # Limit: one line when every frequency shares it, else one per frequency in its colour.
    lims = {key(t): (t.get("evm_limit"), t.get("evm_source", "")) for t in every if t.get("evm_limit") is not None}
    src = "/".join(sorted({s for _, s in lims.values() if s}))
    if lims:
        values = {v for v, _ in lims.values()}
        if len(values) == 1:
            ax.axhline(values.pop(), color=INK if crowd else RED, lw=1.6, ls=(0, (5, 3)),
                       label=f"Limit ({src})" if labels else None)
        else:
            for k, (v, _) in lims.items():
                ax.axhline(v, color=INK2 if crowd else colors[ckey(k)], lw=1.2, ls=(0, (5, 3)))
            if labels:
                ax.plot([], [], color=INK2, lw=1.2, ls=(0, (5, 3)), label=f"Limit per frequency ({src})")
    targets = {t["target"] for t in every if t.get("target") is not None}
    above = False
    if len(targets) == 1:
        tg = next(iter(targets))
        ax.axvline(tg, color=INK2, lw=1, ls=":", label=f"Target {tg:g} dBm" if labels else None)
        top = max(t["power"] for t in every)
        if top > tg + rf_plot.POWER_TOL:  # the spec holds at target +- tolerance, like IQfact
            above = True
            ax.axvspan(tg + rf_plot.POWER_TOL, top + 1, color="#efefed", zorder=0,
                       label=f"Above target + {rf_plot.POWER_TOL:g} dB (not judged)" if labels else None)
    elif kind == "wifi" and not targets and labels:  # (the overall figure says it in the panel title)
        ax.text(0.01, 0.98, "No target power set for this rate: not judged", transform=ax.transAxes,
                va="top", color=INK2, fontsize=9)
    span = max(t["power"] for t in every) - min(t["power"] for t in every)
    # A step that keeps about a dozen ticks (dead chains stretch the axis far below the others).
    ax.xaxis.set_major_locator(MultipleLocator(1 if labels and span <= 30 else
                                               next(st for st in (1, 2, 4, 5, 10, 20) if span / st <= (30 if labels else 12))))
    if kind == "bt":  # DEVM in %: compression shoots to hundreds of %; keep the limit and the judged points readable
        lim = max((t["evm_limit"] for t in every if t.get("evm_limit") is not None), default=None)
        judged_y = [t["evm"] for t in every if t.get("judged", True)]
        top = max([lim * 2.5 if lim else 0] + [y * 1.15 for y in judged_y])
        if top and max(t["evm"] for t in every) > top:
            ax.set_ylim(0, top)
            ax.text(0.99, 0.99, "↑ off scale above target", transform=ax.transAxes, ha="right", va="top",
                    fontsize=8, color=INK2)
    ax.grid(True, axis="x")
    judged = [(evm_margin(t), lab, t["freq"]) for lab, ts in units for t in ts
              if t.get("judged", True) and evm_margin(t) is not None]
    return dict(every=every, keys=keys, colors=colors, crowd=crowd, rings=bool(rings), src=src,
                multi_limit=len({v for v, _ in lims.values()}) > 1, targets=targets, above=above,
                worst=min(judged, key=lambda w: w[0]) if judged else None)


def evm_power_figure(kind, name, units, fig=None):
    """EVM against measured output power for one rate / antenna (BT: antenna / power mode), one line
    per frequency, with the EVM limit. units: [(label, tests)]; one unit alone, or several overlaid
    (same colour per frequency, solid for the first unit, dashed for the second...)."""
    units = evm_units(units)
    if not any(ts for _, ts in units):
        return None
    if fig is None:
        fig = plt.figure(figsize=(12, 6.5), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    info = evm_draw(ax, kind, units)
    unit = info["every"][0].get("evm_unit", "")
    ax.set_xlabel("Measured average power (dBm)")
    ax.set_ylabel("DEVM RMS (%)" if kind == "bt" else f"EVM average ({unit})")
    ax.set_title(f"{'BT' if kind == 'bt' else 'Wi-Fi'} EVM · {name}")
    n = len(ax.get_legend_handles_labels()[1])
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.12), ncol=min(n, 4), fontsize=9)
    return fig


def sem_as_evm(t, k="avg"):
    """A Wi-Fi test seen by the EVM charts as its worst SEM margin: limit 0 dB, higher is better."""
    return dict(t, evm=worst(t, k), evm_limit=0.0, evm_source="min margin 0 dB", evm_unit="dB", higher_better=True)


def overall_layout(a_keys, b_keys, pairs):
    """Grid positions {(a, b): (row, col)} and the grid size, landscape: the longer of the two lists runs
    across. When one list has a single value the panels wrap into a near-square grid instead of a strip."""
    if len(a_keys) == 1 or len(b_keys) == 1:
        flat = [p for p in ((a, b) for a in a_keys for b in b_keys) if p in pairs]
        ncol = len(flat) if len(flat) <= 3 else math.ceil(math.sqrt(len(flat)))
        return {p: divmod(i, ncol) for i, p in enumerate(flat)}, math.ceil(len(flat) / ncol), ncol
    if len(a_keys) >= len(b_keys):  # a across
        return {(a, b): (j, i) for i, a in enumerate(a_keys) for j, b in enumerate(b_keys)}, len(b_keys), len(a_keys)
    return {(a, b): (i, j) for i, a in enumerate(a_keys) for j, b in enumerate(b_keys)}, len(a_keys), len(b_keys)


def evm_overall_figure(kind, secs, labels, band, fig=None, resize=True, metric="evm", k="avg"):
    """Overview of one band against measured power (not backoff / gain index): every EVM chart (metric
    'evm') or every worst-SEM-margin chart (metric 'sem', Wi-Fi mask-judged rates) in one figure.
    Panels: Wi-Fi rate (with its PA mode) x antenna; BT packet type x chain (PA mode + antenna; BR 1DH5
    has no DEVM). Laid out landscape (see overall_layout). A colour per frequency shared by every panel,
    the units overlaid (from CROWD units: green crowd, failing units red); target and not-judged region
    per panel."""
    sem = metric == "sem"

    def cell_of(t):  # (config, chain, title)
        pa, a, b, _ = t["pv"]
        if kind == "bt":
            return b, (pa, a), f"{b} · {a} · {pa}"  # packet, chain
        return (pa, a), b, f"{a} · {b} · {pa}"

    def wanted(t):
        if t.get("band") != band:
            return False
        if sem:
            return kind == "wifi" and t.get("role") == "sem"
        return kind == "bt" or t.get("role", "evm") == "evm"

    per_unit, titles = [], {}
    for sec in secs:
        d = {}
        for g in sec["groups"]:
            for t in g["tests"]:
                if wanted(t):
                    a, b, title = cell_of(t)
                    d.setdefault((a, b), []).append(sem_as_evm(t, k) if sem else t)
                    titles[a, b] = title
        per_unit.append(d)
    cells, a_seen = {}, []
    for c in per_unit[0]:
        units = evm_units([(lab, d.get(c, [])) for lab, d in zip(labels, per_unit)])
        if any(ts for _, ts in units):
            cells[c] = units
            if c[0] not in a_seen:
                a_seen.append(c[0])
    if not cells:
        return None
    if kind == "bt":  # packets in IQfact order; chains ePA before iPA, then antenna
        a_keys = sorted(a_seen, key=lambda p: (PACKET_ORDER.get(p, 9), p))
        b_keys = sorted({c[1] for c in cells}, key=lambda b: (PA_ORDER.get(b[0], 9), b[1]))
    else:  # rates by PA mode then tested order; antennas
        order = {a: i for i, a in enumerate(a_seen)}
        a_keys = sorted(a_seen, key=lambda a: (PA_ORDER.get(a[0], 9), order[a]))
        b_keys = sorted({c[1] for c in cells})
    pos, nrow, ncol = overall_layout(a_keys, b_keys, cells)
    pw = 6.2 if ncol <= 3 else 5.2
    size = (max(pw * ncol + 1, 10), 4.4 * nrow + 1.6)
    if fig is None:
        fig = plt.figure(figsize=size, layout="constrained")
    fig.clear()
    if resize:  # (not in the GUI, whose canvas sets the size)
        fig.set_size_inches(*size)
    axes = fig.subplots(nrow, ncol, sharex=True, squeeze=False)
    used = {pos[c] for c in cells}
    for r in range(nrow):
        for c in range(ncol):
            if (r, c) not in used:
                axes[r][c].set_axis_off()
    colors, bad_styles, infos = {}, {}, []
    freqs = sorted({t["freq"] or 0 for units in cells.values() for _, ts in units for t in ts})
    for f in freqs:  # same colour for a frequency in every panel
        colors[f] = SERIES[len(colors) % len(SERIES)]
    many, crowd = len(secs) > 1, len(secs) >= CROWD
    what = "SEM margin" if sem else "EVM margin"
    ylabel = ("Worst SEM margin (dB)" if sem else "DEVM RMS (%)" if kind == "bt" else "EVM average (dB)")
    bottom = {}  # lowest used row of each column gets the x label
    for (r, c) in used:
        bottom[c] = max(bottom.get(c, -1), r)
    for cell, units in cells.items():
        r, c = pos[cell]
        ax = axes[r][c]
        info = evm_draw(ax, kind, units, colors=colors, bad_styles=bad_styles, labels=False)
        infos.append(info)
        tg = (f" · target {'/'.join(f'{v:g}' for v in sorted(info['targets']))} dBm" if info["targets"]
              else " · no target, fails at every power" if info["worst"] else "")
        w = info["worst"]
        if w is None:
            line2, bad = "not judged (no target power)", False
        else:
            line2 = f"worst {what} {w[0]:+.1f} dB" + (f" ({w[1]}, {w[2]:g} MHz)" if many or w[0] < 0
                                                    else f" ({w[2]:g} MHz)")
            bad = w[0] < 0
        ax.set_title(f"{titles[cell]}{tg}\n{line2}", fontsize=10 if resize else 8, color=RED if bad else INK)
        ax.tick_params(labelbottom=True)
        if r == bottom[c]:
            ax.set_xlabel("Measured average power (dBm)")
        if c == 0 or (r, c - 1) not in used:
            ax.set_ylabel(ylabel)
    # The panels share the x axis. Its range follows the bulk of the curves: a dead or weak chain sits
    # 20-30 dB below the others and would squeeze every panel, so it goes off scale with a note (the
    # Tx power overview shows it). One tick step for all panels.
    curve_lo = sorted(min(t["power"] for t in ts) for units in cells.values() for _, ts in units if ts)
    powers = [t["power"] for units in cells.values() for _, ts in units for t in ts]
    lo = min(min(powers), statistics.median(curve_lo) - 3)
    lo = max(lo, statistics.median(curve_lo) - 8)  # curves starting far below the rest are cut
    hi = max(powers)
    pad = (hi - lo) * 0.03
    axes[0][0].set_xlim(lo - pad, hi + pad)
    axes[0][0].xaxis.set_major_locator(MultipleLocator(next(st for st in (1, 2, 4, 5, 10, 20) if (hi - lo) / st <= 12)))
    for cell, units in cells.items():
        cut = [lab for lab, ts in units if ts and min(t["power"] for t in ts) < lo - pad]
        if cut:
            r, c = pos[cell]
            names = ", ".join(cut[:2]) + (f" +{len(cut) - 2}" if len(cut) > 2 else "")
            axes[r][c].text(0.01, 0.02, f"← off scale (power far below the others): {names}",
                            transform=axes[r][c].transAxes, ha="left", va="bottom",
                            fontsize=7.5 if resize else 6.5, color=INK2)
    # One legend for the figure.
    if crowd:
        n_ok = len([lab for lab in labels if lab not in bad_styles])
        handles = []
        if n_ok:
            handles.append(plt.Line2D([], [], color=CROWD_PASS, lw=1.5,
                                      label=f"{n_ok} unit{'s' * (n_ok > 1)} not failing where judged"))
        handles += [plt.Line2D([], [], color=FAIL_RED, ls=st, lw=2, marker="o", ms=4.5, mec="white",
                               label=f"{lab} (over the limit)") for lab, st in bad_styles.items()]
    else:
        handles = [plt.Line2D([], [], color=colors[f], lw=2, marker="o", ms=5, mec="white", label=f"{f:g} MHz")
                   for f in freqs]
        if many:
            handles += [plt.Line2D([], [], color=INK2, ls=s, lw=1.6, label=lab) for lab, s in zip(labels, UNIT_STYLES)]
    src = "/".join(sorted({i["src"] for i in infos if i["src"]}))
    handles.append(plt.Line2D([], [], color=INK if crowd else RED, lw=1.6, ls=(0, (5, 3)),
                              label=f"Limit ({src})" if src else "Limit"))
    if any(i["targets"] for i in infos):
        handles.append(plt.Line2D([], [], color=INK2, lw=1, ls=":", label="Target power"))
    if any(i["above"] for i in infos):
        handles.append(Patch(color="#efefed", label=f"Above target + {rf_plot.POWER_TOL:g} dB (not judged)"))
    if any(i["rings"] for i in infos):
        handles.append(plt.Line2D([], [], ls="", marker="o", ms=8, mfc="none", mec=INK if crowd else RED,
                                  label="Over the limit"))
    fig.legend(handles=handles, loc="outside lower center", ncol=min(len(handles), 4 if ncol <= 2 else 6), fontsize=9)
    who = f"{len(labels)} units" if crowd else (" vs ".join(labels) if many else labels[0])
    name = "SEM worst margin" if sem else "EVM"
    fig.suptitle(f"{'BT' if kind == 'bt' else 'Wi-Fi'} {band} {name} · Overall (against measured power) · {who}",
                 fontsize=13, fontweight="bold")
    return fig


PA_ORDER = {"ePA": 0, "iPA": 1, "HIGH": 0, "MID": 1, "LOW": 2}
LEVEL_NAMES = {"bt": ("PA_mode", "ANT", "Rate", "Frequency(MHz)", "Backoff_dB"),
               "wifi": ("PA_mode", "Rate", "ANT", "Frequency(MHz)", "Gain_index"),
               "rx": ("Core_type", "ANT", "Rate", "Frequency(MHz)", "Power(dBm)")}
LIMIT_RED = "#dc3c3d"


def bands(files):
    """Bands present in [(label, tests)], 2G first."""
    return sorted({t.get("band") for _, tests in files for t in tests if t.get("band")})


def pivot_keys(items, inner_desc=False, pa_first=False):
    """Category keys (outer..inner) in tested order; items are (pv tuple of 4, inner value)."""
    seen, inner_vals = {}, {}
    for pv, v in items:
        seen.setdefault(pv, len(seen))
        inner_vals.setdefault(pv, set()).add(v)
    first_seen = {}
    for pv, n in seen.items():
        for d in range(1, 5):
            first_seen.setdefault(pv[:d], n)
    sort_key = lambda pv: tuple(((PA_ORDER.get(pv[0], 9) if pa_first else 0), first_seen[pv[:1]]) if d == 1
                                else first_seen[pv[:d]] for d in range(1, 5))
    keys = []
    for pv in sorted(seen, key=sort_key):
        keys += [pv + (v,) for v in sorted(inner_vals[pv], reverse=inner_desc)]
    return keys


def category_axis(bottom, keys, names, width, skip_outer=False):
    """Excel-style multi-level category axis under `bottom`: innermost labels on top, one row per level,
    separators running down to the row of the level that changes. skip_outer drops a constant outer level."""
    n = len(keys)
    tr = bottom.get_xaxis_transform()
    pt_per_cat = width * 72 * 0.9 / n
    depths = range(2 if skip_outer else 1, 5)
    rows_of = {d: 5 - d for d in depths}           # depth 4 (frequency) -> row 1 ... depth 1 -> row 4
    row_top = [-2, -20, -36, -52, -68]
    row_end = [-18, -34, -50, -66, -82]

    def label(x, row, text, size, **kw):
        bottom.annotate(text, (x, 0), xycoords=tr, xytext=(0, row_top[row]), textcoords="offset points",
                        ha="center", va="top", fontsize=size, color=INK if row else INK2,
                        annotation_clip=False, **kw)

    def sep(x, row):
        bottom.annotate("", (x, 0), xycoords=tr, xytext=(0, row_end[row]), textcoords="offset points",
                        arrowprops=dict(arrowstyle="-", color="#b8b8b8", lw=0.8, shrinkA=0, shrinkB=0),
                        annotation_clip=False)

    step = max(1, math.ceil(7.5 / pt_per_cat))
    spans = []
    for d in depths:
        start = 0
        for i in range(1, n + 1):
            if i == n or keys[i][:d] != keys[start][:d]:
                spans.append((d, start, i, keys[start][d - 1]))
                start = i
    last_row = max(rows_of.values())
    for d, s0, s1, text in spans:
        row = rows_of[d]
        if d == 4:
            ticks = list(range(s0, s1, step))
            if s1 - 1 not in ticks and (s1 - 1 - ticks[-1]) * pt_per_cat >= 7.5:
                ticks.append(s1 - 1)
            for i in ticks:
                label(i, 0, f"{keys[i][4]:g}", 6.5, rotation=90)
        room = (s1 - s0) * pt_per_cat
        size = 9 if row < last_row else 10
        while size > 6 and len(str(text)) * size * 0.6 > room:
            size -= 0.5
        if len(str(text)) * size * 0.6 <= room * 1.15:
            label((s0 + s1 - 1) / 2, row, str(text), size)
        sep(s0 - 0.5, row)
    for row in range(last_row + 1):
        sep(n - 0.5, row)
    shown = [names[d - 1] for d in depths]
    bottom.annotate(", ".join([names[4]] + list(reversed(shown))), (0.5, 0), xycoords="axes fraction",
                    xytext=(0, row_end[last_row] - 6), textcoords="offset points", ha="center", va="top",
                    color=INK2, fontsize=10)
    return [(d, s0) for d, s0, _, _ in spans if d <= (3 if skip_outer else 2) and s0]


METRICS = {
    "power": {"value": "power", "title": "Tx Power Sweep", "ylabel": "Power (dBm)", "delta": "Δ (dB)"},
    "evm": {"value": "evm", "title": "Tx EVM Sweep", "delta": "Δ"},
}


OUTLIER_DB = 3.0  # Tx power overview, from CROWD units: a unit this far from the median stands out


def sweep_figure(kind, files, fig=None, band=None, metric="power"):
    """Every Tx sweep end to end on one category axis, like the Excel pivot charts in the RF reports:
    BT    Backoff > Frequency > Rate > ANT > PA_mode
    Wi-Fi Gain_index > Frequency > ANT > Rate > PA_mode  (innermost first).
    files: [(label, tests)], one line per file (unit), matched on all five levels.
    band: '2G', '5G' or '6G' to keep only that band; None keeps all.
    metric: 'power' or 'evm' (EVM with its limit per rate as a dashed red step).
    """
    m = METRICS[metric]
    val = m["value"]
    use = lambda t: (t.get(val) is not None and t["sweep"] is not None
                     and (band is None or t.get("band") == band))
    order = lambda t: int(t["id"]) if str(t["id"]).isdigit() else 0
    items = [(t["pv"], t["sweep"]) for _, tests in files for t in sorted(tests, key=order) if use(t)]
    if not items:
        return None
    keys = pivot_keys(items, inner_desc=(kind == "wifi"), pa_first=True)
    index = {k: i for i, k in enumerate(keys)}
    n = len(keys)
    series, limit, at_target, at_target_by = [], [math.nan] * n, [], []
    sources, unit = set(), ""
    for label, tests in files:
        ys = [math.nan] * n
        nearest = {}  # block -> test whose power is nearest the target power
        for t in tests:
            k = t["pv"] + (t["sweep"],) if use(t) else None
            if k in index:
                ys[index[k]] = t[val]
                if metric == "evm" and t.get("evm_limit") is not None:
                    limit[index[k]] = t["evm_limit"]
                    sources.add(t.get("evm_source", ""))
                unit = t.get("evm_unit", "")
                if t.get("target") is not None and t["power"] is not None:
                    gap = abs(t["power"] - t["target"])
                    if gap < nearest.get(t["pv"], (math.inf, None))[0]:
                        nearest[t["pv"]] = (gap, index[k])
        series.append((label, ys))
        mine = [(i, ys[i]) for gap, i in nearest.values() if gap <= 1.5]
        at_target += mine
        at_target_by.append((label, mine))

    width = min(22.0, max(10.0, 4 + 0.055 * n))
    if fig is None:
        fig = plt.figure(figsize=(width, 8 if len(files) == 2 else 7), layout="constrained")
    fig.clear()
    ax, dax = fig.subplots(), None  # one panel: the units' lines read better without a Δ panel
    xs = range(n)
    crowd = len(files) >= CROWD
    if crowd:
        # Every unit green; red over it on the blocks where it stands out: power more than OUTLIER_DB from
        # the median of the units (a dead or weak chain), EVM over the limit at target power.
        if metric == "power":
            med = [statistics.median(v) if v else math.nan
                   for v in ([ys[i] for _, ys in series if not math.isnan(ys[i])] for i in range(n))]
            bad = {lab: {keys[i][:4] for i, y in enumerate(ys) if abs(y - med[i]) > OUTLIER_DB}
                   for lab, ys in series}
            why = f"more than {OUTLIER_DB:g} dB from the median of the units"
        else:
            over_at = {lab: [i for i, y in pts if not math.isnan(limit[i]) and y > limit[i]] for lab, pts in at_target_by}
            bad = {lab: {keys[i][:4] for i in v} for lab, v in over_at.items()}
            why = "over the limit at target power"
        styles = iter(UNIT_STYLES * 5)
        for label, ys in series:
            crowd_line(ax, xs, ys, False)
            if bad[label]:
                red = [y if keys[i][:4] in bad[label] else math.nan for i, y in enumerate(ys)]
                crowd_line(ax, xs, red, True, label=f"{label} ({why})", style=next(styles), markers=False)
        n_ok = sum(not v for v in bad.values())
        if n_ok:
            ax.plot([], [], color=CROWD_PASS, lw=1.5, label=f"{n_ok} unit{'s' * (n_ok > 1)} in line with the others"
                    if metric == "power" else f"{n_ok} unit{'s' * (n_ok > 1)} within the limit at target")
    for (label, ys), color in zip([] if crowd else series, SERIES):
        ax.plot(xs, ys, color=color, lw=2.25, label=label, solid_joinstyle="round")
    if metric == "evm":
        if any(not math.isnan(v) for v in limit):
            ax.plot(xs, limit, color=LIMIT_RED, lw=1.6, ls=(0, (5, 3)), drawstyle="steps-mid",
                    label="Limit (" + " / ".join(sorted(s for s in sources if s)) + ")")
        # The limit holds at the target power; at full power EVM rises from compression by design.
        if at_target:
            ax.scatter(*zip(*at_target), s=26 if not crowd else 14, color=INK, zorder=5, label="At target power")
            over = [(i, y) for i, y in at_target if not math.isnan(limit[i]) and y > limit[i]]
            if over:
                ax.scatter(*zip(*over), s=90, facecolors="none", edgecolors=INK if crowd else LIMIT_RED, lw=1.8, zorder=6,
                           label=f"Over limit at target ({len(over)})")
        else:
            ax.text(0.005, 0.98, "No target power in the file: the limit is for reference (it holds at "
                                 "the target power, not across the whole sweep)",
                    transform=ax.transAxes, ha="left", va="top", fontsize=8.5, color=INK2)
        data = [y for _, ys in series for y in ys if not math.isnan(y)]
        lo, hi = min(data), max(data)
        near = [v for v in limit if not math.isnan(v) and lo - 5 <= v <= hi + 5]
        lo, hi = min([lo] + near), max([hi] + near)
        pad = (hi - lo) * 0.06 or 1
        ax.set_ylim(lo - pad, hi + pad)
        ax.set_ylabel(f"EVM ({unit})" if unit else "EVM")
    else:
        ax.set_ylabel(m["ylabel"])
    ax.set_xlim(-0.5, n - 0.5)
    names = LEVEL_NAMES[kind]
    what = "BT" if kind == "bt" else "WiFi"
    fig.suptitle(f"{what} {band + ' ' if band else ''}{m['title']}", fontsize=14, fontweight="bold")
    fig.legend(*ax.get_legend_handles_labels(), loc="outside lower center", ncol=4, fontsize=10, frameon=False)

    bottom = dax or ax
    if dax is not None:
        (la, a), (lb, b) = series
        d = [y - x for x, y in zip(a, b)]
        good = [(abs(v), i) for i, v in enumerate(d) if not math.isnan(v)]
        dax.axhline(0, color=INK2, lw=0.8)
        dax.bar(xs, d, width=1.0, color=SERIES[2], linewidth=0)
        dax.set_ylabel(f"Δ ({unit or 'dB'})" if metric == "evm" else m["delta"])
        if good:
            mx, i = max(good)
            lim = max(1.0, math.ceil(mx * 1.15 * 2) / 2)
            dax.set_ylim(-lim, lim)
            where = " · ".join(str(v) for v in keys[i][:4]) + f" · {names[4]} {keys[i][4]:g}"
            dax.set_title(f"{lb} − {la}: max |Δ| {mx:.2f}  ({where}),  mean |Δ| "
                          f"{sum(v for v, _ in good) / len(good):.2f}", loc="left", fontsize=9.5,
                          fontweight="normal", color=INK2)
        ax.tick_params(labelbottom=False)
    for a in (ax, dax):
        if a is not None:
            a.set_xticks([])
            a.grid(False, axis="x")
    for d, s0 in category_axis(bottom, keys, names, width):
        for a in (ax, dax):
            if a is not None:
                a.axvline(s0 - 0.5, color="#cfcfcc" if d == 1 else GRID, lw=1.2 if d == 1 else 1, zorder=0)
    return fig


def rx_figure(files, fig=None, title="Rx PER Sweep", sweeps_only=True):
    """PER against Rx level for every block end to end, like the Rx charts of the RF report:
    Power > Frequency > Rate > ANT > Core_type (innermost first), one line per file (unit).
    The limit is drawn as in the report: PER 10 % from the sensitivity spec upwards, and a vertical
    line at the spec. Points over 10 % at or above spec get a red ring.
    files: [(label, blocks)] from rf_plot.load (kind 'rx').
    sweeps_only drops quick-check blocks that do not sweep the full range."""
    use = lambda b: b["sweep"] or not sweeps_only
    items = [(b["pv"], lvl) for _, blocks in files for b in blocks if use(b) for lvl in b["per"]]
    if not items:
        return None
    keys = pivot_keys(items)
    index = {k: i for i, k in enumerate(keys)}
    n = len(keys)
    spec = {}
    series = []
    for label, blocks in files:
        ys = [math.nan] * n
        for b in blocks:
            if not use(b):
                continue
            if b["spec"] is not None:
                spec.setdefault(b["pv"], b["spec"])
            for lvl, per in b["per"].items():
                ys[index[b["pv"] + (lvl,)]] = per
        series.append((label, ys))

    width = min(22.0, max(10.0, 4 + 0.055 * n))
    if fig is None:
        fig = plt.figure(figsize=(width, 7), layout="constrained")
    fig.clear()
    ax = fig.subplots()
    xs = range(n)
    crowd = len(files) >= CROWD
    if crowd:  # every unit green; red over it only on the blocks where a unit is over the PER limit
        bad = {label: {b["pv"] for b in blocks if use(b) and b["fails"]} for label, blocks in files}
        styles = iter(UNIT_STYLES * 5)
        for label, ys in series:
            crowd_line(ax, xs, ys, False)
            if bad[label]:
                red = [y if keys[i][:4] in bad[label] else math.nan for i, y in enumerate(ys)]
                crowd_line(ax, xs, red, True, label=f"{label} (over the PER limit)", style=next(styles),
                           markers=False)
        crowd_legend(ax, sum(not v for v in bad.values()))
    colors = SERIES[1:] if len(files) > 1 else SERIES
    for (label, ys), color in zip([] if crowd else series, colors):
        ax.plot(xs, ys, color=color, lw=2.25, label=label, solid_joinstyle="round")
    # Limit: for each block, a vertical at the spec level and PER_LIMIT from there to the strongest level.
    first_lim = True
    over = []
    for pv, sp in spec.items():
        idx = [i for i, k in enumerate(keys) if k[:4] == pv]
        at = [i for i in idx if keys[i][4] >= sp - 1e-9]
        if not at:
            continue
        i0 = at[0]
        ax.plot([i0, i0, idx[-1]], [100, rf_plot.PER_LIMIT, rf_plot.PER_LIMIT], color=INK if crowd else LIMIT_RED, lw=1.6,
                ls=(0, (5, 3)), label="Limit (PER 10 % at spec)" if first_lim else None)
        first_lim = False
        for _, ys in series:
            over += [(i, ys[i]) for i in at if not math.isnan(ys[i]) and ys[i] > rf_plot.PER_LIMIT]
    if over:
        ax.scatter(*zip(*over), s=60, facecolors="none", edgecolors=INK if crowd else LIMIT_RED, lw=1.6, zorder=5,
                   label=f"Over limit ({len(over)})")
    ax.set_xlim(-0.5, n - 0.5)
    ax.set_ylim(-3, 103)
    ax.set_ylabel("PER (%)")
    fig.suptitle(title, fontsize=14, fontweight="bold")  # legend at the bottom, under the category axis
    fig.legend(*ax.get_legend_handles_labels(), loc="outside lower center", ncol=4, fontsize=10, frameon=False)
    ax.set_xticks([])
    ax.grid(False, axis="x")
    skip = len({k[0] for k in keys}) == 1 and keys[0][0] == "-"  # BT main core: no Core_type level
    for d, s0 in category_axis(ax, keys, LEVEL_NAMES["rx"], width, skip_outer=skip):
        ax.axvline(s0 - 0.5, color="#cfcfcc" if d <= 1 else GRID, lw=1.2 if d <= 1 else 1, zorder=0)
    return fig


def rx_title(blocks):
    """'WiFi 2G Main Core Rx PER Sweep' style, from the sweeps in the file."""
    sw = [b for b in blocks if b["sweep"]] or blocks
    tech = "BT" if sw[0]["tech"] == "bt" else "WiFi"
    bs = "/".join(sorted({b["band"] for b in sw}))
    core = "Scan" if all(b["pv"][0] == "scan" for b in sw) else "Main"
    return f"{tech} {bs} {core} Core Rx PER Sweep"


def test_signature(section):
    """Files with the same signature are the same test on different units."""
    if section["kind"] == "rx":
        return "rx", frozenset(b["pv"] for b in section["blocks"] if b["sweep"])
    return section["kind"], frozenset(g["name"] for g in section["groups"])


def master_name(labels):
    """Folder name for one or several units: the file name, A_vs_B(_vs_C), or Compare_<n>units_<first>."""
    return slug("_vs_".join(labels) if len(labels) <= 3 else f"Compare_{len(labels)}units_{labels[0]}")


def slug(text):
    return re.sub(r"[^\w.]+", "_", text).strip("_")


FOLDERS = {"power": "Tx Power", "evm": "EVM", "acp": "ACP", "sem": "SEM", "rx": "Rx PER"}


def save_tree(sections, root, k="avg", dpi=150, progress=None, tick=None):
    """Save every chart of the loaded files under root, one master folder per test:
        <file name>/             one unit (A_vs_B/ when several units of the same test are loaded:
                                  every chart then compares them)
            BT Tx Power/          measured vs target power, one per antenna / power mode, + overview per band
            BT EVM/               DEVM vs power, one per antenna / power mode, + overview per band
            BT ACP/<packet>/      <freq>MHz_<antenna>_<PA>_<step>_<power>dBm.png, one per power step
            WiFi Tx Power/, WiFi EVM/
            WiFi SEM/<rate>/      <antenna>_<PA>_<step>_GI<gain index>_<power>dBm.png, one per gain index
            Rx PER/
    Returns the saved paths. progress(text) is called before each master folder, tick(n saved) after each file.
    Uses plain Figure objects (no pyplot), so it can run in a worker thread."""
    from matplotlib.figure import Figure
    saved = []

    def save(fig, path):
        if fig is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=dpi, facecolor="white")
        saved.append(path)
        if tick:
            tick(len(saved))

    def new(size=(12, 6.5)):
        return Figure(figsize=size, layout="constrained")

    by_test = {}
    for sec in sections:
        by_test.setdefault(test_signature(sec), []).append(sec)
    for (kind, _), secs in by_test.items():
        labels = [Path(s["file"]).stem for s in secs]
        master = Path(root) / master_name(labels)
        if progress:
            progress(master.name)
        if kind == "rx":
            files = [(lab, s["blocks"]) for lab, s in zip(labels, secs)]
            save(rx_figure(files, fig=new((13, 7.5)), title=rx_title(secs[0]["blocks"])),
                 master / FOLDERS["rx"] / f"{slug(master.name)}_RxPER_sweep.png")
            continue
        what = "BT" if kind == "bt" else "WiFi"
        folder = lambda key: master / f"{what} {FOLDERS[key]}"
        files = [(lab, [t for g in s["groups"] for t in g["tests"]]) for lab, s in zip(labels, secs)]
        groups = [tx_groups([s]) for s in secs]
        many = len(secs) > 1
        # Tx power: one chart per unit (measured vs target), and the overview of every unit per band.
        for key in groups[0]:
            for lab, g in zip(labels, groups):
                if g.get(key):
                    save(tx_power_figure(kind, f"{key[1]} · {lab}" if many else key[1], g[key], fig=new()),
                         folder("power") / (f"{slug(key[1])}" + (f"_{slug(lab)}" if many else "") + ".png"))
            # EVM against power, the units overlaid. BT: one chart per packet type (a folder each, like ACP):
            # 3DH5 (EDR 8DPSK) and 8DH5 (HDR) are different modulations; BR (1DH5) is GFSK and has no DEVM.
            if kind == "wifi" and groups[0][key][0].get("role") != "evm":
                continue  # mask-limited rate (MCS0...): its EVM says nothing, the SEM margin charts cover it
            for packet in sorted({t.get("packet") for t in groups[0][key]}) if kind == "bt" else [None]:
                units = [(lab, [t for t in g.get(key, []) if packet is None or t.get("packet") == packet])
                         for lab, g in zip(labels, groups)]
                name = f"{packet} · {key[1]}" if packet else key[1]
                save(evm_power_figure(kind, name, units, fig=new()),
                     folder("evm") / (slug(packet) if packet else "") / f"{slug(key[1])}.png")
        for band in bands(files):
            save(sweep_figure(kind, files, fig=new((14, 8)), band=band, metric="power"),
                 folder("power") / f"Overview_{band}.png")
            # Every EVM chart of the band in one figure (rate x antenna), against measured power.
            save(evm_overall_figure(kind, secs, labels, band, fig=new((12, 8))), folder("evm") / f"Overall_{band}.png")
            if kind == "wifi":  # mask-judged rates (MCS0...): worst SEM margin against power, the same grid
                save(evm_overall_figure(kind, secs, labels, band, fig=new((12, 8)), metric="sem", k=k),
                     folder("sem") / f"Overall_{band}.png")
        if kind == "bt":
            # ACP overview per band: every config at target power in one figure.
            for band in sorted({t["band"] for _, ts in files for t in ts}):
                save(acp_overall_figure(secs, labels, band, k), folder("acp") / f"Overall_{band}.png")
            # ACP: a folder per packet type, one chart per power step of each config.
            for g in secs[0]["groups"]:
                units = [(lab, next((h["tests"] for h in s["groups"] if h["name"] == g["name"]), []))
                         for lab, s in zip(labels, secs)]
                t0 = g["tests"][0]
                pa, ant, packet, freq = t0["pv"]
                steps, ylim = acp_steps(units), acp_ylim(units, k)
                for i, step in enumerate(steps, 1):
                    p = next(t["power"] for _, t in step if t is not None)
                    save(acp_power_figure(g["name"], step, k, fig=new((11, 6)), ylim=ylim, index=(i, len(steps))),
                         folder("acp") / slug(packet) / f"{freq}MHz_{slug(ant)}_{pa}_{i:02d}_{p:.1f}dBm.png")
        else:
            # Spectrum mask margin: a folder per rate, one chart per gain index, a line per frequency.
            keys = sorted({(t["tx"], t["pv"][0], t["pv"][1], t["pv"][2]) for _, ts in files for t in ts
                           if t.get("role") == "sem"})  # high-order rates are judged on EVM instead
            for tx, pa, rate, ant in keys:
                units = sem_units(secs, tx, pa)
                steps, ylim = sem_steps(units), sem_ylim(units, k)
                for i, (gi, step) in enumerate(steps, 1):
                    every = [t["power"] for _, ts in step for t in ts]
                    p = sum(every) / len(every)
                    save(sem_margin_figure(f"{tx} · {pa}", gi, step, k, fig=new(), ylim=ylim, index=(i, len(steps))),
                         folder("sem") / slug(rate) / f"{slug(ant)}_{pa}_{i:02d}_GI{gi:g}_{p:.1f}dBm.png")
    return saved


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Save every chart of RFDate exports, one folder per file.")
    ap.add_argument("files", nargs="*", type=Path, help=".xlsx or .csv (default: all beside this script)")
    ap.add_argument("-o", "--outdir", type=Path, default=here / "plots")
    ap.add_argument("--metric", choices=("avg", "max"), default="avg", help="max = worst packet")
    ap.add_argument("--dpi", type=int, default=150)
    ap.add_argument("--spec", choices=("iqfact", "file"), default="iqfact", help="BT ACP limits")
    args = ap.parse_args()
    matplotlib.use("Agg")
    files = args.files or sorted(p for p in here.iterdir()
                                 if p.suffix.lower() in (".xlsx", ".csv") and not p.name.startswith("~$"))
    missing = [str(p) for p in files if not p.is_file()]
    if missing:
        sys.exit("File not found: " + ", ".join(missing))
    print("Reading...")
    sections = rf_plot.load(files)
    rf_plot.use_acp_spec(sections, args.spec)
    saved = save_tree(sections, args.outdir, args.metric, args.dpi, progress=lambda m: print(f"  -> {m}"))
    if not saved:
        sys.exit("Nothing to plot.")
    print(f"Saved {len(saved)} PNG files in {args.outdir}")


if __name__ == "__main__":
    main()
