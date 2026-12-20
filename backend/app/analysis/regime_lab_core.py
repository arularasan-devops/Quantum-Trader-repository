"""Pure, deterministic core of the NIFTY/SENSEX Regime Lab (engine/regime_lab.py).

Shared by the live PAPER books and the offline replay so both run the same rules:
  * completed 1/3/5-minute bars built from 1-minute candles (a bar exists only once
    every one of its minutes has closed; nothing is ever read from a later bar);
  * candle strength, EMA 9/20/50, Wilder ATR/ADX, session VWAP and relative volume
    (only where the futures volume is valid; missing or zero volume is never treated
    as real zero participation);
  * the opening range 09:15-09:30 and swing highs/lows confirmed two bars later;
  * the four-state regime (UP_TREND / DOWN_TREND / SIDEWAYS / UNCERTAIN) with entry
    and exit thresholds (hysteresis) and an N-bar confirmation; an unconfirmed
    transition, a data gap or contradictory evidence reads UNCERTAIN = no trade;
  * the six strategy detectors and the trade manager (structural underlying stop,
    favourable-only trailing, strategy invalidation, time exit).

No I/O, no settings, no broker. Bars are dicts; candles are (t, o, h, l, c, v) tuples.
"""
from __future__ import annotations

import datetime as _dt
import statistics as _st

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
O915, OBS_END, ENTRY_TO, TIME_EXIT, SESSION_END = 555, 570, 870, 920, 930
UP, DOWN, SIDE, UNC = "UP_TREND", "DOWN_TREND", "SIDEWAYS", "UNCERTAIN"

STRATEGIES = {
    "TP_CE": dict(n=1, label="Trend Pullback CE", side="CE", dirn=1, regimes=(UP,)),
    "ORB_CE": dict(n=2, label="ORB Breakout + Retest CE", side="CE", dirn=1, regimes=(UP,)),
    "TP_PE": dict(n=3, label="Trend Pullback PE", side="PE", dirn=-1, regimes=(DOWN,)),
    "ORB_PE": dict(n=4, label="ORB Breakdown + Retest PE", side="PE", dirn=-1, regimes=(DOWN,)),
    "RANGE_REV": dict(n=5, label="Range Support/Resistance Reversal", side="CE/PE", dirn=0, regimes=(SIDE,)),
    "FAILED_BRK": dict(n=6, label="Failed Breakout/Breakdown Reversal", side="CE/PE", dirn=0, regimes=(SIDE,)),
}
INSTRUMENTS = ("NIFTY", "SENSEX")

# Thresholds per instrument. Trend/ADX/slope values are in ATR units so they scale with
# each index; the point floors stop 2-3 point "structural" stops and ranges too narrow
# to pay the spread, charges, slippage and theta. Calibrated on the TRAINING period only
# by the replay (see research/regime_lab_replay.py); frozen here.
# Regime thresholds chosen on the TRAINING period only (first 50% of sessions), then frozen.
PARAMS = {
    "NIFTY": dict(adx_on=25.0, adx_off=21.0, slope_on=0.06, confirm=2, min_stop=10.0, min_room=15.0,
                  min_range=30.0),
    "SENSEX": dict(adx_on=25.0, adx_off=21.0, slope_on=0.06, confirm=2, min_stop=30.0, min_room=50.0,
                   min_range=100.0),
}
# Stop method and exit mode per strategy/instrument, chosen on the TRAINING period only.
STOP_METHODS = ("SWING", "CANDLE", "ATR")
EXIT_MODES = ("T2R", "TRAIL_CANDLE", "TRAIL_SWING", "TRAIL_ATR", "TRAIL_PREMIUM")
VARIANTS: dict[tuple[str, str], tuple[str, str]] = {
    ("TP_CE", "NIFTY"): ("SWING", "TRAIL_CANDLE"),
    ("ORB_CE", "NIFTY"): ("SWING", "TRAIL_CANDLE"),
    ("TP_PE", "NIFTY"): ("CANDLE", "T2R"),
    ("ORB_PE", "NIFTY"): ("ATR", "T2R"),
    ("RANGE_REV", "NIFTY"): ("SWING", "T2R"),
    ("FAILED_BRK", "NIFTY"): ("CANDLE", "T2R"),
    ("TP_CE", "SENSEX"): ("CANDLE", "TRAIL_CANDLE"),
    ("ORB_CE", "SENSEX"): ("SWING", "T2R"),
    ("TP_PE", "SENSEX"): ("CANDLE", "TRAIL_SWING"),
    ("ORB_PE", "SENSEX"): ("SWING", "T2R"),
    ("RANGE_REV", "SENSEX"): ("ATR", "T2R"),
    ("FAILED_BRK", "SENSEX"): ("ATR", "T2R"),
}
EMERGENCY_PREMIUM_DROP = 0.35   # exit on the executable bid at -35% of the entry fill


