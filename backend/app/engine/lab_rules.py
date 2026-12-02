"""Option Buying Lab rules v1: pure detectors for the stage-1 ACTIVE PAPER catalogue rows.

Every detector looks only at COMPLETED bars of the underlying (futures/index) series
and returns "CE", "PE" or None for the bar that just closed. No I/O, no future data.

Inputs (``Ctx``): today's session 1-min bars, today's completed 3-min bars, the
previous sessions' bars (for levels, daily ATR, volume profile, same-minute volume)
and the instrument's session open minute. Parameters not spelled out in the
catalogue rule are fixed here (``P``) and versioned with the policy; they are never
tuned after results are seen.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from app.analysis import indicators as ind
from app.analysis import structure as stx
from app.execution import base_breakout

P = {
    "vol_mult": 1.5,          # A1/B23/B24: bar volume >= 1.5x the previous bars' mean
    "vol_base_bars": 20,      # bars in that mean
    "vol_confirm_mult": 1.5,  # A16/C56/D84/CR1 "with volume" (multiplier not given by the rule)
    "gap_min_pct": 0.3,       # A4/A5/A6/CR16
    "gap_open_min_pct": 0.3,  # A7/CR15 "gap open" (threshold not given by the rule)
    "failed_bars": 3,         # A9/CR11: back inside within 3 bars
    "atr_1m_n": 14,           # 1-min ATR period for retest tolerances
    "engulf_extreme_bars": 20, "engulf_vwap_sd": 1.0,
    "bb_period": 20, "bb_sd": 2.0, "keltner_atr_n": 20,
    "vwap_dev_sd": 2.0,
    "poc_wick_frac": 0.5,
    "or_bars": 15,            # A1/A9/A14: 15-min opening range
    "ib_bars": 60,            # A16: first 60 minutes
    "drive_bars": 5,          # A2: 09:15-09:19
    "drive_atr_mult": 0.6,
    "drive_retrace": 0.30,
    "daily_atr_n": 14,
    "retest_atr": {"A14": 0.10, "B25": 0.15},
    "swing": (3, 3),
    "engulf_vol": 1.3,
    "relvol_mult": 3.0, "relvol_days": 10,
    "squeeze_lookback": 50, "keltner_mult": 1.5,
    "vwap_below_bars": 15,
    "va_pct": 0.70, "vp_bins": 50,
    "cr_or": [(540, 30), (1050, 30)],   # CR1/CR11: 09:00-09:29 and 17:30-17:59 IST ranges
}


@dataclass
class Bars:
    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    v: np.ndarray

    @staticmethod
    def of(cs) -> "Bars":
        a = lambda k: np.array([float(getattr(x, k) or 0.0) for x in cs], dtype=float)  # noqa: E731
        return Bars(a("time"), a("open"), a("high"), a("low"), a("close"), a("volume"))

    def __len__(self) -> int:
        return len(self.c)


@dataclass
class Ctx:
    inst: str
    exchange: str
    open_min: int                 # session open, IST minutes (NSE/BSE 555, MCX 540)
    today: Bars                   # today's completed session 1-min bars
    b3: Bars                      # today's completed 3-min bars
    new3: bool                    # a 3-min bar completed with the last 1-min bar
    prev_days: list = field(default_factory=list)   # [(day, Bars)] oldest -> newest, completed sessions
    mtf: Bars | None = None       # recent completed 1-min bars incl. earlier sessions (E101)
    prev_missing: bool = False    # the latest session was simulated/incomplete: no previous-day levels
    opt: dict | None = None       # option series per side (lab_rules_opt), live chain only

    @property
    def prev(self) -> dict | None:
        if not self.prev_days or self.prev_missing:
            return None
        b = self.prev_days[-1][1]
        return {"open": b.o[0], "high": b.h.max(), "low": b.l.min(), "close": b.c[-1]}


def ist_min(ts: float) -> int:
    return int(((ts + 19800) % 86400) // 60)


def _vol_ok(b: Bars, k: float | None = None, i: int = -1) -> bool:
    k = P["vol_mult"] if k is None else k
    n = len(b) + i if i < 0 else i
    m = int(P["vol_base_bars"])
    if n < m:
        return False
    base = b.v[n - m:n]
    return base.mean() > 0 and b.v[n] >= k * base.mean()


def _atr(b: Bars, n: int | None = None) -> float | None:
    n = int(P["atr_1m_n"]) if n is None else n
    return ind.atr(b.h, b.l, b.c, n) if len(b) > n else None


def _cross_up(c: np.ndarray, lvl: float) -> bool:
    return len(c) >= 2 and c[-2] <= lvl < c[-1]


def _cross_dn(c: np.ndarray, lvl: float) -> bool:
    return len(c) >= 2 and c[-2] >= lvl > c[-1]


def _range(b: Bars, n: int, start_min: int | None = None):
    """(high, low, end index) of the first ``n`` bars from ``start_min``; None unless all present."""
    if not len(b):
        return None
    m = np.array([ist_min(t) for t in b.t])
    s = m[0] if start_min is None else start_min
    idx = np.where((m >= s) & (m < s + n))[0]
    if len(idx) != n or (start_min is None and m[0] != s):
        return None
    return float(b.h[idx].max()), float(b.l[idx].min()), int(idx[-1])


def _opening_range(x: Ctx, n: int):
    r = _range(x.today, n, x.open_min)
    return r if r and len(x.today) - 1 > r[2] else None   # only bars after the range


def _gap_pct(x: Ctx) -> float | None:
    p = x.prev
    if not p or not p["close"] or not len(x.today) or ist_min(x.today.t[0]) != x.open_min:
        return None
    return (x.today.o[0] - p["close"]) / p["close"] * 100.0


def _vwap_series(b: Bars):
    if not len(b) or b.v.sum() <= 0:
        return None, None
    tp = (b.h + b.l + b.c) / 3.0
    cv = np.cumsum(b.v)
    if cv[-1] <= 0:
        return None, None
    with np.errstate(invalid="ignore", divide="ignore"):
        vw = np.cumsum(tp * b.v) / cv
        var = np.cumsum(b.v * tp * tp) / cv - vw * vw
    return vw, np.sqrt(np.clip(var, 0, None))


def a2_skip_reason(x: Ctx) -> str | None:
    """Why A2 cannot be evaluated at the end of its drive window (journalled as SKIPPED)."""
    b = x.today
    if [ist_min(t) for t in b.t] != list(range(x.open_min, x.open_min + P["drive_bars"])):
        return "incomplete drive window"
    if daily_atr(x.prev_days, P["daily_atr_n"]) is None:
        return "no daily ATR"
    return None


def daily_atr(prev_days: list, n: int = 14) -> float | None:
    """Wilder ATR(n) seed over the previous n completed sessions (n+1 sessions needed)."""
    if len(prev_days) < n + 1:
        return None
    d = [(b.h.max(), b.l.min(), b.c[-1]) for _, b in prev_days[-(n + 1):]]
    tr = [max(h - lo, abs(h - d[i][2]), abs(lo - d[i][2])) for i, (h, lo, _c) in enumerate(d[1:])]
    return float(np.mean(tr))


# ------------------------------------------------------------------ opening / gap
def a1_orb(x: Ctx):
    r = _opening_range(x, P["or_bars"])
    if not r:
        return None
    c = x.today.c
    if _cross_up(c, r[0]) and _vol_ok(x.today):
        return "CE"
    if _cross_dn(c, r[1]) and _vol_ok(x.today):
        return "PE"
    return None


def a2_drive(x: Ctx):
    b = x.today
    if len(b) != P["drive_bars"] or ist_min(b.t[0]) != x.open_min \
            or [ist_min(t) for t in b.t] != list(range(x.open_min, x.open_min + P["drive_bars"])):
        return None
    atr = daily_atr(x.prev_days, P["daily_atr_n"])
    if not atr:
        return None
    o, c, hx, lx = b.o[0], b.c[-1], b.h.max(), b.l.min()
    k, r = P["drive_atr_mult"], P["drive_retrace"]
    if c - o >= k * atr and hx - c <= r * (hx - o):
        return "CE"
    if o - c >= k * atr and c - lx <= r * (o - lx):
        return "PE"
    return None


def _first5(x: Ctx):
    r = _range(x.today, 5, x.open_min)
    if not r or len(x.today) - 1 <= r[2]:
        return None
    return r, x.today.o[0], x.today.c[r[2]]


def a4_gap_up(x: Ctx):
    g, f, p = _gap_pct(x), _first5(x), x.prev
    if g is None or f is None or g < P["gap_min_pct"]:
        return None
    (h5, l5, _), o5, c5 = f
    return "CE" if c5 > o5 and l5 > p["high"] and _cross_up(x.today.c, h5) else None


def a5_gap_down(x: Ctx):
    g, f, p = _gap_pct(x), _first5(x), x.prev
    if g is None or f is None or g > -P["gap_min_pct"]:
        return None
    (h5, l5, _), o5, c5 = f
    return "PE" if c5 < o5 and h5 < p["low"] and _cross_dn(x.today.c, l5) else None


def gap_cont(x: Ctx):
    return a4_gap_up(x) or a5_gap_down(x)


def a6_gap_fill(x: Ctx):
    """Gap >= 0.3% that does not extend: the 15-min range closes back past the open;
    enter toward the previous close on the break of the opening range."""
    g, r = _gap_pct(x), _opening_range(x, P["or_bars"])
    if g is None or not r:
        return None
    o, c_or, c = x.today.o[0], x.today.c[r[2]], x.today.c
    if g >= P["gap_min_pct"] and c_or < o and _cross_dn(c, r[1]):
        return "PE"
    if g <= -P["gap_min_pct"] and c_or > o and _cross_up(c, r[0]):
        return "CE"
    return None


def a7_gap_reversal(x: Ctx):
    g, p = _gap_pct(x), x.prev
    if g is None or len(x.today) < 2:
        return None
    c = x.today.c
    if g >= P["gap_open_min_pct"] and _cross_dn(c, p["close"]):
        return "PE"
    if g <= -P["gap_open_min_pct"] and _cross_up(c, p["close"]):
        return "CE"
    return None


def a8_first_pullback(x: Ctx):
    """First 3-bar pullback (3 lower highs / higher lows) after a new day high/low that
    holds EMA20; signal on the close beyond the pullback. ONCE_PER_DAY keeps it the first."""
    b = x.today
    if len(b) < 25:
        return None
    e = ind.ema_series(b.c, 20)
    n = len(b) - 1
    pb = slice(n - 3, n)
    k = n - 4
    if b.h[k] >= b.h[:k + 1].max() and all(b.h[i] < b.h[i - 1] for i in range(n - 3, n)) \
            and (b.l[pb] >= e[pb]).all() and b.c[n] > b.h[pb].max():
        return "CE"
    if b.l[k] <= b.l[:k + 1].min() and all(b.l[i] > b.l[i - 1] for i in range(n - 3, n)) \
            and (b.h[pb] <= e[pb]).all() and b.c[n] < b.l[pb].min():
        return "PE"
    return None


def _failed(c: np.ndarray, hi: float, lo: float, start: int):
    """Close beyond the range then back inside within 3 bars -> opposite side."""
    n = len(c) - 1
    if n - 1 < start or not (lo <= c[n] <= hi):
        return None
    run = 0
    j = n - 1
    while j >= start and c[j] > hi:
        run += 1
        j -= 1
    if 1 <= run <= P["failed_bars"] and (j < start or c[j] <= hi):
        return "PE"
    run, j = 0, n - 1
    while j >= start and c[j] < lo:
        run += 1
        j -= 1
    if 1 <= run <= P["failed_bars"] and (j < start or c[j] >= lo):
        return "CE"
    return None


def a9_or_failed(x: Ctx):
    r = _opening_range(x, P["or_bars"])
    return _failed(x.today.c, r[0], r[1], r[2] + 1) if r else None


def _retest(b: Bars, lvl_up: float | None, lvl_dn: float | None, tol: float, start: int):
    """Breakout earlier (after ``start``), previous bar retested the level within ``tol`` and
    closed back in the break direction; the last bar closes beyond the retest bar."""
    n = len(b) - 1
    if n - 2 < start:
        return None
    if lvl_up is not None and (b.c[start:n - 1] > lvl_up).any() and b.l[n - 1] <= lvl_up + tol \
            and b.c[n - 1] > lvl_up and b.c[n] > b.h[n - 1]:
        return "CE"
    if lvl_dn is not None and (b.c[start:n - 1] < lvl_dn).any() and b.h[n - 1] >= lvl_dn - tol \
            and b.c[n - 1] < lvl_dn and b.c[n] < b.l[n - 1]:
        return "PE"
    return None


def a14_or_retest(x: Ctx):
    r, atr = _opening_range(x, P["or_bars"]), _atr(x.today)
    if not r or not atr:
        return None
    return _retest(x.today, r[0], r[1], P["retest_atr"]["A14"] * atr, r[2] + 1)


def a16_ib(x: Ctx):
    r = _opening_range(x, P["ib_bars"])
    if not r:
        return None
    if _cross_up(x.today.c, r[0]) and _vol_ok(x.today, P["vol_confirm_mult"]):
        return "CE"
    if _cross_dn(x.today.c, r[1]) and _vol_ok(x.today, P["vol_confirm_mult"]):
        return "PE"
    return None


# ----------------------------------------------------------------- structure
def _swings(b: Bars):
    left, right = P["swing"]
    sh, sl = stx.swing_points(b.h[:-1], b.l[:-1], left, right)   # confirmed before the last bar
    return sh, sl


def b21_hh_hl(x: Ctx):
    sh, sl = _swings(x.today)
    if len(sh) < 2 or len(sl) < 2:
        return None
    if sh[-1][1] > sh[-2][1] and sl[-1][1] > sl[-2][1] and sl[-1][0] > sh[-2][0] \
            and _cross_up(x.today.c, sh[-1][1]):
        return "CE"
    return None


def b22_lh_ll(x: Ctx):
    sh, sl = _swings(x.today)
    if len(sh) < 2 or len(sl) < 2:
        return None
    if sh[-1][1] < sh[-2][1] and sl[-1][1] < sl[-2][1] and sh[-1][0] > sl[-2][0] \
            and _cross_dn(x.today.c, sl[-1][1]):
        return "PE"
    return None


def b23_swing_high(x: Ctx):
    sh, _ = _swings(x.today)
    return "CE" if sh and _cross_up(x.today.c, sh[-1][1]) and _vol_ok(x.today) else None


def b24_swing_low(x: Ctx):
    _, sl = _swings(x.today)
    return "PE" if sl and _cross_dn(x.today.c, sl[-1][1]) and _vol_ok(x.today) else None


def swing_break(x: Ctx):
    return b23_swing_high(x) or b24_swing_low(x)


def b25_breakout_retest(x: Ctx):
    b, atr = x.today, _atr(x.today)
    if len(b) < 12 or not atr:
        return None
    sh, sl = stx.swing_points(b.h[:-2], b.l[:-2], *P["swing"])
    up = sh[-1] if sh else None
    dn = sl[-1] if sl else None
    return _retest(b, up[1] if up else None, None, P["retest_atr"]["B25"] * atr,
                   up[0] + P["swing"][1] + 1 if up else len(b)) or \
        _retest(b, None, dn[1] if dn else None, P["retest_atr"]["B25"] * atr,
                dn[0] + P["swing"][1] + 1 if dn else len(b))


def b30_base_breakdown(x: Ctx):
    from app.models import Candle
    cs = [Candle(time=float(t), open=o, high=h, low=lo, close=c, volume=v)
          for t, o, h, lo, c, v in zip(x.today.t, x.today.o, x.today.h, x.today.l, x.today.c, x.today.v)]
    if not cs:
        return None
    r = base_breakout.detect(cs, cs[-1].time + 60)
    return "PE" if r and r["side"] == "PE" else None


def b31_inside_bar(x: Ctx):
    b = x.b3
    if not x.new3 or len(b) < 3:
        return None
    mh, ml = b.h[-3], b.l[-3]
    if not (b.h[-2] <= mh and b.l[-2] >= ml):
        return None
    return "CE" if b.c[-1] > mh else "PE" if b.c[-1] < ml else None


def b32_engulfing(x: Ctx):
    b = x.today
    if len(b) < 23:
        return None
    vw, sd = _vwap_series(b)
    k = len(b) - 2
    bull = b.c[k - 1] < b.o[k - 1] and b.c[k] > b.o[k] and b.o[k] <= b.c[k - 1] and b.c[k] >= b.o[k - 1]
    bear = b.c[k - 1] > b.o[k - 1] and b.c[k] < b.o[k] and b.o[k] >= b.c[k - 1] and b.c[k] <= b.o[k - 1]
    if not _vol_ok(b, P["engulf_vol"], k):
        return None
    w, z = int(P["engulf_extreme_bars"]) - 1, P["engulf_vwap_sd"]
    lo_ext = b.l[k] <= b.l[k - w:k + 1].min() or (vw is not None and b.l[k] <= vw[k] - z * sd[k])
    hi_ext = b.h[k] >= b.h[k - w:k + 1].max() or (vw is not None and b.h[k] >= vw[k] + z * sd[k])
    if bull and lo_ext and b.c[-1] > b.h[k]:
        return "CE"
    if bear and hi_ext and b.c[-1] < b.l[k]:
        return "PE"
    return None


# ------------------------------------------------------------ momentum / vol
def c54_relvol(x: Ctx):
    b = x.today
    if not len(b) or len(x.prev_days) < P["relvol_days"]:
        return None
    m = ist_min(b.t[-1])
    same = []
    for _, d in x.prev_days[-P["relvol_days"]:]:
        i = np.where(np.array([ist_min(t) for t in d.t]) == m)[0]
        if len(i):
            same.append(d.v[i[0]])
    if len(same) < P["relvol_days"] or np.mean(same) <= 0 or b.v[-1] < P["relvol_mult"] * np.mean(same):
        return None
    rng = b.h[-1] - b.l[-1]
    if rng <= 0:
        return None
    pos = (b.c[-1] - b.l[-1]) / rng
    return "CE" if pos >= 0.75 else "PE" if pos <= 0.25 else None


def c56_squeeze(x: Ctx):
    b = x.today
    n = P["squeeze_lookback"]
    if len(b) < n + 21:
        return None
    w = []
    for j in range(len(b) - n - 1, len(b) - 1):
        up, mid, lo = ind.bollinger(b.c[:j + 1], int(P["bb_period"]), P["bb_sd"])
        w.append((up - lo) if up is not None else np.inf)
    k = len(b) - 2
    if w[-1] > min(w):
        return None
    up, mid, lo = ind.bollinger(b.c[:k + 1], int(P["bb_period"]), P["bb_sd"])
    e = ind.ema_series(b.c[:k + 1], int(P["bb_period"]))[-1]
    atr = ind.atr(b.h[:k + 1], b.l[:k + 1], b.c[:k + 1], int(P["keltner_atr_n"]))
    if atr is None or not (up < e + P["keltner_mult"] * atr and lo > e - P["keltner_mult"] * atr):
        return None
    up2, _, lo2 = ind.bollinger(b.c, int(P["bb_period"]), P["bb_sd"])
    if b.c[-1] > up2 and _vol_ok(b, P["vol_confirm_mult"]):
        return "CE"
    if b.c[-1] < lo2 and _vol_ok(b, P["vol_confirm_mult"]):
        return "PE"
    return None


# --------------------------------------------------------------- VWAP/auction
def _vwap_reclaim(x: Ctx, side: str):
    b = x.today
    vw, _ = _vwap_series(b)
    n = P["vwap_below_bars"]
    if vw is None or len(b) < n + 2:
        return None
    prior = slice(len(b) - n - 2, len(b) - 2)
    if side == "CE" and (b.c[prior] < vw[prior]).all() and b.c[-2] > vw[-2] and b.c[-1] > vw[-1]:
        return "CE"
    if side == "PE" and (b.c[prior] > vw[prior]).all() and b.c[-2] < vw[-2] and b.c[-1] < vw[-1]:
        return "PE"
    return None


def d76_vwap_reclaim(x: Ctx):
    return _vwap_reclaim(x, "CE")


def d77_vwap_breakdown(x: Ctx):
    return _vwap_reclaim(x, "PE")


def d78_vwap_pullback(x: Ctx):
    b = x.today
    vw, _ = _vwap_series(b)
    if vw is None or len(b) < 51:
        return None
    e20, e50 = ind.ema_series(b.c, 20)[-1], ind.ema_series(b.c, 50)[-1]
    if e20 > e50 and b.l[-1] <= vw[-1] < b.c[-1] and b.c[-2] > vw[-2] - 1e-9 and b.l[-2] > vw[-2]:
        return "CE"
    if e20 < e50 and b.h[-1] >= vw[-1] > b.c[-1] and b.h[-2] < vw[-2]:
        return "PE"
    return None


def d79_vwap_dev(x: Ctx):
    b = x.today
    vw, sd = _vwap_series(b)
    if vw is None or len(b) < 30:
        return None
    z = P["vwap_dev_sd"]
    if b.c[-2] > vw[-2] + z * sd[-2] and b.c[-1] <= vw[-1] + z * sd[-1]:
        return "PE"
    if b.c[-2] < vw[-2] - z * sd[-2] and b.c[-1] >= vw[-1] - z * sd[-1]:
        return "CE"
    return None


def _sweep(x: Ctx, side: str):
    p, b = x.prev, x.today
    if not p or len(b) < 4:
        return None
    if side == "PE":
        lvl = p["high"]
        now_ok = b.c[-1] < lvl and b.h[-3:].max() > lvl
        before = b.c[-2] < lvl and b.h[-4:-1].max() > lvl
        return "PE" if now_ok and not before and (b.c[-3:-1] > lvl).sum() < 2 else None
    lvl = p["low"]
    now_ok = b.c[-1] > lvl and b.l[-3:].min() < lvl
    before = b.c[-2] > lvl and b.l[-4:-1].min() < lvl
    return "CE" if now_ok and not before and (b.c[-3:-1] < lvl).sum() < 2 else None


def d82_pdh_sweep(x: Ctx):
    return _sweep(x, "PE")


def d83_pdl_sweep(x: Ctx):
    return _sweep(x, "CE")


def pd_sweep(x: Ctx):
    return d82_pdh_sweep(x) or d83_pdl_sweep(x)


def volume_profile(b: Bars, bins: int | None = None, va: float | None = None):
    """(VAL, POC, VAH) of a session from 1-min bars: volume spread evenly over each bar's
    high-low across ``bins`` price bins; value area grows from the POC to ``va`` of volume."""
    bins, va = bins or P["vp_bins"], va or P["va_pct"]
    if not len(b) or b.v.sum() <= 0:
        return None
    lo, hi = float(b.l.min()), float(b.h.max())
    if hi <= lo:
        return None
    edges = np.linspace(lo, hi, bins + 1)
    vol = np.zeros(bins)
    for h, lw, v in zip(b.h, b.l, b.v):
        i0 = min(bins - 1, int((lw - lo) / (hi - lo) * bins))
        i1 = min(bins - 1, int((h - lo) / (hi - lo) * bins))
        vol[i0:i1 + 1] += v / (i1 - i0 + 1)
    poc = int(vol.argmax())
    a, z, tot = poc, poc, vol[poc]
    while tot < va * vol.sum():
        up = vol[z + 1] if z + 1 < bins else -1
        dn = vol[a - 1] if a - 1 >= 0 else -1
        if up >= dn:
            z += 1
            tot += up
        else:
            a -= 1
            tot += dn
    mid = lambda i: (edges[i] + edges[i + 1]) / 2  # noqa: E731
    return float(edges[a]), float(mid(poc)), float(edges[z + 1])


def d84_value_area(x: Ctx):
    if not x.prev_days or x.prev_missing or len(x.today) < 21:
        return None
    vp = volume_profile(x.prev_days[-1][1])
    if not vp:
        return None
    val, _, vah = vp
    c = x.today.c
    if c[-1] > vah and c[-2] > vah and c[-3] <= vah and _vol_ok(x.today, P["vol_confirm_mult"]):
        return "CE"
    if c[-1] < val and c[-2] < val and c[-3] >= val and _vol_ok(x.today, P["vol_confirm_mult"]):
        return "PE"
    return None


def d85_poc_reject(x: Ctx):
    if not x.prev_days or x.prev_missing or not len(x.today):
        return None
    vp = volume_profile(x.prev_days[-1][1])
    if not vp:
        return None
    poc = vp[1]
    b = x.today
    o, h, lw, c = b.o[-1], b.h[-1], b.l[-1], b.c[-1]
    rng = h - lw
    if rng <= 0:
        return None
    f = P["poc_wick_frac"]
    if lw <= poc < min(o, c) and (min(o, c) - lw) >= f * rng:
        return "CE"
    if h >= poc > max(o, c) and (h - max(o, c)) >= f * rng:
        return "PE"
    return None


# ------------------------------------------------------------------ MTF
def _resample(b: Bars, sec: int) -> np.ndarray:
    out, cur, k0 = [], None, None
    for t, c in zip(b.t, b.c):
        k = int(t) // sec
        if k0 is not None and k != k0:
            out.append(cur)
        k0, cur = k, c
    return np.array(out, dtype=float)   # completed buckets only (the open one is dropped)


def e101_mtf(x: Ctx):
    m = x.mtf if x.mtf is not None and len(x.mtf) else x.today
    c15, c3 = _resample(m, 900), _resample(m, 180)
    if len(c15) < 22 or len(c3) < 22 or len(x.today) < 22:
        return None
    s15 = np.sign(np.diff(ind.ema_series(c15, 20)[-2:]))[0]
    s3 = np.sign(np.diff(ind.ema_series(c3, 20)[-2:]))[0]
    e1 = ind.ema_series(x.today.c, 20)
    c = x.today.c
    if s15 > 0 and s3 > 0 and c[-2] <= e1[-2] and c[-1] > e1[-1]:
        return "CE"
    if s15 < 0 and s3 < 0 and c[-2] >= e1[-2] and c[-1] < e1[-1]:
        return "PE"
    return None


# ------------------------------------------------------------------ CRUDEOIL
def _cr_ranges(x: Ctx):
    for start, n in P["cr_or"]:
        r = _range(x.today, n, start)
        if r and len(x.today) - 1 > r[2]:
            yield r


def cr1_orb(x: Ctx):
    for hi, lo, _ in _cr_ranges(x):
        if _cross_up(x.today.c, hi) and _vol_ok(x.today, P["vol_confirm_mult"]):
            return "CE"
        if _cross_dn(x.today.c, lo) and _vol_ok(x.today, P["vol_confirm_mult"]):
            return "PE"
    return None


def cr2_trend_pullback(x: Ctx):
    b = x.b3
    if not x.new3 or len(b) < 51:
        return None
    e20, e50 = ind.ema_series(b.c, 20), ind.ema_series(b.c, 50)
    if e20[-1] > e50[-1] and b.l[-1] <= e20[-1] < b.c[-1]:
        return "CE"
    if e20[-1] < e50[-1] and b.h[-1] >= e20[-1] > b.c[-1]:
        return "PE"
    return None


def cr11_failed(x: Ctx):
    for hi, lo, end in _cr_ranges(x):
        s = _failed(x.today.c, hi, lo, end + 1)
        if s:
            return s
    return None


# strategy id -> detector; the CRUDEOIL "As X" rows reuse X's detector on CRUDEOIL bars
DETECTORS = {
    "A1": a1_orb, "A2": a2_drive, "A4": a4_gap_up, "A5": a5_gap_down, "A6": a6_gap_fill,
    "A7": a7_gap_reversal, "A8": a8_first_pullback, "A9": a9_or_failed, "A14": a14_or_retest,
    "A16": a16_ib, "B21": b21_hh_hl, "B22": b22_lh_ll, "B23": b23_swing_high, "B24": b24_swing_low,
    "B25": b25_breakout_retest, "B30": b30_base_breakdown, "B31": b31_inside_bar,
    "B32": b32_engulfing, "C54": c54_relvol, "C56": c56_squeeze, "D76": d76_vwap_reclaim,
    "D77": d77_vwap_breakdown, "D78": d78_vwap_pullback, "D79": d79_vwap_dev,
    "D82": d82_pdh_sweep, "D83": d83_pdl_sweep, "D84": d84_value_area, "D85": d85_poc_reject,
    "E101": e101_mtf, "CR1": cr1_orb, "CR2": cr2_trend_pullback, "CR4": b25_breakout_retest,
    "CR7": b23_swing_high, "CR8": b24_swing_low, "CR11": cr11_failed, "CR12": pd_sweep,
    "CR15": a7_gap_reversal, "CR16": gap_cont,
}
# Detectors that fire at most once per book per session (opening-type rules).
ONCE_PER_DAY = {"A2", "A4", "A5", "A6", "A7", "A8", "CR15", "CR16"}


# ---------------------------------------------------------------- provenance
# Where every v1 rule detail comes from: A = the catalogue rule the user approved,
# B = existing repository code, C = an implementation choice by Devin. C items run in PAPER
# as experimental v1 defaults (user decision); they are labelled C everywhere and recorded
# with the rules version on every signal and trade, never presented as user-approved.
# (name, value shown, source, strategies, note)
PROVENANCE = [
    ("or_bars", "15 bars from the session open", "A", "A1 A9 A14 A6", "15-min opening range"),
    ("vol_mult", "1.5x", "A", "A1 B23 B24", "rule text: volume >= 1.5x"),
    ("vol_base_bars", "20 bars", "A", "A1", "rule text: 20-bar average"),
    ("vol_base_bars_other", "20 bars", "C", "B23 B24 B32 A16 C56 D84 CR1", "rule gives no averaging window"),
    ("vol_confirm_mult", "1.5x", "C", "A16 C56 D84 CR1", "rule says only 'with volume'"),
    ("drive_window", "09:15-09:19, all 5 bars", "A", "A2", "A2 v1 approved"),
    ("drive_atr_mult", "0.6x daily ATR", "A", "A2", "A2 v1 approved"),
    ("drive_retrace", "<= 30% retrace", "A", "A2", "A2 v1 approved"),
    ("daily_atr", "Wilder ATR(14), previous 14 completed sessions", "A", "A2", "A2 v1 approved"),
    ("a2_once", "1 trade per book per day", "A", "A2", "A2 v1 approved"),
    ("gap_min_pct", "0.3%", "A", "A4 A5 A6 CR16", "rule text"),
    ("gap_open_min_pct", "0.3%", "C", "A7 CR15", "rule says 'gap open' without a size"),
    ("first5_candle", "09:15-09:19 (MCX 09:00-09:04) as the 5m candle", "A", "A4 A5 CR16", "rule text: first 5m candle"),
    ("a4_hold_def", "'holds above prev high' = 5m candle low > previous day high (mirror for A5)", "C", "A4 A5 CR16", ""),
    ("a6_fail_def", "'fails to extend' = close of the 15-min range back past the day open", "C", "A6", ""),
    ("a6_target", "standard v1 targets, not 'target prev close'", "C", "A6", "premium targets cannot be an index level"),
    ("a8_pullback_def", "3 consecutive lower highs (higher lows) on 1-min bars after the bar that made the day high (low)", "C", "A8", ""),
    ("a8_ema", "EMA20 on 1-min bars", "C", "A8", "timeframe not given"),
    ("failed_bars", "back inside within 3 bars", "A", "A9", "rule text"),
    ("cr11_ranges", "'session ranges' = the CR1 09:00-09:29 and 17:30-17:59 ranges", "C", "CR11", ""),
    ("retest_atr_A14", "0.10x ATR", "A", "A14", "rule text"),
    ("retest_atr_B25", "0.15x ATR", "A", "B25 CR4", "rule text"),
    ("atr_1m_n", "ATR(14) on 1-min bars", "C", "A14 B25 CR4", "ATR period/timeframe not given"),
    ("retest_entry", "retest bar closes back past the level, next bar closes beyond the retest bar", "C", "A14 B25 CR4", ""),
    ("ib_bars", "first 60 minutes", "A", "A16", "rule text"),
    ("swing", "swing_points(3,3), confirmed before the signal bar", "A", "B21 B22 B23 B24 B25 CR4 CR7 CR8", "rule text"),
    ("b21_def", "two rising swing highs and lows, close through the last swing high (mirror B22)", "C", "B21 B22", ""),
    ("base_breakout", "repo Base Breakout detector (20-bar base, 4x range, 1.5x volume), PE side only", "B", "B30", "execution/base_breakout.py"),
    ("inside_bar_3m", "3-min inside bar, close beyond mother bar", "A", "B31", "rule text"),
    ("engulf_vol", "1.3x", "A", "B32", "rule text"),
    ("engulf_extreme", "20-bar low/high, or VWAP -/+ 1 sd band", "C", "B32", "'swing extreme / VWAP band' not sized"),
    ("relvol", "3x same-minute mean of 10 sessions, close in top/bottom 25%", "A", "C54", "rule text"),
    ("squeeze_lookback", "BB width at its 50-bar low", "A", "C56", "rule text"),
    ("bb_keltner", "Bollinger(20, 2.0); Keltner EMA20 +/- 1.5x ATR20", "C", "C56", "band settings not given"),
    ("vwap_below_bars", "15 bars below VWAP, next bar holds", "A", "D76 D77", "rule text"),
    ("vwap_session", "VWAP from the session's 1-min bars (typical price x volume)", "C", "D76 D77 D78 D79 B32", "standard definition"),
    ("d78_def", "EMA20/EMA50 on 1-min bars; bar touches VWAP and closes back; previous bar did not touch", "C", "D78", ""),
    ("vwap_dev_sd", "2 sd", "A", "D79", "rule text"),
    ("vwap_sd_def", "volume-weighted standard deviation of typical price", "C", "D79 B32", ""),
    ("sweep_bars", "wick beyond PDH/PDL and close back within 2 bars", "A", "D82 D83 CR12", "rule text"),
    ("volume_profile", "previous day, 50 price bins, 70% value area grown from the POC", "C", "D84 D85", "repo has no volume_profile()"),
    ("d84_closes", "2 closes outside value", "A", "D84", "rule text"),
    ("poc_wick_frac", "rejection wick >= 50% of the bar range", "C", "D85", ""),
    ("e101_slopes", "15m and 3m EMA20 slope same sign", "A", "E101", "rule text"),
    ("e101_trigger", "1-min close crosses the 1-min EMA20 in that direction", "C", "E101", "rule says only '1m trigger'"),
    ("cr_or", "MCX 09:00-09:29 and 17:30-17:59 ranges", "A", "CR1", "rule text"),
    ("cr2_def", "3-min EMA20 > EMA50, bar low <= EMA20 and close back above (mirror)", "A", "CR2", "rule text"),
    ("once_per_day", "opening-type rules fire once per book per day", "C", "A4 A5 A6 A7 A8 CR15 CR16", "A2's once/day is A"),
    ("session_complete", "a previous session counts only with bars in its first and last 30 minutes", "C", "A2 A4 A5 A6 A7 C54 D82 D83 D84 D85 CR12 CR15 CR16", "needed for prev-day levels / daily ATR"),
    ("nse_session_bars", "NSE/BSE 09:15-15:29 bars only", "A", "all NSE/BSE", "A2 v1 approved"),
]


def approved_params() -> set[str]:
    from app.config import settings

    return {x.strip() for x in str(getattr(settings, "lab_approved_params", "") or "").split(",") if x.strip()}


# CRUDEOIL rows that run another row's detector inherit its rule details
ALIASES = {"CR4": "B25", "CR7": "B23", "CR8": "B24"}


def strategy_params(sid: str) -> list[tuple]:
    ids = {sid, ALIASES.get(sid, sid)}
    return [p for p in PROVENANCE if ids & set(p[3].split())]


def experimental_params(sid: str) -> list[str]:
    """C-source (Devin-chosen) items this strategy runs with as experimental v1 defaults."""
    return [p[0] for p in strategy_params(sid) if p[2] == "C"]


def _apply_overrides() -> str:
    """QT_LAB_RULE_PARAMS (JSON) overrides P; any override makes a new rules version."""
    import hashlib
    import json

    from app.config import settings

    raw = str(getattr(settings, "lab_rule_params", "") or "").strip()
    if not raw:
        return "v1"
    ov = json.loads(raw)
    bad = [k for k in ov if k not in P]
    if bad:
        raise ValueError(f"unknown Lab rule params: {bad}")
    P.update(ov)
    return "v1-x" + hashlib.sha256(json.dumps(ov, sort_keys=True).encode()).hexdigest()[:8]


from app.engine import lab_rules_ext as _ext  # noqa: E402  (batch 2 detectors register here)

DETECTORS.update(_ext.EXT_DETECTORS)
ALIASES.update(_ext.EXT_ALIASES)
ONCE_PER_DAY |= _ext.EXT_ONCE
PROVENANCE += _ext.EXT_PROVENANCE

from app.engine import lab_rules_opt as _opt  # noqa: E402  (option-series detectors)

DETECTORS.update(_opt.OPT_DETECTORS)
ALIASES.update(_opt.OPT_ALIASES)
ONCE_PER_DAY |= _opt.OPT_ONCE
PROVENANCE += _opt.OPT_PROVENANCE
OPT_NEEDED = set(_opt.OPT_DETECTORS) - {"F138", "CR48"}
OPT_PINNED = OPT_NEEDED - {"F136", "CR46", "F147"}   # rules that test the contract they buy

OVERRIDE_ERROR = ""
try:
    RULES_VERSION = _apply_overrides()
except Exception as _e:  # noqa: BLE001  (a bad override must never stop the backend)
    import logging

    OVERRIDE_ERROR = f"{type(_e).__name__}: {_e}"
    logging.getLogger(__name__).error("QT_LAB_RULE_PARAMS ignored, Lab idle: %s", OVERRIDE_ERROR)
    RULES_VERSION = "v1-invalid-overrides"
