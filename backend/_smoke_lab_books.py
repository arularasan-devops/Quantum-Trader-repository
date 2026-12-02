"""Smoke: PAPER Option Buying Lab — catalogue, L- isolation, accounting, restart, duplicates."""
import copy
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
from app.config import settings  # noqa: E402
from app.engine import lab_books as L, lab_rules as R  # noqa: E402
from app.engine import paper_books as pb, strategy_books as sbm, syed_books as sy  # noqa: E402
from app.models import Candle  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 12, 3, 9, 15, tzinfo=IST).timestamp()   # today's 09:15 bar
NOW = T0 + 5 * 60 + 5                                          # 09:20:05
spec = NS(lot_size=65, exchange="NSE")
L.get_spec = pb.get_spec = sbm.get_spec = sy.get_spec = lambda s: spec
settings.lab_books_enabled = True
settings.data_provider = "simulated"
type(settings).hours_ignored = lambda self: False
db_url = lambda: f"sqlite:///{tempfile.mkdtemp()}/lab.db"  # noqa: E731

# ------------------------------------------------------------ catalogue
cat = L.load_catalogue()
books_rows = [r for r in cat if r["book_id"]]
check("catalogue: 220 strategies, 405 strategy/instrument rows",
      len({r["strategy_id"] for r in cat}) == 220 and len(cat) == 405)
counts = {}
for r in cat:
    counts[r["lab_status"]] = counts.get(r["lab_status"], 0) + 1
check("statuses 67/177/13/8 + 140 shared", counts == {"ACTIVE PAPER": 67, "WAITING FOR APPROVAL": 177,
      "WAITING FOR DATA": 13, "BLOCKED": 8, "DUPLICATE / SHARED IMPLEMENTATION": 140}, counts)
check("265 unique L- book ids, all ₹2,50,000", len({r["book_id"] for r in books_rows}) == 265
      and all(r["book_id"].startswith("L-") and r["start_capital"] == "250000" for r in books_rows))
check("shared rows have no book and say what they point to",
      all(not r["book_id"] and r["reason_or_stage"] for r in cat
          if r["lab_status"].startswith("DUPLICATE")))
lab = L.LabBooks(Database(db_url()))
check("67 books can trade, each with a v1 detector",
      sum(lab.active(b.id) for b in lab.books) == 67)
check("idle books never trade", not any(lab.active(b.id) for b in lab.books
                                         if lab.meta[b.id]["lab_status"] != "ACTIVE PAPER"))

# ------------------------------------------------------------ pure rules / policy
check("levels v1: stop 2x ATR clamped 6-12%, targets 3/5/8x", L.levels(100.0, 4.0) == (92.0, 112.0, 120.0, 132.0)
      and L.levels(100.0, 10.0)[0] == 88.0 and L.levels(100.0, 1.0)[0] == 94.0)
check("square-off 15:15 NSE", not L.LabBooks._past_cutoff("NIFTY", T0 + 359 * 60)
      and L.LabBooks._past_cutoff("NIFTY", T0 + 360 * 60))
spec_mcx = NS(lot_size=100, exchange="MCX")
L.get_spec = lambda s: spec_mcx if s == "CRUDEOIL" else spec
t2314 = datetime(2026, 12, 3, 23, 14, tzinfo=IST).timestamp()
check("square-off 23:15 CRUDEOIL", not L.LabBooks._past_cutoff("CRUDEOIL", t2314)
      and L.LabBooks._past_cutoff("CRUDEOIL", t2314 + 60))
L.get_spec = lambda s: spec
pbars = L.PremiumBars()
for i in range(20):
    for j, px in enumerate((100, 102, 99, 101)):
        pbars.update("X", px + i * 0.1, T0 + i * 60 + j)
pbars.update("X", 100.0, T0 + 20 * 60)
check("premium ATR from 15 complete 1-min bars", abs((pbars.atr("X", 14, T0 + 20 * 60 + 1) or 0) - 3.0) < 1e-6)
check("premium ATR None with a missing minute", L.PremiumBars().atr("Y", 14, T0) is None)


def day(d, base, rng=100.0):
    t = datetime.fromisoformat(d).replace(hour=9, minute=15, tzinfo=IST).timestamp()
    return (d, R.Bars.of([Candle(time=t, open=base, high=base + rng, low=base, close=base + 50, volume=1),
                          Candle(time=t + 374 * 60, open=base + 50, high=base + 60, low=base + 40,
                                 close=base + 50, volume=1)]))


prev = [day(f"2026-11-{d:02d}", 24900.0) for d in range(10, 26)]   # 16 sessions, TR = 100