def minute(t: float) -> int:
    x = _dt.datetime.fromtimestamp(t, IST)
    return x.hour * 60 + x.minute


def day_of(t: float) -> str:
    return _dt.datetime.fromtimestamp(t, IST).date().isoformat()


# --------------------------------------------------------------------- bars
def build_bars(m1, tf: int = 5, now: float | None = None) -> list[dict]:
    """Completed ``tf``-minute bars aligned to 09:15 from 1-minute candles (bar start
    times). A bar is emitted only when all of its minutes are present and, live, when
    its end is not after ``now``. ``vol_ok`` is False if any minute had no volume."""
    groups: dict[tuple[str, int], list] = {}
    for c in m1:
        t = float(c[0]); m = minute(t)
        if m < O915 or m >= SESSION_END:
            continue
        s = O915 + (m - O915) // tf * tf
        groups.setdefault((day_of(t), s), []).append(c)
    out = []
    for (d, s), cs in sorted(groups.items()):
        cs.sort(key=lambda c: c[0])
        if len({minute(float(c[0])) for c in cs}) < tf:
            continue
        t0 = float(cs[0][0]) - (minute(float(cs[0][0])) - s) * 60
        if now is not None and t0 + tf * 60 > now:
            continue
        vols = [float(c[5] or 0) for c in cs]
        out.append(dict(day=d, s=s, end=s + tf, t=t0, t_end=t0 + tf * 60, o=float(cs[0][1]),
                        h=max(float(c[2]) for c in cs), l=min(float(c[3]) for c in cs),
                        c=float(cs[-1][4]), v=sum(vols), vol_ok=all(v > 0 for v in vols)))
    return out


def candle_metrics(b: dict, atr: float | None = None) -> dict:
    rng = b["h"] - b["l"]
    body = abs(b["c"] - b["o"])
    if rng <= 0:
        return dict(body=0.0, body_pct=0.0, uw_pct=0.0, lw_pct=0.0, close_loc=0.5, strength=0.0, atr_move=None)
    up = b["h"] - max(b["o"], b["c"]); lo = min(b["o"], b["c"]) - b["l"]
    sgn = 1 if b["c"] > b["o"] else -1 if b["c"] < b["o"] else 0
    return dict(body=round(body, 2), body_pct=round(body / rng, 3), uw_pct=round(up / rng, 3),
                lw_pct=round(lo / rng, 3), close_loc=round((b["c"] - b["l"]) / rng, 3),
                strength=round(sgn * body / atr, 3) if atr else None,
                atr_move=round(rng / atr, 3) if atr else None)


