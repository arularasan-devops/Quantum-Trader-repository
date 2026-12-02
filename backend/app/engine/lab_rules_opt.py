"""Option Lab detectors that read the option series itself (forward paper only).

Ctx.opt is built by LabBooks from the live chain the Lab sees: for the strike nearest
the underlying at the signal bar, per side, the contiguous completed 1-min premium bars
ending at that bar, with the last fresh IV/Greeks/OI/volume/top-of-book of each minute.
Missing minutes are never filled: a series stops at the first gap. All thresholds not
written in the catalogue are labelled C (experimental v1 defaults).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from app.engine.lab_rules import Ctx, P, _atr, ist_min

P.update({
    "opt_n": 15,               # F133/F131/F135/F142/F147/F149/CR49: "15-bar"/"15 min" (A)
    "opt_spread_max_pct": 1.0,  # F133: spread <= 1% (A)
    "f135_diff": 0.10,         # F135: CE% - PE% >= 10 percentage points (C)
    "f129_delta": 0.10, "f129_bars": 5,   # F129 (A)
    "f131_iv_pts": 0.02,       # F131: +2 vol points; IV is stored as a decimal (A)
    "f140_drop": 0.30,         # F140 (A)
    "f142_mult": 0.5,          # F142 (A)
    "f144_bars": 5, "f144_move_atr": 1.0, "f144_lag": 0.5,   # F144 (C)
    "f146_rv_bars": 30, "f146_brk_bars": 20,                # F146 (A rv 30; C direction)
    "f149_vol_mult": 3.0,      # F149 (A)
    "d96_ratio": 2.0, "d96_bars": 3,   # D96 (C, top-of-book only)
    "f138_from_min": 780,      # F138: after 13:00 IST (A)
    "f136_skip_min": 15,       # F136: ignore the first 15 min of OI ranking (C)
})


@dataclass
class OptS:
    m: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    iv: np.ndarray
    delta: np.ndarray
    oi: np.ndarray
    vol: np.ndarray            # cumulative day volume as the feed published it
    bid: np.ndarray
    ask: np.ndarray
    bsz: np.ndarray
    asz: np.ndarray

    def __len__(self) -> int:
        return len(self.c)

    def dvol(self) -> np.ndarray:
        d = np.diff(self.vol, prepend=np.nan)
        return np.where(d >= 0, d, np.nan)

    def spread_pct(self) -> np.ndarray:
        mid = (self.bid + self.ask) / 2.0
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where((self.bid > 0) & (self.ask >= self.bid), (self.ask - self.bid) / mid * 100.0, np.nan)

    def vwap(self) -> np.ndarray | None:
        raw = self.dvol()
        if len(raw) < 2 or not np.isfinite(raw[1:]).all():
            return None   # bars without published volume (e.g. restored after a restart): no VWAP
        dv = np.nan_to_num(raw, nan=0.0)
        tp = (self.h + self.l + self.c) / 3.0
        cv = np.cumsum(dv)
        if cv[-1] <= 0:
            return None
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.cumsum(tp * dv) / cv


def _s(x: Ctx, side: str, n: int) -> OptS | None:
    o = getattr(x, "opt", None) or {}
    s = o.get(side)
    return s if s is not None and len(s) >= n else None


def _one(hits: list[str]) -> str | None:
    return hits[0] if len(hits) == 1 else None   # both sides at once is no signal


def _prem_cross(s: OptS, n: int) -> bool:
    if len(s) < n + 2:
        return False
    hi_now, hi_prev = s.h[-(n + 1):-1].max(), s.h[-(n + 2):-2].max()
    return s.c[-1] > hi_now and s.c[-2] <= hi_prev


def f133_premium_breakout(x: Ctx):
    n = int(P["opt_n"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, n + 2)
        if s is not None and _prem_cross(s, n):
            sp = s.spread_pct()[-1]
            if np.isfinite(sp) and sp <= P["opt_spread_max_pct"]:
                hits.append(side)
    return _one(hits)


def f134_premium_pullback(x: Ctx):
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, 15)
        if s is None:
            continue
        vw = s.vwap()
        if vw is None or not np.isfinite(vw[-1]):
            continue
        i = int(np.argmax(s.h[:-1]))
        if i > len(s) - 3:
            continue
        lo, hi = s.l[: i + 1].min(), s.h[i]
        if hi <= lo or s.l[i + 1:].min() < lo + 0.5 * (hi - lo):
            continue
        if s.l[-1] <= vw[-1] < s.c[-1] and s.c[-1] > s.o[-1]:
            hits.append(side)
    return _one(hits)


def f135_relative_strength(x: Ctx):
    n = int(P["opt_n"])
    ce, pe = _s(x, "CE", n + 2), _s(x, "PE", n + 2)
    if ce is None or pe is None or ce.m[-1] != pe.m[-1]:
        return None
    d = lambda k: (ce.c[k] / ce.c[k - n] - 1.0) - (pe.c[k] / pe.c[k - n] - 1.0)  # noqa: E731
    now, prev, t = d(-1), d(-2), P["f135_diff"]
    if now >= t > prev:
        return "CE"
    if now <= -t < prev:
        return "PE"
    return None


def f136_oi_shift(x: Ctx):
    hist = (getattr(x, "opt", None) or {}).get("oi_max") or []
    if len(hist) < int(P["f136_skip_min"]) + 2:
        return None
    a, b = hist[-2], hist[-1]
    (m0, ce0, pe0), (m1, ce1, pe1) = a[:3], b[:3]
    if m1 != m0 + 1 or None in (ce0, pe0, ce1, pe1):
        return None
    if len(a) > 3 and len(b) > 3:   # a strike entering/leaving the ranked window is not a shift
        same = lambda k0, k1, s0, s1: k1 in s0 and k0 in s1  # noqa: E731
        up = pe1 > pe0 and same(pe0, pe1, a[4], b[4])
        dn = ce1 < ce0 and same(ce0, ce1, a[3], b[3])
    else:
        up, dn = pe1 > pe0, ce1 < ce0   # largest put OI moved up / largest call OI moved down
    if up and not dn:
        return "CE"
    if dn and not up:
        return "PE"
    return None


def f138_expiry_momentum(x: Ctx):
    if not (getattr(x, "opt", None) or {}).get("expiry_today") or len(x.today) < 3:
        return None
    if ist_min(float(x.today.t[-1])) < int(P["f138_from_min"]):
        return None
    h, c = x.today.h, x.today.c
    if c[-1] > h[:-1].max() and c[-2] <= h[:-2].max():
        return "CE"
    if c[-1] < x.today.l[:-1].min() and c[-2] >= x.today.l[:-2].min():
        return "PE"
    return None


def f140_premium_reversal(x: Ctx):
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, 20)
        if s is None:
            continue
        vw = s.vwap()
        if vw is None or not np.isfinite(vw[-2:]).all():
            continue
        i = int(np.argmax(s.h[:-2]))
        if s.l[i:].min() > (1.0 - P["f140_drop"]) * s.h[i]:
            continue
        if s.c[-2] < vw[-2] and s.c[-1] > vw[-1]:
            hits.append(side)
    return _one(hits)


def f142_premium_compression(x: Ctx):
    n = int(P["opt_n"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, 2 * n + 2)
        if s is None:
            continue
        tr = np.maximum(s.h[1:] - s.l[1:], np.maximum(abs(s.h[1:] - s.c[:-1]), abs(s.l[1:] - s.c[:-1])))
        before, recent = tr[-(2 * n + 1):-(n + 1)].mean(), tr[-(n + 1):-1].mean()
        if before > 0 and recent < P["f142_mult"] * before and _prem_cross(s, n):
            hits.append(side)
    return _one(hits)


def f129_delta_accel(x: Ctx):
    k = int(P["f129_bars"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, k + 2)
        if s is None:
            continue
        d = np.abs(s.delta)
        if not np.isfinite(d[-(k + 2):]).all():
            continue
        if d[-1] - d[-1 - k] >= P["f129_delta"] > d[-2] - d[-2 - k] and s.c[-1] > s.c[-1 - k]:
            hits.append(side)
    return _one(hits)


def f131_iv_expansion(x: Ctx):
    n = int(P["opt_n"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, n + 2)
        if s is None or not np.isfinite(s.iv[[-1, -1 - n]]).all():
            continue
        if s.iv[-1] - s.iv[-1 - n] >= P["f131_iv_pts"] and _prem_cross(s, n):
            hits.append(side)
    return _one(hits)


def f144_delta_lag(x: Ctx):
    k = int(P["f144_bars"])
    a = _atr(x.today)
    if a is None or len(x.today) < k + 1:
        return None
    if x.today.t[-1] - x.today.t[-1 - k] != 60 * k:
        return None   # a missing underlying minute: the windows would not match
    du = x.today.c[-1] - x.today.c[-1 - k]
    if abs(du) < P["f144_move_atr"] * a:
        return None
    side = "CE" if du > 0 else "PE"
    s = _s(x, side, k + 1)
    if s is None or not np.isfinite(s.delta[-1 - k]):
        return None
    exp, act = abs(s.delta[-1 - k]) * abs(du), s.c[-1] - s.c[-1 - k]
    return side if 0 < act <= P["f144_lag"] * exp else None


def f146_iv_below_rv(x: Ctx):
    n, k = int(P["f146_rv_bars"]), int(P["f146_brk_bars"])
    b = x.today
    if len(b) < max(n, k) + 2:
        return None
    h, l, c = b.h, b.l, b.c  # noqa: E741
    side = ("CE" if c[-1] > h[-(k + 1):-1].max() and c[-2] <= h[-(k + 2):-2].max() else
            "PE" if c[-1] < l[-(k + 1):-1].min() and c[-2] >= l[-(k + 2):-2].min() else None)
    if side is None:
        return None
    s = _s(x, side, 1)
    if s is None or not np.isfinite(s.iv[-1]) or s.iv[-1] <= 0:
        return None
    r = np.diff(np.log(c[-(n + 1):]))[np.diff(b.t[-(n + 1):]) <= 60]   # 1-minute returns only
    if len(r) < n:
        return None   # the full 30-return window, no minute missing
    per_day = 870 if x.exchange == "MCX" else 375
    rv = float(np.std(r, ddof=1)) * np.sqrt(per_day * 252)
    return side if s.iv[-1] <= rv else None


def _und_cross(x: Ctx, n: int) -> str | None:
    b = x.today
    if len(b) < n + 2:
        return None
    if b.c[-1] > b.h[-(n + 1):-1].max() and b.c[-2] <= b.h[-(n + 2):-2].max():
        return "UP"
    if b.c[-1] < b.l[-(n + 1):-1].min() and b.c[-2] >= b.l[-(n + 2):-2].min():
        return "DN"
    return None


def f147_divergence(x: Ctx):
    n = int(P["opt_n"])
    u = _und_cross(x, n)
    if u is None:
        return None
    s = _s(x, "CE" if u == "UP" else "PE", n + 1)
    if s is None:
        return None
    lagging = s.c[-1] <= s.h[-(n + 1):-1].max()
    return ("PE" if u == "UP" else "CE") if lagging else None


def cr49_futures_premium_confirm(x: Ctx):
    n = int(P["opt_n"])
    u = _und_cross(x, n)
    if u is None:
        return None
    side = "CE" if u == "UP" else "PE"
    s = _s(x, side, n + 1)
    return side if s is not None and s.c[-1] > s.h[-(n + 1):-1].max() else None


def f149_liquidity_expansion(x: Ctx):
    n = int(P["opt_n"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, n + 2)
        if s is None:
            continue
        dv, sp = s.dvol(), s.spread_pct()
        base_v, base_s = dv[-(n + 1):-1], sp[-(n + 1):-1]
        if not (np.isfinite(base_v).all() and np.isfinite(base_s).all() and np.isfinite(dv[-1]) and np.isfinite(sp[-1])):
            continue
        if base_v.mean() > 0 and dv[-1] >= P["f149_vol_mult"] * base_v.mean() and sp[-1] < base_s.mean() \
                and s.c[-1] > s.o[-1]:
            hits.append(side)
    return _one(hits)


def d96_book_pressure(x: Ctx):
    k = int(P["d96_bars"])
    hits = []
    for side in ("CE", "PE"):
        s = _s(x, side, k + 1)
        if s is None:
            continue
        b, a = s.bsz[-k:], s.asz[-k:]
        if not (np.isfinite(b).all() and np.isfinite(a).all()) or (a <= 0).any():
            continue
        if (b / a >= P["d96_ratio"]).all() and s.c[-1] > s.c[-1 - k]:
            hits.append(side)
    return _one(hits)


OPT_DETECTORS = {
    "F129": f129_delta_accel, "F131": f131_iv_expansion, "F133": f133_premium_breakout,
    "F134": f134_premium_pullback, "F135": f135_relative_strength, "F136": f136_oi_shift,
    "F138": f138_expiry_momentum, "F140": f140_premium_reversal, "F142": f142_premium_compression,
    "F144": f144_delta_lag, "F146": f146_iv_below_rv, "F147": f147_divergence,
    "F149": f149_liquidity_expansion, "D96": d96_book_pressure, "CR49": cr49_futures_premium_confirm,
    "CR44": f133_premium_breakout, "CR45": f131_iv_expansion, "CR46": f136_oi_shift,
    "CR47": f134_premium_pullback, "CR48": f138_expiry_momentum, "CR50": f135_relative_strength,
}
OPT_ALIASES = {"CR44": "F133", "CR45": "F131", "CR46": "F136", "CR47": "F134", "CR48": "F138", "CR50": "F135"}
OPT_ONCE = {"F138", "CR48"}

_C = "C"
OPT_PROVENANCE = [
    ("opt_series", "series = strike nearest the underlying at the signal bar, per side; contiguous completed 1-min premium bars built from fresh (<= 5 s) quotes; stops at the first missing minute", _C,
     "F129 F131 F133 F134 F135 F140 F142 F144 F146 F147 F149 D96 CR49", "catalogue does not say which contract's series"),
    ("opt_minute_fields", "IV/delta/OI/volume/bid/ask of a minute = the last fresh quote in it; IV and Greeks are the app's own computation", "B",
     "F129 F131 F144 F146 F149 D96", "repo market/angelone.py"),
    ("prem_breakout", "first 1-min premium close above the prior 15 bars' high", "A", "F133 F131 F142 CR49", "rule text"),
    ("f133_spread", "spread at that minute <= 1%", "A", "F133", "rule text"),
    ("both_sides", "if CE and PE trigger on the same bar there is no signal", _C, "F129 F131 F133 F134 F140 F142 F149 D96", "choice"),
    ("f134_def", "leg = lowest low before the series' highest high up to that high; every low since holds >= 50% of it; entry when a bar trades down to the premium VWAP (volume from cumulative-volume differences) and closes above it, up on the bar", _C, "F134", "rule: 'pullback to its own VWAP holding 50% of leg'"),
    ("f135_diff", "CE 15-min % change minus PE 15-min % change crosses +10 points (CE) or -10 points (PE)", _C, "F135", "rule names no threshold"),
    ("f136_def", "strike with the largest PE OI moves up by >= 1 strike from the previous minute (CE) or the largest CE OI moves down (PE); first 15 min ignored; only the provider's ATM strike window is ranked", _C, "F136", "rule: 'shift by >= 1 strike intraday'"),
    ("f138_def", "expiry day = provider's nearest option expiry equals today (IST); after 13:00 IST; first close beyond the day's high (CE) or low (PE)", _C, "F138", "rule text plus expiry-day detection choice"),
    ("cr48_time", "MCX expiry day uses the same 13:00 IST start as F138", _C, "CR48", "catalogue says 'as F138 on MCX expiry'"),
    ("f140_def", "the series fell >= 30% from its highest high, then a close crosses back above its VWAP", "A", "F140", "rule text; series window <= 40 min is a C limit"),
    ("f142_def", "mean true range of the last 15 bars < 0.5x the mean of the 15 before, then the premium breakout", _C, "F142", "rule: '15-bar range < 0.5x its ATR' read as range per bar"),
    ("f129_def", "|delta| rises >= 0.10 over 5 bars (first bar it does) with the premium up over the same 5 bars", "A", "F129", "rule text"),
    ("f131_def", "IV up >= 2 vol points over 15 bars with the premium breakout", "A", "F131", "rule text"),
    ("f144_def", "underlying moved >= 1x its 1-min ATR(14) over 5 bars; option premium moved up but <= 50% of delta x underlying move", _C, "F144", "rule: 'premium lagging = entry'"),
    ("f146_def", "direction = first close beyond the prior 20-bar high/low (C); trade only when ATM IV <= annualised realised vol of the last 30 1-min log returns (375 or 870 bars/day, 252 days)", _C, "F146", "the catalogue states only the filter"),
    ("f147_def", "underlying first close above its 15-bar high while the CE premium stays at/below its 15-bar high -> buy PE; mirror -> buy CE", _C, "F147", "rule: 'underlying new high, premium not'"),
    ("cr49_def", "futures first close beyond the 15-bar high/low confirmed by the same-side premium closing above its 15-bar high", "A", "CR49", "rule text"),
    ("f149_def", "minute volume >= 3x the prior 15 minutes' average, spread below its 15-minute average, premium up on the bar", "A", "F149", "rule text"),
    ("d96_def", "top-of-book bid size / ask size >= 2 on 3 consecutive minutes with the premium up over them; the feed gives no top-5 depth, so top-of-book stands in", _C, "D96", "catalogue asks for top-5 depth"),
]
