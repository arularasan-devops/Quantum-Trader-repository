"""Smoke: PAPER strategy books — 9 independent ₹2.5L books, own trigger only, no shared capital."""
import os
import sys
import tempfile
import time
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
from app.config import settings  # noqa: E402
from app.engine import gapup, paper_books as pb, strategy_books as sbm  # noqa: E402
from app.models import Signal  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


settings.data_provider = "simulated"
settings.strategy_books_enabled = True
settings.strategy_books_capital = 250000.0
settings.strategy_books_risk_pct = 1.0
settings.daily_profit_target = 0.0
settings.daily_lock_steps = ""
settings.auto_trade_min_confidence = 80.0
url = os.environ.get("SB_SMOKE_DB_URL") or f"sqlite:///{tempfile.mkdtemp()}/sb.db"
if os.environ.get("SB_SMOKE_DB_URL"):  # throwaway test DB only
    for t in ("jr_book_trades", "jr_book_days", "jr_book_signals", "jr_book_daily"):
        Database(url).execute(f"DROP TABLE IF EXISTS {t}")
spec = NS(lot_size=65, exchange="NSE")
sbm.get_spec = pb.get_spec = lambda s: spec
sbm.StrategyBooks._past_cutoff = staticmethod(lambda i, n: False)
sbm.StrategyBooks._session_exit = lambda self, p, n: None
gapup.in_window = lambda ex, now: False

SB = sbm.StrategyBooks(Database(url))
ids = [b.id for b in SB.books]
check("12 books by strategy name", len(ids) == 12 and ids == ["S-" + s for s in sbm.STRATEGIES], ids)
check("each book ₹2,50,000", all(b.capital == 250000 for b in SB.books))
check("total ₹30,00,000 (12 x 2.5L)", SB.summary()["total_capital"] == 3000000)

now = time.time()
st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        provider=NS(day_ohlc=lambda: {}))
dec = NS(signal=Signal.BUY, recommended_option="N_CE", entry_trigger="PULLBACK",
         entry_triggers=["PULLBACK", "MOMENTUM"], confidence=85.0, stop_loss=115.0,
         target1=130.0, target2=140.0, target3=150.0, option_type=NS(value="CE"))


def q(sym, prem, typ="CE", strike=25000.0):
    return NS(symbol=sym, bid=prem - 0.5, ask=prem, premium=prem, ask_size=None, strike=strike,
              option_type=NS(value=typ))


SB.on_tick(st, dec, [q("N_CE", 120.0)], now)
held = {b.id for b in SB.books if b.positions}
check("only the signal's strategies bought", held == {"S-PULLBACK", "S-MOMENTUM"}, held)
p = SB._by_id["S-PULLBACK"].positions["NIFTY"]
check("lots from own capital & 1% risk: 2500 // ((120-115)*65) = 7", p.lots == 7, p.lots)
check("entry at the ask", p.entry == 120.0, p.entry)
check("1 lot above the 1% risk budget is not bought",
      SB.size(SB._by_id["S-REVERSAL"], 120.0, 80.0, 65)[0] == 0)
check("1 lot exactly at the risk budget is bought",
      SB.size(SB._by_id["S-REVERSAL"], 1.1, 0.9, 12500)[0] == 1)  # (1.1-0.9)*12500 = 2500.000...1
s0 = {r["book"]: r for r in SB.summary()["books"]}
check("used margin = 120*65*7", s0["S-PULLBACK"]["used_margin"] == 54600, s0["S-PULLBACK"])
check("available = balance - used", s0["S-PULLBACK"]["available"] == 250000 - 54600)
check("untouched book keeps full cash", s0["S-IGNITION"]["available"] == 250000)
SB.on_tick(st, dec, [q("N_CE", 121.0)], now + 1)
check("no duplicate buy on the same signal",
      SB.db.query_one("SELECT COUNT(*) n FROM jr_book_trades")["n"] == 2)

# stop out at the bid -> loss booked per book, other books unchanged
SB.on_tick(st, NS(**{**dec.__dict__, "signal": Signal.HOLD}), [q("N_CE", 110.0)], now + 2)
s1 = {r["book"]: r for r in SB.summary()["books"]}
lp = s1["S-PULLBACK"]["realized_pnl"]
check("stop exit closed both books", not SB._by_id["S-PULLBACK"].positions and not SB._by_id["S-MOMENTUM"].positions)
check("loss booked net of charges", lp < -(120 - 109.5) * 65 * 7 + 1, lp)
check("balance = capital + own realized", s1["S-PULLBACK"]["balance"] == round(250000 + lp, 2))
check("IGNITION capital untouched by others' losses", s1["S-IGNITION"]["balance"] == 250000)
row = SB.trades("S-PULLBACK")["rows"][0]
check("buy and exit recorded", row["status"] == "CLOSED" and row["exit_price"] == 109.5 and row["exit_reason"], row)