def enrich(bars: list[dict]) -> list[dict]:
    """Adds indicators to each bar using that bar and earlier bars only."""
    e9 = e20 = e50 = None
    atr = None; trs: list[float] = []
    pdm_s = mdm_s = tr_s = None; dxs: list[float] = []; adx = None
    slot_vol: dict[int, list[float]] = {}
    day = None; cum_pv = cum_v = 0.0; vwap_ok = True; bull = bear = 0
    sh: list[tuple[float, int]] = []; sl: list[tuple[float, int]] = []
    for i, b in enumerate(bars):
        p = bars[i - 1] if i else None
        if b["day"] != day:
            day = b["day"]; cum_pv = cum_v = 0.0; vwap_ok = True; bull = bear = 0
            b["gap_before"] = b["s"] != O915
        else:
            b["gap_before"] = p is not None and b["s"] != p["end"]
        k = lambda n: 2 / (n + 1)  # noqa: E731
        c = b["c"]
        e9 = c if e9 is None else e9 + k(9) * (c - e9)
        e20 = c if e20 is None else e20 + k(20) * (c - e20)
        e50 = c if e50 is None else e50 + k(50) * (c - e50)
        tr = b["h"] - b["l"] if p is None else max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"]))
        if atr is None:
            trs.append(tr)
            if len(trs) == 14:
                atr = sum(trs) / 14
        else:
            atr = (atr * 13 + tr) / 14
        if p is not None:
            upm, dnm = b["h"] - p["h"], p["l"] - b["l"]
            pdm = upm if upm > dnm and upm > 0 else 0.0
            mdm = dnm if dnm > upm and dnm > 0 else 0.0
            if tr_s is None:
                tr_s, pdm_s, mdm_s = tr, pdm, mdm
            else:
                tr_s = tr_s - tr_s / 14 + tr; pdm_s = pdm_s - pdm_s / 14 + pdm; mdm_s = mdm_s - mdm_s / 14 + mdm
            pdi = 100 * pdm_s / tr_s if tr_s else 0.0; mdi = 100 * mdm_s / tr_s if tr_s else 0.0
            dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0
            if adx is None:
                dxs.append(dx)
                if len(dxs) == 14:
                    adx = sum(dxs) / 14
            else:
                adx = (adx * 13 + dx) / 14
            b["pdi"], b["mdi"] = round(pdi, 2), round(mdi, 2)
        else:
            b["pdi"] = b["mdi"] = None
        b.update(e9=e9, e20=e20, e50=e50, atr=atr, adx=adx, n=i)
        b["slope50"] = ((e50 - bars[i - 3]["e50"]) / (3 * atr)) if i >= 3 and atr else None
        b.update(candle_metrics(b, atr))
        bull = bull + 1 if c > b["o"] else 0
        bear = bear + 1 if c < b["o"] else 0
        b["bull_run"], b["bear_run"] = bull, bear
        # VWAP only while every bar of the session carried real volume
        vwap_ok = vwap_ok and b["vol_ok"] and not b["gap_before"]
        if vwap_ok:
            cum_pv += (b["h"] + b["l"] + c) / 3 * b["v"]; cum_v += b["v"]
        b["vwap"] = cum_pv / cum_v if vwap_ok and cum_v > 0 else None
        hist = slot_vol.get(b["s"], [])
        b["rvol"] = (b["v"] / _st.median(hist[-20:])) if b["vol_ok"] and len(hist) >= 5 and _st.median(hist[-20:]) > 0 else None
        if b["vol_ok"]:
            slot_vol.setdefault(b["s"], []).append(b["v"])
        # swing high/low at i-2 confirmed by two later bars (known only now, at bar i)
        if i >= 4:
            m = bars[i - 2]
            if m["h"] > max(bars[i - 4]["h"], bars[i - 3]["h"], bars[i - 1]["h"], b["h"]):
                sh.append((m["h"], m["t_end"]))
            if m["l"] < min(bars[i - 4]["l"], bars[i - 3]["l"], bars[i - 1]["l"], b["l"]):
                sl.append((m["l"], m["t_end"]))
        b["sh"] = sh[-2:] if sh else []
        b["sl"] = sl[-2:] if sl else []
    return bars


def opening_range(day_bars: list[dict]) -> tuple[float | None, float | None]:
    orb = [b for b in day_bars if O915 <= b["s"] < OBS_END]
    if len(orb) != (OBS_END - O915) // 5:
        return None, None
    return max(b["h"] for b in orb), min(b["l"] for b in orb)


