"""Smoke: PAPER NIFTY Option Buying Lab (N-*) — EMA20 pullback bounce PE, 1 lot, max 1 trade/day,
own ₹2.5L book, isolated from every other book family and from LIVE. Synthetic data only."""
import datetime as dt
import math
import os
import re
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
os.environ.pop("QT_DB_URL", None)
from app.analysis.option_costs import charges  # noqa: E402
from app.config import settings  # noqa: E402
from app.engine import ema_books as eb  # noqa: E402
from app.engine import nifty_lab as nl  # noqa: E402
from app.engine.paper_books import PaperBooks  # noqa: E402
from app.market.instruments import get_spec  # noqa: E402
from app.models import Candle  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


check("off by default", settings.nifty_lab_enabled is False)
nl.on_tick(NS(instrument="NIFTY"), None, [], 0.0)
check("disabled: on_tick builds nothing", nl._books is None)

settings.nifty_lab_enabled = True
settings.data_provider = "angelone"
settings.daily_profit_target = 0.0
settings.daily_lock_steps = ""
type(settings).hours_ignored = lambda self: False
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
LOT = int(get_spec("NIFTY").lot_size)
STEP = float(get_spec("NIFTY").strike_step)


def ep(day, m, s=0):
    return int(dt.datetime(day.year, day.month, day.day, m // 60, m % 60, tzinfo=IST).timestamp()) + s


D0, D1 = dt.date(2026, 12, 7), dt.date(2026, 12, 8)


def series(prev_red=True):
    cs = []
    for i, m in enumerate(range(555, 930)):          # previous session: steady fall (red) or rise
        px = 26300 - i * 0.5 if prev_red else 26100 + i * 0.5
        cs.append(Candle(time=ep(D0, m), open=px, high=px + 1, low=px - 1, close=px - 0.2 if prev_red else px + 0.2, volume=0))
    base = cs[-1].close
    for i, m in enumerate(range(555, 930)):          # today: falling trend with 30-minute pullbacks
        mid = base - i * 0.6 + 25 * math.sin(2 * math.pi * i / 30)
        o, c = mid + 0.8, mid - 0.8
        cs.append(Candle(time=ep(D1, m), open=o, high=max(o, c) + 1.5, low=min(o, c) - 1.5, close=c, volume=0))
    return cs


CS = series()
bars = nl.bars5(CS)
check("5m bars from complete minutes, aligned to 09:15", bars[0]["s"] == 555 and all(b["end"] - b["s"] == 5 for b in bars)
      and len([b for b in bars if b["day"] == D1.isoformat()]) == 75)
gap = [c for c in CS if not (ep(D1, 600) <= c.time < ep(D1, 602))]
check("a bar with a missing minute is skipped, never filled",
      not any(b["day"] == D1.isoformat() and b["s"] == 600 for b in nl.bars5(gap)))
check("previous session direction: red = -1, green = +1",
      nl.prev_day_dir(CS, D1.isoformat()) == -1 and nl.prev_day_dir(series(False), D1.isoformat()) == 1)
check("no previous session -> None", nl.prev_day_dir([c for c in CS if c.time >= ep(D1, 555)], D1.isoformat()) is None)
sig = nl.first_signal("EMA20_PB_PE", bars, D1.isoformat(), -1)
check("first signal found and meets every bar rule", sig is not None and sig["e20"] < sig["e50"]
      and sig["h"] >= sig["e20"] - 0.1 * sig["atr"] and sig["c"] < sig["e20"] and sig["c"] < sig["o"]
      and nl.WIN_FROM <= sig["end"] < nl.WIN_TO, sig)
check("it is the FIRST qualifying bar of the day", not any(
    b["day"] == D1.isoformat() and nl.WIN_FROM <= b["end"] < sig["end"] and nl.is_signal("EMA20_PB_PE", b) for b in bars))
check("previous session green -> no signal (filter)", nl.first_signal("EMA20_PB_PE", bars, D1.isoformat(), 1) is None)
late = [dict(b, end=885, day=D1.isoformat()) for b in [sig]]
check("bar ending 14:45 or later is outside the window", nl.first_signal("EMA20_PB_PE", late, D1.isoformat(), -1) is None)

orders = []


def make_st(spot, upto):
    pv = NS(_spot=spot, futures_candles_live=lambda n: [c for c in CS if c.time + 60 <= upto][-n:],
            place_order=lambda *a, **k: orders.append(a))
    return NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True, provider=pv,
              position=None)


def chain(spot, now, pe_px=None, offset=0.0, ts=None):
    """CE/PE quotes around spot; offset shifts the parity-implied spot away from the futures price."""
    out = []
    k0 = round(spot / STEP) * STEP
    for k in (k0 + j * STEP for j in range(-4, 5)):
        fwd = spot + offset
        ce, pe = max(5.0, 120 + (fwd - k) / 2), max(5.0, 120 - (fwd - k) / 2)
        if pe_px is not None and abs(k - round(fwd / STEP) * STEP) < 1e-6:
            pe = pe_px
        for typ, px in (("CE", ce), ("PE", pe)):
            out.append(NS(symbol=f"NIFTY{int(k)}{typ}", strike=k, option_type=NS(value=typ), premium=px,
                          bid=round(px - 0.25, 2), ask=round(px + 0.25, 2), book_ts=now if ts is None else ts))
    return out


def lab():
    return nl.NiftyLab(Database(f"sqlite:///{tempfile.mkdtemp()}/nl.db"))


T_SIG = ep(D1, sig["end"], 10)
spot0 = sig["c"] - 2
L = lab()
B = L._by_id["N-EMA20_PB_PE"]
check("one N- book per strategy, ₹2.5L each", [b.id for b in L.books] == ["N-EMA20_PB_PE"]
      and B.capital == 250000 and L.balance(B) == 250000)
L.on_tick(make_st(spot0, T_SIG), None, chain(spot0, T_SIG, offset=-120.0), T_SIG)
p = B.positions.get("NIFTY")
ex = L._exec.get(p.trade_id) if p else {}
k_par = round((spot0 - 120) / STEP) * STEP
check("bought 1 lot of the parity-ATM PE (futures basis ignored)", p is not None and p.lots == 1
      and ex.get("strike") == k_par and ex.get("atm_source") == "parity" and p.option == f"NIFTY{int(k_par)}PE", (p, ex))
ask = next(q.ask for q in chain(spot0, T_SIG, offset=-120.0) if q.symbol == p.option)
check("fill = fresh ask + 0.05 slippage, spread recorded", p.entry == round(ask + 0.05, 2)
      and ex["entry_ask"] == ask and ex["slippage"] == 0.05 and ex["entry_spread_pct"] > 0)
check("stop = signal high + 0.1 ATR, target = entry spot - 10",
      ex["stop_spot"] == round(sig["h"] + 0.1 * sig["atr"], 2) and ex["target_spot"] == round(spot0 - 10, 2), ex)
check("no broker call, LIVE position untouched", orders == [] and make_st(0, 0).position is None)
t = T_SIG + 30
L.on_tick(make_st(spot0 - 5, t), None, chain(spot0 - 5, t, offset=-120.0), t)
check("no exit before stop/target", "NIFTY" in B.positions)
t += 30
q_old = chain(spot0 - 10.5, t, offset=-120.0, ts=t - 30)
L.on_tick(make_st(spot0 - 10.5, t), None, q_old, t)
check("target hit with a stale bid: trigger kept, no fill at a stale price", "NIFTY" in B.positions
      and L._exec[p.trade_id]["exit_trigger"] == "TARGET 10 pts")
t += 5
qs = chain(spot0 + 3, t, offset=-120.0)   # price came back, but the trigger stands
L.on_tick(make_st(spot0 + 3, t), None, qs, t)
bid = next(q.bid for q in qs if q.symbol == p.option)
tr = L.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'N-EMA20_PB_PE'")
want = (round(bid - 0.05, 2) - p.entry) * LOT - charges(p.entry, round(bid - 0.05, 2), LOT, "NIFTY").total
check("target exit at the next fresh bid - 0.05, net of charges", tr["status"] == "CLOSED"
      and tr["exit_reason"] == "TARGET 10 pts" and tr["exit_price"] == round(bid - 0.05, 2)
      and abs(tr["net_pnl"] - round(want, 2)) < 0.02, dict(tr))
ex = L._exec[p.trade_id]
check("execution row: spread and slippage costs, exit quote age", ex["exit_fill"] == tr["exit_price"]
      and ex["slippage_cost"] == round(0.10 * LOT, 2) and ex["spread_cost"] > 0 and ex["exit_quote_age"] == 0)
check("book balance = capital + own net P&L", abs(L.balance(B) - (250000 + tr["net_pnl"])) < 0.01)
for m in range(sig["end"] + 5, 880, 5):   # every later signal bar of the day
    tt = ep(D1, m, 10)
    L.on_tick(make_st(spot0, tt), None, chain(spot0, tt), tt)
n = L.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = 'N-EMA20_PB_PE'")["n"]
check("max one trade per day", n == 1 and not B.positions, n)

# --- stop loss, then restart restores the position with its spot levels; time exit 15:20
L2 = lab()
B2 = L2._by_id["N-EMA20_PB_PE"]
L2.on_tick(make_st(spot0, T_SIG), None, chain(spot0, T_SIG), T_SIG)
p2 = B2.positions["NIFTY"]
L3 = nl.NiftyLab(L2.db)
p3 = L3._by_id["N-EMA20_PB_PE"].positions.get("NIFTY")
check("restart restores the open position and its NIFTY stop/target", p3 is not None
      and L3._exec[p3.trade_id]["stop_spot"] == L2._exec[p2.trade_id]["stop_spot"])
stop = L3._exec[p3.trade_id]["stop_spot"]
t = T_SIG + 60
L3.on_tick(make_st(stop + 0.5, t), None, chain(stop + 0.5, t), t)
tr = L3.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'N-EMA20_PB_PE'")
check("NIFTY at the stop -> STOP LOSS at the bid", tr["status"] == "CLOSED" and tr["exit_reason"].startswith("STOP LOSS"), dict(tr))
s = L3.summary()["books"][0]
check("summary: SL count, win %, PF, drawdown, execution quality", s["sl_count"] == 1 and s["target_count"] == 0
      and s["trades"] == 1 and s["max_drawdown"] >= 0 and s["avg_entry_spread_pct"] is not None
      and s["slippage_cost"] > 0, s)

L4 = lab()
B4 = L4._by_id["N-EMA20_PB_PE"]
L4.on_tick(make_st(spot0, T_SIG), None, chain(spot0, T_SIG), T_SIG)
t = ep(D1, 920, 1)
L4.on_tick(make_st(spot0 - 3, t), None, chain(spot0 - 3, t), t)
tr = L4.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'N-EMA20_PB_PE'")
check("time exit at 15:20", tr["status"] == "CLOSED" and tr["exit_reason"] == "TIME EXIT 15:20", dict(tr))

# --- missed first signal uses up the day; stale quotes for 90 s use up the day
L5 = lab()
t = ep(D1, sig["end"] + 7, 10)
L5.on_tick(make_st(spot0, t), None, chain(spot0, t), t)
r = L5.db.query_one("SELECT * FROM nl_days WHERE book = 'N-EMA20_PB_PE'")
check("first signal missed (Lab not running) -> SKIPPED, day used, no trade", r and r["status"] == "MISSED"
      and not L5._by_id["N-EMA20_PB_PE"].positions)
L6 = lab()
for k in range(0, 100, 5):
    tt = T_SIG + k
    L6.on_tick(make_st(spot0, tt), None, chain(spot0, tt, ts=T_SIG - 30), tt)
r = L6.db.query_one("SELECT * FROM nl_days WHERE book = 'N-EMA20_PB_PE'")
check("quote older than the bar close for 90 s -> NO_QUOTE, never filled", r and r["status"] == "NO_QUOTE"
      and L6.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades")["n"] == 0, r)

# --- isolation and capital separation
check("other instruments ignored", (L6.on_tick(NS(instrument="SENSEX"), None, [], T_SIG) is None)
      and L6.db.query_one("SELECT COUNT(*) AS n FROM jr_book_signals WHERE instrument = 'SENSEX'")["n"] == 0)
E = eb.EmaBooks(L.db)
ebk = E._by_id["E-EMA921_NIFTY"]
E.db.execute("INSERT INTO jr_book_trades (trade_id, book, instrument, entry_ts, status, net_pnl, entry_ts_iso, "
             "exit_ts_iso) VALUES ('x1', 'E-EMA921_NIFTY', 'NIFTY', 1, 'CLOSED', -5000, ?, ?)",
             (f"{D1.isoformat()}T10:00:00", f"{D1.isoformat()}T10:30:00"))
E._refresh_realized(ebk)
L._refresh_realized(B)
nl_net = L.db.query_one("SELECT SUM(net_pnl) AS n FROM jr_book_trades WHERE book = 'N-EMA20_PB_PE'")["n"]
check("capital separation: an E- loss leaves the N- balance alone", abs(L.balance(B) - (250000 + nl_net)) < 0.01)
check("... and the N- trade leaves the E- balance alone", abs(E.balance(ebk) - (250000 - 5000)) < 0.01)
check("N- trades stay out of the Paper Books scope", "'N-'" in PaperBooks.scope_sql and L.db.query_one(
    "SELECT COUNT(*) AS n FROM jr_book_trades WHERE book LIKE 'N-%' AND " + PaperBooks.scope_sql)["n"] == 0)
check("N- trades stay out of the E- board and vice versa",
      all(r["book"].startswith("E-") for r in E.trades(None, None, 1, 100)["rows"])
      and all(r["book"].startswith("N-") for r in L.trades(None, None, 1, 100)["rows"]))
main_src = open(os.path.join(os.path.dirname(__file__), "app", "main.py")).read()
fam = re.search(r"BOOK_FAMILIES = \{(.*?)\}", main_src, re.S).group(1)
check("CSV families: paper excludes N-, nifty = N- only", "'E-', 'N-')" in fam and "\"nifty\": \"substr(book, 1, 2) = 'N-'\"" in fam)
src = open(nl.__file__).read()
check("Lab source has no order / LIVE path", not any(x in src for x in ("place_order", "assert_order_allowed", "live_control",
                                                                        "REAL_MONEY", "auto_trade_live")))
check("no broker call anywhere in the run", orders == [])
nl._books = L7 = lab()
before = nl.holds("NIFTY")
L7.on_tick(make_st(spot0, T_SIG), None, chain(spot0, T_SIG), T_SIG)
check("hub keeps NIFTY on every cycle only while a Lab position is open",
      before is False and nl.holds("NIFTY") and nl.holds("SENSEX") is False)

print("ALL PASS" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
