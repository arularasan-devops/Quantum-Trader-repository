"""Smoke: PAPER Syed Lab books — NIFTY/SENSEX only, own Y- books, rules on completed 3m bars."""
import os
import sys
import tempfile
import time
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
import numpy as np  # noqa: E402
from app.config import settings  # noqa: E402
from app.engine import paper_books as pb, strategy_books as sbm, syed_books as sy  # noqa: E402
from app.engine.decision import vol_levels  # noqa: E402
from app.models import Candle, Signal  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


settings.data_provider = "simulated"
settings.syed_books_enabled = True
settings.syed_books_instruments = "NIFTY,SENSEX"
settings.daily_profit_target = 0.0
settings.daily_lock_steps = ""
url = f"sqlite:///{tempfile.mkdtemp()}/sy.db"
spec = NS(lot_size=65, exchange="NSE")
sy.get_spec = sbm.get_spec = pb.get_spec = lambda s: spec
sy.SyedBooks._past_cutoff = staticmethod(lambda i, n: False)
sy.SyedBooks._session_exit = lambda self, p, n: None

# pure rules
def b(t, o, h, l, c, v=100.0):
    return (t, o, h, l, c, v)

prev = {"high": 100.0, "low": 90.0, "close": 95.0}
b3 = [b(i * 180, 98, 99, 97, 98) for i in range(5)] + [b(900, 98, 99, 97, 99.5), b(1080, 99.5, 101, 99, 100.6)]
check("PDH cross -> CE", sy.signals(b3[-3:], b3, np.array([]), prev, 0.25).get("PDH_PDL") == "CE")
P = (100 + 90 + 95) / 3
r1 = 2 * P - 90
b3p = b3[:-1] + [b(1080, 99.5, r1 + 1, 99, r1 + 0.5)]
check("pivot R1 cross -> CE", sy.signals([], b3p, np.array([]), prev, 0.25).get("PIVOT_R1S1") == "CE")
day = [b(0, 96.0, 96.5, 95.8, 96.2), b(180, 96.2, 96.8, 96.1, 96.7)]
check("gap-up 1% + close above opening range -> CE", sy.signals(day, day, np.array([]), prev, 0.25).get("GAP_ORB") == "CE")
check("no gap -> no GAP_ORB", "GAP_ORB" not in sy.signals(day, day, np.array([]), {**prev, "close": 96.1}, 0.25))
check("no previous day -> no level signals", not sy.signals(b3[-3:], b3, np.array([]), None, 0.25))

# live wiring
SY = sy.SyedBooks(Database(url))
check("5 Y- books, ₹2.5L each", [x.id for x in SY.books] == ["Y-" + s for s in sy.STRATEGIES]
      and all(x.capital == 250000 for x in SY.books))
SY._save_levels("NIFTY", "2000-01-01", [Candle(time=0, open=95, high=100.0, low=90.0, close=95.0, volume=1)])
now = (int(time.time()) // 180) * 180 + 5
k = now - 5 - 180
cs = []
for i in range(30, 0, -1):  # earlier 3m bars below PDH
    t0 = k - 180 * i
    cs += [Candle(time=t0 + 60 * j, open=98.0, high=98.5, low=97.5, close=98.0, volume=100) for j in range(3)]
cs += [Candle(time=k, open=98.0, high=99.0, low=97.9, close=99.0, volume=100),
       Candle(time=k + 60, open=99.0, high=100.5, low=98.9, close=100.4, volume=100),
       Candle(time=k + 120, open=100.4, high=100.9, low=100.2, close=100.8, volume=100)]
cs.append(Candle(time=k + 180, open=100.8, high=101, low=100.7, close=100.9, volume=10))  # forming
st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        provider=NS(futures_candles_live=lambda n: cs), _option_atr=lambda s: 4.0)


def q(sym, prem, typ, strike=25000.0):
    return NS(symbol=sym, bid=prem - 0.5, ask=prem, premium=prem, ask_size=None, strike=strike,
              option_type=NS(value=typ))


chain = [q("N_CE", 150.0, "CE"), q("N_PE", 149.0, "PE")]
hold0 = NS(signal=Signal.HOLD, recommended_option=None, entry_trigger=None, entry_triggers=[],
           confidence=0.0, stop_loss=None, target1=None, target2=None, target3=None, option_type=None)
st0 = NS(**{**st.__dict__, "_option_atr": lambda s: None})
SY.on_tick(st0, hold0, chain, now)
p0 = SY._by_id["Y-PDH_PDL"].positions.get("NIFTY")
check("no option candles: estimated ATR (0.5x underlying), labelled in the journal",
      p0 is not None and any("ATR est" in (r["reason"] or "") for r in SY.signals()), SY.signals()[:2])
