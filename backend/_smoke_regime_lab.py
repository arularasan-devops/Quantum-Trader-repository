"""Smoke: PAPER NIFTY/SENSEX Regime Lab (M-*) — 6 strategies x 2 instruments = 12 books, ₹2.5L each,
exactly 1 lot, completed candles only, 4-state regime gate, executable ask/bid fills, isolation from
every other book family and from LIVE. Synthetic data only; no network, no broker."""
import datetime as dt
import json
import math
import os
import random
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
os.environ.pop("QT_DB_URL", None)
from app.analysis import regime_lab_core as C  # noqa: E402
from app.analysis.option_costs import charges  # noqa: E402
from app.config import settings  # noqa: E402
from app.engine import regime_lab as rl  # noqa: E402
from app.engine.nifty_lab import NiftyLab  # noqa: E402
from app.engine.paper_books import PaperBooks  # noqa: E402
from app.engine.strategy_books import StrategyBooks  # noqa: E402
from app.market.instruments import get_spec  # noqa: E402
from app.models import Candle  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


IST = C.IST


def ep(day, m, s=0):
    return int(dt.datetime(day.year, day.month, day.day, m // 60, m % 60, tzinfo=IST).timestamp()) + s


DAYS = [dt.date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8)]
D = DAYS[-1]


def session(day, f, vol=100.0):
    out = []
    for m in range(555, 930):
        a, b = f(m - 555), f(m - 554)
        out.append(Candle(time=ep(day, m), open=a, high=max(a, b) + 1.0, low=min(a, b) - 1.0, close=b, volume=vol))
    return out


def series(today, base=26000.0):
    cs = []
    for k, d in enumerate(DAYS[:-1]):     # warm-up sessions: gentle wave
        cs += session(d, lambda i, k=k: base + 30 * math.sin(i / 25 + k))
    return cs + session(D, today)


up = lambda i: 26000 + 0.9 * i + 6 * math.sin(i / 4)           # noqa: E731  steady rise with small pullbacks
down = lambda i: 26000 - 0.9 * i + 6 * math.sin(i / 4)         # noqa: E731
flat = lambda i: 26000 + 25 * math.sin(i / 9)                  # noqa: E731  oscillating range
P = C.PARAMS["NIFTY"]


def day_of(cs, now=None):
    bars = C.enrich(C.build_bars([(c.time, c.open, c.high, c.low, c.close, c.volume) for c in cs], 5, now))
    return [b for b in bars if b["day"] == D.isoformat()]


# ------------------------------------------------------------------ static
check("off by default", settings.regime_lab_enabled is False)
check("exactly six strategies, NIFTY/SENSEX only (no CRUDEOIL)", len(C.STRATEGIES) == 6
      and C.INSTRUMENTS == ("NIFTY", "SENSEX"))
src = open(rl.__file__).read() + open(C.__file__).read()
check("no order path in the Lab code", not any(w in src for w in ("place_order", "placeOrder", "modify_order",
                                                                     "cancel_order", "smart_api", "auto_trade")))
check("no profit/loss lock or dynamic sizing in the Lab", "lock" not in open(C.__file__).read().lower()
      and "risk_pct" not in rl.RegimeLab.size.__code__.co_names)

# ------------------------------------------------------------------ bars / no lookahead
cs = series(up)
db = day_of(cs)
check("5m bars aligned 09:15, complete only (75/day)", len(db) == 75 and db[0]["s"] == 555)
gap = [c for c in cs if not (ep(D, 600) <= c.time < ep(D, 602))]
check("a 5m bar with a missing minute is skipped, never filled", not any(b["s"] == 600 for b in day_of(gap)))
check("bar after a gap is flagged and reads UNCERTAIN",
      [r for b, r in zip(day_of(gap), C.regimes_for_day(day_of(gap), P)) if b["s"] == 605][0][0] == C.UNC)
part = day_of(cs, now=ep(D, 602, 30))
check("live: the forming bar (10:00-10:05 at 10:02:30) is not built", part[-1]["end"] == 600, part[-1]["end"])
check("3m bars built from complete minutes",
      all(b["end"] - b["s"] == 3 for b in C.build_bars([(c.time, c.open, c.high, c.low, c.close, 1) for c in cs], 3)))
random.seed(7)
px = [26000.0]
for _ in range(374):
    px.append(px[-1] + random.gauss(0, 6))
rw = series(lambda i: px[min(i, 374)])
full = day_of(rw)
R_full, S_full = C.regimes_for_day(full, P), C.detect(full, C.regimes_for_day(full, P), P)
ok_prefix = True
for k in range(5, 76, 7):
    pre = day_of([c for c in rw if c.time + 60 <= ep(D, 555 + 5 * k)], now=ep(D, 555 + 5 * k))
    rp = C.regimes_for_day(pre, P)
    sp = [(s["j"], s["strategy"], s["dirn"]) for s in C.detect(pre, rp, P)]
    ok_prefix &= rp == R_full[:len(pre)] and sp == [(s["j"], s["strategy"], s["dirn"]) for s in S_full if s["j"] < len(pre)]
check("no lookahead: regimes and signals on a prefix equal the full-day result", ok_prefix)
check("every signal fires after 09:30 and by 14:30, at a completed bar", all(C.OBS_END < s["end"] <= C.ENTRY_TO for s in S_full))

# ------------------------------------------------------------------ regimes
for name, f, want in (("UP_TREND", up, C.UP), ("DOWN_TREND", down, C.DOWN), ("SIDEWAYS", flat, C.SIDE)):
    d = day_of(series(f))
    rg = [r[0] for r in C.regimes_for_day(d, P)]
    later = rg[30:]
    check(f"{name} day classified {want} most of the session", later.count(want) / len(later) >= 0.6,
          {x: later.count(x) for x in set(later)})
rg = C.regimes_for_day(db, P)
check("09:15-09:30 is observation (UNCERTAIN, no entries)", all(r[0] == C.UNC for b, r in zip(db, rg) if b["end"] < 570))
first = next(j for j, r in enumerate(rg) if r[0] == C.UP)
check("first trend needs confirmation bars (unconfirmed transition = UNCERTAIN)",
      "unconfirmed" in rg[first - 1][1] or rg[first - 1][0] == C.UNC, rg[first - 1])
flips = sum(1 for a, b in zip(rg, rg[1:]) if a[0] != b[0])
check("hysteresis: a trend day does not flicker (<= 4 changes)", flips <= 4, flips)
bad = [dict(b) for b in db]
for b in bad[40:]:
    b["adx"] = None
check("missing indicator data -> UNCERTAIN", all(r[0] == C.UNC for r in C.regimes_for_day(bad, P)[40:]))


# ------------------------------------------------------------------ strategy rules (hand-built bars)
def bar(j, o, h, l, c, e20=None, e50=None, atr=10.0, adx=15.0, s=None):
    s = 575 + 5 * j if s is None else s
    b = dict(day=D.isoformat(), s=s, end=s + 5, t=ep(D, s), t_end=ep(D, s + 5), o=o, h=h, l=l, c=c, v=1, vol_ok=True,
             e9=c, e20=e20 if e20 is not None else c, e50=e50 if e50 is not None else c, atr=atr, adx=adx,
             pdi=20, mdi=20, slope50=0.0, vwap=None, rvol=None, sh=[], sl=[], gap_before=False)
    b.update(C.candle_metrics(b, atr))
    return b


def opening(lo=1000.0, hi=1020.0):
    return [bar(0, lo + 5, hi, lo, lo + 10, s=555), bar(0, lo + 10, hi - 2, lo + 2, lo + 8, s=560),
            bar(0, lo + 8, hi - 4, lo + 4, lo + 12, s=565)]


def run(bars, regime):
    return C.detect(bars, [(regime, "test")] * len(bars), P)


def trend_bars(d):
    """Trend with a pullback to EMA20 then a strong confirmation bar (d=+1 CE, -1 PE)."""
    s0 = opening()
    e20, e50 = 1010 + d * 20, 1010
    pb = bar(0, e20 + d * 8, max(e20 + d * 8, e20 + d * 1) + 1, min(e20 + d * 8, e20 + d * 1) - 1, e20 + d * 1, e20, e50)
    cf_o, cf_c = e20 + d * 1, e20 + d * 9
    cf = bar(1, cf_o, max(cf_o, cf_c) + 0.5, min(cf_o, cf_c) - 0.5, cf_c, e20, e50)
    return s0 + [bar(0, e20 + d * 12, e20 + d * 14 if d > 0 else e20 + d * 6, e20 + d * 6 if d > 0 else e20 + d * 14,
                     e20 + d * 10, e20, e50, s=570), pb, cf]


for d, strat, reg in ((1, "TP_CE", C.UP), (-1, "TP_PE", C.DOWN)):
    sg = [s for s in run(trend_bars(d), reg) if s["strategy"] == strat]
    check(f"{strat}: pullback to EMA20 + completed confirmation -> {('CE' if d > 0 else 'PE')} signal",
          len(sg) == 1 and sg[0]["side"] == ("CE" if d > 0 else "PE") and sg[0]["j"] == 5, sg)
    st_ = sg[0]["stops"] if sg else {}
    check(f"{strat}: structural stops beyond the pullback, never 2-3 pts",
          sg and all((sg[0]["entry_ref"] - v) * d >= P["min_stop"] - 1e-9 for v in st_.values()), st_)
    check(f"{strat}: wrong regime / UNCERTAIN -> no signal",
          not [s for s in run(trend_bars(d), C.UNC) + run(trend_bars(d), C.SIDE) if s["strategy"] == strat])
    ext = trend_bars(d)
    ext[-1] = bar(1, ext[-1]["o"], ext[-1]["o"] + d * 20 if d > 0 else ext[-1]["o"] + 0.5,
                  ext[-1]["o"] - 0.5 if d > 0 else ext[-1]["o"] + d * 20, ext[-1]["o"] + d * 19.5, ext[-1]["e20"], 1010)
    check(f"{strat}: extended confirmation (> 1 ATR from EMA20) is not chased",
          not [s for s in run(ext, reg) if s["strategy"] == strat])


def orb_bars(d, fail=False):
    s0 = opening()
    lvl = 1020 if d > 0 else 1000
    br = bar(0, lvl - d * 2, lvl + d * 8 if d > 0 else lvl + 2, lvl - 2 if d > 0 else lvl + d * 8, lvl + d * 6)
    rt = bar(1, lvl + d * 6, lvl + d * 7 if d > 0 else lvl - d * 1, lvl - d * 1 if d > 0 else lvl + d * 7, lvl + d * 2)
    if fail:
        rt = bar(1, lvl + d * 6, lvl + d * 7 if d > 0 else lvl + 4, lvl - 4 if d > 0 else lvl + d * 7, lvl - d * 3)
    cf = bar(2, lvl + d * 2, lvl + d * 10 if d > 0 else lvl + 1, lvl + 1 if d < 0 else lvl + 1, lvl + d * 9)
    if d < 0:
        cf = bar(2, lvl - 2, lvl - 1, lvl - 10, lvl - 9)
    return s0 + [bar(0, 1010, 1015, 1005, 1012, s=570), br, rt, cf]


for d, strat, reg in ((1, "ORB_CE", C.UP), (-1, "ORB_PE", C.DOWN)):
    sg = [s for s in run(orb_bars(d), reg) if s["strategy"] == strat]
    check(f"{strat}: break of {'ORH' if d > 0 else 'ORL'}, retest, confirmation -> 1 signal", len(sg) == 1, sg)
    check(f"{strat}: immediate return into the range = failed breakout, no ORB signal",
          not [s for s in run(orb_bars(d, fail=True), reg) if s["strategy"] == strat])
    check(f"{strat}: opposite regime -> no signal", not [s for s in run(orb_bars(d), C.DOWN if d > 0 else C.UP)
                                                         if s["strategy"] == strat])


def range_bars(width=60.0, side=1, mid_close=False):
    lo, hi = 1000.0, 1000.0 + width
    bs = opening(lo + 10, lo + 30)[:0]
    seq = [(lo + 20, hi, lo + 15, hi - 5), (hi - 5, hi - 2, lo + 5, lo + 8), (lo + 8, hi - 3, lo + 1, hi - 6),
           (hi - 6, hi - 1, lo + 2, lo + 4), (lo + 4, hi - 4, lo + 3, hi - 8), (hi - 8, hi - 3, lo + 2, lo + 6),
           (lo + 6, hi - 6, lo + 4, hi - 10), (hi - 10, hi - 5, lo + 6, lo + 12), (lo + 12, hi - 8, lo + 8, lo + 16)]
    for k, (o, h, l, c) in enumerate(seq):
        bs.append(bar(k, o, h, l, c, s=555 + 5 * k, atr=15.0))
    n = len(bs)
    if side > 0:
        rej = bar(n, lo + 10, lo + 12, lo - 1, lo + 9, atr=15.0, s=555 + 5 * n)
        cc = (lo + width / 2) if mid_close else lo + 14
        cf = bar(n + 1, lo + 9, cc + 1, lo + 8, cc, atr=15.0, s=560 + 5 * n)
    else:
        rej = bar(n, hi - 10, hi + 1, hi - 12, hi - 9, atr=15.0, s=555 + 5 * n)
        cc = (lo + width / 2) if mid_close else hi - 14
        cf = bar(n + 1, hi - 9, hi - 8, cc - 1, cc, atr=15.0, s=560 + 5 * n)
    return bs + [rej, cf]


for side, nm in ((1, "CE at support"), (-1, "PE at resistance")):
    sg = [s for s in run(range_bars(side=side), C.SIDE) if s["strategy"] == "RANGE_REV"]
    check(f"RANGE_REV: {nm} after rejection + confirmation", len(sg) == 1 and sg[0]["dirn"] == side
          and sg[0]["target"] is not None, sg)
    check(f"RANGE_REV {nm}: confirmation at the midpoint is refused",
          not [s for s in run(range_bars(side=side, mid_close=True), C.SIDE) if s["strategy"] == "RANGE_REV"])
    check(f"RANGE_REV {nm}: narrow range (cannot pay costs) is refused",
          not [s for s in run(range_bars(width=20.0, side=side), C.SIDE) if s["strategy"] == "RANGE_REV"])
    check(f"RANGE_REV {nm}: trend regime -> no signal",
          not [s for s in run(range_bars(side=side), C.UP) if s["strategy"] == "RANGE_REV"])


def failed_bars(d, confirm=True):
    """Range day; PE (d=-1): a poke above ORH that closes back below, then a bearish confirmation."""
    s0 = opening(1000.0, 1040.0)
    mid = [bar(k, 1020, 1030, 1010, 1022, s=570 + 5 * k, atr=15.0) for k in range(3)]
    lvl = 1040.0 if d < 0 else 1000.0
    att = bar(0, lvl + d * 5, lvl + 6 if d < 0 else lvl + 5, lvl - 5 if d < 0 else lvl - 6, lvl - d * 0 + (2 if d < 0 else -2),
              s=585, atr=15.0)
    back = bar(1, att["c"], att["c"] + 0.5 if d < 0 else att["c"] + 4, att["c"] - 4 if d < 0 else att["c"] - 0.5,
               lvl + d * 3, s=590, atr=15.0)
    cf_c = lvl + d * 9
    cf = bar(2, back["c"], max(back["c"], cf_c) + 0.5, min(back["c"], cf_c) - 0.5, cf_c if confirm else back["c"] - d * 1,
             s=595, atr=15.0)
    return s0 + mid + [att, back, cf]


for d, nm in ((-1, "PE after failed breakout"), (1, "CE after failed breakdown")):
    sg = [s for s in run(failed_bars(d), C.SIDE) if s["strategy"] == "FAILED_BRK"]
    check(f"FAILED_BRK: {nm} only after close back inside + separate confirmation", len(sg) == 1
          and sg[0]["dirn"] == d and sg[0]["j"] == len(failed_bars(d)) - 1, sg)
    check(f"FAILED_BRK {nm}: stop beyond the failure extreme",
          sg and (sg[0]["stops"]["SWING"] - sg[0]["entry_ref"]) * -d > 0, sg)
    check(f"FAILED_BRK {nm}: no entry on the attempt or the failure bar itself",
          not [s for s in run(failed_bars(d)[:-1], C.SIDE) if s["strategy"] == "FAILED_BRK"])
    check(f"FAILED_BRK {nm}: no confirmation -> no signal",
          not [s for s in run(failed_bars(d, confirm=False), C.SIDE) if s["strategy"] == "FAILED_BRK"])

# ------------------------------------------------------------------ trade manager
sig0 = dict(dirn=1, strategy="TP_CE", t=0, stops={"SWING": 990.0}, invalid={"kind": "LEVEL", "level": 995.0}, j=0)
tr = C.Trade(sig0, "SWING", "TRAIL_CANDLE", 1000.0, 100.0)
b1 = bar(0, 1000, 1012, 1004, 1010)
tr.on_bar(b1, C.UP)
s1 = tr.stop
tr.on_bar(bar(1, 1010, 1011, 996, 999), C.UP)
check("trail tightens only after a favourable move and never loosens", s1 > 990 and tr.stop == s1, (s1, tr.stop))
check("trailing history recorded", tr.trail and tr.trail[0]["old"] == 990.0)
check("LEVEL invalidation on a completed close", C.Trade(sig0, "SWING", "T2R", 1000, 100).on_bar(
    bar(0, 1000, 1001, 990, 994), C.UP) == "STRUCTURE INVALIDATED")
t2 = C.Trade(sig0, "SWING", "T2R", 1000.0, 100.0)
check("T2R target = entry + 2R", abs(t2.target - 1020) < 1e-9 and t2.on_price(1021, 1001)[0] == "TARGET")
check("stop checked before target in the same range (conservative)", t2.on_price(1025, 989)[0] == "STOP LOSS")
check("emergency premium stop at -35% of the fill", t2.on_premium(64.9) == "EMERGENCY PREMIUM STOP"
      and C.Trade(sig0, "SWING", "T2R", 1000, 100).on_premium(66) is None)
r = C.Trade.restore(json.loads(json.dumps(tr.state())))
check("trade state survives JSON round-trip (restart)", r.stop == tr.stop and r.trail == tr.trail)

# ------------------------------------------------------------------ engine (12 books)
settings.regime_lab_enabled = True
settings.data_provider = "angelone"
type(settings).hours_ignored = lambda self: False
orders = []
CS = series(up)
DB_ = day_of(CS)
J = 20
SIG_T = DB_[J]["t_end"]


def fake_detect(inst_side="CE", strat="TP_CE", regime=C.UP, j=J, ref=None):
    def f(day_bars, regimes, Pp):
        if len(day_bars) <= j:
            return []
        b = day_bars[j]
        d = 1 if inst_side == "CE" else -1
        e = b["c"] if ref is None else ref
        return [dict(j=j, t=b["t_end"], end=b["end"], strategy=strat, dirn=d, side=inst_side, regime=regime,
                     entry_ref=e, atr=10.0, stops={"SWING": e - d * 15, "CANDLE": e - d * 12, "ATR": e - d * 10},
                     bar={}, reason="test", invalid={})]
    return f


def make_st(inst, spot, upto, ready=True):
    step = float(get_spec(inst).strike_step)
    pv = NS(_spot=spot, futures_candles_live=lambda n: [c for c in CS if c.time + 60 <= upto][-n:],
            place_order=lambda *a, **k: orders.append(a), _future=None, _quotes={})
    return NS(instrument=inst, _last_market_status="X", _feed_ready=lambda: ready, provider=pv, position=None,
              _feed_health=lambda: NS(mode="push", live=True, state="CONNECTED", source="LIVE", ws_connected=True,
                                      underlying_age_sec=0.5, option_age_sec=0.5), step=step)


def chain(inst, spot, now, ts=None, half=0.25, ask_size=500, crossed=False):
    step = float(get_spec(inst).strike_step)
    k0 = round(spot / step) * step
    out = []
    for k in (k0 + j * step for j in range(-3, 4)):
        for typ in ("CE", "PE"):
            px = max(5.0, 120 + ((spot - k) if typ == "CE" else (k - spot)) / 2)
            bid, ask = round(px - half, 2), round(px + half, 2)
            if crossed:
                bid, ask = ask, bid
            out.append(NS(symbol=f"{inst}{int(k)}{typ}", strike=k, option_type=NS(value=typ), premium=px, bid=bid,
                          ask=ask, bid_size=500, ask_size=ask_size, book_ts=now if ts is None else ts, volume=1, oi=1,
                          lot_size=None, expiry="2026-12-15"))
    return out


_PG = os.environ.get("QT_SMOKE_PG")   # e.g. postgresql://postgres:pw@localhost:55432/qt -> fresh DB per lab
_n = [0]


def lab():
    if not _PG:
        return rl.RegimeLab(Database(f"sqlite:///{tempfile.mkdtemp()}/rl.db"))
    import psycopg
    _n[0] += 1
    name = f"rl_smoke_{os.getpid()}_{_n[0]}"
    with psycopg.connect(_PG, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    return rl.RegimeLab(Database(_PG.rsplit("/", 1)[0] + "/" + name))


orig_detect = C.detect
L = lab()
ids = [b.id for b in L.books]
check("exactly 12 books: 6 strategies x NIFTY/SENSEX", len(ids) == 12 and len(set(ids)) == 12
      and all(rl.book_id(i, s) in ids for i in ("NIFTY", "SENSEX") for s in C.STRATEGIES), ids)
check("each book ₹2,50,000 own capital", all(b.capital == 250000 and L.balance(b) == 250000 for b in L.books))
L.on_tick(make_st("CRUDEOIL", 6000, SIG_T + 5), None, [], SIG_T + 5)
check("CRUDEOIL ticks are ignored", L.db.query_one("SELECT COUNT(*) AS n FROM ml_intel")["n"] == 0)

C.detect = fake_detect()
spot = DB_[J]["c"] + 1
t = SIG_T + 5
L.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t), t)
B = L._by_id["M-NIFTY-TP_CE"]
p = B.positions.get("NIFTY")
ex = L._exec.get(p.trade_id) if p else {}
LOT = int(get_spec("NIFTY").lot_size)
q = next((x for x in chain("NIFTY", spot, t) if p and x.symbol == p.option), None)
check("signal -> exactly 1 lot of the ATM CE", p is not None and p.lots == 1 and p.lot_size == LOT
      and p.option.endswith("CE"), p)
