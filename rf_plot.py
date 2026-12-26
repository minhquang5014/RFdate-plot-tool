#!/usr/bin/env python3
"""Read RFDate exports (.xlsx or .csv): Bluetooth ACP and Wi-Fi spectrum mask (SEM) from Tx runs,
Tx power and EVM, and PER sweeps from Rx runs, and recover their limits. Standard library only. Used by rf_plot_mpl.py, which draws the plots.
"""
import csv
import re
import statistics
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
CFG = "cfg-carrier_01-"
TEST_ID = "auto-testconfig_id"
BT_KEY = "meas-offset_frequency-MHz"
WIFI_KEY = "meas-sem_area"
RX_KEY = "meas-rx_power_level-dBm"
PER_KEY = "per-%"

# Rx: a 31-point sweep runs from spec + 15 dB to spec - 15 dB, so the sensitivity spec is the middle
# of the levels swept. Checked against the IQfact log (START_POWER_LEVEL_DBM, PER <= 10 %) and the
# Limit series of the Excel report for every rate.
PER_LIMIT = 10.0

# BT ACP limits per packet type from the IQfact log (BT_TX_MULTI_VERIFICATION, ePA steps):
# {|offset MHz|: ("dBm" absolute | "dBc" relative to the in-band power, level)}. Offsets past the last
# one listed take the last level; offsets below the first listed have no limit.
BT_ACP_SPEC = {
    "1DH5": {2: ("dBm", -20), 3: ("dBm", -40)},                    # BR
    "3DH5": {1: ("dBc", -26), 2: ("dBm", -20), 3: ("dBm", -40)},   # EDR
    "8DH5": {3: ("dBc", -7), 4: ("dBm", -21), 5: ("dBm", -25), 8: ("dBm", -35)},  # HDR
    "4DH5": {4: ("dBm", -21), 5: ("dBm", -25), 8: ("dBm", -35)},   # HDR, no +-3 MHz limit in the log
}
BT_ACP_SPEC["2DH5"] = BT_ACP_SPEC["3DH5"]
# Spec holds at the target power; IQfact accepts the power within +-1.5 dB of it. Tests swept higher
# than target + POWER_TOL are shown but not judged.
POWER_TOL = 1.5

# Wi-Fi exports carry no target power, so the targets come from this table (band, rate as HT20-MCS7,
# PA mode or blank for any, target_dBm). IQfact judges Wi-Fi like BT (TX_MULTI_VERIFICATION: power within
# TARGET_POWER_DBM +-1.5 dB, mask margin >= 0, EVM limit), so the mask / EVM is judged up to
# target + POWER_TOL. A rate without a target is not judged: the sweep runs far past any real power.
# Targets the IQfact log gives (1DT.txt), used when the table has no value for the rate:
WIFI_TARGETS_IQFACT = {
    # From the IQfact PASS log (steps 116-131, every Wi-Fi Tx item run); an older log skipped most of them.
    # (band, RFDate rate, PA mode = EPA_MODE 0/1/2): target dBm per chain. HT MCS8-15 = MCS0-7 x 2 streams.
    ("2G", "HT20-MCS7", "HIGH"): 19.0,    # step 116, 2412 HT MCS15
    ("2G", "HT20-MCS0", "HIGH"): 21.0,    # step 117, 2472 HT MCS8
    ("5G", "VHT20-MCS0", "HIGH"): 20.0,   # step 118, 5180 VHT MCS0
    ("2G", "EHT20-MCS9", "MID"): 17.0,    # step 120, 2472 EHT20 MCS9
    ("5G", "EHT80-MCS11", "MID"): 14.0,   # step 121, 5775 EHT80 MCS11
    ("5G", "HE160-MCS11", "MID"): 14.0,   # step 122, 5570 HE160 MCS11
    ("5G", "HE160-MCS0", "HIGH"): 20.0,   # step 124, 5250 HE160 MCS0
    ("6G", "EHT20-MCS0", "HIGH"): 19.0,   # step 125, 6775 EHT20 MCS0
    ("6G", "HE160-MCS7", "HIGH"): 16.5,   # step 126, 6985 HE160 MCS7
    ("6G", "EHT80-MCS11", "MID"): 13.0,   # step 128, 5985 EHT80 MCS11
    ("6G", "HE160-MCS11", "MID"): 12.5,   # step 129, 6985 HE160 MCS11
    ("5G", "HE160-MCS11", "LOW"): -10.0,  # step 131, 5570 HE160 MCS11, EPA_MODE_2 (low-power mode)
}
# Which spec limits each Wi-Fi rate: low orders (BPSK/QPSK, run at the highest power) are judged and plotted
# on the spectrum mask, higher orders (16-QAM and up) on EVM. MCS <= WIFI_MASK_MAX_MCS (per stream) -> mask.
WIFI_MASK_MAX_MCS = 2
WIFI_MASK_MAX_RATE = 12  # legacy 11a/b/g, Mbps