SY._by_id["Y-PDH_PDL"].positions.clear()
SY.db.execute("DELETE FROM jr_book_trades WHERE book = 'Y-PDH_PDL'")
SY._done.clear()
SY._bar3.clear()  # same bar re-evaluated with the option's own ATR
hold = NS(signal=Signal.HOLD, recommended_option=None, entry_trigger=None, entry_triggers=[],
          confidence=0.0, stop_loss=None, target1=None, target2=None, target3=None, option_type=None)
SY.on_tick(st, hold, chain, now)
p = SY._by_id["Y-PDH_PDL"].positions.get("NIFTY")
lv = vol_levels(150.0, 4.0, "NSE", 65)
check("PDH_PDL book bought the ATM CE at the ask", p is not None and p.option == "N_CE" and p.entry == 150.0, p)
check("stop/T1 from vol_levels", p and p.stop == round(150 - lv[0], 2) and p.t1 == round(150 + lv[1], 2))
SY.on_tick(st, hold, chain, now + 1)
check("once per 3m bar / side / day",
      SY.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='Y-PDH_PDL'")["n"] == 1)
# stale book at the close: only that signal is retried, and only within RETRY_SEC
SY._by_id["Y-PDH_PDL"].positions.clear()
SY.db.execute("DELETE FROM jr_book_trades WHERE book = 'Y-PDH_PDL'")
SY._done.clear(); SY._bar3.clear(); SY._retry.clear()
sc = [q("N_CE", 150.0, "CE"), q("N_PE", 149.0, "PE")]
for x in sc:
    x.book_ts = k + 100  # before the 3m close (k + 180)
SY.on_tick(st, hold, sc, now)
check("stale book: no fill, queued for retry", not SY._by_id["Y-PDH_PDL"].positions
      and [i[0] for i in SY._retry.get("NIFTY", [])] == ["PDH_PDL"], SY._retry)
for x in sc:
    x.book_ts = k + 181
SY.on_tick(st, hold, sc, now + 30)
check("retry fills once a post-close book arrives", "NIFTY" in SY._by_id["Y-PDH_PDL"].positions
      and not SY._retry.get("NIFTY"))
n_g = SY.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='Y-GAP_ORB'")["n"]
SY._retry["NIFTY"] = [("GAP_ORB", "CE", now - 200, 0.0)]
SY.on_tick(st, hold, sc, now + 31)
check("expired retry is journaled as skipped, not filled", not SY._retry.get("NIFTY")
      and SY.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='Y-GAP_ORB'")["n"] == n_g
      and any(r["book"] == "Y-GAP_ORB" and r["reason"] == "no fresh bid/ask after the signal candle close"
              for r in SY.signals()))
n_p = SY.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='Y-DONCHIAN_REV'")["n"]
SY._retry["NIFTY"] = [("DONCHIAN_REV", "CE", now + 20, 0.0)]  # still inside its window
sy.SyedBooks._past_cutoff = staticmethod(lambda i, n: True)
SY.on_tick(st, hold, sc, now + 32)
sy.SyedBooks._past_cutoff = staticmethod(lambda i, n: False)
check("queued signal past the entry cutoff: skipped, no buy", not SY._retry.get("NIFTY")
      and SY.db.query_one("SELECT COUNT(*) n FROM jr_book_trades WHERE book='Y-DONCHIAN_REV'")["n"] == n_p
      and any(r["reason"] == "past the entry cutoff" for r in SY.signals()))
st_c = NS(**{**st.__dict__, "instrument": "CRUDEOIL"})
sy._books = SY
sy.on_tick(st_c, hold, chain, now + 2)
check("CRUDEOIL ignored (NIFTY/SENSEX only)", not any("CRUDEOIL" in x.positions for x in SY.books))
check("journal + daily rows in DB", any(r["action"] == "TAKEN" for r in SY.signals())
      and any(r["book"] == "Y-PDH_PDL" for r in SY.daily()))
SB = sbm.StrategyBooks(Database(url))
PB = pb.PaperBooks(Database(url))
check("Syed rows not on the Strategy or Paper boards",
      SB.trades()["total"] == 0 and PB.trades()["total"] == 0 and not SB.signals())
SY2 = sy.SyedBooks(Database(url))
check("restart restores the open position", "NIFTY" in SY2._by_id["Y-PDH_PDL"].positions)
settings.syed_books_enabled = False
n0 = SY.db.query_one("SELECT COUNT(*) n FROM jr_book_signals")["n"]
sy.on_tick(st, hold, chain, now + 200)
check("OFF: nothing recorded", SY.db.query_one("SELECT COUNT(*) n FROM jr_book_signals")["n"] == n0)
src = open(sy.__file__).read()
check("no broker/order code", not any(w in src for w in ("place_order", "smartapi", "SmartConnect", "def sell", ".buy(")))
print("ALL SYED BOOK CHECKS PASSED" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