# breakout book
SB.on_breakout(st, {"option": "N_PE", "r_pts": 20.0}, [q("N_PE", 100.0, "PE")], now + 3)
bp = SB._by_id["S-BASE_BREAKOUT"].positions.get("NIFTY")
check("BASE_BREAKOUT book: stop = ask - R/2, T1 = +R/2", bp and bp.stop == 90.0 and bp.t1 == 110.0, bp)

# gap-up book
gapup.in_window = lambda ex, now: True
st_s = NS(instrument="SENSEX", _last_market_status="", _feed_ready=lambda: True,
          provider=NS(day_ohlc=lambda: {"open": 101.0, "prev_close": 100.0}))
chain = [q("S_CE_A", 300.0, "CE", 80000.0), q("S_PE_A", 150.0, "PE", 80000.0),
         q("S_CE_B", 200.0, "CE", 80100.0), q("S_PE_B", 205.0, "PE", 80100.0)]
SB.on_tick(st_s, NS(**{**dec.__dict__, "signal": Signal.HOLD}), chain, now + 4)
gp = SB._by_id["S-GAPUP"].positions.get("SENSEX")
check("GAPUP book bought the ATM CE on a 1% gap-up", gp and gp.option == "S_CE_B", gp)
SB.on_tick(st_s, NS(**{**dec.__dict__, "signal": Signal.HOLD}), chain, now + 5)
check("one GAPUP entry per day",
      SB.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='S-GAPUP'")["n"] == 1)
SB_r = sbm.StrategyBooks(Database(url))
SB_r._by_id["S-GAPUP"].positions.clear()
SB_r.on_tick(st_s, NS(**{**dec.__dict__, "signal": Signal.HOLD}), chain, now + 6)
check("no second GAPUP entry after a restart",
      SB_r.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='S-GAPUP'")["n"] == 1)

# SuperTrend flip books: paper-only flip detection, split by the engine regime
from app.analysis import indicators as ind  # noqa: E402
from app.models import Candle  # noqa: E402
for b in SB.books:
    b.positions.clear()
gapup.in_window = lambda ex, now: False
settings.supertrend_entry_enabled = False  # LIVE flag off: the paper books must not depend on it
t_st = (int(time.time()) // 60) * 60 + 7
bar_st = t_st - 7 - 60
fl = []
for i in range(40):  # steady fall, then one strong up close on the just-closed bar
    p0 = 200.0 - 0.6 * i
    fl.append(Candle(time=bar_st - 60 * (40 - i), open=p0, high=p0 + 0.2, low=p0 - 0.7, close=p0 - 0.6, volume=1000.0))
fl.append(Candle(time=bar_st, open=176.0, high=186.5, low=175.9, close=186.0, volume=1000.0))
fl.append(Candle(time=bar_st + 60, open=186.0, high=186.2, low=185.8, close=186.1, volume=10.0))  # forming
done = [x for x in fl if x.time + 60 <= t_st]
import numpy as np  # noqa: E402
flip = ind.supertrend_flip(np.array([x.high for x in done]), np.array([x.low for x in done]),
                           np.array([x.close for x in done]), settings.supertrend_period,
                           settings.supertrend_multiplier, settings.supertrend_confirm_bars)
check("test fixture is a SuperTrend FLIP_UP", flip == "FLIP_UP", flip)
hold = NS(**{**dec.__dict__, "signal": Signal.HOLD, "recommended_option": None})
for inst_, regime_, ch in (("BANKNIFTY", "TRENDING", "B"), ("CRUDEOIL", "BREAKOUT_MODE", "C"), ("FINNIFTY", "RANGING", "F")):
    st_x = NS(instrument=inst_, _last_market_status=regime_, _feed_ready=lambda: True,
              provider=NS(day_ohlc=lambda: {}, futures_candles_live=lambda n: fl), _option_atr=lambda s: 4.0)
    SB.on_tick(st_x, hold, [q(ch + "_CE", 120.0, "CE", 1.0), q(ch + "_PE", 119.0, "PE", 1.0)], t_st)
check("flip in TRENDING -> TRENDING_SUPERTREND book (LIVE flag off)",
      SB._by_id["S-TRENDING_SUPERTREND"].positions.get("BANKNIFTY") is not None
      and SB._by_id["S-TRENDING_SUPERTREND"].positions["BANKNIFTY"].option == "B_CE")
check("flip in BREAKOUT_MODE -> BREAKOUT_SUPERTREND book",
      "CRUDEOIL" in SB._by_id["S-BREAKOUT_SUPERTREND"].positions
      and "CRUDEOIL" not in SB._by_id["S-TRENDING_SUPERTREND"].positions)
st_y = NS(instrument="MIDCPNIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
          provider=NS(day_ohlc=lambda: {}, futures_candles_live=lambda n: fl), _option_atr=lambda s: 4.0)
stale = [q("M_CE", 120.0, "CE", 1.0), q("M_PE", 119.0, "PE", 1.0)]
for x in stale:
    x.book_ts = bar_st + 30  # quoted before the signal bar closed
SB.on_tick(st_y, hold, stale, t_st)
check("stale bid/ask (before the bar close) is not used as a fill",
      "MIDCPNIFTY" not in SB._by_id["S-TRENDING_SUPERTREND"].positions)
for x in stale:
    x.book_ts = bar_st + 61  # a fresh post-close book arrives on the next tick
SB.on_tick(st_y, hold, stale, t_st + 1)
check("the same signal fills once a post-close bid/ask arrives",
      "MIDCPNIFTY" in SB._by_id["S-TRENDING_SUPERTREND"].positions)
check("filled signal leaves the retry queue", not SB._retry.get("MIDCPNIFTY"))
SB._retry["MIDCPNIFTY"] = [("BREAKOUT_SUPERTREND", "CE", t_st - 200)]  # past its 90 s window
SB.on_tick(st_y, hold, stale, t_st + 2)
check("expired retry: skipped with reason, no fill",
      not SB._retry.get("MIDCPNIFTY") and "MIDCPNIFTY" not in SB._by_id["S-BREAKOUT_SUPERTREND"].positions
      and any(r["reason"] == "no fresh bid/ask after the signal candle close" and r["book"] == "S-BREAKOUT_SUPERTREND"
              for r in SB.signals()))
check("flip in another regime -> neither book",
      not any("FINNIFTY" in SB._by_id[k].positions for k in ("S-TRENDING_SUPERTREND", "S-BREAKOUT_SUPERTREND")))
st_t = NS(instrument="BANKNIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
          provider=NS(day_ohlc=lambda: {}))
dst = NS(**{**dec.__dict__, "recommended_option": "B_CE", "entry_trigger": "SUPERTREND",
            "entry_triggers": ["SUPERTREND"]})

# IGNITION_CLOSE: ignition on the just-closed 1-min bar, bought at the ask, vol_levels stops
t_now = (int(time.time()) // 60) * 60 + 5
bar = t_now - 5 - 60
cs = [Candle(time=bar - 60 * (20 - i), open=100.0, high=100.3, low=99.8, close=100.1, volume=1000.0)
      for i in range(20)]
cs.append(Candle(time=bar, open=100.1, high=101.6, low=100.0, close=101.5, volume=5000.0))
cs.append(Candle(time=bar + 60, open=101.5, high=101.6, low=101.4, close=101.5, volume=100.0))  # forming
st_i = NS(instrument="SENSEX", _last_market_status="TRENDING", _feed_ready=lambda: True,
          provider=NS(day_ohlc=lambda: {}, futures_candles_live=lambda n: cs),
          _option_atr=lambda sym: 4.0)
SB._ign_bar.clear()
ich = [q("X_CE", 200.0, "CE", 80000.0), q("X_PE", 198.0, "PE", 80000.0)]
SB.on_tick(st_i, NS(**{**dec.__dict__, "signal": Signal.HOLD}), ich, t_now)
ip = SB._by_id["S-IGNITION_CLOSE"].positions.get("SENSEX")
from app.engine.decision import vol_levels  # noqa: E402
lv = vol_levels(200.0, 4.0, "NSE", 65)
check("IGNITION_CLOSE bought ATM CE at the ask on the ignition bar close",
      ip is not None and ip.option == "X_CE" and ip.entry == 200.0, ip)
check("IGNITION_CLOSE stop/T1 from vol_levels", ip and ip.stop == round(200 - lv[0], 2)
      and ip.t1 == round(200 + lv[1], 2), (ip, lv))
SB.on_tick(st_i, NS(**{**dec.__dict__, "signal": Signal.HOLD}), ich, t_now + 1)
check("IGNITION_CLOSE once per bar",
      SB.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='S-IGNITION_CLOSE'")["n"] == 1)

# estimated ATR uses this session's bars only (an overnight gap is not one minute's range)
from app.engine.strategy_books import option_atr  # noqa: E402
d1 = int(time.mktime(time.strptime("2026-11-27 15:00", "%Y-%m-%d %H:%M"))) - time.timezone - 19800 + 19800
y = [Candle(time=d1 - 7200 + 60 * i, open=100, high=100.5, low=99.5, close=100, volume=1) for i in range(20)]
t9 = d1 + 3 * 86400 - 6 * 3600  # next session morning
tday = [Candle(time=t9 + 60 * i, open=150, high=150.5, low=149.5, close=150, volume=1) for i in range(20)]
a_est, note_est = option_atr(NS(), "X", y + tday)
check("ATR estimate ignores the overnight gap", a_est == 0.5 and "ATR est" in note_est, (a_est, note_est))

# journal + daily report in the DB
sg = SB.signals()
check("signal journal has TAKEN rows with setup", any(r["action"] == "TAKEN" and r["book"] == "S-IGNITION_CLOSE"
                                                      for r in sg), sg[:3])
SB.on_tick(st_t, dst, [q("B_CE", 120.0)], now + 12)          # S-SUPERTREND buys BANKNIFTY
SB.on_tick(st_t, NS(**{**dst.__dict__, "recommended_option": "B_CE2"}), [q("B_CE2", 120.0)], now + 13)
check("signal journal records SKIPPED with reason",
      any(r["action"] == "SKIPPED" and r["reason"] == "already holding this instrument" for r in SB.signals()))
dl = {r["book"]: r for r in SB.daily()}
check("daily report row per book", "S-PULLBACK" in dl and dl["S-PULLBACK"]["trades"] >= 1
      and round(dl["S-PULLBACK"]["net_pnl"], 2) == round(lp, 2), dl.get("S-PULLBACK"))

# isolation from the existing Paper Books board, restart, off switch
PB = pb.PaperBooks(Database(url))
check("Paper Books board does not list strategy rows", PB.trades()["total"] == 0, PB.trades()["total"])
SB2 = sbm.StrategyBooks(Database(url))
check("restart restores open positions and realized P&L",
      "NIFTY" in SB2._by_id["S-BASE_BREAKOUT"].positions
      and round(SB2.realized["S-PULLBACK"], 2) == round(lp, 2))
settings.strategy_books_enabled = False
n0 = SB.db.query_one("SELECT COUNT(*) n FROM jr_book_trades")["n"]
sbm._books = SB
sbm.on_tick(st, NS(**{**dec.__dict__, "recommended_option": "N_CE2", "entry_triggers": ["IGNITION"]}),
            [q("N_CE2", 50.0)], now + 6)
check("OFF: nothing recorded", SB.db.query_one("SELECT COUNT(*) n FROM jr_book_trades")["n"] == n0)
src = open(sbm.__file__).read()
check("no broker/order code in strategy_books",
      not any(w in src for w in ("place_order", "smartapi", "SmartConnect", "def sell", ".buy(")))
import asyncio  # noqa: E402
import app.engine.strategy_books as _sbm  # noqa: E402
from app import main as _main  # noqa: E402
_sbm._books = SB


def _csv(**kw):
    r = asyncio.run(_main.books_export_csv(**{"kind": "trades", "family": "all", "book": None,
                                               "since": None, "until": None, **kw}))
    return r.body.decode().strip().splitlines()


tr, sg, dy = _csv(), _csv(kind="signals", family="strategy"), _csv(kind="daily", family="strategy")
check("CSV export: trades/signals/daily with header + rows",
      len(tr) > 1 and "trade_id" in tr[0] and len(sg) > 1 and "action" in sg[0] and len(dy) > 1 and "net_pnl" in dy[0])
check("CSV export: book filter", all("S-GAPUP" in ln for ln in _csv(book="S-GAPUP")[1:]) and len(_csv(book="S-GAPUP")) > 1)
check("CSV export: date range excludes everything after", len(_csv(until=1.0)) == 1 and len(_csv(kind="daily", until=1.0)) == 1)
check("CSV export: Syed family excludes S- rows", all("S-" not in ln for ln in _csv(family="syed")[1:]))
try:
    asyncio.run(_main.books_export_csv(kind="x", family="all", book=None, since=None, until=None))
    check("CSV export: bad kind rejected", False)
except Exception as e:  # noqa: BLE001
    check("CSV export: bad kind rejected", getattr(e, "status_code", 0) == 400)
print("ALL STRATEGY BOOK CHECKS PASSED" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
