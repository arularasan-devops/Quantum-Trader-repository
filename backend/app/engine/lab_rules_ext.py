"""Option Buying Lab rules v1, batch 2: underlying-bar detectors for the remaining
catalogue rows whose required data is the underlying series (U) plus live options (O).

Same contract as ``lab_rules``: pure functions of COMPLETED bars that return "CE", "PE"
or None for the bar that just closed. Every threshold the catalogue rule does not state
is an experimental choice (source C in ``PROVENANCE``) kept in ``P`` so an override makes
a new rules version. Statistical rules (E112-E116) estimate only from previous sessions.
"""
from __future__ import annotations

import numpy as np

from app.analysis import indicators as ind
from app.analysis import structure as stx
from app.engine import lab_rules as R
from app.engine.lab_rules import (Bars, Ctx, P, _atr, _cross_dn, _cross_up, _opening_range,
                                  _swings, _vwap_series, ist_min)

P.update({
    "a3_hold": 0.5, "a3_ema": 9,
    "avg_days": 20, "avg_days_min": 10,
    "a10_mult": 1.5, "a15_mult": 0.5,
    "a12_bars": 3, "a12_window": 30,
    "a13_wick": 0.6,
    "a18_sweep_bars": 3,
    "level_cluster_atr": 0.15, "touch_atr": 0.10, "rej_wick": 0.5,
    "zone_base_bars": 2, "zone_small_atr": 0.5, "zone_impulse_atr": 1.5, "zone_lookback": 60,
    "auction_vol_bars": 5,
    "equal_level_atr": 0.10,
    "dbl_atr": 0.15,
    "exh_legs": 5, "exh_stretch": 2.5, "rsi_n": 14,
    "comp_bars": 10, "comp_atr": 0.6, "exp_atr": 1.5,
    "micro_swing": (2, 2), "htf_ema": 20,
    "fvg_lookback": 30,
    "accept_closes": 3,
    "climax_mult": 4.0, "climax_base": 20,
    "c57_atr_rising": 3, "c57_break_bars": 20, "c57_recent": 10,
    "accel_atr": 2.0, "accel_close_frac": 0.2, "accel_high_bars": 20,
    "c61_after_min": 75, "c61_open_frac": 0.1, "c61_ema": 9,
    "shock_atr": 3.0,
    "rv_short": 20, "rv_long": 100, "rv_ratio": 1.5,
    "velocity_bars": 5, "velocity_base": 60, "velocity_mult": 2.0,
    "persist_bars": 60, "persist_frac": 0.8,
    "cluster_ac": 0.2, "cluster_bar_atr": 1.5,
    "stat_bars": 60, "stat_sd": 2.0,
    "adapt_grid": (30, 15, 5),
    "confluence_atr": 0.1,
    "adx_n": 14, "adx_hi": 25.0, "adx_lo": 20.0, "adx_quiet_bars": 30, "adx_quiet_within": 30,
    "mr_z": 2.5,
    "cusum_k": 0.5, "cusum_h": 5.0,
    "trend_z": 1.5,
    "bayes_n": 10, "bayes_p": 0.6, "bayes_min": 30,
    "brk_bars": 20, "brk_fwd": 10, "brk_rate": 0.55, "brk_min": 30,
    "anom_sd": 4.0, "anom_win": 2,
    "tod_bucket": 15, "tod_t": 2.0, "tod_min_days": 20,
    "us_range": (1110, 30), "us_end": 1260,
})


def _n(b: Bars) -> int:
    return len(b) - 1


def _ema(c: np.ndarray, k: int) -> np.ndarray:
    return ind.ema_series(c, k)


def _rsi_at(c: np.ndarray, i: int) -> float | None:
    return ind.rsi(c[:i + 1], int(P["rsi_n"]))


def _days(x: Ctx) -> list:
    d = x.prev_days[-int(P["avg_days"]):]
    return d if len(d) >= int(P["avg_days_min"]) else []


def _hist_or_width(x: Ctx, n: int) -> float | None:
    w = []
    for _d, b in _days(x):
        r = R._range(b, n, x.open_min)
        if r:
            w.append(r[0] - r[1])
    return float(np.mean(w)) if len(w) >= int(P["avg_days_min"]) else None


def _break(x: Ctx, hi: float, lo: float):
    c = x.today.c
    return "CE" if _cross_up(c, hi) else "PE" if _cross_dn(c, lo) else None


def _sub(x: Ctx, k: int) -> Ctx:
    t = x.today
    s = slice(0, k)
    return Ctx(x.inst, x.exchange, x.open_min, Bars(t.t[s], t.o[s], t.h[s], t.l[s], t.c[s], t.v[s]),
               x.b3, False, x.prev_days, x.mtf)


# ------------------------------------------------------------- opening family
def a3_drive_pullback(x: Ctx):
    b, k = x.today, int(P["drive_bars"])
    if len(b) < k + 2:
        return None
    side = R.a2_drive(_sub(x, k))
    if side not in ("CE", "PE"):
        return None
    vw, _ = _vwap_series(b)
    e9 = _ema(b.c, int(P["a3_ema"]))
    if vw is None:
        return None
    n = _n(b)
    o0, hi, lo = b.o[0], b.h[:k].max(), b.l[:k].min()
    for j in range(k, n):
        if side == "CE":
            half = o0 + P["a3_hold"] * (hi - o0)
            if b.l[j] <= max(vw[j], e9[j]) and b.l[j:n + 1].min() >= half:
                ok = b.c[n] > b.h[j] and (n == j + 1 or b.c[j + 1:n].max() <= b.h[j])
                return "CE" if ok else None
        else:
            half = o0 - P["a3_hold"] * (o0 - lo)
            if b.h[j] >= min(vw[j], e9[j]) and b.h[j:n + 1].max() <= half:
                ok = b.c[n] < b.l[j] and (n == j + 1 or b.c[j + 1:n].min() >= b.l[j])
                return "PE" if ok else None
    return None


def a10_open_vol_expansion(x: Ctx):
    r = _opening_range(x, int(P["or_bars"]))
    avg = _hist_or_width(x, int(P["or_bars"]))
    if not r or not avg or (r[0] - r[1]) < P["a10_mult"] * avg:
        return None
    return _break(x, r[0], r[1])


