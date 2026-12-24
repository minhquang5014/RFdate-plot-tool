"""Make dummy RFDate units from a real (good) export, to try the plots on many pieces.

    python3 make_dummy.py good_unit_WIFI5GTx.xlsx -n 8 -o data_sample/dummy

writes, next to each other in <out>/<source name>/:
    P01_<source>.csv ... P08_<source>.csv   good units: the source with unit-to-unit noise
    F01_<source>.csv, F02_<source>.csv ...  failing units: noise plus a known fault (see FAULTS)

Every value changed is changed consistently (ACP in dBm and dBc and its margin, SEM power and margin,
PER per level), so the tool judges the dummy units the way it judges real ones. Dummy data only:
the file names start with P/F and the faults are listed in <out>/<source>/README.txt.
"""
import argparse
import csv
import random
from pathlib import Path

import rf_plot

# Faults per kind: (file tag, description, function(row, unit noise) -> None), applied to F01, F02...
# BT Tx --------------------------------------------------------------------------------------------


def bt_acp_spur(r, rng):
    """ePA, Core1: adjacent channel power +12 dB at |offset| >= 2 MHz (a PA running non-linear)."""
    if r.get("cfg-carrier_01-high_power") == "1" and r.get("meas-antenna", "").endswith("Core1"):
        x = rf_plot.num(r.get(rf_plot.BT_KEY))
        if x is not None and abs(x) >= 2:
            shift(r, 12, ("acp_avg-dBm", "acp_avg-dBc", "acp_max-dBm", "acp_max-dBc"),
                  ("acp_avg_margin-dB", "acp_max_margin-dB"))


def bt_devm(r, rng):
    """Core0: DEVM x5 (a bad LO / IQ imbalance)."""
    if r.get("meas-antenna", "").endswith("Core0"):
        scale(r, 5, [c for c in r if c.startswith(("evm_aver", "evm_peak", "max_evm_peak", "evm_99pct"))])


# Wi-Fi Tx -----------------------------------------------------------------------------------------


def wifi_evm(r, rng):
    """Core1: EVM +9 dB on every rate (a bad IQ calibration)."""
    if r.get("meas-antenna", "").endswith("Core1"):
        shift(r, 9, ("evm_min-dB", "evm_aver-dB", "evm_max-dB"))


def wifi_sem(r, rng):
    """Core0: spectrum emission +12 dB nearest the mask (margin -12 dB)."""
    if r.get("meas-antenna", "").endswith("Core0"):
        shift(r, 12, ("sem_power_avg-dBm", "sem_power_max-dBm"), ("sem_margin_avg-dB", "sem_margin_min-dB"))


def wifi_dead_core(r, rng):
    """Core1: output power -25 dB (a dead PA / open antenna path)."""
    if r.get("meas-antenna", "").endswith("Core1"):
        shift(r, -25, [c for c in r if c.startswith("power_") and c.endswith("-dBm")])


# Rx -----------------------------------------------------------------------------------------------
# Rx faults act on a whole PER curve (one block), not on a row: see make_rx.


FAULTS = {
    "bt": [("ACP", bt_acp_spur.__doc__, bt_acp_spur), ("DEVM", bt_devm.__doc__, bt_devm)],
    "wifi": [("EVM", wifi_evm.__doc__, wifi_evm), ("SEM", wifi_sem.__doc__, wifi_sem),
             ("DEADCORE", wifi_dead_core.__doc__, wifi_dead_core)],
    "rx": [("SENS", "First antenna of the main sweep: sensitivity 5 dB worse on every rate and frequency.", None),
           ("FLOOR", "Every antenna, the first rate at the first frequency: PER stuck at 15 % (an "
                     "interferer / spur on that channel).", None)],
}


def shift(r, d, cols, margins=()):
    for c in cols:
        v = rf_plot.num(r.get(c))
        if v is not None:
            r[c] = f"{v + d:.3f}"
    for c in margins:
        v = rf_plot.num(r.get(c))
        if v is not None:
            r[c] = f"{v - d:.3f}"


def scale(r, k, cols):
    for c in cols:
        v = rf_plot.num(r.get(c))
        if v is not None:
            r[c] = f"{v * k:.4f}"


def tx_noise(kind, rows, rng):
    """Unit-to-unit spread, one draw per test and antenna (a curve moves as a whole)."""
    draws = {}
    for r in rows:
        key = (r.get(rf_plot.TEST_ID), r.get("meas-antenna"))
        if key not in draws:
            draws[key] = (rng.gauss(0, 0.3), rng.gauss(0, 0.8), rng.gauss(0, 0.6))
        p, a, e = draws[key]
        shift(r, p, [c for c in r if c.startswith("power_") and c.endswith("-dBm")])
        if kind == "bt":
            # ACP follows the carrier power, plus its own spread: dBm moves by p + a, dBc by a.
            shift(r, p + a, ("acp_avg-dBm", "acp_max-dBm"), ("acp_avg_margin-dB", "acp_max_margin-dB"))
            shift(r, a, ("acp_avg-dBc", "acp_max-dBc"))
            scale(r, 10 ** (e / 20), [c for c in r if c.startswith(("evm_aver", "evm_peak", "max_evm_peak"))])
        else:
            shift(r, p + a, ("sem_power_avg-dBm", "sem_power_max-dBm"), ("sem_margin_avg-dB", "sem_margin_min-dB"))
            shift(r, e, ("evm_min-dB", "evm_aver-dB", "evm_max-dB"))