def drive(up=True, n=5):
    out = []
    for i in range(n):
        o = 25000 + (14 * i if up else -14 * i)
        c = o + (14 if up else -14)
        out.append(Candle(time=T0 + 60 * i, open=o, high=max(o, c) + 1, low=min(o, c) - 1, close=c, volume=100))
    return out


def ctx(cs, pd=prev):
    return R.Ctx("NIFTY", "NSE", 555, R.Bars.of(cs), R.Bars(*(R.np.array([]),) * 6), False, pd, None)


check("A2 up drive -> CE", R.a2_drive(ctx(drive(True))) == "CE")
check("A2 down drive -> PE", R.a2_drive(ctx(drive(False))) == "PE")
check("A2 skips a missing drive bar", R.a2_drive(ctx(drive(True)[:2] + drive(True)[3:])) is None)
check("A2 skips with < 15 prior sessions", R.a2_drive(ctx(drive(True), prev[-14:])) is None)
check("A2 skip reasons", R.a2_skip_reason(ctx(drive(True)[:2] + drive(True)[3:])) == "incomplete drive window"
      and R.a2_skip_reason(ctx(drive(True), prev[-14:])) == "no daily ATR" and R.a2_skip_reason(ctx(drive(True))) is None)
check("A2 daily ATR = mean TR of the previous 14 sessions", R.daily_atr(prev) == 100.0)

# ------------------------------------------------------------ entry, accounting
L.LabBooks._prev_days = lambda self, st, inst, d, o, c: prev
cs = drive(True) + [Candle(time=T0 + 300, open=25070, high=25071, low=25069, close=25070, volume=1)]


def q(strike, typ, prem, bts=None, spread=0.5):
    return NS(symbol=f"N{int(strike)}{typ}", strike=strike, option_type=NS(value=typ), premium=prem,
              bid=prem - spread, ask=prem, book_ts=bts, iv=12.0, delta=0.5, oi=1000)


def chain(bts=None, spread=0.5):
    # CE/PE premiums are closest at 25000, the strike nearest the 25060 underlying is 25050
    return [q(25000, "CE", 120.0, bts), q(25000, "PE", 119.0, bts), q(25050, "CE", 100.0, bts, spread),
            q(25050, "PE", 140.0, bts), q(25100, "CE", 80.0, bts), q(25100, "PE", 170.0, bts)]


st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        _feed_health=lambda: NS(underlying_age_sec=1.0), _option_atr=lambda s: 4.0,
        provider=NS(futures_candles_live=lambda n: cs, _store_key="NIFTY"))
d = NS(spot_price=25060.0)
url = db_url()
lab = L.LabBooks(Database(url))
lab.on_tick(st, d, chain(), NOW)
t = lab.db.query("SELECT * FROM jr_book_trades WHERE book = 'L-NIFTY-A2'")
check("A2 paper BUY taken in its own book", len(t) == 1, t)
tr = t[0] if t else {}
check("nearest listed strike to the underlying (25050 CE), not premium-equal strike",
      tr.get("option_symbol") == "N25050CE", tr.get("option_symbol"))
check("bought at the ask", tr.get("entry_price") == 100.0)
check("1% of equity: floor(2500 / (8 x 65)) = 4 lots", tr.get("lots") == 4, tr.get("lots"))
check("stop/targets v1", (tr.get("stop"), tr.get("target1"), tr.get("target2"), tr.get("target3"))
      == (92.0, 112.0, 120.0, 132.0))
ctxrow = lab.db.query_one("SELECT * FROM lab_trade_context WHERE book = 'L-NIFTY-A2'") or {}
check("trade context saved (strike, spread, ATR source)", ctxrow.get("strike") == 25050.0
      and ctxrow.get("atr_source") == "option 1m candles")
sig = lab.db.query("SELECT * FROM jr_book_signals WHERE book = 'L-NIFTY-A2'")
check("one TAKEN journal row + market context", len(sig) == 1 and sig[0]["action"] == "TAKEN"
      and lab.db.query_one("SELECT COUNT(*) AS n FROM lab_signal_context WHERE book = 'L-NIFTY-A2'")["n"] == 1)