def a15_or_compression(x: Ctx):
    r = _opening_range(x, int(P["or_bars"]))
    avg = _hist_or_width(x, int(P["or_bars"]))
    if not r or not avg or (r[0] - r[1]) >= P["a15_mult"] * avg:
        return None
    return _break(x, r[0], r[1])


def a12_open_accel(x: Ctx):
    b, k = x.today, int(P["a12_bars"])
    n = _n(b)
    if n < k - 1 or ist_min(b.t[n]) >= x.open_min + int(P["a12_window"]):
        return None
    s = slice(n - k + 1, n + 1)
    body = b.c[s] - b.o[s]
    ab, v = np.abs(body), b.v[s]
    if not (np.all(np.diff(ab) > 0) and np.all(np.diff(v) > 0)):
        return None
    return "CE" if np.all(body > 0) else "PE" if np.all(body < 0) else None


def a13_open_rejection(x: Ctx):
    k = int(P["or_bars"])
    r = _opening_range(x, k)
    if not r:
        return None
    b, hi, lo, end = x.today, r[0], r[1], r[2]
    rng = hi - lo
    if rng <= 0:
        return None
    o0, c15 = b.o[0], b.c[end]
    if hi - max(o0, c15) >= P["a13_wick"] * rng:
        j = int(np.argmax(b.h[:end + 1]))
        return "PE" if _cross_dn(b.c, float(b.l[j])) else None
    if min(o0, c15) - lo >= P["a13_wick"] * rng:
        j = int(np.argmin(b.l[:end + 1]))
        return "CE" if _cross_up(b.c, float(b.h[j])) else None
    return None


def a18_first_hour_reversal(x: Ctx):
    r = _opening_range(x, int(P["ib_bars"]))
    if not r:
        return None
    b, (hi, lo, end) = x.today, r
    n, w = _n(b), int(P["a18_sweep_bars"])
    s = slice(max(end + 1, n - w + 1), n + 1)
    if n <= end:
        return None
    if lo <= b.c[n] and (b.h[s].max() > hi and b.c[n] < hi <= b.c[n - 1] or (b.h[n] > hi > b.c[n] and b.c[n - 1] <= hi)):
        return "PE"
    if b.c[n] <= hi and (b.l[s].min() < lo and b.c[n] > lo >= b.c[n - 1] or (b.l[n] < lo < b.c[n] and b.c[n - 1] >= lo)):
        return "CE"
    return None


# ------------------------------------------------------- structure / levels
def _cluster(pts: list, tol: float):
    """Price of the newest pair of swing points within ``tol`` of each other."""
    for i in range(len(pts) - 1, 0, -1):
        for j in range(i - 1, -1, -1):
            if abs(pts[i][1] - pts[j][1]) <= tol:
                return (pts[i][1] + pts[j][1]) / 2.0, pts[j][0], pts[i][0]
    return None


def _wicks(b: Bars, i: int):
    rng = b.h[i] - b.l[i]
    return rng, b.h[i] - max(b.o[i], b.c[i]), min(b.o[i], b.c[i]) - b.l[i]


def b26_support_rejection(x: Ctx):
    b = x.today
    a = _atr(b)
    _, sl = _swings(b)
    cl = _cluster(sl, P["level_cluster_atr"] * a) if a else None
    if not cl:
        return None
    n = _n(b)
    rng, _up, dn = _wicks(b, n)
    ok = rng > 0 and b.l[n] <= cl[0] + P["touch_atr"] * a and dn >= P["rej_wick"] * rng and b.c[n] > b.o[n]
    return "CE" if ok and b.c[n] > cl[0] else None


def b27_resistance_rejection(x: Ctx):
    b = x.today
    a = _atr(b)
    sh, _ = _swings(b)
    cl = _cluster(sh, P["level_cluster_atr"] * a) if a else None
    if not cl:
        return None
    n = _n(b)
    rng, up, _dn = _wicks(b, n)
    ok = rng > 0 and b.h[n] >= cl[0] - P["touch_atr"] * a and up >= P["rej_wick"] * rng and b.c[n] < b.o[n]
    return "PE" if ok and b.c[n] < cl[0] else None


def b28_zone_reaction(x: Ctx):
    b = x.today
    a = _atr(b)
    n = _n(b)
    if not a or n < 5:
        return None
    nb = int(P["zone_base_bars"])
    for k in range(n - 1, max(nb, n - int(P["zone_lookback"])) - 1, -1):
        rng = b.h - b.l
        if rng[k] < P["zone_impulse_atr"] * a or not np.all(rng[k - nb:k] <= P["zone_small_atr"] * a):
            continue
        zh, zl = b.h[k - nb:k].max(), b.l[k - nb:k].min()
        if b.c[k] > b.o[k]:      # demand
            if b.l[k + 1:n].min(initial=np.inf) > zh and b.l[n] <= zh and b.c[n] > b.o[n] and b.c[n] > zh and b.l[n] >= zl:
                return "CE"
        else:                    # supply
            if b.h[k + 1:n].max(initial=-np.inf) < zl and b.h[n] >= zl and b.c[n] < b.o[n] and b.c[n] < zl and b.h[n] <= zh:
                return "PE"
        return None
    return None


def b34_failed_auction(x: Ctx):
    b = x.today
    n, m = _n(b), int(P["auction_vol_bars"])
    for k in (n - 1, n):
        if k < m + 1:
            continue
        prior_hi, prior_lo = b.h[:k].max(), b.l[:k].min()
        weak = b.v[k] < b.v[k - m:k].mean()
        if b.h[k] > prior_hi and weak and b.c[n] < prior_hi and (k == n or b.c[n - 1] >= prior_hi):
            return "PE"
        if b.l[k] < prior_lo and weak and b.c[n] > prior_lo and (k == n or b.c[n - 1] <= prior_lo):
            return "CE"
    return None