def wifi_role(std, mcs, rate):
    """'sem' or 'evm': the spec that limits this Wi-Fi rate."""
    m = num(mcs)
    if m is None:
        r = num(re.sub(r"[^\d.]", "", rate or ""))
        return "sem" if std == "b" or r is None or r <= WIFI_MASK_MAX_RATE else "evm"
    m = int(m) % 8 if std == "n" else int(m)
    return "sem" if m <= WIFI_MASK_MAX_MCS else "evm"


def app_dir():
    """Folder of this script; in the packaged app, the folder holding RFdate Plot.app (where
    wifi_targets.csv and the reference data are kept beside it)."""
    if getattr(sys, "frozen", False):  # .../RFdate Plot.app/Contents/MacOS/RFdate Plot
        exe = Path(sys.executable).resolve()
        return exe.parents[3] if exe.parents[2].suffix == ".app" else exe.parent
    return Path(__file__).resolve().parent


def _targets_path():
    """wifi_targets.csv beside the script, or beside the app once packaged."""
    return app_dir() / "wifi_targets.csv"


WIFI_TARGETS = _targets_path()
WIFI_TARGET_COLS = ["band", "rate", "pa_mode", "target_dBm"]


def wifi_margin(t, k="avg"):
    """Margin on the spec that limits the rate: EVM limit - EVM, or the worst mask margin."""
    if t.get("role") == "evm":
        e, lim = t.get("evm"), t.get("evm_limit")
        return None if e is None or lim is None else lim - e
    g = [v for v in t["m"][k]["margin"] if v is not None]
    return min(g) if g else None


