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
spec = NS(lot_size=65, exchange="NFO")   # as instruments.py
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
check("67 ACTIVE PAPER books have a v1 detector",
      sum(1 for b in lab.books if lab.meta[b.id]["lab_status"] == "ACTIVE PAPER"
          and lab.meta[b.id]["strategy_id"] in R.DETECTORS) == 67)
settings.lab_approved_params = ""
ELIGIBLE = {b.id for b in lab.books if lab.meta[b.id]["lab_status"] in L.BUILDABLE
            and lab.meta[b.id]["strategy_id"] in R.DETECTORS}
check("PAPER needs no QT_LAB_APPROVED_PARAMS: every buildable book with a detector can trade",
      {b.id for b in lab.books if lab.active(b.id)} == ELIGIBLE and len(ELIGIBLE) > 67, len(ELIGIBLE))
check("approved-params setting has no effect on eligibility",
      (setattr(settings, "lab_approved_params", "anything") or True)
      and {b.id for b in lab.books if lab.active(b.id)} == ELIGIBLE)
settings.lab_approved_params = ""
check("Lab instruments only NIFTY / SENSEX / CRUDEOIL",
      {lab.meta[b.id]["instrument"] for b in lab.books} <= L.LAB_INSTRUMENTS)
st_a2 = lab.effective_status("L-NIFTY-A2")
check("A2 runs with its C detail labelled experimental (not approved)",
      st_a2[0] == "RUNNING" and "session_complete" in st_a2[1], st_a2)
check("every C item is listed with the strategies that use it",
      all(p[3] for p in R.PROVENANCE) and "session_complete" in R.experimental_params("A2"))
check("data-less rows show WAITING FOR DATA",
      all(lab.effective_status(b.id)[0] == "WAITING FOR DATA" for b in lab.books
          if lab.meta[b.id]["lab_status"] in ("WAITING FOR DATA", "BLOCKED")))
nd = [b.id for b in lab.books if lab.meta[b.id]["lab_status"] in L.BUILDABLE
      and lab.meta[b.id]["strategy_id"] not in R.DETECTORS]
check("books without a detector say DETECTOR NOT IMPLEMENTED (or WAITING FOR DATA for event feeds) with a reason, never trade",
      all(lab.effective_status(i)[0] == ("WAITING FOR DATA" if L.NOT_IMPLEMENTED.get(lab.meta[i]["strategy_id"], "")
                                         .startswith("WAITING FOR DATA") else "DETECTOR NOT IMPLEMENTED")
          and lab.effective_status(i)[1] and not lab.active(i) for i in nd), len(nd))
check("idle books never trade", not any(lab.active(b.id) for b in lab.books
                                         if lab.meta[b.id]["lab_status"] not in L.BUILDABLE))
settings.lab_books_enabled = False
check("Lab switch OFF: status READY (LAB OFF), on_tick does nothing",
      lab.effective_status("L-NIFTY-A1")[0] == "READY (LAB OFF)")
settings.lab_books_enabled = True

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