def b35_liquidity_sweep(x: Ctx):
    b = x.today
    a = _atr(b)
    if not a:
        return None
    sh, sl = _swings(b)
    p = x.prev
    hi_lv = [v for v in ((_cluster(sh, P["equal_level_atr"] * a) or (None,))[0], p and p["high"]) if v]
    lo_lv = [v for v in ((_cluster(sl, P["equal_level_atr"] * a) or (None,))[0], p and p["low"]) if v]
    n = _n(b)
    if any(b.h[n] > lv > b.c[n] for lv in hi_lv):
        return "PE"
    if any(b.l[n] < lv < b.c[n] for lv in lo_lv):
        return "CE"
    return None


def b36_double_top(x: Ctx):
    b = x.today
    a = _atr(b)
    sh, _ = _swings(b)
    if not a or len(sh) < 2 or abs(sh[-1][1] - sh[-2][1]) > P["dbl_atr"] * a:
        return None
    neck = float(b.l[sh[-2][0]:sh[-1][0] + 1].min())
    return "PE" if _cross_dn(b.c, neck) else None


def b37_double_bottom(x: Ctx):
    b = x.today
    a = _atr(b)
    _, sl = _swings(b)
    if not a or len(sl) < 2 or abs(sl[-1][1] - sl[-2][1]) > P["dbl_atr"] * a:
        return None
    neck = float(b.h[sl[-2][0]:sl[-1][0] + 1].max())
    return "CE" if _cross_up(b.c, neck) else None


def _divergence(b: Bars, pts: list, up: bool) -> bool:
    if len(pts) < 2:
        return False
    (i0, p0), (i1, p1) = pts[-2], pts[-1]
    r0, r1 = _rsi_at(b.c, i0), _rsi_at(b.c, i1)
    if r0 is None or r1 is None:
        return False
    return (p1 > p0 and r1 < r0) if up else (p1 < p0 and r1 > r0)


def b38_trend_exhaustion(x: Ctx):
    b = x.today
    a = _atr(b)
    sh, sl = _swings(b)
    k = int(P["exh_legs"])
    if not a or len(b) < 30:
        return None
    e20 = _ema(b.c, 20)
    stretch = np.max(np.abs(b.c[-10:] - e20[-10:])) / a
    if len(sh) >= k and all(sh[i][1] > sh[i - 1][1] for i in range(-k + 1, 0)) and stretch >= P["exh_stretch"] \
            and _divergence(b, sh, True) and sl and _cross_dn(b.c, sl[-1][1]):
        return "PE"
    if len(sl) >= k and all(sl[i][1] < sl[i - 1][1] for i in range(-k + 1, 0)) and stretch >= P["exh_stretch"] \
            and _divergence(b, sl, False) and sh and _cross_up(b.c, sh[-1][1]):
        return "CE"
    return None


def b39_structure_shift(x: Ctx):
    b = x.today
    n = _n(b)
    sh, sl = _swings(b)
    if n < 10:
        return None
    ih, il = int(np.argmax(b.h[:n])), int(np.argmin(b.l[:n]))
    lows_before = [p for p in sl if p[0] < ih]
    highs_before = [p for p in sh if p[0] < il]
    if ih > il and lows_before and _cross_dn(b.c, lows_before[-1][1]):
        return "PE"
    if il > ih and highs_before and _cross_up(b.c, highs_before[-1][1]):
        return "CE"
    return None


def b42_compression_expansion(x: Ctx):
    b = x.today
    n, k = _n(b), int(P["comp_bars"])
    a = _atr(Bars(*(arr[:n] for arr in (b.t, b.o, b.h, b.l, b.c, b.v)))) if n > 15 else None
    if not a or n < k + 1:
        return None
    if b.h[n - k:n].max() - b.l[n - k:n].min() >= P["comp_atr"] * a or b.h[n] - b.l[n] < P["exp_atr"] * a:
        return None
    return "CE" if b.c[n] > b.o[n] else "PE" if b.c[n] < b.o[n] else None


def b43_micro_breakout(x: Ctx):
    b = x.today
    if len(x.b3) < int(P["htf_ema"]) + 2:
        return None
    e = _ema(x.b3.c, int(P["htf_ema"]))
    slope = e[-1] - e[-2]
    lft, rgt = P["micro_swing"]
    sh, sl = stx.swing_points(b.h[:-1], b.l[:-1], lft, rgt)
    if slope > 0 and sh and _cross_up(b.c, sh[-1][1]):
        return "CE"
    if slope < 0 and sl and _cross_dn(b.c, sl[-1][1]):
        return "PE"
    return None


def b47_order_block(x: Ctx):
    b = x.today
    n = _n(b)
    sh, sl = _swings(b)
    right = int(P["swing"][1])
    for k in range(n - 1, 5, -1):
        hs = [p for p in sh if p[0] + right < k]   # confirmed before the breakout bar
        ls = [p for p in sl if p[0] + right < k]
        if hs and b.c[k] > hs[-1][1] >= b.c[k - 1]:
            j = next((i for i in range(k - 1, -1, -1) if b.c[i] < b.o[i]), None)
            if j is None:
                return None
            zh, zl = b.h[j], b.l[j]
            fresh = b.l[k + 1:n].min(initial=np.inf) > zh
            return "CE" if fresh and zl <= b.l[n] <= zh and b.c[n] > zh and b.c[n] > b.o[n] else None
        if ls and b.c[k] < ls[-1][1] <= b.c[k - 1]:
            j = next((i for i in range(k - 1, -1, -1) if b.c[i] > b.o[i]), None)
            if j is None:
                return None
            zh, zl = b.h[j], b.l[j]
            fresh = b.h[k + 1:n].max(initial=-np.inf) < zl
            return "PE" if fresh and zl <= b.h[n] <= zh and b.c[n] < zl and b.c[n] < b.o[n] else None
    return None


def b48_fvg(x: Ctx):
    b = x.today
    n = _n(b)
    for i in range(n - 3, max(-1, n - int(P["fvg_lookback"])), -1):
        if b.h[i] < b.l[i + 2]:
            top, bot = b.l[i + 2], b.h[i]
            mid = (top + bot) / 2
            fresh = b.l[i + 3:n].min(initial=np.inf) > top
            return "CE" if fresh and mid <= b.l[n] <= top and b.c[n] > top else None
        if b.l[i] > b.h[i + 2]:
            top, bot = b.l[i], b.h[i + 2]
            mid = (top + bot) / 2
            fresh = b.h[i + 3:n].max(initial=-np.inf) < bot
            return "PE" if fresh and bot <= b.h[n] <= mid and b.c[n] < bot else None
    return None