def read_wifi_targets(path=WIFI_TARGETS):
    """{(band, rate, pa_mode or ""): target dBm or None}, in file order."""
    if not Path(path).is_file():
        return {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return {(r["band"].strip(), r["rate"].strip(), (r.get("pa_mode") or "").strip()): num(r.get("target_dBm") or "")
                for r in csv.DictReader(fh) if r.get("band") and r.get("rate")}


def write_wifi_targets(table, path=WIFI_TARGETS):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(WIFI_TARGET_COLS)
        for (band, rate, pa), v in table.items():
            w.writerow([band, rate, pa, "" if v is None else f"{v:g}"])


def apply_wifi_targets(sections, path=WIFI_TARGETS):
    """Set target and judged on every Wi-Fi test from the table; add a blank row for any rate it lacks."""
    table = read_wifi_targets(path)
    grew = False
    for key, v in WIFI_TARGETS_IQFACT.items():
        if table.get(key) is None:
            table[key], grew = v, True
    for sec in sections:
        if sec["kind"] != "wifi":
            continue
        for g in sec["groups"]:
            for t in g["tests"]:
                key = (t["band"], t["pv"][1], t["pv"][0])
                if key not in table and key[:2] + ("",) not in table:
                    table[key], grew = None, True
                tgt = table.get(key)
                if tgt is None:
                    tgt = table.get(key[:2] + ("",))
                t["target"] = tgt
                t["judged"] = tgt is not None and t["power"] is not None and t["power"] <= tgt + POWER_TOL
                t.pop("fails_everywhere", None)
            # No target, but over the limit at every power, the lowest included: it fails whatever the target.
            ts = [t for t in g["tests"] if t["target"] is None and t["power"] is not None]
            margins = [wifi_margin(t) for t in ts]
            if ts and None not in margins and all(m < 0 for m in margins):
                for t in ts:
                    t["judged"] = t["fails_everywhere"] = True
    if grew:
        try:
            write_wifi_targets(dict(sorted(table.items())), path)
        except OSError:  # read-only folder (an app still quarantined runs from a random read-only copy)
            pass


def bt_acp_rule(packet, offset):
    """(unit, level) of the IQfact ACP limit at |offset| MHz, or None when not specified."""
    rules = BT_ACP_SPEC.get(packet)
    if not rules or offset is None:
        return None
    o = abs(offset)
    keys = [k for k in sorted(rules) if k <= o + 1e-9]
    return rules[keys[-1]] if keys else None


def use_acp_spec(sections, which="iqfact"):
    """Point every BT test's limit and margin at the IQfact spec ('iqfact') or the RFDate file ('file')."""
    for sec in sections:
        if sec["kind"] != "bt":
            continue
        for g in sec["groups"]:
            for t in g["tests"]:
                for m in t["m"].values():
                    m["limit"], m["margin"] = m[f"limit_{which}"], m[f"margin_{which}"]


# Tx frequency offset limits, from the IQfact log (WM2305).
# BT: BR FREQ_OFFSET_HEADER and EDR/HDR OMEGA_I, +/- kHz: 75 in 2.4 GHz, 150 in 5/6 GHz.
BT_FO_LIMIT = {"2G": 75.0, "5G": 150.0, "6G": 150.0}
# Wi-Fi FREQ_ERROR_AVG_ALL (ppm), every band: the factory window around the CFO calibration.
WIFI_FO_LIMIT = (-10.0, -2.0)

# Tx EVM limits.
# BT EDR/HDR, DEVM RMS (%), from the IQfact log: 4 % in 2.4 GHz, 8 % in 5/6 GHz; peak 18 %.
BT_EVM_LIMIT = {"2G": 4.0, "5G": 8.0, "6G": 8.0}
# Wi-Fi (dB) by MCS of one stream, IEEE 802.11n/ac/ax/be transmit constellation error.
WIFI_EVM_IEEE = {0: -5, 1: -10, 2: -13, 3: -16, 4: -19, 5: -22, 6: -25, 7: -27, 8: -30, 9: -32,
                 10: -35, 11: -35, 12: -38, 13: -38}
# Stricter customer limits found in the IQfact log, (PHY, MCS of one stream): dB.
WIFI_EVM_SPEC = {("HT", 7): -29.0, ("HE", 7): -29.0, ("HE", 11): -36.0, ("EHT", 9): -33.0, ("EHT", 11): -36.0,
                 # MCS0 (judged on the mask, EVM shown for reference): -6 dB in the IQfact log
                 ("HT", 0): -6.0, ("VHT", 0): -6.0, ("HE", 0): -6.0, ("EHT", 0): -6.0}

# Mask levels (dBr) at the four SEM area edges. The edge frequencies come from the file.
MASK_DBR = (0, -20, -28, -40)
# RFDate applies an absolute floor to the worst-packet limits only, not to the averaged ones.
# -63 dBm is -53 dBm/MHz expressed in 100 kHz.
MASK_FLOOR = {"avg": float("-inf"), "max": -63.0}
MASK_TOLERANCE = 0.5  # dB: do not draw the mask if the file's own limits disagree by more


# ---------- reading ----------

def column_index(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref)[0]:
        n = n * 26 + ord(ch) - 64
    return n - 1


def xlsx_sheets(path):
    """Yield each worksheet as an iterator of rows (lists of strings)."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(NS + "t")) for si in root]

        def rows(name):
            with z.open(name) as fh:
                for _, el in ET.iterparse(fh):
                    if el.tag != NS + "row":
                        continue
                    row = []
                    for c in el:
                        i = column_index(c.get("r")) if c.get("r") else len(row)
                        row.extend([""] * (i + 1 - len(row)))
                        v = c.find(NS + "v")
                        if v is None:
                            row[i] = "".join(t.text or "" for t in c.iter(NS + "t"))
                        elif c.get("t") == "s":
                            row[i] = shared[int(v.text)]
                        else:
                            row[i] = v.text or ""
                    el.clear()
                    yield row

        for name in names:
            if re.fullmatch(r"xl/worksheets/[^/]+\.xml", name):
                yield rows(name)


def csv_sheets(path):
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        yield csv.reader(fh)


def read_tests(path):
    """Return (kind, {test id: [row dict, ...]}) or (None, None) if not an RFDate export."""
    sheets = xlsx_sheets if path.suffix.lower() == ".xlsx" else csv_sheets
    for rows in sheets(path):
        header = next(iter(rows), None) or []
        kind = ("bt" if BT_KEY in header else "wifi" if WIFI_KEY in header
                else "rx" if RX_KEY in header and PER_KEY in header else None)
        if not kind or TEST_ID not in header:
            continue
        tests = {}
        for row in rows:
            d = dict(zip(header, row))
            if d.get(TEST_ID):
                tests.setdefault(d[TEST_ID], []).append(d)
        return kind, tests
    return None, None


def num(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def first(rows, key):
    return next((r[key] for r in rows if r.get(key)), "")


def target_power(rows):
    """Target power of a test, from any column named like target_power, if the file has one."""
    for r in rows:
        for k, v in r.items():
            if "target_power" in k.lower() and num(v) is not None:
                return num(v)
    return None


def khz(text):
    v = num(text)
    return None if v is None else round(v / 1e3, 3)


def ppm(hz, mhz):
    v, f = num(hz), num(mhz)
    return None if v is None or not f else round(v / f, 3)


def add(a, b, digits=2):
    return None if a is None or b is None else round(a + b, digits)


def wifi_evm_limit(std, mcs):
    """{'evm_limit': dB, 'evm_source': 'IQfact' or 'IEEE'}; the limit is None for 11a/b/g."""
    m = num(mcs)
    if std not in PHY or m is None:
        return {"evm_limit": None, "evm_source": ""}
    m = int(m) % 8 if std == "n" else int(m)  # HT MCS8-15 are MCS0-7 on two streams
    spec = WIFI_EVM_SPEC.get((PHY[std], m))
    return {"evm_limit": spec if spec is not None else WIFI_EVM_IEEE.get(m),
            "evm_source": "IQfact" if spec is not None else "IEEE"}


# ---------- Bluetooth ----------

def band_of(band, freq):
    """'2G', '5G' or '6G', from the band column or else the frequency."""
    b = num(band)
    if b is None:
        f = num(freq) or 0
        b = 2.4 if f < 3000 else 5 if f < 5925 else 6
    return "2G" if b < 3 else f"{b:g}G"


PHY = {"n": "HT", "ac": "VHT", "ax": "HE", "be": "EHT"}


def phy_rate(std, bw, mcs, rate):
    """HT20-MCS7 style, as in the Excel reports; 11a/b/g keep their data rate."""
    if std in PHY and mcs:
        return f"{PHY[std]}{bw}-MCS{mcs}"
    return f"11{std} {rate}"


def build_bt(tests):
    out = []
    for tid, rows in tests.items():
        pts = sorted((r for r in rows if num(r.get(BT_KEY)) is not None),
                     key=lambda r: num(r[BT_KEY]))
        if not pts:
            continue
        cfg = lambda k: first(rows, CFG + k)
        hp = "high power" if cfg("high_power") == "1" else "normal power"
        t = {
            "id": tid, "sweep": num(cfg("backoff-dB")), "power": num(first(rows, "power_aver-dBm")),
            "group": f"{cfg('protocol')} {cfg('packet_type')} · {cfg('frequency-MHz')} MHz · "
                     f"{first(rows, 'meas-antenna')} · {hp}",
            "protocol": cfg("protocol"), "m": {},
            # For the Tx power view: one figure per antenna and power mode, one line per frequency.
            "freq": num(cfg("frequency-MHz")), "target": target_power(rows),
            "tx": f"{first(rows, 'meas-antenna')} · {hp}", "line": f"{cfg('protocol')} {cfg('packet_type')}",
            # For the sweep overview: PA mode > antenna > frequency and packet > backoff.
            "top": "ePA" if cfg("high_power") == "1" else "iPA", "ant": first(rows, "meas-antenna"),
            "block": f"{cfg('frequency-MHz')}\n{cfg('packet_type')}",
            # Excel-style pivot (outer to inner, backoff innermost): PA mode > ANT > rate > frequency.
            "band": band_of(cfg("band"), cfg("frequency-MHz")),
            # DEVM, EDR and HDR only (BR is GFSK and has none).
            "evm": num(first(rows, "evm_aver_aver-%")), "evm_pk": num(first(rows, "evm_peak_aver-%")),
            "evm_unit": "%", "evm_limit": BT_EVM_LIMIT.get(band_of(cfg("band"), cfg("frequency-MHz"))),
            "evm_source": "IQfact", "packet": cfg("packet_type"),
            # Frequency offset (kHz), as IQfact judges it: BR its initial offset, EDR/HDR omega i.
            "fo": khz(first(rows, "initial_frequency_offset_aver-Hz" if cfg("protocol") == "BR" else "omega_i_aver-Hz")),
            "fo_limit": (-BT_FO_LIMIT.get(band_of(cfg("band"), cfg("frequency-MHz")), 150.0),
                         BT_FO_LIMIT.get(band_of(cfg("band"), cfg("frequency-MHz")), 150.0)),
            "pv": ("ePA" if cfg("high_power") == "1" else "iPA", first(rows, "meas-antenna"),
                   cfg("packet_type"), cfg("frequency-MHz")),
        }
        for k in ("avg", "max"):
            t["m"][k] = {
                "x": [num(r[BT_KEY]) for r in pts],
                "y": [num(r.get(f"acp_{k}-dBm")) for r in pts],
                "margin": [num(r.get(f"acp_{k}_margin-dB")) for r in pts],
                "dbc": [num(r.get(f"acp_{k}-dBc")) for r in pts],
            }
        out.append(t)
    add_bt_limits(out)
    return out


def add_bt_limits(tests):
    """Two sets of limits per point: the RFDate file's own (level + margin, constant in dBm or in dBc
    per protocol/offset), and the IQfact spec per packet type. Starts on the IQfact one."""
    seen = {}
    for t in tests:
        for k, m in t["m"].items():
            for x, y, c, g in zip(m["x"], m["y"], m["dbc"], m["margin"]):
                if None not in (y, c, g):
                    seen.setdefault((t["protocol"], k, x), []).append((y + g, c + g))
    rule = {}
    for key, pairs in seen.items():
        dbm, dbc = zip(*pairs)
        absolute = max(dbm) - min(dbm) <= max(dbc) - min(dbc) + 0.5
        rule[key] = ("dBm" if absolute else "dBc",
                     round(statistics.median(dbm if absolute else dbc)))
    for t in tests:
        for k, m in t["m"].items():
            m["limit"] = []
            for x, y, c, g in zip(m["x"], m["y"], m["dbc"], m["margin"]):
                if None in (y, c, g):
                    m["limit"].append(None)
                    continue
                unit, level = rule[(t["protocol"], k, x)]
                m["limit"].append(level if unit == "dBm" else round(level + y - c, 2))
            m["limit_file"], m["margin_file"] = m["limit"], m["margin"]
            m["limit_iqfact"], m["margin_iqfact"] = [], []
            for x, y, c in zip(m["x"], m["y"], m["dbc"]):
                r = bt_acp_rule(t.get("packet"), x)
                if r is None or y is None or (r[0] == "dBc" and c is None):
                    m["limit_iqfact"].append(None)
                    m["margin_iqfact"].append(None)
                    continue
                lim = r[1] if r[0] == "dBm" else round(r[1] + y - c, 2)
                m["limit_iqfact"].append(lim)
                m["margin_iqfact"].append(round(lim - y, 2))
            m["limit"], m["margin"] = m["limit_iqfact"], m["margin_iqfact"]
        # Judged only up to target + POWER_TOL: the backoff sweep goes past the target on purpose.
        tgt, pw = t.get("target"), t.get("power")
        t["judged"] = tgt is None or pw is None or pw <= tgt + POWER_TOL


# ---------- Wi-Fi ----------

def area_edges(text):
    a, b = re.findall(r"[-+]?\d+(?:\.\d+)?", text.replace("MHz", ""))[:2]
    return float(a), float(b)


def mask_level(f, edges):
    f = abs(f)
    if f <= edges[0]:
        return float(MASK_DBR[0])
    for i in range(1, len(MASK_DBR)):
        if f <= edges[i]:
            part = (f - edges[i - 1]) / (edges[i] - edges[i - 1])
            return MASK_DBR[i - 1] + part * (MASK_DBR[i] - MASK_DBR[i - 1])
    return float(MASK_DBR[-1])


def build_wifi(tests):
    out, fit = [], []
    for tid, rows in tests.items():
        pts = [r for r in rows if r.get(WIFI_KEY)]
        if not pts:
            continue
        cfg = lambda k: first(rows, CFG + k)
        rate = f"MCS{cfg('mcs')}" if cfg("mcs") else f"{cfg('rate-Mbps')} Mbps"
        t = {
            "id": tid, "sweep": num(cfg("analog_gain_index")),
            "power": num(first(rows, "power_aver-dBm")),
            "group": f"11{cfg('standard')} {rate} · {cfg('bandwidth-MHz')} MHz BW · "
                     f"{cfg('frequency-MHz')} MHz · {first(rows, 'meas-antenna')}",
            "m": {},
            "freq": num(cfg("frequency-MHz")), "target": target_power(rows),
            "tx": f"11{cfg('standard')} {rate} · {cfg('bandwidth-MHz')} MHz BW · {first(rows, 'meas-antenna')}",
            "line": "",
            "top": f"11{cfg('standard')} {rate}", "ant": first(rows, "meas-antenna"),
            "block": cfg("frequency-MHz"),
            # Excel-style pivot (outer to inner, gain index innermost): PA mode > rate > ANT > frequency.
            "band": band_of(cfg("band"), cfg("frequency-MHz")),
            "evm": num(first(rows, "evm_aver-dB")), "evm_pk": num(first(rows, "evm_max-dB")), "evm_unit": "dB",
            **wifi_evm_limit(cfg("standard"), cfg("mcs")),
            "role": wifi_role(cfg("standard"), cfg("mcs"), rate),
            # Frequency error in ppm (Hz / MHz), as IQfact FREQ_ERROR_AVG_ALL.
            "fo": ppm(first(rows, "frequency_error_aver-Hz"), cfg("frequency-MHz")), "fo_limit": WIFI_FO_LIMIT,
            "pv": (cfg("fem_pa_mode") or "-", phy_rate(cfg("standard"), cfg("bandwidth-MHz"), cfg("mcs"), rate),
                   first(rows, "meas-antenna"), cfg("frequency-MHz")),
        }
        edges = sorted({abs(e) for r in pts for e in area_edges(r[WIFI_KEY])})
        for k, (fk, pk, mk) in {
            "avg": ("sem_margin_freq_avg-MHz", "sem_power_avg-dBm", "sem_margin_avg-dB"),
            "max": ("sem_margin_freq_min-MHz", "sem_power_max-dBm", "sem_margin_min-dB"),
        }.items():
            got = sorted((num(r.get(fk)), num(r.get(pk)), num(r.get(mk)), r[WIFI_KEY])
                         for r in pts
                         if None not in (num(r.get(fk)), num(r.get(pk)), num(r.get(mk))))
            m = {"x": [g[0] for g in got], "y": [g[1] for g in got],
                 "margin": [g[2] for g in got], "area": [g[3] for g in got],
                 "limit": [add(g[1], g[2]) for g in got], "ref": None, "mask": None}
            floor = MASK_FLOOR[k]
            # Points on the absolute floor say nothing about the 0 dBr reference.
            refs = [lim - mask_level(x, edges) for x, lim in zip(m["x"], m["limit"])
                    if lim > floor + 0.05]
            if len(edges) == 5 and refs:
                ref = statistics.median(refs)
                err = max(abs(max(ref + mask_level(x, edges), floor) - lim)
                          for x, lim in zip(m["x"], m["limit"]))
                fit.append(err)
                if err <= MASK_TOLERANCE:
                    m["ref"], m["mask"] = round(ref, 2), mask_line(ref, edges, floor)
            t["m"][k] = m
        out.append(t)
    return out, fit


def mask_line(ref, edges, floor):
    xs = set(edges)
    for a, b in zip(edges, edges[1:]):   # extra points so the floor clips cleanly
        xs.update(a + (b - a) * i / 40 for i in range(41))
    right = [(round(x, 3), round(max(ref + mask_level(x, edges), floor), 2))
             for x in sorted(xs)]
    return [(-x, y) for x, y in reversed(right)] + right


# ---------- loading ----------

# ---------- Rx PER ----------

def build_rx(tests):
    """One block per core type, antenna, rate and frequency, with PER at each Rx level.
    Wi-Fi main-core runs put each level in its own test, so levels are gathered across tests."""
    blocks = {}
    for rows in tests.values():
        cfg = lambda k: first(rows, CFG + k)
        std = cfg("standard")
        rate = phy_rate(std, cfg("bandwidth-MHz"), cfg("mcs"), cfg("rate-Mbps")) if std else cfg("packet_type")
        for r in rows:
            lvl, per = num(r.get(RX_KEY)), num(r.get(PER_KEY))
            if lvl is None or per is None:
                continue
            ant = r.get("meas-antenna") or ""
            pv = (cfg("core_type") or "-", ant, rate, cfg("frequency-MHz"))
            b = blocks.setdefault(pv, {
                "pv": pv, "tech": "wifi" if std else "bt", "band": band_of(cfg("band"), cfg("frequency-MHz")),
                "per": {}, "rssi": {}})
            b["per"][lvl] = per
            if num(r.get("rssi_avg-dBm")) is not None:
                b["rssi"][lvl] = num(r["rssi_avg-dBm"])
    for b in blocks.values():
        # Measured sensitivity: the lowest level from which PER stays within the limit all the way up.
        sens = None
        for lvl in sorted(b["per"], reverse=True):
            if b["per"][lvl] > PER_LIMIT:
                break
            sens = lvl
        b["sens"] = sens
    # A block with a different number of levels than the usual sweep is a quick check: flag it.
    sizes = [len(b["per"]) for b in blocks.values()]
    usual = max(set(sizes), key=sizes.count) if sizes else 0
    for b in blocks.values():
        b["sweep"] = len(b["per"]) == usual
        # Wi-Fi main-core runs give each level its own test, so take the middle of the levels swept.
        b["spec"] = (max(b["per"]) + min(b["per"])) / 2 if b["sweep"] else None
        sens = b["sens"]
        b["margin"] = None if sens is None or b["spec"] is None else round(b["spec"] - sens, 2)
        b["fails"] = [l for l, v in b["per"].items() if b["spec"] is not None and l >= b["spec"] and v > PER_LIMIT]
    return list(blocks.values())


def load(paths):
    sections = []
    for path in paths:
        kind, tests = read_tests(path)
        if not kind:
            print(f"  skip  {path.name}: no RFDate ACP or SEM columns")
            continue
        if kind == "rx":
            blocks = build_rx(tests)
            if not blocks:
                print(f"  skip  {path.name}: no Rx levels")
                continue
            fails = sum(bool(b["fails"]) for b in blocks)
            sections.append({"kind": "rx", "file": path.name, "blocks": blocks, "groups": []})
            print(f"  ok    {path.name}: Rx, {len(blocks)} blocks ({sum(b['sweep'] for b in blocks)} sweeps), "
                  f"{fails} over the PER limit at or above spec")
            continue
        if kind == "bt":
            data, note = build_bt(tests), ""
        else:
            data, fit = build_wifi(tests)
            bad = sum(e > MASK_TOLERANCE for e in fit)
            note = f", mask fit error max {max(fit):.2f} dB" if fit else ", no mask fit"
            if bad:
                note += f" ({bad} traces without mask line)"
        if not data:
            print(f"  skip  {path.name}: no measurement points")
            continue
        groups = {}
        for t in data:
            t.pop("protocol", None)
            groups.setdefault(t.pop("group"), []).append(t)
        for g in groups.values():
            g.sort(key=lambda t: (t["sweep"] is None, t["sweep"]))
        sections.append({"kind": kind, "file": path.name,
                         "groups": [{"name": n, "tests": g} for n, g in groups.items()]})
        if kind == "wifi":
            apply_wifi_targets(sections[-1:])
        print(f"  ok    {path.name}: {len(data)} tests, {len(groups)} configs{note}")
    return sections