# ------------------------------------------------------------------- regime
def _raw(b: dict, prev: list[dict], P: dict, orh, orl) -> tuple[str, str]:
    a, adx, sl = b["atr"], b["adx"], b["slope50"]
    if not a or adx is None or sl is None or b["pdi"] is None:
        return UNC, "indicators warming up"
    e9, e20, e50, c = b["e9"], b["e20"], b["e50"], b["c"]
    shs, sls = b["sh"], b["sl"]
    hh = len(shs) == 2 and shs[1][0] > shs[0][0]; hl = len(sls) == 2 and sls[1][0] > sls[0][0]
    lh = len(shs) == 2 and shs[1][0] < shs[0][0]; ll = len(sls) == 2 and sls[1][0] < sls[0][0]
    up = (e9 > e20 > e50 and sl >= P["slope_on"] and adx >= P["adx_on"] and b["pdi"] > b["mdi"] and c > e20
          and (hl or hh or (orh is not None and c > orh)))
    dn = (e9 < e20 < e50 and sl <= -P["slope_on"] and adx >= P["adx_on"] and b["mdi"] > b["pdi"] and c < e20
          and (lh or ll or (orl is not None and c < orl)))
    if up and dn:
        return UNC, "contradictory trend evidence"
    if up:
        return UP, f"EMA9>20>50, slope {sl:+.2f}ATR, ADX {adx:.0f}, +DI>-DI"
    if dn:
        return DOWN, f"EMA9<20<50, slope {sl:+.2f}ATR, ADX {adx:.0f}, -DI>+DI"
    win = prev[-11:] + [b]
    width = max(x["h"] for x in win) - min(x["l"] for x in win)
    crosses = sum(1 for x, y in zip(win, win[1:]) if (x["c"] - x["e20"]) * (y["c"] - y["e20"]) < 0)
    if adx < P["adx_off"] + 2 and abs(sl) < P["slope_on"] * 2.5 and width <= 5 * a and (crosses >= 1 or adx < P["adx_off"]):
        return SIDE, f"ADX {adx:.0f}, flat EMA50 ({sl:+.2f}ATR), {len(win)}-bar range {width / a:.1f}ATR"
    return UNC, f"mixed: ADX {adx:.0f}, slope {sl:+.2f}ATR"


def _holds(state: str, b: dict, P: dict) -> bool:
    a, adx, sl = b["atr"], b["adx"], b["slope50"]
    if not a or adx is None or sl is None:
        return False
    if state == UP:
        return b["c"] > b["e50"] and b["e20"] > b["e50"] and adx >= P["adx_off"] and sl > 0
    if state == DOWN:
        return b["c"] < b["e50"] and b["e20"] < b["e50"] and adx >= P["adx_off"] and sl < 0
    if state == SIDE:
        return adx < P["adx_on"] and abs(sl) < P["slope_on"] * 3
    return False


def regimes_for_day(day_bars: list[dict], P: dict) -> list[tuple[str, str]]:
    """Regime after each completed bar of one session, in order. Reset to UNCERTAIN at
    09:15; bars of the 09:15-09:30 observation window are classified OBSERVATION."""
    orh, orl = opening_range(day_bars)
    cur, pend, cnt = UNC, None, 0
    out = []
    for j, b in enumerate(day_bars):
        if b["end"] < OBS_END:
            out.append((UNC, "observation 09:15-09:30")); continue
        if b.get("gap_before") and b["s"] != O915:
            cur, pend, cnt = UNC, None, 0
            out.append((UNC, "missing bar before this one")); continue
        if cur != UNC and _holds(cur, b, P):
            pend, cnt = None, 0
            out.append((cur, "holding: " + _raw(b, day_bars[:j], P, orh, orl)[1])); continue
        raw, why = _raw(b, day_bars[:j], P, orh, orl)
        if raw == UNC:
            cur, pend, cnt = UNC, None, 0
            out.append((UNC, why)); continue
        cnt = cnt + 1 if raw == pend else 1
        pend = raw
        if cnt >= P["confirm"]:
            cur = raw
            out.append((cur, why))
        else:
            cur = UNC
            out.append((UNC, f"unconfirmed {raw} ({cnt}/{P['confirm']}): {why}"))
    return out


# --------------------------------------------------------------- strategies
def _range(day_bars, j, a, P):
    """Session range from bars before ``j`` (needs 8+ bars = 40 minutes)."""
    pre = day_bars[:j]
    if len(pre) < 8:
        return None
    hi, lo = max(x["h"] for x in pre), min(x["l"] for x in pre)
    w = hi - lo
    if w < max(1.5 * a, P["min_range"]) or w > 6 * a:
        return None
    rt = sum(1 for x in pre if x["h"] >= hi - 0.2 * a)
    st = sum(1 for x in pre if x["l"] <= lo + 0.2 * a)
    return dict(hi=hi, lo=lo, mid=(hi + lo) / 2, width=w, res_tests=rt, sup_tests=st)