def b50_accept_reject(x: Ctx):
    b, p = x.today, x.prev
    k = int(P["accept_closes"])
    n = _n(b)
    if not p or n < k:
        return None
    c = b.c
    if np.all(c[n - k + 1:] > p["high"]) and c[n - k] <= p["high"]:
        return "CE"
    if np.all(c[n - k + 1:] < p["low"]) and c[n - k] >= p["low"]:
        return "PE"
    if b.h[n] > p["high"] > c[n]:
        return "PE"
    if b.l[n] < p["low"] < c[n]:
        return "CE"
    return None


# --------------------------------------------------- momentum / volatility
def c55_volume_exhaustion(x: Ctx):
    b = x.today
    n, m = _n(b), int(P["climax_base"])
    k = n - 1
    if k < m:
        return None
    base = b.v[k - m:k].mean()
    if base <= 0 or b.v[k] < P["climax_mult"] * base:
        return None   # no volume published is never a climax
    inside = b.h[n] <= b.h[k] and b.l[n] >= b.l[k]
    if b.h[k] >= b.h[:k].max() and (inside or b.c[n] < b.o[n]):
        return "PE"
    if b.l[k] <= b.l[:k].min() and (inside or b.c[n] > b.o[n]):
        return "CE"
    return None


def _atr_series(b: Bars, k: int) -> list:
    n = _n(b)
    return [ind.atr(b.h[:i + 1], b.l[:i + 1], b.c[:i + 1], int(P["atr_1m_n"])) for i in range(n - k, n + 1)]


def c57_vol_expansion_cont(x: Ctx):
    b = x.today
    n, r = _n(b), int(P["c57_atr_rising"])
    if n < int(P["c57_break_bars"]) + int(P["c57_recent"]) + 2:
        return None
    a = _atr_series(b, r)
    if any(v is None for v in a) or not all(a[i] > a[i - 1] for i in range(1, len(a))):
        return None
    w, rec = int(P["c57_break_bars"]), int(P["c57_recent"])
    up = any(b.c[i] > b.h[i - w:i].max() for i in range(n - rec, n - 1))
    dn = any(b.c[i] < b.l[i - w:i].min() for i in range(n - rec, n - 1))
    if up and b.c[n - 1] < b.o[n - 1] and b.c[n] > b.h[n - 1]:
        return "CE"
    if dn and b.c[n - 1] > b.o[n - 1] and b.c[n] < b.l[n - 1]:
        return "PE"
    return None


def c59_momentum_divergence(x: Ctx):
    b = x.today
    sh, sl = _swings(b)
    if _divergence(b, sh, True) and sl and _cross_dn(b.c, sl[-1][1]):
        return "PE"
    if _divergence(b, sl, False) and sh and _cross_up(b.c, sh[-1][1]):
        return "CE"
    return None


def c60_accel_breakout(x: Ctx):
    b = x.today
    n, w = _n(b), int(P["accel_high_bars"])
    if n < w + 15:
        return None
    a = ind.atr(b.h[:n], b.l[:n], b.c[:n], int(P["atr_1m_n"]))
    rng = b.h[n] - b.l[n]
    if not a or rng < P["accel_atr"] * a:
        return None
    f = P["accel_close_frac"]
    if b.c[n] >= b.h[n] - f * rng and b.c[n] > b.h[n - w:n].max():
        return "CE"
    if b.c[n] <= b.l[n] + f * rng and b.c[n] < b.l[n - w:n].min():
        return "PE"
    return None


def c61_trend_day(x: Ctx):
    b = x.today
    n = _n(b)
    start = x.open_min + int(P["c61_after_min"])
    if ist_min(b.t[n]) < start or n < 2:
        return None
    vw, _ = _vwap_series(b)
    if vw is None:
        return None
    hi, lo = b.h.max(), b.l.min()
    rng = hi - lo
    if rng <= 0:
        return None
    after = np.array([ist_min(t) >= start for t in b.t])
    e9 = _ema(b.c, int(P["c61_ema"]))
    near_low = b.o[0] - lo <= P["c61_open_frac"] * rng
    near_high = hi - b.o[0] <= P["c61_open_frac"] * rng
    if near_low and np.all(b.c[after] > vw[after]) and b.l[n - 1] <= e9[n - 1] and b.c[n] > b.h[n - 1]:
        return "CE"
    if near_high and np.all(b.c[after] < vw[after]) and b.h[n - 1] >= e9[n - 1] and b.c[n] < b.l[n - 1]:
        return "PE"
    return None


def c62_vol_shock_reversal(x: Ctx):
    b = x.today
    n = _n(b)
    k = n - 2
    if k < 16:
        return None
    a = ind.atr(b.h[:k], b.l[:k], b.c[:k], int(P["atr_1m_n"]))
    if not a or b.h[k] - b.l[k] < P["shock_atr"] * a:
        return None
    if b.c[k] > b.o[k] and b.h[k + 1:].max() <= b.h[k]:
        return "PE"
    if b.c[k] < b.o[k] and b.l[k + 1:].min() >= b.l[k]:
        return "CE"
    return None


def _rv(c: np.ndarray, n: int, t: np.ndarray | None = None) -> float | None:
    if len(c) < n + 1:
        return None
    r = np.diff(np.log(c[-n - 1:]))
    if t is not None:
        r = r[np.diff(t[-n - 1:]) <= 60]   # an overnight/session gap is not a 1-minute return
    return float(r.std()) if len(r) >= 2 else None


def _rv_ratio_at(c: np.ndarray, t: np.ndarray | None = None) -> float | None:
    s, lg = _rv(c, int(P["rv_short"]), t), _rv(c, int(P["rv_long"]), t)
    return s / lg if s is not None and lg else None