check("entry fill = fresh ask + 0.05 slippage (never LTP/mid)", p and q and p.entry == round(q.ask + 0.05, 2))
check("execution row: regime, setup, stop, strike, spread, quote age, delay, intel link", ex.get("regime") == C.UP
      and ex.get("initial_stop_spot") is not None and ex.get("strike") and ex.get("entry_spread_pct") is not None
      and ex.get("entry_quote_age") == 0 and ex.get("signal_to_entry_sec") == 5 and ex.get("intel_id")
      and L.db.query_one("SELECT COUNT(*) AS n FROM ml_intel WHERE id = ?", (ex.get("intel_id"),))["n"] == 1, ex)
check("journal: TAKEN signal row", L.db.query_one("SELECT COUNT(*) AS n FROM jr_book_signals WHERE book = ? "
                                                  "AND action = 'TAKEN'", (B.id,))["n"] == 1)
for k in range(1, 6):
    tt = t + k
    L.on_tick(make_st("NIFTY", spot, tt), None, chain("NIFTY", spot, tt), tt)
check("repeated ticks on the same signal -> no duplicate trade",
      L.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ?", (B.id,))["n"] == 1)
check("other 11 books untouched", all(not b.positions and L.balance(b) == 250000 for b in L.books if b is not B))
check("no broker call", orders == [])
intel = L.intel()["NIFTY"]
check("intel: regime + NOT AVAILABLE fields (never fabricated)", intel.get("regime") in (C.UP, C.DOWN, C.SIDE, C.UNC)
      and intel["not_available"]["cvd"] and intel["news"]["status"] == "NOT AVAILABLE"
      and intel["futures"] == {"available": False, "note": "NOT AVAILABLE"}, intel.get("futures"))

# restart: position, stop and dedupe survive
L2 = rl.RegimeLab(L.db)
p2 = L2._by_id["M-NIFTY-TP_CE"].positions.get("NIFTY")
check("restart restores the open position and its trade state", p2 is not None and p2.trade_id in L2._trades
      and L2._trades[p2.trade_id].stop == L._trades[p.trade_id].stop)
tt = t + 20
L2.on_tick(make_st("NIFTY", spot, tt), None, chain("NIFTY", spot, tt), tt)
check("restart: the same signal is not taken twice",
      L2.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ?", (B.id,))["n"] == 1)
stop = L2._trades[p2.trade_id].stop
tt = t + 40
L2.on_tick(make_st("NIFTY", stop - 1, tt), None, chain("NIFTY", stop - 1, tt, ts=tt - 30), tt)
check("stop hit with a stale bid: trigger kept, no fill", "NIFTY" in L2._by_id["M-NIFTY-TP_CE"].positions
      and L2._exec[p2.trade_id]["exit_trigger"].startswith("STOP LOSS"))
tt += 3
qs = chain("NIFTY", stop - 1, tt)
L2.on_tick(make_st("NIFTY", stop - 1, tt), None, qs, tt)
row = L2.db.query_one("SELECT * FROM jr_book_trades WHERE book = ?", (B.id,))
bid = next(x.bid for x in qs if x.symbol == p2.option)
want = (round(bid - 0.05, 2) - p2.entry) * LOT - charges(p2.entry, round(bid - 0.05, 2), LOT, "NIFTY").total
check("stop exit at the next fresh bid - 0.05, net of charges", row["status"] == "CLOSED"
      and row["exit_price"] == round(bid - 0.05, 2) and abs(row["net_pnl"] - round(want, 2)) < 0.02, dict(row))
B2 = L2._by_id["M-NIFTY-TP_CE"]
check("book balance = own capital + own net P&L; others unchanged",
      abs(L2.balance(B2) - (250000 + row["net_pnl"])) < 0.01
      and all(L2.balance(b) == 250000 for b in L2.books if b is not B2))
ex2 = L2._exec[p2.trade_id]
check("execution row closed: exit fill, gross, charges, net, MFE/MAE, slippage cost", ex2["exit_fill"] == row["exit_price"]
      and ex2["net_pnl"] == row["net_pnl"] and ex2["charges"] == row["costs"] and ex2["mae_spot"] is not None
      and ex2["slippage_cost"] == round(0.10 * LOT, 2))
s = next(x for x in L2.summary()["books"] if x["book"] == B.id)
check("dashboard summary = ledger (trades, net, SL count, %)", s["trades"] == 1 and s["net_pnl"] == row["net_pnl"]
      and s["sl_count"] == 1 and s["sl_pct"] == 100.0 and s["strategy_id"] == "TP_CE" and s["instrument"] == "NIFTY")

# held strike outside the ATM chain window: exit priced from the provider's own quote cache
C.detect = fake_detect()
Lh = lab()
Lh.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t), t)
ph = Lh._by_id["M-NIFTY-TP_CE"].positions["NIFTY"]
sth = make_st("NIFTY", spot, ep(D, 920, 5))
sth.provider._options = [NS(symbol=ph.option, token="T1")]
sth.provider._quotes = {"T1": dict(bid=111.0, ask=111.5, bid_size=900, ask_size=900, book_ts=ep(D, 920, 5))}
Lh.on_tick(sth, None, [], ep(D, 920, 5))
rh = Lh.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'M-NIFTY-TP_CE'")
check("held strike missing from the chain: exits at the cached fresh bid", rh["status"] == "CLOSED"
      and rh["exit_price"] == round(111.0 - 0.05, 2), dict(rh))