def _stops(method_base: dict, entry: float, dirn: int, a: float, P: dict):
    """Stop candidates for a signal; each widened to the instrument noise floor."""
    out = {}
    for k, v in method_base.items():
        if v is None:
            continue
        dist = (entry - v) * dirn
        dist = max(dist, P["min_stop"], 0.3 * a)
        out[k] = round(entry - dirn * dist, 2)
    return out


def detect(day_bars: list[dict], regimes: list[tuple[str, str]], P: dict) -> list[dict]:
    """Every signal of the six strategies over one session, at the close of the completed
    bar that confirms it. Each carries the setup levels its exits need."""
    orh, orl = opening_range(day_bars)
    sigs: list[dict] = []
    orb = {1: dict(phase="wait"), -1: dict(phase="wait")}
    fail = {1: None, -1: None}   # pending failed-break attempt per reversal direction
    for j, b in enumerate(day_bars):
        a = b["atr"]
        if not a or b["end"] <= OBS_END:
            continue
        reg = regimes[j][0]
        p = day_bars[j - 1]
        cm = b
        in_window = b["end"] <= ENTRY_TO

        def emit(strat, dirn, base, extra):
            stops = _stops(base, b["c"], dirn, a, P)
            if not stops:
                return
            sigs.append(dict(j=j, t=b["t_end"], end=b["end"], strategy=strat, dirn=dirn,
                             side="CE" if dirn > 0 else "PE", regime=reg, entry_ref=b["c"], atr=a,
                             stops=stops, bar=dict(o=b["o"], h=b["h"], l=b["l"], c=b["c"]), **extra))

        # ---- 1 / 3: trend pullback
        for dirn, strat, need in ((1, "TP_CE", UP), (-1, "TP_PE", DOWN)):
            if reg != need or not in_window:
                continue
            look = day_bars[max(0, j - 2): j + 1]
            ref = b["e20"] if b["vwap"] is None else (b["e20"] if dirn * (b["e20"] - b["vwap"]) > 0 else b["vwap"])
            if dirn > 0:
                pb = min(x["l"] for x in look)
                touched = pb <= ref + 0.25 * a and pb > b["e50"] - 0.25 * a
                conf = (b["c"] > b["o"] and cm["body_pct"] >= 0.5 and cm["close_loc"] >= 0.65
                        and b["c"] > b["e20"] and b["c"] > p["c"])
                ext = b["c"] - b["e20"] <= 1.0 * a
            else:
                pb = max(x["h"] for x in look)
                touched = pb >= ref - 0.25 * a and pb < b["e50"] + 0.25 * a
                conf = (b["c"] < b["o"] and cm["body_pct"] >= 0.5 and cm["close_loc"] <= 0.35
                        and b["c"] < b["e20"] and b["c"] < p["c"])
                ext = b["e20"] - b["c"] <= 1.0 * a
            if touched and conf and ext:
                emit(strat, dirn, dict(SWING=pb - dirn * 0.1 * a, CANDLE=(b["l"] if dirn > 0 else b["h"]) - dirn * 0.05 * a,
                                       ATR=b["c"] - dirn * 1.0 * a),
                     dict(reason=f"pullback to {'VWAP' if ref is b['vwap'] else 'EMA20'} {ref:.1f}, "
                                 f"confirm body {cm['body_pct']:.0%} close@{cm['close_loc']:.0%}",
                          invalid=dict(kind="EMA50", level=None)))

        # ---- 2 / 4: ORB breakout/breakdown + retest
        if orh is not None:
            for dirn, strat, need, lvl in ((1, "ORB_CE", UP, orh), (-1, "ORB_PE", DOWN, orl)):
                s = orb[dirn]
                beyond = (b["c"] - lvl) * dirn
                if s["phase"] == "wait":
                    if beyond >= 0.05 * a and (b["c"] - b["o"]) * dirn > 0:
                        s.update(phase="broken", j=j, ext=b["h"] if dirn > 0 else b["l"])
                    continue
                if s["phase"] in ("done", "failed"):
                    continue
                if beyond < -0.1 * a:          # immediate return into the range: failed
                    s["phase"] = "failed"; continue
                if j - s["j"] > 12:
                    s["phase"] = "done"; continue
                if s["phase"] == "broken":
                    near = (b["l"] <= lvl + 0.25 * a) if dirn > 0 else (b["h"] >= lvl - 0.25 * a)
                    if near and beyond >= 0:
                        s.update(phase="retest", rj=j, rx=b["l"] if dirn > 0 else b["h"], rbar=b)
                        strong = (b["c"] - b["o"]) * dirn > 0 and (cm["close_loc"] >= 0.6 if dirn > 0 else cm["close_loc"] <= 0.4)
                        if not strong:
                            continue
                    else:
                        continue
                if s["phase"] == "retest":
                    rb = s["rbar"]
                    if j > s["rj"]:
                        s["rx"] = min(s["rx"], b["l"]) if dirn > 0 else max(s["rx"], b["h"])
                    conf = (b["c"] - b["o"]) * dirn > 0 and (j == s["rj"] or (b["c"] - (rb["h"] if dirn > 0 else rb["l"])) * dirn > 0)
                    if j - s["rj"] > 3:
                        s["phase"] = "done"; continue
                    if not conf:
                        continue
                    s["phase"] = "done"
                    if reg != need or not in_window or beyond > 1.2 * a:
                        continue
                    emit(strat, dirn, dict(SWING=s["rx"] - dirn * 0.1 * a,
                                           CANDLE=(b["l"] if dirn > 0 else b["h"]) - dirn * 0.05 * a,
                                           ATR=b["c"] - dirn * 1.0 * a),
                         dict(reason=f"{'ORH' if dirn > 0 else 'ORL'} {lvl:.1f} broken at bar {s['j']}, retested, confirmed",
                              invalid=dict(kind="LEVEL", level=lvl - dirn * 0.1 * a)))

        # ---- 5: range support/resistance reversal (CE at support, PE at resistance)
        if reg == SIDE and in_window and j >= 1:
            rg = _range(day_bars, j - 1, a, P)
            r = day_bars[j - 1]
            if rg:
                mc, mr = b, r
                # CE: rejection bar r at validated support, confirmation bar b
                if (r["l"] <= rg["lo"] + 0.25 * rg["width"] and r["l"] >= rg["lo"] - 0.5 * a and rg["sup_tests"] >= 1
                        and mr["lw_pct"] >= 0.35 and mr["close_loc"] >= 0.5 and r["c"] > rg["lo"]
                        and b["c"] > b["o"] and b["c"] > r["c"] and mc["close_loc"] >= 0.6
                        and b["c"] <= rg["mid"] - 0.1 * rg["width"]):
                    tgt = rg["hi"] - 0.15 * rg["width"]
                    lowx = min(r["l"], b["l"])
                    if tgt - b["c"] >= max(1.0 * a, P["min_room"]):
                        emit("RANGE_REV", 1, dict(SWING=lowx - 0.1 * a, CANDLE=b["l"] - 0.05 * a, ATR=b["c"] - 1.0 * a),
                             dict(reason=f"support {rg['lo']:.1f} ({rg['sup_tests']}+1 tests) rejected; range {rg['width']:.0f} pts",
                                  target=round(tgt, 2), invalid=dict(kind="RANGE", lo=rg["lo"], hi=rg["hi"])))
                if (r["h"] >= rg["hi"] - 0.25 * rg["width"] and r["h"] <= rg["hi"] + 0.5 * a and rg["res_tests"] >= 1
                        and mr["uw_pct"] >= 0.35 and mr["close_loc"] <= 0.5 and r["c"] < rg["hi"]
                        and b["c"] < b["o"] and b["c"] < r["c"] and mc["close_loc"] <= 0.4
                        and b["c"] >= rg["mid"] + 0.1 * rg["width"]):
                    tgt = rg["lo"] + 0.15 * rg["width"]
                    hix = max(r["h"], b["h"])
                    if b["c"] - tgt >= max(1.0 * a, P["min_room"]):
                        emit("RANGE_REV", -1, dict(SWING=hix + 0.1 * a, CANDLE=b["h"] + 0.05 * a, ATR=b["c"] + 1.0 * a),
                             dict(reason=f"resistance {rg['hi']:.1f} ({rg['res_tests']}+1 tests) rejected; range {rg['width']:.0f} pts",
                                  target=round(tgt, 2), invalid=dict(kind="RANGE", lo=rg["lo"], hi=rg["hi"])))

        # ---- 6: failed breakout (PE) / failed breakdown (CE)
        rg = _range(day_bars, j, a, P)
        levels = {1: [], -1: []}       # CE reverses a failed breakdown below support; PE a failed breakout above resistance
        if orh is not None:
            levels[-1].append(("ORH", orh)); levels[1].append(("ORL", orl))
        if rg:
            levels[-1].append(("range high", rg["hi"])); levels[1].append(("range low", rg["lo"]))
        for dirn in (1, -1):
            f = fail[dirn]
            if f is None:
                for name, lv in levels[dirn]:
                    poke = (lv - b["l"]) if dirn > 0 else (b["h"] - lv)
                    if poke >= 0.1 * a:
                        fail[dirn] = dict(phase="attempt", j=j, name=name, lvl=lv, x=b["l"] if dirn > 0 else b["h"])
                        if (b["c"] - lv) * dirn > 0:      # the same bar already closed back inside
                            fail[dirn]["phase"] = "failed"
                        break
                continue
            f["x"] = min(f["x"], b["l"]) if dirn > 0 else max(f["x"], b["h"])
            back = (b["c"] - f["lvl"]) * dirn > 0
            if f["phase"] == "attempt":
                if j - f["j"] > 3:
                    fail[dirn] = None
                elif back:
                    f.update(phase="failed", fj=j, fbar=b)
                continue
            if f["phase"] == "failed":
                if not back:
                    fail[dirn] = None; continue        # accepted beyond the level again
                if j - f.get("fj", f["j"]) > 2:
                    fail[dirn] = None; continue
                if j == f.get("fj", -1) or j == f["j"]:
                    continue                            # entry needs a separate confirmation bar
                fb = f.get("fbar", day_bars[f["j"]])
                conf = (b["c"] - b["o"]) * dirn > 0 and (b["c"] - fb["c"]) * dirn > 0 and \
                       (cm["close_loc"] >= 0.6 if dirn > 0 else cm["close_loc"] <= 0.4)
                if not conf:
                    continue
                fail[dirn] = None
                strong = b["adx"] is not None and b["adx"] >= P["adx_on"]
                if reg != SIDE or strong or not in_window:
                    continue
                opp = None
                if f["name"].startswith("OR") and orh is not None:
                    opp = orh if dirn > 0 else orl
                elif rg:
                    opp = rg["hi"] if dirn > 0 else rg["lo"]
                stop = f["x"] - dirn * 0.1 * a
                if opp is None or (opp - b["c"]) * dirn < max(1.0 * a, P["min_room"]):
                    continue
                emit("FAILED_BRK", dirn, dict(SWING=stop, CANDLE=(b["l"] if dirn > 0 else b["h"]) - dirn * 0.05 * a,
                                              ATR=b["c"] - dirn * 1.0 * a),
                     dict(reason=f"failed {'breakdown below' if dirn > 0 else 'breakout above'} {f['name']} {f['lvl']:.1f}, "
                                 f"extreme {f['x']:.1f}, confirmed",
                          target=round(opp - dirn * 0.1 * a, 2), invalid=dict(kind="LEVEL", level=f["lvl"])))
    return sigs