def c65_vol_regime_transition(x: Ctx):
    src = x.mtf if x.mtf is not None and len(x.mtf) else x.today
    c, t = src.c, src.t
    r1, r0 = _rv_ratio_at(c, t), _rv_ratio_at(c[:-1], t[:-1])
    if r1 is None or r0 is None or not (r0 < P["rv_ratio"] <= r1):
        return None
    k = int(P["rv_short"])
    return "CE" if c[-1] > c[-k - 1] else "PE"


def c67_price_velocity(x: Ctx):
    b = x.today
    k, m = int(P["velocity_bars"]), int(P["velocity_base"])
    n = _n(b)
    if n < k + m + 1:
        return None
    v = np.abs(b.c[k:] - b.c[:-k]) / k
    med = np.median(v[-m - 1:-1])
    if med <= 0 or not (v[-2] < P["velocity_mult"] * med <= v[-1]):
        return None
    return "CE" if b.c[n] > b.c[n - k] else "PE"


def c69_trend_persistence(x: Ctx):
    b = x.today
    m = int(P["persist_bars"])
    vw, _ = _vwap_series(b)
    if vw is None or len(b) < m + 1:
        return None
    above = b.c > vw
    f1, f0 = above[-m:].mean(), above[-m - 1:-1].mean()
    p = P["persist_frac"]
    if f0 < p <= f1:
        return "CE"
    if f0 > 1 - p >= f1:
        return "PE"
    return None


def c70_vol_clustering(x: Ctx):
    b = x.today
    n = _n(b)
    if n < 62:
        return None
    r = np.abs(np.diff(np.log(b.c[n - 61:n])))
    if r.std() == 0:
        return None
    ac = float(np.corrcoef(r[:-1], r[1:])[0, 1])
    a = ind.atr(b.h[:n], b.l[:n], b.c[:n], int(P["atr_1m_n"]))
    if not a or not np.isfinite(ac) or ac < P["cluster_ac"] or b.h[n] - b.l[n] < P["cluster_bar_atr"] * a:
        return None
    return "CE" if b.c[n] > b.o[n] else "PE" if b.c[n] < b.o[n] else None


def _zscore(c: np.ndarray, m: int, i: int) -> float | None:
    if i < m:
        return None
    w = c[i - m:i]
    sd = w.std()
    return float((c[i] - w.mean()) / sd) if sd > 0 else None


def c73_statistical_breakout(x: Ctx):
    c, m = x.today.c, int(P["stat_bars"])
    n = len(c) - 1
    z1, z0 = _zscore(c, m, n), _zscore(c, m, n - 1)
    if z1 is None or z0 is None:
        return None
    k = P["stat_sd"]
    return "CE" if z0 <= k < z1 else "PE" if z0 >= -k > z1 else None


def c74_adaptive_momentum(x: Ctx):
    src = x.mtf if x.mtf is not None and len(x.mtf) else x.today
    c, t = src.c, src.t
    n = len(c) - 1
    if n < int(P["rv_long"]) + 40:
        return None
    rvs = [_rv(c[:i + 1], int(P["rv_short"]), t[:i + 1]) for i in range(n - int(P["rv_long"]), n + 1)]
    if any(v is None for v in rvs):
        return None
    cur = rvs[-1]
    lo, hi = np.percentile(rvs[:-1], [33.3, 66.7])
    look = P["adapt_grid"][0 if cur <= lo else 2 if cur >= hi else 1]
    m1, m0 = c[n] - c[n - look], c[n - 1] - c[n - 1 - look]
    return "CE" if m0 <= 0 < m1 else "PE" if m0 >= 0 > m1 else None


# -------------------------------------------------------------------- VWAP
def _avwap(b: Bars, i: int) -> np.ndarray | None:
    s = Bars(b.t[i:], b.o[i:], b.h[i:], b.l[i:], b.c[i:], b.v[i:])
    vw, _ = _vwap_series(s)
    return vw


def d87_anchored_vwap(x: Ctx):
    b = x.today
    n = _n(b)
    sh, sl = _swings(b)
    if sl:
        av = _avwap(b, sl[-1][0])
        if av is not None and b.l[n] <= av[-1] < b.c[n] and b.c[n] > b.o[n]:
            return "CE"
    if sh:
        av = _avwap(b, sh[-1][0])
        if av is not None and b.h[n] >= av[-1] > b.c[n] and b.c[n] < b.o[n]:
            return "PE"
    return None


def d88_vwap_confluence(x: Ctx):
    b = x.today
    n = _n(b)
    a = _atr(b)
    vw, _ = _vwap_series(b)
    _, sl = _swings(b)
    sh, _ = _swings(b)
    if not a or vw is None:
        return None
    for pts in (sl, sh):
        if not pts:
            continue
        av = _avwap(b, pts[-1][0])
        if av is None or abs(av[-1] - vw[n]) > P["confluence_atr"] * a:
            continue
        top, bot = max(av[-1], vw[n]), min(av[-1], vw[n])
        if b.l[n] <= top < b.c[n] and b.c[n] > b.o[n]:
            return "CE"
        if b.h[n] >= bot > b.c[n] and b.c[n] < b.o[n]:
            return "PE"
    return None


# ------------------------------------------------- regime / statistical
def e102_htf_level(x: Ctx):
    b = x.today
    a = _atr(b)
    if not a or not x.prev_days:
        return None
    days = x.prev_days[-5:]
    highs = [float(d.h.max()) for _, d in days]
    lows = [float(d.l.min()) for _, d in days]
    n = _n(b)
    rng, up, dn = _wicks(b, n)
    if rng <= 0:
        return None
    t = P["touch_atr"] * a
    if any(b.h[n] >= lv - t and b.c[n] < lv for lv in highs) and up >= P["rej_wick"] * rng:
        return "PE"
    if any(b.l[n] <= lv + t and b.c[n] > lv for lv in lows) and dn >= P["rej_wick"] * rng:
        return "CE"
    return None


def _adx_at(b: Bars, i: int) -> float | None:
    return ind.adx(b.h[:i + 1], b.l[:i + 1], b.c[:i + 1], int(P["adx_n"]))


