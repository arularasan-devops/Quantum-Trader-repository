"""Pure rules of the PAPER Strategy Lab (engine/strategy_lab.py): 26 entry strategies, 8 confirmation
modules and 10 combinations on NIFTY/SENSEX, options buying only (CE for a bullish signal, PE for bearish).

* Bars: completed 5-minute futures bars from regime_lab_core.build_bars/enrich (nothing is read from a
  forming or later bar). Entries only between 09:30 and 14:30. 1/15/30-minute bars feed the
  multi-timeframe confirmation only.
* Every rule is written once for the bullish side and evaluated on a mirrored copy of the bars
  (prices negated, high/low swapped) for the bearish side, so CE and PE rules are exact mirrors.
* A rule that needs data the feed does not carry (VWAP without valid futures volume, chain OI, breadth,
  VIX) is reported as NOT AVAILABLE with the reason; nothing is estimated or filled.
* Each signal carries a structural stop on the underlying; the engine turns it into the option stop and
  the fixed 1:2 / 1:3 target from the actual fill.

No I/O, no settings, no broker.
"""
from __future__ import annotations

from app.analysis import regime_lab_core as RC

O915, OBS_END, ENTRY_TO = RC.O915, RC.OBS_END, RC.ENTRY_TO
NA = "NOT AVAILABLE"

STRATEGIES: dict[str, dict] = {}
_RULES: dict[str, callable] = {}


class _NA(Exception):
    """A rule's required input is not available on this bar."""


def _rule(sid: str, n: int, label: str, group: str):
    def deco(f):
        STRATEGIES[sid] = dict(n=n, label=label, group=group, kind="STRATEGY")
        _RULES[sid] = f
        return f
    return deco


# --------------------------------------------------------------- helpers
_SWAP = {"h": "l", "l": "h", "sh": "sl", "sl": "sh", "pdi": "mdi", "mdi": "pdi", "uw_pct": "lw_pct",
         "lw_pct": "uw_pct", "bull_run": "bear_run", "bear_run": "bull_run"}
_NEG = ("o", "h", "l", "c", "e9", "e20", "e50", "vwap", "slope50")


def mirror(bars: list[dict]) -> list[dict]:
    """Bearish view of the bars: a PE rule is the CE rule applied to this copy."""
    out = []
    for b in bars:
        m = dict(b)
        for k, v in _SWAP.items():
            if k in b:
                m[v] = b[k]
        for k in _NEG:
            v = m.get(k)
            if v is not None:
                m[k] = -v
        m["sh"] = [(-p, t) for p, t in (b.get("sl") or [])]
        m["sl"] = [(-p, t) for p, t in (b.get("sh") or [])]
        if b.get("close_loc") is not None:
            m["close_loc"] = round(1 - b["close_loc"], 3)
        out.append(m)
    return out


def _bull(b, body=0.5, loc=0.6) -> bool:
    return b["c"] > b["o"] and b["body_pct"] >= body and b["close_loc"] >= loc


def _low(x, j, n=2) -> float:
    return min(x[k]["l"] for k in range(max(0, j - n + 1), j + 1))


def _need_vwap(b):
    if b.get("vwap") is None:
        raise _NA("VWAP NOT AVAILABLE (futures volume missing or invalid this session)")
    return b["vwap"]


def _or(x):
    o = [b for b in x if O915 <= b["s"] < OBS_END]
    if len(o) != (OBS_END - O915) // 5:
        raise _NA("opening range 09:15-09:30 incomplete")
    return max(b["h"] for b in o), min(b["l"] for b in o)


def _fvgs(x, lo: int, hi: int):
    """Fair value gaps formed at bars k in [lo, hi]: (k, kind, bottom, top). kind +1 bullish, -1 bearish."""
    out = []
    for k in range(max(2, lo), hi + 1):
        if x[k - 2]["h"] < x[k]["l"]:
            out.append((k, 1, x[k - 2]["h"], x[k]["l"]))
        elif x[k - 2]["l"] > x[k]["h"]:
            out.append((k, -1, x[k]["h"], x[k - 2]["l"]))
    return out