# restored position with no trade state -> recovery exit at the next fresh bid
Lr = lab()
Lr.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t), t)
pr = Lr._by_id["M-NIFTY-TP_CE"].positions["NIFTY"]
Lr.db.execute("DELETE FROM ml_exec WHERE trade_id = ?", (pr.trade_id,))
Lr2 = rl.RegimeLab(Lr.db)
tt = t + 30
Lr2.on_tick(make_st("NIFTY", spot, tt), None, chain("NIFTY", spot, tt), tt)
rr = Lr2.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'M-NIFTY-TP_CE'")
check("restart without trade state: position is not stranded (RECOVERY EXIT)", rr["status"] == "CLOSED"
      and rr["exit_reason"].startswith("RECOVERY EXIT"), dict(rr))

# thin top bid: wait up to 30 s for a bid that carries the lot, then fill and flag it
Lt = lab()
Lt.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t), t)
te_ = ep(D, 920, 1)
thin = lambda tt: [NS(**dict(vars(x), bid_size=10)) for x in chain("NIFTY", spot, tt)]  # noqa: E731
Lt.on_tick(make_st("NIFTY", spot, te_), None, thin(te_), te_)
check("thin bid (< 1 lot): no exit fill yet", "NIFTY" in Lt._by_id["M-NIFTY-TP_CE"].positions)
Lt.on_tick(make_st("NIFTY", spot, te_ + 31), None, thin(te_ + 31), te_ + 31)
rt = Lt.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'M-NIFTY-TP_CE'")
check("thin bid after 30 s: filled at the bid and flagged in the exit reason", rt["status"] == "CLOSED"
      and "thin bid 10" in rt["exit_reason"], dict(rt))