def e106_range_to_trend(x: Ctx):
    b = x.today
    n = _n(b)
    q, w = int(P["adx_quiet_bars"]), int(P["adx_quiet_within"])
    if n < q + w + 2 * int(P["adx_n"]) + 2:
        return None
    ax = [_adx_at(b, i) for i in range(n - q - w, n + 1)]
    if any(v is None for v in ax) or not (ax[-2] <= P["adx_hi"] < ax[-1]):
        return None
    run = best = 0
    for v in ax[:-1]:
        run = run + 1 if v < P["adx_lo"] else 0
        best = max(best, run)
    if best < q:
        return None
    return "CE" if b.c[n] > b.c[n - 10] else "PE"


def e109_mean_reversion(x: Ctx):
    b = x.today
    c, m = b.c, int(P["stat_bars"])
    n = len(c) - 1
    z1, z0 = _zscore(c, m, n), _zscore(c, m, n - 1)
    ax = _adx_at(b, n) if n > 2 * int(P["adx_n"]) else None
    if z1 is None or z0 is None or ax is None or ax >= P["adx_lo"]:
        return None
    k = P["mr_z"]
    return "CE" if z0 > -k >= z1 else "PE" if z0 < k <= z1 else None


def e110_change_point(x: Ctx):
    c = x.today.c
    if len(c) < 62:
        return None
    r = np.diff(np.log(c))
    sp = sn = 0.0
    hit = None
    for i in range(60, len(r)):
        sd = r[i - 60:i].std()
        if sd <= 0:
            continue
        z = (r[i] - r[i - 60:i].mean()) / sd
        sp, sn = max(0.0, sp + z - P["cusum_k"]), max(0.0, sn - z - P["cusum_k"])
        hit = None
        if sp > P["cusum_h"]:
            hit, sp, sn = "CE", 0.0, 0.0
        elif sn > P["cusum_h"]:
            hit, sp, sn = "PE", 0.0, 0.0
    return hit


def _trend_state(c: np.ndarray) -> int:
    k = int(P["rv_short"])
    if len(c) < 2 * k + 2:
        return 0
    r = np.diff(np.log(c[-2 * k - 1:]))
    sd = r[:k].std()
    if sd <= 0:
        return 0
    z = r[k:].sum() / (sd * np.sqrt(k))
    return 1 if z >= P["trend_z"] else -1 if z <= -P["trend_z"] else 0


def e111_regime_switch(x: Ctx):
    c = x.today.c
    s1, s0 = _trend_state(c), _trend_state(c[:-1])
    if s1 == s0 or s1 == 0:
        return None
    return "CE" if s1 > 0 else "PE"


_STAT_CACHE: dict = {}


def _state(b: Bars, vw: np.ndarray, i: int) -> tuple:
    return (int(b.c[i] > b.c[i - 5]), int(b.c[i] > vw[i]))


def _bayes_table(x: Ctx) -> dict:
    key = ("bayes", x.inst, x.prev_days[-1][0] if x.prev_days else None, len(x.prev_days))
    if key in _STAT_CACHE:
        return _STAT_CACHE[key]
    tab: dict = {}
    k = int(P["bayes_n"])
    for _d, b in x.prev_days:
        vw, _ = _vwap_series(b)
        if vw is None:
            continue
        for i in range(5, len(b) - k):
            s = _state(b, vw, i)
            up, tot = tab.get(s, (0, 0))
            tab[s] = (up + int(b.c[i + k] > b.c[i]), tot + 1)
    _STAT_CACHE.clear()
    _STAT_CACHE[key] = tab
    return tab


def e112_bayes_direction(x: Ctx):
    b = x.today
    n = _n(b)
    vw, _ = _vwap_series(b)
    if vw is None or n < 7 or not x.prev_days:
        return None
    s, s0 = _state(b, vw, n), _state(b, vw, n - 1)
    if s == s0:
        return None
    up, tot = _bayes_table(x).get(s, (0, 0))
    if tot < int(P["bayes_min"]):
        return None
    pr = (up + 1) / (tot + 2)
    return "CE" if pr >= P["bayes_p"] else "PE" if pr <= 1 - P["bayes_p"] else None


def _brk_table(x: Ctx) -> dict:
    key = ("brk", x.inst, x.prev_days[-1][0] if x.prev_days else None, len(x.prev_days))
    if key in _STAT_CACHE:
        return _STAT_CACHE[key]
    w, f = int(P["brk_bars"]), int(P["brk_fwd"])
    tab: dict = {}
    for _d, b in x.prev_days:
        vw, _ = _vwap_series(b)
        if vw is None:
            continue
        for i in range(w + 1, len(b) - f):
            for side, hit in (("CE", b.c[i] > b.h[i - w:i].max() and b.c[i - 1] <= b.h[i - w - 1:i - 1].max()),
                              ("PE", b.c[i] < b.l[i - w:i].min() and b.c[i - 1] >= b.l[i - w - 1:i - 1].min())):
                if not hit:
                    continue
                s = (side, int(b.c[i] > vw[i]))
                ok = b.c[i + f] > b.c[i] if side == "CE" else b.c[i + f] < b.c[i]
                g, t = tab.get(s, (0, 0))
                tab[s] = (g + int(ok), t + 1)
    _STAT_CACHE[key] = tab
    return tab


def e113_breakout_probability(x: Ctx):
    b = x.today
    n, w = _n(b), int(P["brk_bars"])
    vw, _ = _vwap_series(b)
    if vw is None or n < w + 2 or not x.prev_days:
        return None
    side = None
    if b.c[n] > b.h[n - w:n].max() and b.c[n - 1] <= b.h[n - w - 1:n - 1].max():
        side = "CE"
    elif b.c[n] < b.l[n - w:n].min() and b.c[n - 1] >= b.l[n - w - 1:n - 1].min():
        side = "PE"
    if not side:
        return None
    g, t = _brk_table(x).get((side, int(b.c[n] > vw[n])), (0, 0))
    return side if t >= int(P["brk_min"]) and g / t >= P["brk_rate"] else None