# ------------------------------------------------------- trend / price action
@_rule("EMA9_MOM", 1, "EMA 9 Momentum Crossover / Continuation", "Trend and Price Action")
def _ema9_mom(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    if not _bull(b) or b["e9"] <= b["e20"]:
        return None
    if p["c"] <= p["e9"] < b["c"]:
        return "close crossed EMA9 with a strong candle, EMA9 beyond EMA20", _low(x, j) - 0.1 * a
    if j >= 3 and x[j - 2]["c"] > x[j - 2]["e9"] and p["c"] > p["e9"] and b["c"] > p["h"] and b["body_pct"] >= 0.6:
        return "3 closes beyond EMA9, close beyond the previous high", _low(x, j) - 0.1 * a
    return None


@_rule("EMA9_PB", 2, "EMA 9 Pullback Continuation", "Trend and Price Action")
def _ema9_pb(x, j, a, ctx):
    b = x[j]
    if not (b["e9"] > b["e20"] > b["e50"]):
        return None
    touched = min(x[j - 1]["l"], b["l"]) <= b["e9"] + 0.1 * a and b["l"] > b["e20"] - 0.25 * a
    if touched and b["c"] > b["e9"] and _bull(b, 0.4, 0.65):
        return "EMA9>EMA20>EMA50, pullback touched EMA9 and closed back with a strong candle", _low(x, j) - 0.1 * a
    return None


@_rule("EMA50_STRONG", 3, "EMA 50 Strong Candle Continuation", "Trend and Price Action")
def _ema50_strong(x, j, a, ctx):
    b = x[j]
    if b["slope50"] is None or b["slope50"] <= 0 or b["c"] <= b["e50"]:
        return None
    if _bull(b, 0.6, 0.7) and b["h"] - b["l"] >= 1.0 * a and b["l"] - b["e50"] <= 1.5 * a:
        return "above rising EMA50, strong candle (body>=60%, range>=1 ATR)", b["l"] - 0.05 * a
    return None


@_rule("VWAP_RECLAIM", 4, "VWAP Reclaim", "Trend and Price Action")
def _vwap_reclaim(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    v = _need_vwap(b)
    pv = _need_vwap(p)
    if p["c"] < pv and b["c"] > v and _bull(b):
        return f"close reclaimed VWAP {abs(v):.1f} with a strong candle", min(b["l"], v) - 0.1 * a
    return None


@_rule("VWAP_REJECT", 5, "VWAP Rejection", "Trend and Price Action")
def _vwap_reject(x, j, a, ctx):
    b = x[j]
    v = _need_vwap(b)
    if b["l"] <= v + 0.1 * a and b["c"] > v and b["lw_pct"] >= 0.4 and b["c"] > b["o"] and x[j - 1]["c"] > _need_vwap(x[j - 1]):
        return f"tested VWAP {abs(v):.1f} from the trend side and rejected (wick>=40%)", b["l"] - 0.1 * a
    return None


@_rule("HH_HL", 6, "Higher High / Higher Low Trend Continuation", "Trend and Price Action")
def _hh_hl(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    sh, sl = b["sh"], b["sl"]
    if len(sh) < 2 or len(sl) < 2 or not (sh[-1][0] > sh[-2][0] and sl[-1][0] > sl[-2][0]):
        return None
    if p["c"] <= sh[-1][0] < b["c"] and b["c"] > b["o"]:
        return f"higher highs and higher lows; close broke the last swing high {abs(sh[-1][0]):.1f}", sl[-1][0] - 0.1 * a
    return None


@_rule("LH_LL", 7, "Lower High / Lower Low Trend Continuation", "Trend and Price Action")
def _lh_ll(x, j, a, ctx):
    # Written for the bullish view like every rule; on the mirrored bars this is the bearish LH/LL break.
    # The bullish side of LH/LL is not a continuation, so the engine keeps only its PE signals.
    return _hh_hl(x, j, a, ctx)


@_rule("INTRADAY_PB", 8, "Intraday Pullback Entry", "Trend and Price Action")
def _intraday_pb(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    if j < 4 or not (b["e20"] > b["e50"] and b["c"] > b["e50"]):
        return None
    pulled = p["c"] < p["o"] and x[j - 2]["c"] < x[j - 2]["o"]
    if pulled and b["c"] > p["h"] and b["c"] > b["e20"] and _bull(b):
        return "trend (EMA20>EMA50), 2-bar pullback, close back above the pullback high and EMA20", _low(x, j, 3) - 0.1 * a
    return None


@_rule("CANDLE_MOM", 9, "Candle Strength and Momentum", "Trend and Price Action")
def _candle_mom(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    if _bull(p, 0.6, 0.7) and _bull(b, 0.6, 0.7) and b["h"] - b["l"] >= 0.8 * a and p["h"] - p["l"] >= 0.8 * a and b["c"] > p["h"]:
        return "two consecutive strong candles (body>=60%, range>=0.8 ATR), second beyond the first", p["l"] - 0.1 * a
    return None


# -------------------------------------------------------------- breakouts
def _orb_break_idx(x, j, a, orh):
    for k in range(len(x)):
        if x[k]["s"] < OBS_END or k > j or not x[k]["atr"]:
            continue
        if x[k]["c"] - orh >= 0.05 * x[k]["atr"] and x[k]["c"] > x[k]["o"]:
            return k
    return None


@_rule("ORB", 10, "Opening Range Breakout", "Breakout")
def _orb(x, j, a, ctx):
    orh, orl = _or(x)
    if _orb_break_idx(x, j, a, orh) == j:
        return f"first close beyond the opening range {abs(orh):.1f}", max(orl, x[j]["l"] - 0.5 * a) - 0.1 * a
    return None


@_rule("ORB_RETEST", 11, "ORB Retest", "Breakout")
def _orb_retest(x, j, a, ctx):
    orh, _ = _or(x)
    k = _orb_break_idx(x, j - 1, a, orh)
    if k is None or j - k > 12 or any(x[i]["c"] < orh - 0.1 * x[i]["atr"] for i in range(k + 1, j)):
        return None
    if any(x[i]["l"] <= orh + 0.25 * x[i]["atr"] for i in range(k + 1, j)):
        return None      # already retested earlier: one retest entry per break
    b = x[j]
    if b["l"] <= orh + 0.25 * a and b["c"] > orh and _bull(b, 0.4, 0.6):
        return f"broke the opening range {abs(orh):.1f} at bar {k}, retested and held", b["l"] - 0.1 * a
    return None


def _level(x, j, n=12):
    pre = x[max(0, j - n):j - 1]
    return max(y["h"] for y in pre) if len(pre) >= 6 else None


@_rule("BRK_RETEST", 12, "Breakout and Retest", "Breakout")
def _brk_retest(x, j, a, ctx):
    for k in range(max(1, j - 6), j):
        lvl = _level(x, k)
        if lvl is None or not (x[k]["c"] - lvl >= 0.05 * a and x[k - 1]["c"] <= lvl):
            continue
        if any(x[i]["c"] < lvl - 0.1 * a for i in range(k + 1, j)) or any(x[i]["l"] <= lvl + 0.2 * a for i in range(k + 1, j)):
            continue
        b = x[j]
        if b["l"] <= lvl + 0.2 * a and b["c"] > lvl and b["c"] > b["o"]:
            return f"broke the 1-hour high {abs(lvl):.1f}, retested and held", b["l"] - 0.1 * a
    return None


@_rule("MULTI_RETEST", 13, "Multiple Retest Confirmation", "Breakout")
def _multi_retest(x, j, a, ctx):
    pre = x[max(0, j - 20):j]
    if len(pre) < 10:
        return None
    lvl = max(y["h"] for y in pre)
    tests = sum(1 for y in pre if y["h"] >= lvl - 0.2 * a)
    b = x[j]
    if tests >= 3 and b["c"] - lvl >= 0.05 * a and _bull(b, 0.5, 0.65):
        return f"level {abs(lvl):.1f} tested {tests} times, then a strong close through it", b["l"] - 0.1 * a
    return None


@_rule("FAILED_BRK_REV", 14, "Failed Breakout Reversal", "Breakout")
def _failed_brk(x, j, a, ctx):
    # bullish side = failed breakdown: the previous bar poked below the 1-hour low and closed back inside.
    if j < 8:
        return None
    p, b = x[j - 1], x[j]
    lows = [y["l"] for y in x[max(0, j - 13):j - 1]]
    if len(lows) < 6:
        return None
    lvl = min(lows)
    if lvl - p["l"] >= 0.1 * a and p["c"] > lvl and b["c"] > b["o"] and b["c"] > p["h"] and b["close_loc"] >= 0.6:
        return f"failed breakdown below {abs(lvl):.1f} (swept and closed back), confirmed", min(p["l"], b["l"]) - 0.1 * a
    return None


@_rule("INSIDE_BAR", 15, "Inside Bar Breakout / Breakdown", "Breakout")
def _inside_bar(x, j, a, ctx):
    if j < 3:
        return None
    m, ib, b = x[j - 2], x[j - 1], x[j]
    if ib["h"] < m["h"] and ib["l"] > m["l"] and b["c"] > m["h"] and b["c"] > b["o"]:
        return f"inside bar inside the mother bar {abs(m['l']):.1f}-{abs(m['h']):.1f}, close beyond the mother high", ib["l"] - 0.1 * a
    return None


@_rule("VOL_SQUEEZE", 16, "Volatility Compression and Expansion", "Breakout")
def _squeeze(x, j, a, ctx):
    pre = x[max(0, j - 6):j]
    if len(pre) < 6:
        return None
    avg = sum(y["h"] - y["l"] for y in pre) / 6
    hi = max(y["h"] for y in pre)
    b = x[j]
    if avg < 0.6 * a and b["h"] - b["l"] >= 1.2 * a and b["c"] > hi and _bull(b):
        return f"6-bar compression (avg range {avg:.1f} < 0.6 ATR) then expansion through {abs(hi):.1f}", min(y["l"] for y in pre) - 0.1 * a
    return None


# --------------------------------------------------------- smart money concepts
@_rule("LIQ_SWEEP", 17, "Liquidity Sweep", "Smart Money Concepts")
def _liq_sweep(x, j, a, ctx):
    pre = x[max(0, j - 12):j]
    if len(pre) < 8:
        return None
    lvl = min(y["l"] for y in pre)
    b = x[j]
    if lvl - b["l"] >= 0.05 * a and b["c"] > lvl and b["close_loc"] >= 0.6 and b["c"] > b["o"]:
        return f"swept the 1-hour low {abs(lvl):.1f} and closed back above it", b["l"] - 0.1 * a
    return None


@_rule("BSL_SSL_SWEEP", 18, "Buy-Side / Sell-Side Liquidity Sweep", "Smart Money Concepts")
def _session_sweep(x, j, a, ctx):
    # bullish side = sell-side liquidity (previous-session low or today's low so far) swept and reclaimed.
    b = x[j]
    levels = []
    if ctx.get("pdl") is not None:
        levels.append(("previous-session low", ctx["pdl"]))
    today = [y["l"] for y in x[:j] if y["day"] == b["day"]]
    if len(today) >= 6:
        levels.append(("session low", min(today)))
    for name, lvl in levels:
        if lvl - b["l"] >= 0.05 * a and b["c"] > lvl and b["close_loc"] >= 0.6:
            return f"sell-side liquidity at the {name} {abs(lvl):.1f} swept and reclaimed", b["l"] - 0.1 * a
    return None


@_rule("EQ_HL_SWEEP", 19, "Equal High / Equal Low Sweep", "Smart Money Concepts")
def _eq_sweep(x, j, a, ctx):
    pre = x[max(0, j - 24):j - 1]
    lows = sorted(((y["l"], k) for k, y in enumerate(pre)), key=lambda t: t[0])[:4]
    b = x[j]
    for i in range(len(lows) - 1):
        l1, l2 = lows[i][0], lows[i + 1][0]
        if abs(l1 - l2) <= 0.15 * a and abs(lows[i][1] - lows[i + 1][1]) >= 3:
            lvl = min(l1, l2)
            if lvl - b["l"] >= 0.05 * a and b["c"] > lvl and b["c"] > b["o"]:
                return f"equal lows {abs(l1):.1f}/{abs(l2):.1f} swept and reclaimed", b["l"] - 0.1 * a
            return None
    return None


@_rule("BOS", 20, "Break of Structure", "Smart Money Concepts")
def _bos(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    if not b["sh"] or not b["sl"] or b["e20"] <= b["e50"]:
        return None
    lvl = b["sh"][-1][0]
    if p["c"] <= lvl < b["c"] and b["c"] > b["o"]:
        return f"trend structure intact (EMA20>EMA50); close broke the last swing high {abs(lvl):.1f}", b["sl"][-1][0] - 0.1 * a
    return None


@_rule("CHOCH", 21, "Change of Character", "Smart Money Concepts")
def _choch(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    sh = b["sh"]
    if len(sh) < 2 or not b["sl"] or not (sh[-1][0] < sh[-2][0] or b["e20"] < b["e50"]):
        return None
    lvl = sh[-1][0]
    if p["c"] <= lvl < b["c"] and _bull(b, 0.5, 0.6):
        return f"downtrend structure (lower highs) broken: close above the last lower high {abs(lvl):.1f}", b["sl"][-1][0] - 0.1 * a
    return None


@_rule("FVG", 22, "Fair Value Gap", "Smart Money Concepts")
def _fvg(x, j, a, ctx):
    b = x[j]
    for k, kind, bot, top in reversed(_fvgs(x, j - 10, j - 2)):
        if kind != 1 or any(x[i]["c"] < bot for i in range(k + 1, j)):
            continue
        if any(x[i]["l"] <= top for i in range(k + 1, j)):
            continue      # one entry per gap: the first return into it
        if b["l"] <= top and b["c"] > top and b["c"] > b["o"]:
            return f"returned into the bullish gap {abs(bot):.1f}-{abs(top):.1f} and closed above it", bot - 0.1 * a
    return None


@_rule("IFVG", 23, "Inverse Fair Value Gap", "Smart Money Concepts")
def _ifvg(x, j, a, ctx):
    b, p = x[j], x[j - 1]
    for k, kind, bot, top in reversed(_fvgs(x, j - 15, j - 1)):
        if kind == -1 and p["c"] <= top < b["c"] and b["c"] > b["o"]:
            return f"bearish gap {abs(bot):.1f}-{abs(top):.1f} inverted: close above it", bot - 0.1 * a
    return None


@_rule("BPR", 24, "Balanced Price Range", "Smart Money Concepts")
def _bpr(x, j, a, ctx):
    g = _fvgs(x, j - 15, j - 1)
    bull = [z for z in g if z[1] == 1]
    bear = [z for z in g if z[1] == -1]
    b = x[j]
    for kb, _, b1, t1 in reversed(bull):
        for ks, _, b2, t2 in bear:
            lo, hi = max(b1, b2), min(t1, t2)
            if hi > lo and kb > ks and b["l"] <= hi and b["c"] > hi and b["c"] > b["o"]:
                return f"balanced range {abs(lo):.1f}-{abs(hi):.1f} (bullish gap after a bearish gap) held", lo - 0.1 * a
    return None


@_rule("ORDER_BLOCK", 25, "Order Block Reaction", "Smart Money Concepts")
def _order_block(x, j, a, ctx):
    b = x[j]
    for k in range(j - 2, max(0, j - 15), -1):
        ob, nx = x[k], x[k + 1]
        if not (ob["c"] < ob["o"] and nx["c"] > ob["h"] and nx["h"] - nx["l"] >= 1.2 * (nx["atr"] or a)):
            continue
        if any(x[i]["l"] <= ob["h"] for i in range(k + 2, j)) or any(x[i]["c"] < ob["l"] for i in range(k + 2, j)):
            return None
        if b["l"] <= ob["h"] and b["c"] > ob["h"] and b["c"] > b["o"]:
            return f"first return to the bullish order block {abs(ob['l']):.1f}-{abs(ob['h']):.1f}, reacted", ob["l"] - 0.1 * a
        return None
    return None


@_rule("FIB_PB", 26, "Fibonacci 0.5-0.618 Pullback Confirmation", "Smart Money Concepts")
def _fib(x, j, a, ctx):
    pre = x[max(0, j - 20):j]
    if len(pre) < 10:
        return None
    hi_k = max(range(len(pre)), key=lambda i: pre[i]["h"])
    lo_k = min(range(hi_k + 1), key=lambda i: pre[i]["l"])
    hi, lo = pre[hi_k]["h"], pre[lo_k]["l"]
    if hi - lo < 2.0 * a or hi_k - lo_k < 2 or hi_k >= len(pre) - 1:
        return None
    f50, f618 = hi - 0.5 * (hi - lo), hi - 0.618 * (hi - lo)
    b = x[j]
    if f618 - 0.1 * a <= b["l"] <= f50 and b["c"] > f50 and _bull(b, 0.4, 0.6):
        return f"up leg {abs(lo):.1f}->{abs(hi):.1f}, pullback into 0.5-0.618 ({abs(f618):.1f}-{abs(f50):.1f}) and confirmed", \
            hi - 0.786 * (hi - lo) - 0.1 * a
    return None


BULL_ONLY = set()          # every rule trades both sides except LH/LL (PE only) and HH/HL (CE only)
SIDE_ONLY = {"HH_HL": 1, "LH_LL": -1}

# ------------------------------------------------------------ confirmations
CONFIRMATIONS = {
    "OI_CONF": dict(n=27, label="Option Chain OI Confirmation"),
    "OI_CHANGE": dict(n=28, label="Call / Put OI Change"),
    "PCR": dict(n=29, label="PCR Confirmation"),
    "FUT_DIR": dict(n=30, label="Futures Direction Confirmation"),
    "MTF": dict(n=31, label="Multi-Timeframe Confirmation (1m/5m/15m/30m)"),
    "BREADTH": dict(n=32, label="Market Breadth Confirmation (NIFTY 50 advances/declines)"),
    "VIX": dict(n=33, label="India VIX / Volatility Regime Confirmation"),
    "PREM_MOM": dict(n=34, label="Option Premium Momentum and Execution Confirmation"),
}


def _near_atm(chain, spot, n=2):
    ks = sorted({c["strike"] for c in chain})
    if not ks or not spot:
        return []
    k0 = min(range(len(ks)), key=lambda i: abs(ks[i] - spot))
    keep = set(ks[max(0, k0 - n):k0 + n + 1])
    return [c for c in chain if c["strike"] in keep]


def confirm(cid: str, dirn: int, bar: dict, ctx: dict):
    """(True | False | None, detail). None = input NOT AVAILABLE (never treated as a pass)."""
    chain = ctx.get("chain") or []
    if cid in ("OI_CONF", "OI_CHANGE", "PCR"):
        near = _near_atm(chain, ctx.get("spot"))
        ce = [c for c in near if c["type"] == "CE"]
        pe = [c for c in near if c["type"] == "PE"]
        if cid == "PCR":
            coi, poi = sum(c["oi"] for c in chain if c["type"] == "CE"), sum(c["oi"] for c in chain if c["type"] == "PE")
            if coi <= 0 or poi <= 0:
                return None, "PCR NOT AVAILABLE (no OI in the chain)"
            pcr = poi / coi
            return (pcr > 1.0 if dirn > 0 else pcr < 1.0), f"PCR {pcr:.2f} (CE needs > 1.00, PE < 1.00)"
        coi, poi = sum(c["oi"] for c in ce), sum(c["oi"] for c in pe)
        if coi <= 0 or poi <= 0:
            return None, "OI NOT AVAILABLE near ATM"
        if cid == "OI_CONF":
            return (poi >= coi if dirn > 0 else coi >= poi), f"ATM±2 put OI {poi:,} vs call OI {coi:,}"
        dc, dp = sum(c["oi_change"] for c in ce), sum(c["oi_change"] for c in pe)
        if dc == 0 and dp == 0:
            return None, "OI change NOT AVAILABLE (all zero)"
        ok = (dp > 0 and dp > dc) if dirn > 0 else (dc > 0 and dc > dp)
        return ok, f"ATM±2 OI change put {dp:+,} call {dc:+,}"
    if cid == "FUT_DIR":
        ref = bar.get("vwap") if bar.get("vwap") is not None else bar.get("e20")
        if ref is None or bar.get("e9") is None:
            return None, "futures indicators warming up"
        ok = (bar["c"] > ref and bar["e9"] > bar["e20"]) if dirn > 0 else (bar["c"] < ref and bar["e9"] < bar["e20"])
        return ok, f"futures close {bar['c']:.1f} vs {'VWAP' if bar.get('vwap') is not None else 'EMA20'} {ref:.1f}, EMA9 {'>' if bar['e9'] > bar['e20'] else '<'} EMA20"
    if cid == "MTF":
        parts, oks = [], []
        for tf in (1, 5, 15, 30):
            tb = bar if tf == 5 else (ctx.get("tf") or {}).get(tf)
            if not tb or tb.get("e20") is None or tb.get("n", 0) < 20:
                return None, f"{tf}m bar NOT AVAILABLE or EMA20 warming up"
            ok = tb["c"] > tb["e20"] if dirn > 0 else tb["c"] < tb["e20"]
            oks.append(ok)
            parts.append(f"{tf}m {'ok' if ok else 'no'}")
        return all(oks), "close vs EMA20: " + ", ".join(parts)
    if cid == "BREADTH":
        br = ctx.get("breadth") or {}
        if not br.get("available") or not (br.get("advances") or 0) + (br.get("declines") or 0):
            return None, "breadth NOT AVAILABLE" + (f" ({br.get('note')})" if br.get("note") else "")
        share = br["advances"] / (br["advances"] + br["declines"])
        return (share >= 0.55 if dirn > 0 else share <= 0.45), f"NIFTY 50 advances {br['advances']} / declines {br['declines']} ({share:.0%})"
    if cid == "VIX":
        v = ctx.get("vix") or {}
        if not v.get("available") or v.get("last") is None:
            return None, "India VIX NOT AVAILABLE"
        return 11.0 <= v["last"] <= 24.0, f"India VIX {v['last']} (buying allowed 11-24)"
    if cid == "PREM_MOM":
        pm = (ctx.get("prem") or {}).get("CE" if dirn > 0 else "PE")
        if not pm:
            return None, "ATM premium history NOT AVAILABLE"
        return pm
    raise KeyError(cid)


def confirmations(dirn: int, bar: dict, ctx: dict) -> dict:
    return {cid: confirm(cid, dirn, bar, ctx) for cid in CONFIRMATIONS}


# --------------------------------------------------------------- combinations
COMBOS: dict[str, dict] = {
    "C_EMA9_VWAP_PA": dict(n=101, label="EMA 9 + VWAP + Price Action",
                           rule="EMA9 crossover/pullback signal, close beyond VWAP, candle body>=50% & close in top 35%"),
    "C_EMA50_TREND": dict(n=102, label="EMA 50 + Strong Candle + Trend",
                          rule="EMA50 strong-candle signal with EMA20 beyond EMA50 and ADX >= 20"),
    "C_ORB_RETEST_CANDLE": dict(n=103, label="ORB + Retest + Candle Strength",
                                rule="ORB retest signal whose confirmation candle has body >= 60%"),
    "C_SWEEP_CHOCH_FVG": dict(n=104, label="Liquidity Sweep + CHoCH + FVG",
                              rule="CHoCH now, a same-side liquidity sweep in the last 6 bars and a same-side FVG formed in the last 6 bars"),
    "C_IFVG_PA": dict(n=105, label="IFVG + Price Action", rule="IFVG signal with candle body >= 60% and close in top 30%"),
    "C_VWAP_FUT_OI": dict(n=106, label="VWAP + Futures Direction + OI",
                          rule="VWAP reclaim signal, futures direction confirmed and ATM±2 OI change confirmed"),
    "C_MTF_CHAIN": dict(n=107, label="Multi-Timeframe + Option Chain Confirmation",
                        rule="1m/5m/15m/30m newly aligned on this bar (not aligned on the previous bar), OI and PCR confirmed; a later re-alignment is a fresh confirmation"),
    "C_BREADTH_VWAP_EMA": dict(n=108, label="Market Breadth + VWAP + EMA",
                               rule="EMA9 crossover signal, close beyond VWAP and breadth confirmed"),
    "C_FIB_TREND": dict(n=109, label="Fibonacci Pullback + Trend Continuation",
                        rule="Fibonacci 0.5-0.618 signal with EMA20 beyond EMA50 and EMA50 sloping with the trade"),
    "C_BRK_OI_VOL": dict(n=110, label="Breakout + OI + Volume Confirmation",
                         rule="ORB / breakout-retest / multiple-retest signal, OI change confirmed and relative volume >= 1.2"),
}
for _k, _v in COMBOS.items():
    STRATEGIES[_k] = dict(n=_v["n"], label=_v["label"], group="Combination", kind="COMBO", rule=_v["rule"])


def _combo(cid, dirn, x, j, a, raw, conf, ctx):
    """raw: {bar index: {strategy id: (reason, stop)}} for this side (mirrored prices); conf: confirmations for this side."""
    b = x[j]
    now = raw.get(j, {})

    def ok(c):
        return conf.get(c, (None, ""))[0] is True

    def recent(sid, n):
        return any(sid in raw.get(k, {}) for k in range(j - n, j + 1))

    if cid == "C_EMA9_VWAP_PA":
        s = now.get("EMA9_MOM") or now.get("EMA9_PB")
        if s and b["c"] > _need_vwap(b) and _bull(b, 0.5, 0.65):
            return "EMA9 signal + beyond VWAP + strong candle", s[1]
    elif cid == "C_EMA50_TREND":
        s = now.get("EMA50_STRONG")
        if s and b["e20"] > b["e50"] and (b["adx"] or 0) >= 20:
            return f"EMA50 strong candle in trend (ADX {b['adx']:.0f})", s[1]
    elif cid == "C_ORB_RETEST_CANDLE":
        s = now.get("ORB_RETEST")
        if s and b["body_pct"] >= 0.6:
            return "ORB retest with a strong confirmation candle", s[1]
    elif cid == "C_SWEEP_CHOCH_FVG":
        s = now.get("CHOCH")
        if s and recent("LIQ_SWEEP", 6) and any(z[1] == 1 for z in _fvgs(x, j - 6, j)):
            return "liquidity sweep -> CHoCH -> fair value gap", s[1]
    elif cid == "C_IFVG_PA":
        s = now.get("IFVG")
        if s and _bull(b, 0.6, 0.7):
            return "IFVG with strong price action", s[1]
    elif cid == "C_VWAP_FUT_OI":
        s = now.get("VWAP_RECLAIM")
        if s and ok("FUT_DIR") and ok("OI_CHANGE"):
            return "VWAP reclaim + futures direction + OI change", s[1]
    elif cid == "C_MTF_CHAIN":
        prev_ok = ctx.get("mtf_prev", {}).get(dirn)
        if ok("MTF") and prev_ok is False and ok("OI_CONF") and ok("PCR"):
            return "all four timeframes aligned + OI + PCR", _low(x, j) - 0.1 * a
    elif cid == "C_BREADTH_VWAP_EMA":
        s = now.get("EMA9_MOM")
        if s and b["c"] > _need_vwap(b) and ok("BREADTH"):
            return "EMA9 crossover + beyond VWAP + breadth", s[1]
    elif cid == "C_FIB_TREND":
        s = now.get("FIB_PB")
        if s and b["e20"] > b["e50"] and (b["slope50"] or 0) > 0:
            return "Fibonacci pullback in trend", s[1]
    elif cid == "C_BRK_OI_VOL":
        s = now.get("ORB") or now.get("BRK_RETEST") or now.get("MULTI_RETEST")
        if s:
            if b.get("rvol") is None:
                raise _NA("relative volume NOT AVAILABLE")
            if ok("OI_CHANGE") and b["rvol"] >= 1.2:
                return f"breakout + OI change + volume {b['rvol']:.1f}x", s[1]
    return None


# ------------------------------------------------------------------ evaluation
def raw_signals(x: list[dict], j: int, ctx: dict) -> tuple[dict, dict]:
    """Every strategy rule on bar ``j`` of one side's (possibly mirrored) bars: ({id: (reason, stop)}, {id: NA reason})."""
    out, na = {}, {}
    b = x[j]
    if j < 1 or not b.get("atr") or b["end"] <= OBS_END or b["end"] > ENTRY_TO or b.get("gap_before"):
        return out, na
    for sid, f in _RULES.items():
        try:
            r = f(x, j, b["atr"], ctx)
        except _NA as e:
            na[sid] = str(e)
            continue
        if r:
            out[sid] = r
    return out, na


def evaluate(day_bars: list[dict], j: int, P: dict, ctx: dict) -> tuple[list[dict], dict]:
    """All signals (strategies + combinations) at completed bar ``j`` (today's 5-minute bars), and NOT AVAILABLE reasons.

    ``ctx``: pdh/pdl (previous session), chain, spot, breadth, vix, prem, tf (latest 1/15/30m bars at or before
    this bar), mtf_prev {dirn: bool|None}. Returns real-price stops."""
    sigs, na = [], {}
    b = day_bars[j]
    for dirn in (1, -1):
        x = day_bars if dirn > 0 else mirror(day_bars)
        cx = dict(ctx)
        if dirn < 0:
            cx["pdl"] = -ctx["pdh"] if ctx.get("pdh") is not None else None
        raw = {}
        for k in range(max(1, j - 6), j + 1):
            r, n = raw_signals(x, k, cx)
            raw[k] = {s: v for s, v in r.items() if SIDE_ONLY.get(s, dirn) == dirn}
            if k == j:
                for s, why in n.items():
                    na[s] = why
        conf = ctx.get("conf", {}).get(dirn) or confirmations(dirn, b, ctx)
        found = dict(raw.get(j, {}))
        if b.get("atr") and OBS_END < b["end"] <= ENTRY_TO and not b.get("gap_before"):
            for cid in COMBOS:
                try:
                    r = _combo(cid, dirn, x, j, b["atr"], raw, conf, cx)
                except _NA as e:
                    na[cid] = str(e)
                    continue
                if r:
                    found[cid] = r
        for sid, (reason, stop) in found.items():
            stop = stop if dirn > 0 else -stop
            entry = b["c"]
            dist = max((entry - stop) * dirn, P.get("min_stop", 0.0), 0.3 * b["atr"])
            sigs.append(dict(strategy=sid, kind=STRATEGIES[sid]["kind"], dirn=dirn, side="CE" if dirn > 0 else "PE",
                             j=j, t=b["t_end"], end=b["end"], entry_ref=entry, atr=b["atr"],
                             stop_spot=round(entry - dirn * dist, 2), risk_pts=round(dist, 2), reason=reason,
                             confirmations={k: dict(ok=v[0], detail=v[1]) for k, v in conf.items()}))
    return sigs, na


__all__ = ["STRATEGIES", "CONFIRMATIONS", "COMBOS", "evaluate", "confirmations", "confirm", "mirror", "NA"]
