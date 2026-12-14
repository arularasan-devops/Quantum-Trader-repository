"""Smoke: PAPER EMA books (E-*) — 8/20 breakout + 9/21 crossover on 5m option bars, 1 lot, no orders."""
import datetime as dt
import os
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
os.environ.pop("QT_DB_URL", None)
from app.config import settings  # noqa: E402
from app.engine import ema_books as eb  # noqa: E402
from app.market.instruments import get_spec  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


check("off by default", settings.ema_books_enabled is False)
eb.on_tick(NS(instrument="NIFTY"), None, [], 0.0)
check("disabled: on_tick builds nothing", eb._books is None)

settings.data_provider = "simulated"
settings.ema_books_enabled = True
settings.daily_profit_target = 0.0
settings.daily_lock_steps = ""
type(settings).hours_ignored = lambda self: False
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
D0 = int(dt.datetime(2026, 12, 7, 9, 15, tzinfo=IST).timestamp())
T = lambda m, s=30: D0 + (m - 555) * 60 + s  # noqa: E731  IST minute -> epoch

check("sessions: NSE/BSE 09:15 / 15:15 / 14:45, MCX 09:00 / <=23:00",
      eb.session("NIFTY") == (555, 915, 885) and eb.session("SENSEX") == (555, 915, 885)
      and eb.session("CRUDEOIL")[0] == 540 and eb.session("CRUDEOIL")[1] <= 1380)

# --- 9/21 crossover on bars: falling then rising
fall = {555 + i: 100 - i * 0.5 for i in range(40)}
bs = eb.bars5(fall, 555, 555 + 40)
check("bars only from completed 5m windows", len(bs) == 8 and bs[-1]["end"] == 595)
rise = dict(fall)
for i in range(40, 60):
    rise[555 + i] = 80 + (i - 39) * 2.0
fired = [len(eb.bars5(rise, 555, e)) for e in range(600, 620, 5) if eb.signal("EMA921", eb.bars5(rise, 555, e)) == 0.0]
check("9/21 fires once, on the crossing bar", len(fired) == 1, fired)
check("no signal before the 7th bar", eb.signal("EMA921", eb.bars5(rise, 555, 580)) is None)
gap = {k: v for k, v in rise.items() if not 600 <= k < 603}
check("a bar with < 3 minutes is skipped, never filled", all(b["end"] != 605 for b in eb.bars5(gap, 555, 615)))

# --- 8/20 breakout end-to-end on NIFTY via on_tick
step = float(get_spec("NIFTY").strike_step)
K = 26000.0
lot = int(get_spec("NIFTY").lot_size)
ce = {}
for b5 in range(6):
    for k in range(5):
        ce[555 + b5 * 5 + k] = 89 + b5 * 2 + k * 0.25
for b5, (lo, hi) in zip(range(6, 9), [(99.6, 100.4), (99.7, 100.5), (99.5, 100.2)]):
    for k in range(5):
        ce[555 + b5 * 5 + k] = (lo, hi, lo, hi, (lo + hi) / 2)[k]
for k, v in enumerate([100.6, 101, 102, 103, 104]):
    ce[600 + k] = v
url = f"sqlite:///{tempfile.mkdtemp()}/eb.db"
E = eb.EmaBooks(Database(url))
check("6 E- books, ₹2.5L each", [b.id for b in E.books] == ["E-" + s for s in eb.STRATEGIES]
      and all(b.capital == 250000 for b in E.books))
mk = lambda typ, px, now, strike=K, sp=0.5: NS(  # noqa: E731
    symbol=f"N{int(strike)}{typ}", bid=px - sp / 2, ask=px + sp / 2, premium=px, strike=strike,
    option_type=NS(value=typ), book_ts=now)
orders = []
st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        provider=NS(_spot=K, place_order=lambda *a, **k: orders.append(a)))
for m in range(555, 605):
    now = T(m)
    E.on_tick(st, None, [mk("CE", ce[m], now), mk("PE", 100.0, now)], now)
check("no entry before the breakout bar closes", not any(b.positions for b in E.books))
bs = eb.bars5(E._m1["NIFTY"]["N26000CE"], 555, 605)
check("8/20 signal on the 10:00-10:05 bar, stop = its low", eb.signal("EMA820", bs) == 100.6, eb.signal("EMA820", bs))
now = T(605, 5)
E.on_tick(st, None, [mk("CE", 104.0, now), mk("PE", 100.0, now)], now)
b = E._by_id["E-EMA820_NIFTY"]
p = b.positions.get("NIFTY")
check("bought 1 lot of the ATM CE at the ask, candle stop, 2R target",
      p is not None and p.lots == 1 and p.entry == 104.25 and p.stop == 100.6
      and abs(p.t1 - round(104.25 + 2 * (104.25 - 100.6), 2)) < 1e-9, p)