def opt_candles(sym, limit=44, atr=4.0, now=None):
    t_end = (int(now or NOW) // 60) * 60
    return [Candle(time=t_end - 60 * (20 - i), open=100, high=100 + atr / 2, low=100 - atr / 2, close=100, volume=1)
            for i in range(20)]


st = NS(instrument="NIFTY", _last_market_status="TRENDING", _feed_ready=lambda: True,
        _feed_health=lambda: NS(underlying_age_sec=1.0),
        provider=NS(futures_candles_live=lambda n: cs, _store_key="NIFTY", option_candles=opt_candles,
                    nearest_expiry=lambda: datetime(2026, 12, 8).date()))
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
check("trade context saved (strike, spread, ATR source, expiry)", ctxrow.get("strike") == 25050.0
      and ctxrow.get("atr_source") == "option 1m candles" and ctxrow.get("expiry") == "2026-12-08")
check("risk at stop incl. charges <= 1% of equity", ctxrow.get("risk_rupees") is not None
      and ctxrow["risk_rupees"] <= 2500 and ctxrow["risk_rupees"] == round(8 * 260 + ctxrow["charges_planned"], 2),
      ctxrow.get("risk_rupees"))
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

# ------------------------------------------------------------ sizing (1% incl. charges, never rounded up)
n3, r3, c3 = L.size_lots(100.0, 90.5, 65, 2500.0, 250000.0, "NIFTY")
check("9.5-pt stop: 4 lots would be ₹2,470 + charges > ₹2,500 -> 3 lots", n3 == 3 and r3 <= 2500
      and abs(r3 - (9.5 * 195 + c3)) < 0.01, (n3, r3, c3))
check("1 lot over budget -> 0 lots (skip)", L.size_lots(100.0, 60.0, 65, 2500.0, 250000.0, "NIFTY")[0] == 0)
check("capital cap incl. charges", L.size_lots(100.0, 99.0, 65, 1e9, 6600.0, "NIFTY")[0] == 1)

# ------------------------------------------------------------ exit / trail scenarios vs Paper Books manage()


def scenario(bids, restart_after=None, at=None):
    lb = L.LabBooks(Database(u := db_url()))
    lb.on_tick(st, d, chain(), NOW)
    bk = lb._by_id["L-NIFTY-A2"]
    shadow = copy.deepcopy(next(iter(bk.positions.values())))
    seq = []
    for i, bid in enumerate(bids):
        if restart_after is not None and i == restart_after:
            lb = L.LabBooks(Database(u))
            bk = lb._by_id["L-NIFTY-A2"]
        ch = chain()
        ch[2] = q(25050, "CE", bid + 0.5, None)
        ch[2].bid = bid
        t = (at or NOW + 10) + i
        lb.on_tick(st, d, ch, t)
        seq.append(pb.manage(shadow, bid, 250000.0) if not (at and lb._past_cutoff("NIFTY", t)) else "SQUARE-OFF")
        if any(seq):
            break
    row = lb.db.query_one("SELECT * FROM jr_book_trades WHERE book = 'L-NIFTY-A2'")
    x = lb.db.query_one("SELECT * FROM lab_trade_context WHERE book = 'L-NIFTY-A2'")
    return lb, bk, row, x, shadow, next((r for r in seq if r), None)


lb, bk, row, x, sh, want = scenario([95.0, 92.0])
check("stop loss at the initial stop, at the bid", row["exit_reason"] == "STOP LOSS" == want and row["exit_price"] == 92.0)
check("loss at the stop stays within the planned risk", x["loss_beyond_plan"] == 0.0 and -row["net_pnl"] <= x["risk_rupees"] + 0.01)
lb, bk, row, x, sh, want = scenario([85.0])
check("gap through the stop: exit at the actual bid, overrun recorded", row["exit_reason"] == "STOP LOSS"
      and row["exit_price"] == 85.0 and x["loss_beyond_plan"] > 0, (row["exit_price"], x["loss_beyond_plan"]))
lb, bk, row, x, sh, want = scenario([105.0, 103.0])
check("pre-T1: arms at 40% to T1, break-even, 30% give-back trail", row["exit_reason"] == "PRE-T1 PEAK TRAIL" == want
      and row["stop"] == 103.5 and row["exit_price"] == 103.0, (row["exit_reason"], row["stop"]))
lb, bk, row, x, sh, want = scenario([112.5, 121.0, 125.0, 117.0])
check("T2 trail: floor max(T2, peak - 50% of peak-T1)", row["exit_reason"] == "T2 TRAIL" == want
      and row["floor"] == sh.floor == 120.0, (row["exit_reason"], row["floor"]))
lb, bk, row, x, sh, want = scenario([113.0, 121.0, 133.0, 140.0, 128.0])
check("T3 runner: floor max(T3, peak x 0.92)", row["exit_reason"] == "T3 RUNNER TRAIL" == want
      and row["floor"] == 132.0, (row["exit_reason"], row["floor"]))
check("no partial exits: full quantity closed, reserved capital released",
      row["lots"] == 4 and not bk.positions and bk.deployed() == 0.0
      and abs(lb.available(bk) - (250000 + row["net_pnl"])) < 0.01)
lb, bk, row, x, sh, want = scenario([101.0], at=T0 + 360 * 60)
check("square-off at 15:15 at the bid", row["exit_reason"] == "SQUARE-OFF" and row["exit_price"] == 101.0)
lb, bk, row, x, sh, want = scenario([105.0, 103.0], restart_after=1)
check("restart keeps the trail state (armed stop 103.5, peak 105)", row["exit_reason"] == "PRE-T1 PEAK TRAIL" == want
      and row["exit_price"] == 103.0, row["exit_reason"])

# ------------------------------------------------------------ option ATR persistence
lp = L.LabBooks(Database(u2 := db_url()))
base_t = NOW + 3600
for i in range(16):
    for j, px in enumerate((100.0, 102.0, 99.0, 101.0)):
        qq = q(25050, "CE", px, None)
        lp._premium_bars([qq], base_t + i * 60 + j * 10)
lp._premium_bars([], base_t + 16 * 60 + 1)
check("finished premium bars are persisted", lp.db.query_one("SELECT COUNT(*) AS n FROM lab_premium_bars")["n"] == 16)
L_time = L.time.time
L.time.time = lambda: base_t + 16 * 60 + 5
lp3 = L.LabBooks(Database(u2))
L.time.time = lambda: base_t + 10 * 3600
lp4 = L.LabBooks(Database(u2))
L.time.time = L_time
check("after a restart the ATR is available at once from persisted bars (no 15-min warm-up)",
      abs((lp3._prem.atr("N25050CE", 14, base_t + 16 * 60 + 5) or 0) - 3.0) < 1e-6)
check("a restart hours later loads no old bars", not lp4._prem.done)
check("persisted bars are never reused for another contract", lp3._prem.atr("N25000CE", 14, base_t + 16 * 60 + 5) is None)
check("bars older than 30 min are not used", lp3._prem.atr("N25050CE", 14, base_t + 60 * 60) is None)
settings.data_provider = "angelone"
lst = L.LabBooks(Database(db_url()))
for i in range(3):
    lst._premium_bars([q(25050, "CE", 100.0, base_t - 30)], base_t + i * 60)
check("stale quotes (> 5 s) never enter an option bar", not lst._prem.done and not lst._prem.cur)
lst2 = L.LabBooks(Database(db_url()))
m0 = int(base_t // 60) * 60
lst2._premium_bars([q(25050, "CE", 100.0, m0 + 58)], m0 + 59)
lst2._premium_bars([q(25050, "CE", 100.0, m0 + 58)], m0 + 62)
lst2._premium_bars([q(25050, "CE", 101.0, m0 + 61)], m0 + 63)
cb = lst2._prem.cur.get("N25050CE") or []
cb_done = list(lst2._prem.done.get("N25050CE") or [])
check("a cached quote counts once, in the minute of its quote time", cb_done and cb_done[-1][0] == m0 // 60
      and cb_done[-1][5] == 1 and cb and cb[0] == m0 // 60 + 1 and cb[5] == 1, (cb_done, cb))
lst3 = L.LabBooks(Database(db_url()))
lst3._premium_bars([q(25050, "CE", 100.0, m0 + 50)], m0 + 51)
lst3._premium_bars([q(25050, "CE", 102.0, m0 + 58)], m0 + 61)
ox0 = dict(lst3._ox.get("N25050CE", {})).get(m0 // 60)
check("a late quote that closes the bar sets its book, keeps the minute's IV/volume", ox0 and ox0[0] == 12.0
      and ox0[4] == 101.5 and ox0[5] == 102.0, ox0)
lst3._premium_bars([q(25050, "CE", 103.0, m0 + 59)], m0 + 62)
check("a quote for an already-finished bar changes none of its fields",
      lst3._ox["N25050CE"][m0 // 60] == ox0 and lst3._prem.done["N25050CE"][-1][4] == 102.0)
settings.data_provider = "simulated"

closed_v1 = len(lb._closed())
_rv = R.RULES_VERSION
R.RULES_VERSION = "v1-xdeadbeef"
check("evidence counts only trades of the active rules version", closed_v1 >= 1 and len(lb._closed()) == 0, closed_v1)
R.RULES_VERSION = _rv

import subprocess  # noqa: E402
for bad_raw in ('{"vol_mult": 1.8', '{"no_such_param": 1}'):
    pr = subprocess.run([sys.executable, "-c", "from app.engine import lab_books as L, lab_rules as R; "
                         "print(R.RULES_VERSION, bool(R.OVERRIDE_ERROR))"],
                        env={**os.environ, "QT_LAB_RULE_PARAMS": bad_raw}, capture_output=True, text=True,
                        cwd=os.path.dirname(os.path.abspath(__file__)))
    check(f"bad QT_LAB_RULE_PARAMS {bad_raw!r} does not stop the import",
          pr.returncode == 0 and pr.stdout.split()[-2:] == ["v1-invalid-overrides", "True"], pr.stderr[-300:])
R.OVERRIDE_ERROR = "ValueError: test"
_ib = next(b for b, r in lb.meta.items() if r["lab_status"] not in ("WAITING FOR DATA", "BLOCKED"))
check("with invalid overrides no Lab book can trade", not any(lb.active(b) for b in lb.meta))
check("invalid overrides are shown on the board", lb.effective_status(_ib)[1].startswith("invalid QT_LAB_RULE_PARAMS"))
R.OVERRIDE_ERROR = ""

_c = ctx(drive(True))
_c.prev_missing = True
check("a simulated/incomplete latest session gives no previous-day levels (no false gap)",
      _c.prev is None and R.a4_gap_up(_c) is None and R.d84_value_area(_c) is None and R.d85_poc_reject(_c) is None)

# ------------------------------------------------------------ versions and metrics
settings.lab_rule_params = '{"vol_mult": 1.8}'
v = R._apply_overrides()
check("a rule override is a new rules version", v.startswith("v1-x") and R.P["vol_mult"] == 1.8)
R.P["vol_mult"] = 1.5
settings.lab_rule_params = ""
mt = L.LabBooks.metrics([{"net_pnl": x} for x in (100.0, -50.0, -30.0, 200.0)])
check("metrics: PF, expectancy, avg win/loss, max consecutive losses, drawdown",
      (mt["profit_factor"], mt["expectancy"], mt["avg_win"], mt["avg_loss"], mt["max_consec_losses"],
       mt["max_drawdown"], mt["evidence"]) == (3.75, 55.0, 150.0, -40.0, 2, 80.0, "INSUFFICIENT EVIDENCE"), mt)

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
st_n = NS(**{**st.__dict__, "provider": NS(**{**st.provider.__dict__, "option_candles": lambda s, limit=0: []})})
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

# ------------------------------------------------------------ option-series detectors (lab_rules_opt)
O = R._opt
np_ = R.np


def oseries(n=40, c=None, h=None, l=None, o=None, iv=0.15, delta=0.5, dv=100.0, bid=99.75, ask=100.25, bsz=100.0, asz=100.0):
    c = np_.full(n, 100.0) if c is None else np_.asarray(c, dtype=float)
    n = len(c)
    h = c + 0.5 if h is None else np_.asarray(h, dtype=float)
    l = c - 0.5 if l is None else np_.asarray(l, dtype=float)  # noqa: E741
    o = c.copy() if o is None else np_.asarray(o, dtype=float)
    f = lambda v: np_.full(n, float(v)) if np_.isscalar(v) else np_.asarray(v, dtype=float)  # noqa: E731
    vol = np_.cumsum(f(dv))
    return O.OptS(np_.arange(n, dtype=float) + 1000, o, h, l, c, f(iv), f(delta), f(5000), vol, f(bid), f(ask), f(bsz), f(asz))


def ubars(c, t0=T0, h=None, l=None):
    c = np_.asarray(c, dtype=float)
    return R.Bars(t0 + 60.0 * np_.arange(len(c)), c.copy(), c + 1 if h is None else h, c - 1 if l is None else l, c, np_.full(len(c), 1000.0))


def octx(ce=None, pe=None, today=None, **extra):
    x = R.Ctx("NIFTY", "NSE", 555, today if today is not None else ubars(np_.full(40, 25000.0)),
              R.Bars(*(np_.array([]),) * 6), False, [], None)
    x.opt = {"CE": ce if ce is not None else oseries(), "PE": pe if pe is not None else oseries(), **extra}
    return x


brk = np_.r_[np_.full(39, 100.0), 103.0]
check("F133 premium breakout (spread <= 1%)", O.f133_premium_breakout(octx(oseries(c=brk))) == "CE")
check("F133 no signal with a wide spread", O.f133_premium_breakout(octx(oseries(c=brk, bid=95.0, ask=105.0))) is None)
check("F133 CE and PE together is no signal", O.f133_premium_breakout(octx(oseries(c=brk), oseries(c=brk))) is None)
check("F133 needs 17 contiguous bars", O.f133_premium_breakout(octx(oseries(c=brk[-10:]))) is None)
check("F135 CE-PE relative strength crosses +10 pts", O.f135_relative_strength(octx(oseries(c=np_.r_[np_.full(39, 100.0), 115.0]))) == "CE")
check("F135 mirror for PE", O.f135_relative_strength(octx(None, oseries(c=np_.r_[np_.full(39, 100.0), 115.0]))) == "PE")
check("F131 IV +2 pts with premium breakout", O.f131_iv_expansion(octx(oseries(c=brk, iv=np_.r_[np_.full(39, 0.15), 0.18]))) == "CE")
check("F131 no signal without the IV rise", O.f131_iv_expansion(octx(oseries(c=brk))) is None)
check("F129 delta +0.10 in 5 bars with premium up",
      O.f129_delta_accel(octx(oseries(c=np_.r_[np_.full(39, 100.0), 104.0], delta=np_.r_[np_.full(39, 0.5), 0.62]))) == "CE")
cc = np_.r_[np_.full(31, 100.0), 103.0]
hh = np_.r_[np_.full(16, 103.0), np_.full(15, 100.5), 103.5]
ll = np_.r_[np_.full(16, 97.0), np_.full(15, 99.5), 102.5]
check("F142 premium compression then break", O.f142_premium_compression(octx(oseries(c=cc, h=hh, l=ll))) == "CE")
check("F142 no compression, no signal", O.f142_premium_compression(octx(oseries(c=cc))) is None)
check("F149 volume 3x, spread narrowing, premium up",
      O.f149_liquidity_expansion(octx(oseries(c=brk, o=np_.r_[np_.full(39, 100.0), 100.0],
                                              dv=np_.r_[np_.full(39, 100.0), 1000.0], bid=np_.r_[np_.full(39, 99.5), 99.9],
                                              ask=np_.r_[np_.full(39, 100.5), 100.1]))) == "CE")
check("D96 top-of-book bid/ask size >= 2 for 3 minutes, premium up",
      O.d96_book_pressure(octx(oseries(c=brk, bsz=np_.r_[np_.full(37, 100.0), 300, 300, 300]))) == "CE")
check("D96 no sizes published: no signal", O.d96_book_pressure(octx(oseries(c=brk, bsz=float("nan")))) is None)
c140 = np_.r_[np_.full(10, 150.0), np_.full(29, 95.0), 115.0]
check("F140 premium -30% then reclaims VWAP", O.f140_premium_reversal(octx(oseries(c=c140))) == "CE")
c134 = np_.r_[np_.full(5, 100.0), [104, 107.2, 110.4, 113.6, 116.8, 120.0], np_.full(9, 117.0), 118.0]
h134, l134 = c134 + 0.5, c134 - 0.5
l134[-1] = 111.0
o134 = c134.copy()
o134[-1] = 112.0
check("F134 premium pullback to VWAP holding 50% of the leg", O.f134_premium_pullback(octx(oseries(c=c134, h=h134, l=l134, o=o134))) == "CE")
oim = [(1000 + i, 25100.0, 24900.0) for i in range(17)] + [(1017, 25100.0, 24950.0)]
check("F136 put-OI strike moves up -> CE", O.f136_oi_shift(octx(oi_max=oim)) == "CE")
ws0, ws1 = frozenset([24850.0, 24900.0, 24950.0]), frozenset([24900.0, 24950.0, 25000.0])
oiw = [(1000 + i, 25100.0, 24900.0, ws0, ws0) for i in range(17)] + [(1017, 25100.0, 24950.0, ws0, ws0)]
check("F136 put-OI winner moves up inside the same ranked strikes -> CE", O.f136_oi_shift(octx(oi_max=oiw)) == "CE")
oiw2 = [(1000 + i, 25100.0, 24850.0, ws0, ws0) for i in range(17)] + [(1017, 25100.0, 25000.0, ws1, ws1)]
check("F136 a window move (new strike ranked) is not a shift", O.f136_oi_shift(octx(oi_max=oiw2)) is None)
nv = oseries(c=c140)
nv.vol[:20] = np_.nan
check("premium VWAP is withheld when some bars have no published volume", nv.vwap() is None)
check("F136 a gap in the OI minutes is no signal", O.f136_oi_shift(octx(oi_max=oim[:-1] + [(1019, 25100.0, 24950.0)])) is None)
up = np_.r_[np_.full(39, 25000.0), 25030.0]
t13 = T0 + (780 - 555) * 60
check("F138 expiry day after 13:00, day-high break", O.f138_expiry_momentum(octx(today=ubars(up, t13), expiry_today=True)) == "CE")
check("F138 not on a non-expiry day", O.f138_expiry_momentum(octx(today=ubars(up, t13), expiry_today=False)) is None)
check("F138 not before 13:00", O.f138_expiry_momentum(octx(today=ubars(up, T0), expiry_today=True)) is None)
c144 = np_.r_[np_.full(35, 100.0), [101, 102, 103, 104, 102.0]]
check("F144 premium lagging delta x underlying move -> CE",
      O.f144_delta_lag(octx(oseries(c=c144), today=ubars(np_.r_[np_.full(35, 25000.0), [25002, 25004, 25006, 25008, 25010]], h=None))) == "CE")
check("F147 underlying new high, CE premium not -> PE", O.f147_divergence(octx(today=ubars(up))) == "PE")
check("CR49 futures break confirmed by premium break -> CE", O.cr49_futures_premium_confirm(octx(oseries(c=brk), today=ubars(up))) == "CE")
rng = np_.random.default_rng(7)
walk = 25000 + np_.cumsum(rng.normal(0, 5, 40))
walk[-1] = walk[:-1].max() + 20
check("F146 breakout taken when IV <= realised vol", O.f146_iv_below_rv(octx(oseries(iv=0.01), today=ubars(walk))) == "CE")
check("F146 skipped when IV > realised vol", O.f146_iv_below_rv(octx(oseries(iv=5.0), today=ubars(walk))) is None)
check("option detectors return nothing without an option context",
      all(f(R.Ctx("NIFTY", "NSE", 555, ubars(up), R.Bars(*(np_.array([]),) * 6), False, [], None)) is None
          for f in O.OPT_DETECTORS.values()))
check("option detectors registered (21 incl. CR aliases)", set(O.OPT_DETECTORS) <= set(R.DETECTORS) and len(O.OPT_DETECTORS) == 21)

lo5 = L.LabBooks(Database(db_url()))
t5 = int(NOW // 60) * 60 + 7200
for i in range(20):
    lo5._premium_bars([q(25050, "CE", 100.0 + i, None), q(25050, "PE", 100.0 - i * 0.5, None)], t5 + i * 60 + 5)
lo5._premium_bars([], t5 + 20 * 60 + 1)


class _Prov:
    _spot = 25040.0

    @staticmethod
    def nearest_expiry():
        return None


class _St:
    provider = _Prov()


qd = {x.symbol: x for x in (q(25050, "CE", 119.0, None), q(25050, "PE", 90.0, None))}
oc = lo5._opt_ctx(_St(), "NIFTY", L.session_date(t5), t5 + 19 * 60, qd)
check("Lab builds the option series from its own premium bars (CE+PE, 20 bars, IV recorded)",
      oc and len(oc.get("CE") or []) == 20 and len(oc.get("PE") or []) == 20 and oc["CE"].c[-1] == 119.0
      and np_.isfinite(oc["CE"].iv).all(), oc and {k: len(v) for k, v in oc.items() if hasattr(v, "c")})

E = R._ext
check("RV ignores the overnight gap between sessions",
      E._rv(np_.r_[np_.full(10, 100.0), np_.full(10, 110.0)], 19,
            np_.r_[np_.arange(10) * 60.0, 86400 + np_.arange(10) * 60.0]) == 0.0)
zv = R.Bars(T0 + 60.0 * np_.arange(25), np_.full(25, 100.0), np_.r_[np_.full(23, 101.0), 105.0, 104.0],
            np_.full(25, 99.0), np_.r_[np_.full(24, 100.0), 99.0], np_.zeros(25))
check("C55: zero published volume is never a climax",
      E.c55_volume_exhaustion(R.Ctx("NIFTY", "NSE", 555, zv, R.Bars(*(np_.array([]),) * 6), False, [], None)) is None)

src = open(L.__file__).read() + open(R.__file__).read() + open(R._ext.__file__).read() + open(R._opt.__file__).read()
check("Lab has no broker/order path", not any(k in src for k in ("place_order", "execution.live", "smartapi",
                                                                  "jr_open_positions", "kill_switch")))
check("switch is OFF by default", type(settings).model_fields["lab_books_enabled"].default is False)

print("ALL LAB BOOK CHECKS PASSED" if not fails else f"{fails} LAB CHECK(S) FAILED")
sys.exit(1 if fails else 0)