# a REST candle that lands late inside the same minute is still seen in time
late_cs = [c for c in CS if c.time < DB_[J]["t_end"] - 60]
C.detect = fake_detect()
Ll = lab()
stl = make_st("NIFTY", spot, t)
stl.provider.futures_candles_live = lambda n: late_cs[-n:]
Ll.on_tick(stl, None, chain("NIFTY", spot, t), t)
stl.provider.futures_candles_live = lambda n: [c for c in CS if c.time + 60 <= t][-n:]
Ll.on_tick(stl, None, chain("NIFTY", spot, t + 12), t + 12)
check("late REST candle in the same minute: signal still taken within 10 s",
      "NIFTY" in Ll._by_id["M-NIFTY-TP_CE"].positions)

# rejections
cases = [
    ("UNCERTAIN regime signal is rejected", fake_detect(regime=C.UNC), {}, "regime UNCERTAIN"),
    ("spread above the limit is rejected", fake_detect(), dict(half=5.0), "spread"),
    ("crossed/invalid book is rejected", fake_detect(), dict(crossed=True), "invalid book"),
    ("ask size below 1 lot is rejected", fake_detect(), dict(ask_size=10), "ask size"),
]
for name, det, kw, why in cases:
    C.detect = det
    Lx = lab()
    Lx.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t, **kw), t)
    r = Lx.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'M-NIFTY-TP_CE'")
    check(name, r is not None and r["action"] == "SKIPPED" and why in r["reason"]
          and Lx.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades")["n"] == 0, dict(r or {}))
C.detect = fake_detect()
Lx = lab()
for k in range(0, 100, 5):
    Lx.on_tick(make_st("NIFTY", spot, t + k), None, chain("NIFTY", spot, t + k, ts=SIG_T - 30), t + k)
r = Lx.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'M-NIFTY-TP_CE'")
check("stale quote for 90 s -> NO_QUOTE skip, never filled", r and "no fresh executable quote" in r["reason"]
      and Lx.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades")["n"] == 0, dict(r or {}))
Lx = lab()
Lx.on_tick(make_st("NIFTY", spot, t, ready=False), None, chain("NIFTY", spot, t), t)
check("feed not ready -> no entry", Lx.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades")["n"] == 0
      and "feed not ready" in Lx.summary()["books"][0]["last_reject"])
Lx = lab()
Lx.on_tick(make_st("NIFTY", spot + 20, t), None, chain("NIFTY", spot + 20, t), t)
r = Lx.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'M-NIFTY-TP_CE'")
check("late entry (> 0.5R from the signal close) is rejected", r and r["reason"].startswith("late"), dict(r or {}))
Lx = lab()
tl = SIG_T + 200
Lx.on_tick(make_st("NIFTY", spot, tl), None, chain("NIFTY", spot, tl), tl)
r = Lx.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'M-NIFTY-TP_CE'")
check("signal older than 90 s at start-up -> journalled as missed, no trade", r and r["reason"].startswith("missed"))

# one open position per book; PE side; SENSEX independent; time exit
C.detect = fake_detect("PE", "TP_PE", C.DOWN)
Ls = lab()
sp = DB_[J]["c"] - 1
Ls.on_tick(make_st("SENSEX", sp, t), None, chain("SENSEX", sp, t), t)
ps = Ls._by_id["M-SENSEX-TP_PE"].positions.get("SENSEX")
check("SENSEX PE book: 1 lot of the ATM PE, SENSEX lot size", ps is not None and ps.option.endswith("PE")
      and ps.lots == 1 and ps.lot_size == int(get_spec("SENSEX").lot_size))
check("NIFTY books unaffected by a SENSEX signal", all(not b.positions for b in Ls.books if "NIFTY" in b.id))
C.detect = fake_detect("PE", "TP_PE", C.DOWN, j=J + 1)
t3 = DB_[J + 1]["t_end"] + 3
Ls.on_tick(make_st("SENSEX", DB_[J + 1]["c"], t3), None, chain("SENSEX", DB_[J + 1]["c"], t3), t3)
r = Ls.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'M-SENSEX-TP_PE' AND action = 'SKIPPED'")
check("second signal while in a trade -> rejected (max one open position)", r and "already holds" in r["reason"])
te = ep(D, 920, 2)
Ls.on_tick(make_st("SENSEX", sp, te), None, chain("SENSEX", sp, te), te)
r = Ls.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'M-SENSEX-TP_PE'")
check("time exit at 15:20 at the fresh bid", r["status"] == "CLOSED" and r["exit_reason"] == "TIME EXIT 15:20")

# all 12 books trade independently on their own signals
Lall = lab()
for inst in ("NIFTY", "SENSEX"):
    for strat, cfg in C.STRATEGIES.items():
        side = "PE" if cfg["dirn"] < 0 else "CE"
        C.detect = fake_detect(side, strat, cfg["regimes"][0])
        Lall._bars.clear()
        Lall.on_tick(make_st(inst, spot, t), None, chain(inst, spot, t), t)
check("all 12 books opened exactly one 1-lot position each", all(len(b.positions) == 1 and
      all(p.lots == 1 for p in b.positions.values()) for b in Lall.books),
      [(b.id, len(b.positions)) for b in Lall.books])
check("12 separate ledgers", Lall.db.query_one("SELECT COUNT(DISTINCT book) AS n FROM jr_book_trades")["n"] == 12)
C.detect = orig_detect

# restart with all 12 open + rows of every other family in the same database
src = Lall.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'M-NIFTY-TP_CE'")
for fam in ("S-X", "Y-X", "L-X", "R-X", "E-X", "N-X", "PAPER-RISK"):
    row = dict(src, book=fam, trade_id=f"foreign-{fam}")
    Lall.db.execute(f"INSERT INTO jr_book_trades ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
foreign = lambda db: db.query("SELECT * FROM jr_book_trades WHERE substr(book, 1, 2) <> 'M-' ORDER BY trade_id")  # noqa: E731
before = foreign(Lall.db)
pos_before = {b.id: [(p.trade_id, p.option, p.entry, p.lots) for p in b.positions.values()] for b in Lall.books}
bal_before = {b.id: Lall.available(b) for b in Lall.books}
LR = rl.RegimeLab(Lall.db)
check("restart: all 12 books restore exactly their own position", pos_before ==
      {b.id: [(p.trade_id, p.option, p.entry, p.lots) for p in b.positions.values()] for b in LR.books}, pos_before)
check("restart: each book's available capital unchanged", bal_before == {b.id: LR.available(b) for b in LR.books})
check("restart: trade state restored for all 12", all(p.trade_id in LR._trades for b in LR.books for p in b.positions.values()))
for inst in ("NIFTY", "SENSEX"):
    LR.on_tick(make_st(inst, spot, t + 20), None, chain(inst, spot, t + 20), t + 20)
check("restart + ticks: still 12 trades, no duplicate entries", LR.trades()["total"] == 12)
check("restart + ticks: other families' rows byte-identical", foreign(LR.db) == before and len(before) == 7)
check("restart: Lab trade list carries no foreign rows", all(r["book"].startswith("M-") for r in LR.trades()["rows"]))

# isolation from other families
pb = PaperBooks(Lall.db, specs=["250000:RISK"])
check("Paper Books never see M- rows", all(not r["book"].startswith("M-") for r in pb.trades()["rows"]) and "'M-'" in PaperBooks.scope_sql)
check("Strategy books never see M- rows", StrategyBooks.scope_sql == "substr(book, 1, 2) = 'S-'"
      and all(not r["book"].startswith("M-") for r in StrategyBooks(Lall.db).trades()["rows"]))
check("NIFTY Lab never sees M- rows", all(not r["book"].startswith("M-") for r in NiftyLab(Lall.db).trades()["rows"]))
from app.engine import syed_books  # noqa: E402
check("Syed books scope excludes M-", "'Y-'" in syed_books.SyedBooks.scope_sql)
check("M- ledger rows only in the Regime Lab", Lall.trades()["total"] == 12
      and all(r["book"].startswith("M-") for r in Lall.trades()["rows"]))
check("enabled: NIFTY and SENSEX tick every cycle, CRUDEOIL not", rl.wants("NIFTY") and rl.wants("SENSEX") and not rl.wants("CRUDEOIL"))
settings.regime_lab_enabled = False
L0 = lab()
L0.on_tick(make_st("NIFTY", spot, t), None, chain("NIFTY", spot, t), t)
check("disabled: no rows written", L0.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades")["n"] == 0
      and L0.db.query_one("SELECT COUNT(*) AS n FROM ml_intel")["n"] == 0)
rl.on_tick(make_st("NIFTY", spot, t), None, [], t)
check("disabled: NIFTY/SENSEX not forced onto the priority tick list", not rl.wants("NIFTY") and not rl.wants("SENSEX"))
check("disabled: module on_tick builds nothing", rl._books is None)

print(f"\n{'ALL PASS' if not fails else f'{fails} FAILED'}")
raise SystemExit(1 if fails else 0)