# duplicates: the same bar again, and the same signal pushed directly
lab.on_tick(st, d, chain(), NOW + 1)
lab._bar.clear()
lab._once.clear()
lab.on_tick(st, d, chain(), NOW + 2)
item = ["L-NIFTY-A2", "A2", "CE", T0 + 240, T0 + 300, {}, ""]
lab._seen.clear()
lab._try(st, d, {x.symbol: x for x in chain()}, item, NOW + 3)
check("duplicate signal never creates a second trade",
      lab.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = 'L-NIFTY-A2'")["n"] == 1
      and lab.db.query_one("SELECT COUNT(*) AS n FROM jr_book_signals WHERE book = 'L-NIFTY-A2'")["n"] == 1,
      lab.db.query("SELECT ts, action, reason FROM jr_book_signals WHERE book = 'L-NIFTY-A2'"))

# restart recovery
lab2 = L.LabBooks(Database(url))
b2 = lab2._by_id["L-NIFTY-A2"]
check("restart: open position restored to the same book only",
      len(b2.positions) == 1 and sum(len(b.positions) for b in lab2.books) == 1)
lab2.on_tick(st, d, chain(), NOW + 4)
check("restart: same signal not re-bought",
      lab2.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = 'L-NIFTY-A2'")["n"] == 1)

# trail parity with the Paper Books manage()
p = next(iter(b2.positions.values()))
shadow = copy.deepcopy(p)
reasons = []
for i, bid in enumerate((105.0, 110.0, 112.5, 113.0, 111.9)):
    ch = [x for x in chain()]
    ch[2] = q(25050, "CE", bid + 0.5, None)
    ch[2].bid = bid
    lab2.on_tick(st, d, ch, NOW + 10 + i)
    reasons.append(pb.manage(shadow, bid, 250000.0))
row = lab2.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'L-NIFTY-A2'")
check("trail = existing Paper Books manage(): same exit reason and floor",
      row["status"] == "CLOSED" and row["exit_reason"] == next(r for r in reasons if r)
      and abs(row["floor"] - shadow.floor) < 1e-9, (row["exit_reason"], reasons))
check("exit at the bid", row["exit_price"] == 111.9)
net = (111.9 - 100.0) * 260 - row["costs"]
check("net P&L after charges", abs(row["net_pnl"] - round(net, 2)) < 0.02 and row["costs"] > 0)
check("realized only in its own book", lab2.realized.get("L-NIFTY-A2") == row["net_pnl"]
      and all(lab2.balance(b) == 250000.0 for b in lab2.books if b.id != "L-NIFTY-A2"))
lc = lab2.db.query_one("SELECT * FROM lab_trade_context WHERE book = 'L-NIFTY-A2'")
check("MFE/MAE/holding recorded", lc["mfe"] == 13.0 and lc["mae"] == -0.5 and lc["holding_sec"] > 0, lc)
s = lab2.summary()
a2 = next(r for r in s["books"] if r["book"] == "L-NIFTY-A2")
check("summary: 1 trade = INSUFFICIENT EVIDENCE", a2["trades"] == 1 and a2["evidence"] == "INSUFFICIENT EVIDENCE")
check("analytics by strategy and by trend", lab2.analytics("strategy")["groups"][0]["key"] == ["A2", "NIFTY"]
      and lab2.analytics("trend")["groups"])

lab8 = L.LabBooks(Database(db_url()))
_pd = L.LabBooks._prev_days
L.LabBooks._prev_days = lambda self, st, inst, d, o, c: prev[-14:]
lab8.on_tick(st, d, chain(), NOW)
L.LabBooks._prev_days = _pd
sk = lab8.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'L-NIFTY-A2'") or {}
check("A2 with < 15 sessions journalled SKIPPED 'no daily ATR'", sk.get("reason") == "no daily ATR"
      and not lab8.db.query("SELECT * FROM jr_book_trades WHERE book = 'L-NIFTY-A2'"))

# ------------------------------------------------------------ skips (live freshness rules)
settings.data_provider = "angelone"
lab3 = L.LabBooks(Database(db_url()))
lab3.on_tick(st, d, chain(bts=T0 + 299), NOW)
check("quote older than the signal close is retried", len(lab3._retry.get("NIFTY", [])) == 1
      and not lab3.db.query("SELECT * FROM jr_book_trades"))
lab3.on_tick(st, d, chain(bts=T0 + 299), NOW + 100)
sk = lab3.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'L-NIFTY-A2'") or {}
check("no fresh quote in 90 s -> SKIPPED with reason", sk.get("action") == "SKIPPED"
      and "90 s" in str(sk.get("reason")), sk.get("reason"))
lab4 = L.LabBooks(Database(db_url()))
lab4.on_tick(st, d, chain(bts=NOW - 1, spread=8.0), NOW)
check("spread > 5% is not bought (retried)", lab4._retry["NIFTY"][0][6].startswith("spread"))
lab5 = L.LabBooks(Database(db_url()))
lab5.on_tick(st, d, chain(bts=NOW + 21), NOW + 30)
check("option quote older than 5 s is not bought", lab5._retry["NIFTY"][0][6] == "option quote older than 5 s")
st_u = NS(**{**st.__dict__, "_feed_health": lambda: NS(underlying_age_sec=7.0)})
lab6 = L.LabBooks(Database(db_url()))
lab6.on_tick(st_u, d, chain(bts=NOW - 1), NOW)
check("underlying older than 5 s is not bought", lab6._retry["NIFTY"][0][6] == "underlying quote older than 5 s")
st_n = NS(**{**st.__dict__, "_option_atr": lambda s: None})
lab7 = L.LabBooks(Database(db_url()))
lab7.on_tick(st_n, d, chain(bts=NOW - 1), NOW)
sk = lab7.db.query_one("SELECT * FROM jr_book_signals WHERE book = 'L-NIFTY-A2'") or {}
check("no actual option ATR -> SKIPPED, no underlying proxy",
      sk.get("reason") == "no option ATR from actual premium bars" and not lab7.db.query("SELECT * FROM jr_book_trades"))
settings.data_provider = "simulated"

# ------------------------------------------------------------ isolation from other families
db = Database(url)
for bk in ("S-PULLBACK", "Y-PDH_PDL", "5L-RISK"):
    db.execute("INSERT INTO jr_book_trades (trade_id, book, capital, sizing, instrument, option_symbol, lot_size, "
               "lots, entry_ts, entry_price, stop, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
               (f"t-{bk}", bk, 1, "RISK", "NIFTY", "X", 65, 1, NOW, 10.0, 9.0, "OPEN"))
db.execute("INSERT INTO jr_book_trades (trade_id, book, capital, sizing, instrument, option_symbol, lot_size, lots, "
           "entry_ts, entry_price, stop, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
           ("t-lab-open", "L-NIFTY-A1", 1, "RISK", "NIFTY", "X", 65, 1, NOW, 10.0, 9.0, "OPEN"))
P = pb.PaperBooks(Database(url), specs=["500000:FULL"])
S = sbm.StrategyBooks(Database(url))
Y = sy.SyedBooks(Database(url))
books_of = lambda o: {r["book"] for r in o.trades(page_size=0)["rows"]}  # noqa: E731
check("Paper Books board/trade list excludes L-", not any(x.startswith("L-") for x in books_of(P)), books_of(P))
check("Strategy Books excludes L-", books_of(S) == {"S-PULLBACK"})
check("Syed Lab excludes L-", books_of(Y) == {"Y-PDH_PDL"})
check("Lab sees only L-", all(x.startswith("L-") for x in books_of(L.LabBooks(Database(url)))))
check("restore: no L- position loaded into other families",
      not any(p.trade_id == "t-lab-open" for o in (P, S, Y) for b in o.books for p in b.positions.values()))
check("Paper/Strategy/Syed daily+signals exclude L-",
      not any(str(r["book"]).startswith("L-") for o in (S, Y) for r in o.signals() + o.daily()))
try:
    import ast
    src_main = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "main.py")).read()
    node = next(n for n in ast.parse(src_main).body if isinstance(n, ast.Assign)
                and getattr(n.targets[0], "id", "") == "BOOK_FAMILIES")
    BOOK_FAMILIES = ast.literal_eval(node.value)
    fam = lambda f: {r["book"] for r in db.query(f"SELECT DISTINCT book FROM jr_book_trades WHERE {BOOK_FAMILIES[f]}")}  # noqa: E731,E501
    check("CSV family=paper excludes L-", not any(x.startswith("L-") for x in fam("paper")), fam("paper"))
    check("CSV family=lab is only L-", fam("lab") and all(x.startswith("L-") for x in fam("lab")))
    check("CSV family=all includes L- and the other families",
          {"S-PULLBACK", "Y-PDH_PDL", "5L-RISK", "L-NIFTY-A1"} <= fam("all"))
except Exception as e:  # noqa: BLE001
    check("read app/main.py BOOK_FAMILIES", False, repr(e))

src = open(L.__file__).read() + open(R.__file__).read()
check("Lab has no broker/order path", not any(k in src for k in ("place_order", "execution.live", "smartapi",
                                                                  "jr_open_positions", "kill_switch")))
check("switch is OFF by default", type(settings).model_fields["lab_books_enabled"].default is False)

print("ALL LAB BOOK CHECKS PASSED" if not fails else f"{fails} LAB CHECK(S) FAILED")
sys.exit(1 if fails else 0)