def e114_anomaly(x: Ctx):
    b = x.today
    n = _n(b)
    if n < 1 or len(x.prev_days) < int(P["avg_days_min"]):
        return None
    m, win = ist_min(b.t[n]), int(P["anom_win"])
    rets, vols = [], []
    for _d, d in x.prev_days[-int(P["avg_days"]):]:
        mins = np.array([ist_min(t) for t in d.t])
        for i in np.where(np.abs(mins - m) <= win)[0]:
            if i > 0 and d.c[i - 1] > 0:
                rets.append(np.log(d.c[i] / d.c[i - 1]))
                vols.append(d.v[i])
    if len(rets) < 20 or np.std(rets) <= 0:
        return None
    z = (np.log(b.c[n] / b.c[n - 1]) - np.mean(rets)) / np.std(rets)
    if abs(z) < P["anom_sd"] or b.v[n] <= np.mean(vols):
        return None
    return "CE" if z > 0 else "PE"


def e116_time_of_day(x: Ctx):
    b = x.today
    n = _n(b)
    q = int(P["tod_bucket"])
    m = ist_min(b.t[n]) + 1 - x.open_min
    if m <= 0 or m % q or len(x.prev_days) < int(P["tod_min_days"]):
        return None
    s, e = x.open_min + m, x.open_min + m + q
    rs = []
    for _d, d in x.prev_days:
        mins = np.array([ist_min(t) for t in d.t])
        i0, i1 = np.where(mins == s - 1)[0], np.where(mins == e - 1)[0]
        if len(i0) and len(i1) and d.c[i0[0]] > 0:
            rs.append(np.log(d.c[i1[0]] / d.c[i0[0]]))
    if len(rs) < int(P["tod_min_days"]) or np.std(rs) <= 0:
        return None
    t = np.mean(rs) / (np.std(rs, ddof=1) / np.sqrt(len(rs)))
    return "CE" if t >= P["tod_t"] else "PE" if t <= -P["tod_t"] else None


def e124_sequence(x: Ctx):
    b = x.today
    n = _n(b)
    if n < 4:
        return None
    inside = b.h[n - 1] <= b.h[n - 2] and b.l[n - 1] >= b.l[n - 2]
    if not inside:
        return None
    if b.c[n - 4] < b.c[n - 3] < b.c[n - 2] and b.c[n] > b.h[n - 1]:
        return "CE"
    if b.c[n - 4] > b.c[n - 3] > b.c[n - 2] and b.c[n] < b.l[n - 1]:
        return "PE"
    return None


def cr31_us_session(x: Ctx):
    s, k = P["us_range"]
    r = R._range(x.today, int(k), int(s))
    if not r or len(x.today) - 1 <= r[2] or ist_min(x.today.t[-1]) >= int(P["us_end"]):
        return None
    return _break(x, r[0], r[1])


EXT_DETECTORS = {
    "A3": a3_drive_pullback, "A10": a10_open_vol_expansion, "A12": a12_open_accel,
    "A13": a13_open_rejection, "A15": a15_or_compression, "A18": a18_first_hour_reversal,
    "B26": b26_support_rejection, "B27": b27_resistance_rejection, "B28": b28_zone_reaction,
    "B34": b34_failed_auction, "B35": b35_liquidity_sweep, "B36": b36_double_top,
    "B37": b37_double_bottom, "B38": b38_trend_exhaustion, "B39": b39_structure_shift,
    "B42": b42_compression_expansion, "B43": b43_micro_breakout, "B47": b47_order_block,
    "B48": b48_fvg, "B50": b50_accept_reject, "C55": c55_volume_exhaustion,
    "C57": c57_vol_expansion_cont, "C59": c59_momentum_divergence, "C60": c60_accel_breakout,
    "C61": c61_trend_day, "C62": c62_vol_shock_reversal, "C65": c65_vol_regime_transition,
    "C67": c67_price_velocity, "C69": c69_trend_persistence, "C70": c70_vol_clustering,
    "C73": c73_statistical_breakout, "C74": c74_adaptive_momentum, "D87": d87_anchored_vwap,
    "D88": d88_vwap_confluence, "E102": e102_htf_level, "E106": e106_range_to_trend,
    "E109": e109_mean_reversion, "E110": e110_change_point, "E111": e111_regime_switch,
    "E112": e112_bayes_direction, "E113": e113_breakout_probability, "E114": e114_anomaly,
    "E116": e116_time_of_day, "E124": e124_sequence, "CR31": cr31_us_session,
    "CR6": c60_accel_breakout, "CR9": b42_compression_expansion, "CR13": b28_zone_reaction,
    "CR14": b38_trend_exhaustion, "CR17": b26_support_rejection, "CR18": b27_resistance_rejection,
    "CR19": b39_structure_shift, "CR20": e109_mean_reversion,
}
EXT_ALIASES = {"CR6": "C60", "CR9": "B42", "CR13": "B28", "CR14": "B38", "CR17": "B26",
               "CR18": "B27", "CR19": "B39", "CR20": "E109"}
EXT_ONCE = {"A3", "A10", "A13", "A15", "A18", "CR31"}