check("other books untouched", all(not x.positions for x in E.books if x.id != b.id))
E2 = eb.EmaBooks(Database(url))
p2 = E2._by_id[b.id].positions.get("NIFTY")
check("restart restores the open position with stop and target", p2 is not None and p2.stop == p.stop and p2.t1 == p.t1)
now = T(606)
E.on_tick(st, None, [mk("CE", 110.0, now - 30), mk("PE", 100.0, now)], now)
check("stale bid is never an exit price", "NIFTY" in b.positions)
E.on_tick(st, None, [mk("CE", 111.9, now), mk("PE", 100.0, now)], now)
tr = E.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'E-EMA820_NIFTY'")
check("target exit at the bid, net of charges", tr["status"] == "CLOSED" and tr["exit_reason"] == "TARGET 2R"
      and tr["exit_price"] == 111.65 and tr["net_pnl"] < (111.65 - 104.25) * lot, dict(tr))
check("no broker call", orders == [])

# --- 9/21 entry via _try: stale quote is retried, then -10% / +10%
sb = E._by_id["E-EMA921_SENSEX"]
stS = NS(instrument="SENSEX", _last_market_status="TRENDING", _feed_ready=lambda: True, provider=NS(_spot=85000))
item = dict(book=sb.id, setup="EMA921 PE", sym="S85000PE", ssl=0.0, end=700, t_close=T(700, 0), kind="EMA921")
qs = mk("PE", 500.0, T(700, 0) - 10, strike=85000)
qs.symbol = "S85000PE"
check("quote older than the bar close -> retried, not filled", E._try(stS, "SENSEX", {qs.symbol: qs}, item, T(700, 2)) == "stale")
qs.book_ts = T(700, 3)
E._try(stS, "SENSEX", {qs.symbol: qs}, item, T(700, 4))
ps = sb.positions.get("SENSEX")
check("9/21: stop -10% and target +10% of the ask", ps is not None and ps.stop == round(500.25 * 0.9, 2)
      and ps.t1 == round(500.25 * 1.1, 2), ps)
wide = NS(**{**qs.__dict__, "bid": 450.0, "ask": 500.0, "book_ts": T(700, 5)})
check("second signal while holding is skipped", E._try(stS, "SENSEX", {qs.symbol: wide}, item, T(700, 5)) is None
      and len([1 for x in sb.positions.values()]) == 1)
qs.book_ts = T(915, 0)
qs.bid, qs.ask = 520.0, 520.5
E.on_tick(stS, None, [qs], T(915, 1))
tr = E.db.query_one("SELECT * FROM jr_book_trades WHERE book = ?", (sb.id,))
check("square-off 15:15 at the bid", tr["status"] == "CLOSED" and tr["exit_reason"].startswith("SQUARE-OFF 15:15")
      and tr["exit_price"] == 520.0, dict(tr))
sig = E.db.query("SELECT action, reason FROM jr_book_signals WHERE book = ?", (sb.id,))
check("journal records taken and skipped signals", {r["action"] for r in sig} >= {"TAKEN", "SKIPPED"}, sig)
# --- a premium the feed stopped refreshing is never recorded as a minute close
ages = {"T1": 5.0, "T2": 300.0}
pv = NS(_options=[NS(symbol="N1CE", token="T1"), NS(symbol="N2CE", token="T2")], _token_age=lambda tok, now: ages.get(tok))
q1, q2 = mk("CE", 50.0, T(700)), mk("CE", 60.0, T(700))
q1.symbol, q2.symbol = "N1CE", "N2CE"
E._record(NS(provider=pv), "NIFTY", {"N1CE": q1, "N2CE": q2}, T(700))
check("fresh contract recorded, carried (300 s old) contract skipped",
      E._m1["NIFTY"].get("N1CE", {}).get(700) == 50.0 and 700 not in E._m1["NIFTY"].get("N2CE", {}))

q3 = mk("CE", float("nan"), T(701)); q3.symbol = "N1CE"
E._record(NS(provider=pv), "NIFTY", {"N1CE": q3}, T(701))
check("NaN premium is never recorded", 701 not in E._m1["NIFTY"].get("N1CE", {}))

check("E- trades stay out of the general Paper Books scope", "'E-'" in eb.PaperBooks.scope_sql
      and E.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE " + eb.PaperBooks.scope_sql)["n"] == 0)

print("ALL PASS" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