def rx_block(r):
    """The PER curve a row belongs to, the way rf_plot.build_rx groups them."""
    g = lambda k: r.get(rf_plot.CFG + k, "")
    std = g("standard")
    rate = rf_plot.phy_rate(std, g("bandwidth-MHz"), g("mcs"), g("rate-Mbps")) if std else g("packet_type")
    return (g("core_type") or "-", r.get("meas-antenna") or "", rate, g("frequency-MHz"))


def make_rx(rows, rng, fault):
    """Move each PER curve along the level axis: PER(L) <- source PER(L - d). d is the unit's spread
    (+-1 dB), plus 5 dB on the first antenna for SENS; FLOOR holds one curve at >= 15 %."""
    curves = {}
    for r in rows:
        lvl, per = rf_plot.num(r.get(rf_plot.RX_KEY)), rf_plot.num(r.get(rf_plot.PER_KEY))
        if lvl is not None and per is not None:
            curves.setdefault(rx_block(r), {})[lvl] = per
    # Faults go on the main sweep only, not on a quick check of another band (fewer levels, not judged).
    sizes = [len(c) for c in curves.values()]
    usual = max(set(sizes), key=sizes.count) if sizes else 0
    blocks = sorted(b for b in curves if len(curves[b]) == usual)
    ants = sorted({b[1] for b in blocks})
    first = blocks[0] if blocks else None
    moves = {b: rng.gauss(0, 0.5) + (5 if fault == "SENS" and b in blocks and b[1] == ants[0] else 0)
             for b in curves}
    for r in rows:
        lvl = rf_plot.num(r.get(rf_plot.RX_KEY))
        b = rx_block(r)
        if lvl is None or b not in curves or rf_plot.num(r.get(rf_plot.PER_KEY)) is None:
            continue
        levels = sorted(curves[b])
        src = lvl - moves[b]
        if src < levels[0] - 0.5:
            per = 100.0  # below the lowest level swept: nothing received
        else:
            per = curves[b][min(levels, key=lambda v: abs(v - src))]
        if fault == "FLOOR" and b in blocks and b[2:] == first[2:]:
            per = max(per, 15.0)
        r[rf_plot.PER_KEY] = f"{per:.3f}"
        for c in ("rssi_min-dBm", "rssi_avg-dBm", "rssi_max-dBm"):
            v = rf_plot.num(r.get(c))
            if v is not None:
                r[c] = f"{v + rng.gauss(0, 0.5):.2f}"


def read_rows(path):
    sheets = rf_plot.xlsx_sheets if path.suffix.lower() == ".xlsx" else rf_plot.csv_sheets
    for rows in sheets(path):
        header = next(iter(rows), None) or []
        if rf_plot.TEST_ID in header:
            return header, [dict(zip(header, row)) for row in rows]
    raise SystemExit(f"{path.name}: not an RFDate export")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", type=Path, help="good RFDate exports (xlsx/csv)")
    ap.add_argument("-n", type=int, default=8, help="good dummy units per file (default 8)")
    ap.add_argument("-o", "--out", type=Path, default=Path("data_sample/dummy"))
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    for src in args.files:
        kind, _ = rf_plot.read_tests(src)
        header, base = read_rows(src)
        out = args.out / src.stem
        out.mkdir(parents=True, exist_ok=True)
        rng = random.Random(f"{args.seed}{src.stem}")
        units = [(f"P{i:02d}", None) for i in range(1, args.n + 1)]
        units += [(f"F{i:02d}", f) for i, f in enumerate(FAULTS[kind], 1)]
        notes = [f"Dummy units made from {src.name} by make_dummy.py (seed {args.seed}). Not real data.", ""]
        for tag, fault in units:
            rows = [dict(r) for r in base]
            if kind == "rx":
                make_rx(rows, rng, fault and fault[0])
            else:
                tx_noise(kind, rows, rng)
                for r in rows:
                    if fault:
                        fault[2](r, rng)
            path = out / f"{tag}_{src.stem}.csv"
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerows([r.get(c, "") for c in header] for r in rows)
            notes.append(f"{path.name}: " + (f"FAULT {fault[0]}: {' '.join(fault[1].split())}" if fault
                                             else "good (unit-to-unit noise only)"))
        (out / "README.txt").write_text("\n".join(notes) + "\n")
        print(f"{src.name}: {len(units)} dummy units in {out}")


if __name__ == "__main__":
    main()