# ------------------------------------------------------------ trade manager
class Trade:
    """Underlying-side exit state of one position. Stops only ever tighten."""

    def __init__(self, sig: dict, stop_method: str, exit_mode: str, entry_spot: float, entry_premium: float):
        self.dirn = sig["dirn"]; self.strategy = sig["strategy"]; self.mode = exit_mode
        self.entry = entry_spot; self.stop = float(sig["stops"][stop_method]); self.init_stop = self.stop
        self.R = max(1e-6, (entry_spot - self.stop) * self.dirn)
        tgt = sig.get("target")
        if tgt is None and exit_mode == "T2R":
            tgt = entry_spot + self.dirn * 2 * self.R
        self.target = tgt; self.invalid = sig.get("invalid") or {}
        self.best = entry_spot; self.entry_t = float(sig["t"])
        self.prem_entry = entry_premium; self.prem_peak = entry_premium
        self.trail: list[dict] = []

    def state(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def restore(cls, d: dict) -> "Trade":
        t = cls.__new__(cls)
        t.__dict__.update(d)
        return t

    def _tighten(self, lvl: float, t: float, why: str) -> None:
        if (lvl - self.stop) * self.dirn > 1e-9 and (lvl - self.best) * self.dirn < 0:
            self.trail.append(dict(t=t, old=round(self.stop, 2), new=round(lvl, 2), why=why))
            self.stop = lvl

    def on_price(self, hi: float, lo: float) -> tuple[str, float] | None:
        """Intrabar check on the underlying range; adverse first (conservative)."""
        adv, fav = (lo, hi) if self.dirn > 0 else (hi, lo)
        self.best = max(self.best, fav) if self.dirn > 0 else min(self.best, fav)
        if (adv - self.stop) * self.dirn <= 0:
            return ("STOP LOSS" if not self.trail else "TRAIL STOP", self.stop)
        if self.target is not None and (fav - self.target) * self.dirn >= 0:
            return ("TARGET", self.target)
        return None

    def on_premium(self, bid: float) -> str | None:
        if bid <= 0:
            return None
        self.prem_peak = max(self.prem_peak, bid)
        if bid <= self.prem_entry * (1 - EMERGENCY_PREMIUM_DROP):
            return "EMERGENCY PREMIUM STOP"
        if self.mode == "TRAIL_PREMIUM" and self.prem_peak >= self.prem_entry * 1.2 and bid <= self.prem_peak * 0.85:
            return "PREMIUM TRAIL"
        return None

    def on_bar(self, b: dict, regime: str) -> str | None:
        """At each completed 5-minute bar after entry: invalidation, then trailing."""
        d, a = self.dirn, b["atr"] or 0.0
        self.best = max(self.best, b["h"]) if d > 0 else min(self.best, b["l"])
        inv = self.invalid
        k = inv.get("kind")
        if k == "EMA50" and (b["c"] - b["e50"]) * d < -0.1 * a:
            return "TREND FAILURE"
        if k == "EMA50" and regime == (DOWN if d > 0 else UP):
            return "TREND FAILURE"
        if k == "LEVEL" and inv.get("level") is not None and (b["c"] - inv["level"]) * d < 0:
            return "STRUCTURE INVALIDATED"
        if k == "RANGE" and ((d > 0 and b["c"] < inv["lo"] - 0.25 * a) or (d < 0 and b["c"] > inv["hi"] + 0.25 * a)):
            return "RANGE BROKEN"
        moved = (b["c"] - self.entry) * d
        if self.mode == "TRAIL_CANDLE" and moved >= 0.5 * self.R:
            self._tighten((b["l"] if d > 0 else b["h"]) - d * 0.05 * a, b["t_end"], "previous candle")
        elif self.mode == "TRAIL_SWING":
            sw = b["sl"] if d > 0 else b["sh"]
            if sw and sw[-1][1] > self.entry_t and moved > 0:
                self._tighten(sw[-1][0] - d * 0.1 * a, b["t_end"], "swing")
        elif self.mode == "TRAIL_ATR" and (self.best - self.entry) * d >= self.R:
            self._tighten(self.best - d * 1.5 * a, b["t_end"], "1.5 ATR from best")
        return None


__all__ = ["STRATEGIES", "INSTRUMENTS", "PARAMS", "VARIANTS", "STOP_METHODS", "EXIT_MODES", "UP", "DOWN",
           "SIDE", "UNC", "build_bars", "enrich", "opening_range", "regimes_for_day", "detect", "Trade",
           "candle_metrics", "minute", "day_of"]
