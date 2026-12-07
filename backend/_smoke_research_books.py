"""Smoke: PAPER research-candidate books (R-*) — replay rules on completed 5m bars, 1 lot, no orders."""
import datetime as dt
import os
import sys
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
os.environ.pop("QT_DB_URL", None)
from app.config import settings  # noqa: E402
from app.engine import paper_books as pb, research_books as rb  # noqa: E402
from app.market.instruments import get_spec  # noqa: E402
from app.models import Candle  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


settings.data_provider = "simulated"
settings.research_books_enabled = True
settings.daily_profit_target = 0.0
settings.daily_lock_steps = ""
type(settings).hours_ignored = lambda self: False  # square-off clock under test
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
D0 = int(dt.datetime(2026, 12, 7, 9, 15, tzinfo=IST).timestamp())
T = lambda hhmm: D0 + ((hhmm // 100) * 60 + hhmm % 100 - 555) * 60  # noqa: E731
url = f"sqlite:///{tempfile.mkdtemp()}/rb.db"
R = rb.ResearchBooks(Database(url))
check("4 R- books, ₹2.5L each", [b.id for b in R.books] == ["R-" + s for s in rb.STRATEGIES]
      and all(b.capital == 250000 for b in R.books))

# ORB on NIFTY: 09:15-09:30 range 100..110, 09:35 bar closes above 110
cs = []
for m in range(25):  # 09:15 .. 09:39
    t = D0 + 60 * m
    if m < 20:
        cs.append(Candle(time=t, open=105, high=110 if m == 3 else 106, low=100 if m == 7 else 104, close=105, volume=1))
    else:
        cs.append(Candle(time=t, open=108, high=112, low=107, close=111 if m == 24 else 109, volume=1))
step = float(get_spec("NIFTY").strike_step)
k = round(111 / step) * step
lot = int(get_spec("NIFTY").lot_size)
q = lambda typ, bid, ask, strike=k: NS(symbol=f"N{int(strike)}{typ}", bid=bid, ask=ask, premium=ask, strike=strike,  # noqa: E731
                                       option_type=NS(value=typ), book_ts=None)
st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        provider=NS(futures_candles_live=lambda n: cs))
bs = rb.bars5({rb.ist_minutes(c.time): (c.open, c.high, c.low, c.close) for c in cs})
check("ORB signal on the 09:35 bar", [s for i, d, s, _ in rb.signals(bs) if i == len(bs) - 1 and s == "ORB"] == ["ORB"])
R.on_tick(st, None, [q("CE", 99.5, 100.0), q("PE", 99.5, 100.0)], T(940) + 5)
b = R._by_id["R-ORB_NIFTY"]
p = b.positions.get("NIFTY")
check("ORB book bought 1 lot of the nearest-spot CE at the ask, stop 20% of premium",
      p is not None and p.lots == 1 and p.entry == 100.0 and p.stop == 80.0 and p.option.endswith("CE"), p)
check("other books untouched", all(not x.positions for x in R.books if x.id != "R-ORB_NIFTY"))
R.on_tick(st, None, [q("CE", 120.0, 120.5)], T(941) + 5)
check("bid +20%: stop trails to keep 65% of the gain", p.stop == round(120 - 0.35 * 20, 2), p.stop)
R2 = rb.ResearchBooks(Database(url))
check("restart restores the position and its rule state", "NIFTY" in R2._by_id["R-ORB_NIFTY"].positions
      and R2._meta.get(p.trade_id, {}).get("trailing"))
R.on_tick(st, None, [q("CE", 112.0, 112.5)], T(942) + 5)
tr = R.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'R-ORB_NIFTY'")
check("exit at the bid on the trail, net of charges", tr["status"] == "CLOSED" and tr["exit_price"] == 112.0
      and tr["exit_reason"].startswith("PEAK TRAIL") and tr["net_pnl"] < (112 - 100) * lot, dict(tr))

# EMA pullback (FAST trail) on spot: entry spot 100, structural stop 95 (risk 5)
eb = R._by_id["R-EMA_PB_NIFTY"]
k2 = round(100 / step) * step
item = dict(book="R-EMA_PB_NIFTY", dirn=1, ssl=95.0, spot=100.0, end=10 * 60, t_close=T(1000), exit="FAST",
            setup="EMA_PULLBACK CE")
R._try(st, "NIFTY", {"x": q("CE", 59.5, 60.0, k2)}, item, T(1000) + 5)
p2 = eb.positions.get("NIFTY")
check("EMA book: 1 lot, spot stop recorded", p2 is not None and R._meta[p2.trade_id]["sstop"] == 95.0)
cs2 = [Candle(time=T(1000), open=100, high=106, low=99.5, close=105, volume=1)]
st2 = NS(**{**st.__dict__, "provider": NS(futures_candles_live=lambda n: cs2)})
R.on_tick(st2, None, [q("CE", 70.0, 70.5, k2)], T(1001) + 5)
check("spot +1 risk: stop to max(entry spot, best - risk) = 101", R._meta[p2.trade_id]["sstop"] == 101.0,
      R._meta[p2.trade_id])
cs2.append(Candle(time=T(1001), open=105, high=105, low=100.5, close=101, volume=1))
R.on_tick(st2, None, [q("CE", 62.0, 62.5, k2)], T(1002) + 5)
t2 = R.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'R-EMA_PB_NIFTY'")
check("spot trail hit: exit at the bid", t2["status"] == "CLOSED" and t2["exit_reason"] == "SPOT TRAIL"
      and t2["exit_price"] == 62.0, dict(t2))

# guards
R._try(st, "NIFTY", {"x": q("CE", 15.0, 15.2, k2)}, {**item, "t_close": T(1030)}, T(1030) + 5)
check("ask < 20 skipped", not eb.positions and any("needs ask >= 20" in (r["reason"] or "") for r in R.signals()))
R._try(st, "NIFTY", {"x": q("CE", 50.0, 60.0, k2)}, {**item, "t_close": T(1031)}, T(1031) + 5)
check("spread > 3% skipped", not eb.positions)
R._try(st, "NIFTY", {"x": q("CE", 59.5, 60.0, k2)}, {**item, "end": 14 * 60 + 35}, T(1435))
check("after 14:30 skipped", not eb.positions and any(r["reason"] == "after 14:30" for r in R.signals()))
R._try(st, "NIFTY", {"x": q("CE", 59.5, 60.0, k2)}, {**item, "t_close": T(1100)}, T(1100) + 5)
p3 = eb.positions.get("NIFTY")
R.on_tick(st2, None, [q("CE", 61.0, 61.5, k2)], T(1515) + 5)
t3 = R.db.query_one("SELECT * FROM jr_book_trades WHERE trade_id = ?", (p3.trade_id,))
check("square-off at 15:15", t3["status"] == "CLOSED" and t3["exit_reason"] == "SQUARE-OFF 15:15", dict(t3))
R._try(st, "NIFTY", {"x": q("CE", 59.5, 60.0, k2)}, {**item, "t_close": T(1200)}, T(1200) + 5)
check("max 2 entries per book per day", not eb.positions
      and any(r["reason"] == "2 entries already today" for r in R.signals()))
check("stale book is retried, not filled", R._try(st, "NIFTY", {"x": NS(**{**q("CE", 59.5, 60.0, k2).__dict__,
      "book_ts": T(1300) - 30})}, {**dict(item, book="R-ORB_NIFTY"), "t_close": T(1300)}, T(1300) + 5) == "stale")

check("post-close book older than 5 s is retried, not filled", R._try(st, "NIFTY", {"x": NS(**{**q("CE", 59.5, 60.0, k2).__dict__,
      "book_ts": T(1300) + 1})}, {**dict(item, book="R-ORB_NIFTY"), "t_close": T(1300)}, T(1300) + 70) == "stale")
R._try(st, "NIFTY", {"x": q("CE", 59.5, 60.0, k2)}, {**dict(item, book="R-BRK_RETEST_SENSEX"), "t_close": T(1300)},
       T(1301) + 20)
p4 = R._by_id["R-BRK_RETEST_SENSEX"].positions.get("NIFTY")
check("delayed fill: spot rules start at the fill minute, not the signal close",
      p4 is not None and R._meta[p4.trade_id]["from_t"] == T(1301), p4 and R._meta[p4.trade_id])
R.on_tick(st2, None, [NS(**{**q("CE", 1.0, 1.5, k2).__dict__, "book_ts": T(1515)})], T(1515) + 30)
check("stale bid is never an exit price", "NIFTY" in R._by_id["R-BRK_RETEST_SENSEX"].positions)
R.on_tick(st2, None, [q("CE", 61.0, 61.5, k2)], T(1515) + 31)
check("fresh bid then squares off", "NIFTY" not in R._by_id["R-BRK_RETEST_SENSEX"].positions)
R._by_id["R-ORB_NIFTY"].positions.clear()
R._try(st, "NIFTY", {"x": q("CE", 99.5, 100.0)}, {**dict(item, book="R-ORB_NIFTY", exit="PEAK35"), "t_close": T(1400)},
       T(1400) + 5)
p5 = R._by_id["R-ORB_NIFTY"].positions.get("NIFTY")
R.on_tick(st, None, [q("CE", 101.0, 101.5)], T(1401) + 5)
R.on_tick(st, None, [q("CE", 130.0, 130.5)], T(1401) + 30)
check("ORB peak only from the once-per-minute bid", p5.peak == 101.0 and p5.stop == 80.0, (p5.peak, p5.stop))

PB = pb.PaperBooks(Database(url))
check("R- rows not on the Paper Books board", PB.trades()["total"] == 0)
check("journal + daily rows in DB", any(r["action"] == "TAKEN" for r in R.signals())
      and any(r["book"] == "R-ORB_NIFTY" for r in R.daily()))
settings.research_books_enabled = False
rb._books = R
n0 = R.db.query_one("SELECT COUNT(*) n FROM jr_book_signals")["n"]
rb.on_tick(st, None, [q("CE", 99.5, 100.0)], T(941))
check("OFF: nothing recorded", R.db.query_one("SELECT COUNT(*) n FROM jr_book_signals")["n"] == n0)
check("OFF by default", type(settings).model_fields["research_books_enabled"].default is False)
src = open(rb.__file__).read()
check("no broker/order code", not any(w in src for w in ("place_order", "smartapi", "SmartConnect", "def sell", ".buy(")))
print("ALL RESEARCH BOOK CHECKS PASSED" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