_C = "C"
EXT_PROVENANCE = [
    ("a3_def", "A2 drive in the first 5 bars; first later bar touching VWAP or EMA9 while all lows hold 50% of the drive; entry on the first close beyond that bar", _C, "A3", "rule: 'first pullback to VWAP/EMA9 holding 50%'"),
    ("a10_mult", "first-15m range >= 1.5x", "A", "A10", "rule text"),
    ("avg_days", "average of the last 20 completed sessions (at least 10)", _C, "A10 A15 E114", "rule: '20-day avg'; minimum 10 is a choice"),
    ("a12_def", "3 consecutive same-colour 1m bars, each with a larger body and volume, within the first 30 min", "A", "A12", "rule text"),
    ("a13_def", "first 15 min as one candle: wick >= 60% of its range; entry on a close through the bar that made that extreme", _C, "A13", "rule: '60% of range at day extreme'"),
    ("a15_mult", "OR width < 0.5x", "A", "A15", "rule text"),
    ("a18_def", "high (low) beyond the 60-min IB within 3 bars, first close back inside", _C, "A18", "rule: 'sweep then close back inside'"),
    ("level_cluster_atr", "support/resistance = 2 swing points within 0.15x ATR", _C, "B26 B27 CR17 CR18", "rule: 'swing low cluster'"),
    ("touch_atr", "touch = within 0.10x ATR", _C, "B26 B27 E102 CR17 CR18", ""),
    ("rej_wick", "wick >= 50% of the bar range", "A", "B26 B27 E102 CR17 CR18", "rule text (B26)"),
    ("zone_def", "base = >= 2 bars of range <= 0.5x ATR; impulse >= 1.5x ATR; most recent impulse in 60 bars", _C, "B28 CR13", "impulse 1.5x is rule text; base size is a choice"),
    ("b34_def", "new session extreme on volume below the previous 5 bars' mean, close back inside within 2 bars", _C, "B34", "'falling volume' measure is a choice"),
    ("equal_level_atr", "equal highs/lows = 2 swing points within 0.10x ATR", _C, "B35", ""),
    ("dbl_atr", "two swings within 0.15x ATR", "A", "B36 B37", "rule text"),
    ("b38_def", "5 rising (falling) swing highs (lows), max |close-EMA20| over 10 bars >= 2.5x ATR, RSI(14) divergence at the last two swings, close through the last opposite swing", _C, "B38 CR14", "leg count = swing count is a choice"),
    ("b39_def", "close through the last swing low (high) before the session high (low)", _C, "B39 CR19", "CHoCH per Phase 0 definitions"),
    ("b42_def", "10-bar range < 0.6x ATR then bar range >= 1.5x ATR (ATR excludes the bar)", "A", "B42 CR9", "rule text"),
    ("b43_def", "1m swing_points(2,2) break with 3m EMA20 slope in the same direction", _C, "B43", "'3m trend' measure is a choice"),
    ("b47_def", "BOS = close through the last swing high (low); OB = last opposite-colour candle before it; first return, rejection close beyond the OB", _C, "B47", "Phase 0 definition"),
    ("b48_def", "most recent 3-candle gap in 30 bars; first return holds the gap midpoint and closes back beyond it", _C, "B48", "Phase 0 definition"),
    ("b50_def", "levels = previous day high/low; acceptance 3 closes beyond, rejection wick beyond and close back", _C, "B50", "level choice"),
    ("c55_def", "volume >= 4x the previous 20 bars at the session extreme, next bar inside or opposite colour", _C, "C55", "4x is rule text; 20-bar base is a choice"),
    ("c57_def", "ATR(14) rising 3 bars, a 20-bar breakout in the last 10 bars, entry on the first counter bar's break", _C, "C57", "'squeeze break' measured as a 20-bar breakout"),
    ("c59_def", "RSI(14) divergence at the last two swings, close through the last opposite swing", _C, "C59", ""),
    ("c60_def", "bar range >= 2x ATR, close in the top 20% and above the 20-bar high", _C, "C60 CR6", "20-bar high is a choice"),
    ("c61_def", "open within 10% of the day's range from the low (high); every close after 10:30 above (below) VWAP; EMA9 pullback then break", _C, "C61", "10:30 is rule text"),
    ("c62_def", "bar range >= 3x ATR, next 2 bars fail to extend", "A", "C62", "rule text"),
    ("c65_def", "realized vol 20 vs 100 bars crossing 1.5x; direction of the 20-bar return", _C, "C65", "catalogue calls this a context filter; entry on transition is an experimental interpretation"),
    ("c67_def", "5-bar points/min crossing 2x the 60-bar median", "A", "C67", "rule text"),
    ("c69_def", "share of the last 60 closes above VWAP crossing 80% (below 20% for PE)", _C, "C69", "context filter used as entry on crossing"),
    ("c70_def", "lag-1 autocorrelation of |returns| over 60 bars >= 0.2 and a bar range >= 1.5x ATR", _C, "C70", "GARCH-like persistence approximated"),
    ("c73_def", "close crossing mean + 2 sd of the previous 60 closes", "A", "C73", "rule text"),
    ("c74_def", "lookback 30/15/5 bars for low/normal/high 20-bar realized vol terciles over 100 bars; momentum sign change", _C, "C74", "pre-registered grid"),
    ("d87_def", "AVWAP anchored at the latest confirmed swing low (CE) / high (PE); rejection close", _C, "D87", "anchor choice"),
    ("d88_def", "session VWAP and swing AVWAP within 0.1x ATR; reaction close", "A", "D88", "0.1x is rule text; anchor is C as D87"),
    ("e102_def", "levels = last 5 sessions' highs/lows; wick rejection", _C, "E102", "'60m/daily swing' simplified to daily extremes"),
    ("e106_def", "ADX(14) on 1m crosses 25 after 30 consecutive bars < 20 within the window; direction of the 10-bar change", _C, "E106", "direction measure is a choice"),
    ("e109_def", "z of close vs previous 60 closes crossing -/+2.5 while ADX(14) < 20", _C, "E109 CR20", "RANGING = ADX < 20 is a choice"),
    ("e110_def", "two-sided CUSUM on 60-bar standardized 1m returns, k=0.5, h=5", _C, "E110", "threshold pre-registered"),
    ("e111_def", "2-state trend model: 20-bar return z >= 1.5 vs the prior 20 bars' vol; entry on transition", _C, "E111", ""),
    ("e112_def", "state = (5-bar up, above VWAP); P(up in 10 bars) with Beta(1,1) prior from previous sessions only; >= 0.6 CE, <= 0.4 PE, >= 30 samples", _C, "E112", "Phase 0 definition"),
    ("e113_def", "20-bar breakout success (close 10 bars later beyond) by side and VWAP state from previous sessions; >= 55% with >= 30 samples", _C, "E113", ""),
    ("e114_def", "1m log return >= 4 sd vs the same minute (+/-2) over 20 sessions, volume above that minute's mean", _C, "E114", "4 sd is rule text"),
    ("e116_def", "at each 15-min bucket start, mean bucket return over >= 20 previous sessions with |t| >= 2", _C, "E116", "walk-forward out of sample"),
    ("e124_def", "3 higher (lower) closes + inside bar, close beyond the inside bar", "A", "E124", "rule text example"),
    ("cr31_def", "range of 18:30-18:59, break before 21:00", _C, "CR31", "18:30-21:00 is rule text; range length is a choice"),
    ("ext_once", "opening/session rules fire once per book per day", _C, "A3 A10 A13 A15 A18 CR31", ""),
]
