"""Smoke: PAPER Strategy Lab (X-*) — 26 strategies + 10 combinations, NIFTY/SENSEX CE/PE, signal -> entry in the
same tick, individual SL + fixed 1:2/1:3 target on executable bid/ask, guards, persistence, restart recovery,
duplicate blocking and isolation from every other book family. Synthetic data only; no network, no broker."""
import datetime as dt
import json
import math
import os
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("QT_DATA_DIR", tempfile.mkdtemp())
os.environ.pop("QT_DB_URL", None)
from app.analysis import regime_lab_core as RC  # noqa: E402
from app.analysis import strategy_lab_core as X  # noqa: E402
from app.analysis.option_costs import charges  # noqa: E402
from app.config import settings  # noqa: E402
from app.engine import strategy_lab as SL  # noqa: E402
from app.engine.paper_books import PaperBooks  # noqa: E402
from app.engine.regime_lab import RegimeLab  # noqa: E402
from app.engine.strategy_books import StrategyBooks  # noqa: E402
from app.models import Candle  # noqa: E402
from app.research.db import Database  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f" — {info}"))
    fails += 0 if ok else 1


IST = RC.IST
DAYS = [dt.date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8)]
D = DAYS[-1]


def ep(day, m, s=0):
    return int(dt.datetime(day.year, day.month, day.day, m // 60, m % 60, tzinfo=IST).timestamp()) + s


def session(day, f, vol=100.0, upto=930):
    out = []
    for m in range(555, upto):
        a, b = f(m - 555), f(m - 554)
        out.append(Candle(time=ep(day, m), open=a, high=max(a, b) + 1.0, low=min(a, b) - 1.0, close=b, volume=vol))
    return out


def series(today, base=26000.0, upto=930, vol=100.0):
    cs = []
    for k, d in enumerate(DAYS[:-1]):
        cs += session(d, lambda i, k=k: base + 30 * math.sin(i / 25 + k), vol)
    return cs + session(D, today, vol, upto)


wave = lambda i: 26000 + 1.2 * i + 18 * math.sin(i / 5)    # noqa: E731  rising trend with pullbacks
P = RC.PARAMS["NIFTY"]


def day5(cs, now=None):
    bars = RC.enrich(RC.build_bars([(c.time, c.open, c.high, c.low, c.close, c.volume) for c in cs], 5, now))
    return [b for b in bars if b["day"] == D.isoformat()]


# ------------------------------------------------------------------ static
check("off by default", settings.strategy_lab_enabled is False)
n_s = sum(1 for v in X.STRATEGIES.values() if v["kind"] == "STRATEGY")
check("26 strategies + 10 combinations + 8 confirmation modules", n_s == 26 and len(X.COMBOS) == 10 and len(X.CONFIRMATIONS) == 8,
      (n_s, len(X.COMBOS), len(X.CONFIRMATIONS)))
check("confirmation modules are not standalone books", not set(X.CONFIRMATIONS) & set(X.STRATEGIES))
check("NIFTY/SENSEX only", SL.INSTRUMENTS == ("NIFTY", "SENSEX"))
src = open(SL.__file__).read() + open(X.__file__).read()
check("no order path in the Lab code", not any(w in src for w in ("place_order", "placeOrder", "modify_order", "cancel_order",
                                                                     "smart_api", "auto_trade", "live_control")))
check("no T1/T2/T3 ladder, trailing or profit lock in the Lab", "trail" not in open(SL.__file__).read().lower().replace("trailing, no partial", "")
      and "profit_lock" not in src)
main_src = open(os.path.join(os.path.dirname(SL.__file__), "..", "main.py")).read()
check("X- excluded from the original Paper Books scope and the 'paper' CSV family",
      "'X-'" in PaperBooks.scope_sql and "'M-', 'X-')\"" in main_src and '"xlab": "substr(book, 1, 2) = \'X-\'"' in main_src)

# ------------------------------------------------------------------ core: no lookahead, mirror, NOT AVAILABLE
full = day5(series(wave))
ctx0 = dict(pdh=26050.0, pdl=25950.0, conf={1: {}, -1: {}})
allsig = {(j, s["strategy"], s["dirn"]) for j in range(len(full)) for s in X.evaluate(full, j, P, ctx0)[0]}
ok = True
for k in range(20, 75, 9):
    pre = day5([c for c in series(wave) if c.time + 60 <= ep(D, 555 + 5 * k)], now=ep(D, 555 + 5 * k))
    got = {(j, s["strategy"], s["dirn"]) for j in range(len(pre)) for s in X.evaluate(pre, j, P, ctx0)[0]}
    ok &= got == {x for x in allsig if x[0] < len(pre)}
check("no lookahead: signals on every prefix equal the full-day signals", ok)
check("signals only on completed bars between 09:30 and 14:30", all(X.OBS_END < full[j]["end"] <= X.ENTRY_TO for j, _, _ in allsig))
fired = {s for _, s, _ in allsig}
check("several distinct strategies fire on a trend day", len(fired) >= 6, sorted(fired))
mir = [dict(b) for b in X.mirror(full)]
SWAPN = {"HH_HL": "LH_LL", "LH_LL": "HH_HL"}   # HH/HL on a mirrored day is LH/LL on the real day
neg = {(j, SWAPN.get(s["strategy"], s["strategy"]), -s["dirn"]) for j in range(len(mir)) for s in X.evaluate(mir, j, P, dict(pdh=-25950.0, pdl=-26050.0, conf={1: {}, -1: {}}))[0]}
check("CE and PE rules are exact mirrors", neg == allsig, len(neg ^ allsig))
novol = day5(series(wave, vol=0.0))
_, na = X.evaluate(novol, 30, P, ctx0)
check("VWAP rules report NOT AVAILABLE without valid futures volume", "VWAP_RECLAIM" in na and "NOT AVAILABLE" in na["VWAP_RECLAIM"], na)
c = X.confirmations(1, full[30], {})
check("confirmations without chain/breadth/VIX/premium read NOT AVAILABLE (None), never pass",
      all(c[k][0] is None for k in ("OI_CONF", "OI_CHANGE", "PCR", "BREADTH", "VIX", "PREM_MOM")), c)
chain = [dict(strike=26000.0 + 50 * i, type=t, oi=1000 + (500 if t == "PE" else 0), oi_change=50 if t == "PE" else 10)
         for i in range(-3, 4) for t in ("CE", "PE")]
cc = X.confirmations(1, full[30], dict(chain=chain, spot=26000.0, breadth=dict(available=True, advances=35, declines=15),
                                       vix=dict(available=True, last=14.0)))
check("OI / OI change / PCR / breadth / VIX confirm a CE on bullish inputs",
      all(cc[k][0] is True for k in ("OI_CONF", "OI_CHANGE", "PCR", "BREADTH", "VIX")), cc)


# ------------------------------------------------------------------ engine
class Prov:
    def __init__(self, cs, spot):
        self.cs, self._spot, self._options, self._quotes = cs, spot, [], {}

    def futures_candles_live(self, n):
        return self.cs[-n:]

    def futures_price(self):
        return self._spot


def quote(sym, k, typ, bid, ask, now, delta=0.5):
    return NS(symbol=sym, strike=k, option_type=typ, bid=bid, ask=ask, bid_size=1000, ask_size=1000, book_ts=now,
              delta=delta if typ == "CE" else -delta, oi=1000, oi_change=0, lot_size=65, expiry="2026-12-15", premium=(bid + ask) / 2)


def mkchain(spot, now, ce=(100.0, 100.5), pe=(90.0, 90.5)):
    k = round(spot / 50) * 50
    return [quote(f"NIFTY{k:.0f}CE", float(k), "CE", *ce, now), quote(f"NIFTY{k:.0f}PE", float(k), "PE", *pe, now)]


def st_for(cs, spot, inst="NIFTY"):
    return NS(instrument=inst, provider=Prov(cs, spot), _feed_ready=lambda: True)


settings.strategy_lab_enabled = True
settings.strategy_lab_giveback_trigger = 0
dbfile = os.path.join(tempfile.mkdtemp(), "x.db")
db = Database(f"sqlite:///{dbfile}")
SL.StrategyLab(db)   # creates the tables and the run row; move the run start before the synthetic session
db.execute("UPDATE sl_runs SET started_ts = ? WHERE run_id = ?", (ep(DAYS[0], 500), SL.RUN_ID))
db.execute("INSERT INTO jr_book_trades (trade_id, book, instrument, option_symbol, lot_size, lots, entry_ts, entry_price, stop, "
           "status, exit_ts, exit_ts_iso, net_pnl, gross_pnl, costs) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           ("old-run", "X-ORB", "NIFTY", "OLD", 65, 3, ep(DAYS[0], 400), 100, 90, "CLOSED", ep(DAYS[0], 450),
            "2026-12-01T07:30:00", 99999, 100000, 1))
lab = SL.StrategyLab(db)
check("36 independent X- books, each with its own ₹2,50,000", len(lab.books) == 36 and len({b.id for b in lab.books}) == 36
      and all(b.id.startswith("X-") and b.capital == 250000.0 for b in lab.books))
check("lot size / capital are fixed in the engine, not settings", SL.LOTS == 1 and SL.CAPITAL == 250000.0
      and not hasattr(settings, "strategy_lab_lots") and not hasattr(settings, "strategy_lab_capital"))
b_orb = lab._by_id["X-ORB"]
check("size(): exactly 1 lot whenever affordable, never more", lab.size(b_orb, 5.0, 4.0, 65) == (1, 0.0)
      and lab.size(b_orb, 10000.0, 9000.0, 65) == (0, 0.0))
check("an earlier run's trade is not in this run's capital or P&L", lab.realized["X-ORB"] == 0.0)

# walk the session minute by minute: each completed bar is evaluated once and its signals driven to a final status
allcs = series(wave)
open_seen = set()
for m in range(575, 900):
    now = ep(D, m, 2)
    cs = [c for c in allcs if c.time + 60 <= now]
    spot = cs[-1].close
    lab.on_tick(st_for(cs, spot), None, mkchain(spot, now), now)
    for b in lab.books:
        for p in list(b.positions.values()):
            open_seen.add(p.trade_id)
            # drive exits: alternate target and stop hits through the executable bid
            e = lab._exec[p.trade_id]
            if now - e["entry_ts"] >= 240:
                hit = e["target_premium"] + 1 if len(open_seen) % 2 else e["stop_premium"] - 1
                ch = [quote(p.option, float(e["strike"]), e["side"], hit, hit + 0.5, now)]
                lab.on_tick(st_for(cs, spot), None, ch, now)
sig = db.query("SELECT * FROM sl_signals")
check("signals were recorded", len(sig) > 10, len(sig))
check("every signal has a final status and reason", all(r["status"] in SL.FINAL and r["status_reason"] for r in sig),
      [r["status"] for r in sig if r["status"] not in SL.FINAL][:5])
tk = [r for r in sig if r["status"] == "TAKEN"]
check("entries were created in the same tick as the signal (fresh quote)", tk and all(r["attempts"] == 1 for r in tk[:20]),
      [r["attempts"] for r in tk[:5]])
ex = db.query("SELECT * FROM sl_exec")
check("each TAKEN signal has exactly one trade and one execution row", len(ex) == len(tk) == len({r["trade_id"] for r in tk}))
okrr = all(abs(e["target_premium"] - (e["entry_fill"] + e["rr"] * (e["entry_fill"] - e["stop_premium"]))) < 0.02
           and e["rr"] in (2.0, 3.0) and e["stop_premium"] < e["entry_fill"] for e in ex)
check("SL and fixed target saved at entry; target = fill + RR x (fill - SL), RR 1:2 / 1:3", okrr)
check("every Strategy Lab trade is exactly 1 lot (execution rows and ledger)",
      all(e["lots"] == 1 for e in ex) and all(r["lots"] == 1 for r in db.query(
          "SELECT lots FROM jr_book_trades WHERE substr(book, 1, 2) = 'X-' AND trade_id != 'old-run'")))
check("trades exist across several strategies (each in its own book)", len({e["book"] for e in ex}) >= 3, {e["book"] for e in ex})
check("entry at ask + slippage", all(abs(e["entry_fill"] - (e["entry_ask"] + 0.05)) < 1e-6 for e in ex))
closed = db.query("SELECT t.*, e.exit_bid, e.exit_fill FROM jr_book_trades t JOIN sl_exec e ON e.trade_id = t.trade_id WHERE t.status = 'CLOSED'")
check("target and SL exits happened", any(str(r["exit_reason"]).startswith("TARGET") for r in closed)
      and any(str(r["exit_reason"]).startswith("STOP") for r in closed), {str(r["exit_reason"])[:6] for r in closed})
check("exit at bid - slippage, P&L net of charges",
      all(abs(r["exit_price"] - (r["exit_bid"] - 0.05)) < 1e-6 and abs(r["net_pnl"] - (r["gross_pnl"] - r["costs"])) < 0.02
          and abs(r["costs"] - charges(r["entry_price"], r["exit_price"], r["lot_size"] * r["lots"], "NIFTY").total) < 0.02 for r in closed))
check("one open position per book per instrument", all(len([p for p in b.positions.values() if p.instrument == "NIFTY"]) <= 1 for b in lab.books))
check("signals persisted with confirmations, regime and underlying",
      all(json.loads(r["confirmations"]) and r["regime"] and r["underlying"] for r in sig[:50]))

# duplicates and restart
n0 = len(sig)
now = ep(D, 899, 30)
cs = [c for c in allcs if c.time + 60 <= now]
lab.on_tick(st_for(cs, cs[-1].close), None, mkchain(cs[-1].close, now), now)
check("re-ticking the same bars records no duplicate signals", len(db.query("SELECT id FROM sl_signals")) == n0)
lab2 = SL.StrategyLab(db)
lab2.on_tick(st_for(cs, cs[-1].close), None, mkchain(cs[-1].close, now), now)
check("restart: no duplicate signals or entries", len(db.query("SELECT id FROM sl_signals")) == n0
      and len(db.query("SELECT trade_id FROM sl_exec")) == len(ex))
openA = sorted(p.trade_id for b in lab.books for p in b.positions.values())
openB = sorted(p.trade_id for b in lab2.books for p in b.positions.values())
check("restart: open positions restored with their saved SL/target", openA == openB
      and all(lab2._exec[t]["stop_premium"] for t in openB))

# MISSED, NO_QUOTE, EXPIRED, guards
db3 = Database(f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'y.db')}")
lab3 = SL.StrategyLab(db3)
now = ep(D, 700, 5)
cs = [c for c in allcs if c.time + 60 <= now]
lab3.on_tick(st_for(cs, cs[-1].close), None, [], now)    # first tick at 11:40: earlier bars were not evaluated live
s3 = db3.query("SELECT * FROM sl_signals")
old = [r for r in s3 if r["bar_t_end"] < now - 60]
check("bars closed while the Lab was down are recorded as MISSED, never entered late",
      old and all(r["status"] == "MISSED" for r in old) and not db3.query("SELECT * FROM sl_exec"))
pend = [r for r in s3 if r["status"] == "PENDING"]
if pend:
    check("no quote in the chain -> PENDING with a waiting reason", all(r["last_wait"] for r in pend))
    lab3.on_tick(st_for(cs, cs[-1].close), None, [], now + 120)
    check("no fresh quote within the retry window -> NO_QUOTE with reason",
          all(db3.query_one("SELECT status FROM sl_signals WHERE id = ?", (r["id"],))["status"] == "NO_QUOTE" for r in pend))
else:
    check("(no live signal on the 11:40 bar to test NO_QUOTE)", True)
db3.execute("UPDATE sl_signals SET status = 'PENDING', status_reason = NULL WHERE id = ?", (s3[0]["id"],))
SL.StrategyLab(db3)
check("restart after the window: a PENDING signal becomes EXPIRED with reason",
      db3.query_one("SELECT status, status_reason FROM sl_signals WHERE id = ?", (s3[0]["id"],))["status"] == "EXPIRED")
b0 = lab3.books[0]
lab3.run_start = ep(DAYS[0], 500)   # the synthetic session is in the past; count it as this run
db3.execute("INSERT INTO jr_book_trades (trade_id, book, instrument, option_symbol, lot_size, lots, entry_ts, entry_price, stop, "
            "status, exit_ts, exit_ts_iso, net_pnl) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("t-loss", b0.id, "NIFTY", "X", 65, 1, now - 900, 100, 90, "CLOSED", now - 300, RC.day_of(now) + "T11:35:00", -6000))
check("daily max loss blocks new entries in that book", "daily max loss" in (lab3._guard(b0, "NIFTY", now) or ""))
settings.strategy_lab_daily_max_loss = 0
check("cooldown after a loss blocks that book/instrument", "cooldown" in (lab3._guard(b0, "NIFTY", now) or ""))
check("cooldown is per instrument", lab3._guard(b0, "SENSEX", now) is None)
settings.strategy_lab_daily_max_loss = 5000

# isolation
pb = PaperBooks(db)
check("Paper Books never see X- trades", not any(r["book"].startswith("X-") for r in pb.trades(None, None, 1, 0)["rows"]))
check("Strategy / Regime books never list X- books", not any(b.id.startswith("X-") for b in StrategyBooks(db).books + RegimeLab(db).books))
check("X- trades exist only in X- books", all(r["book"].startswith("X-") for r in db.query("SELECT book FROM sl_exec")))
summ = lab.summary()
orb = next(r for r in summ["books"] if r["book"] == "X-ORB")
check("dashboard summary excludes the earlier run's closed trade", orb["net_pnl"] < 99999 and all(r["capital"] == 250000.0
      and r["lots"] == 1 for r in summ["books"]))
act = lab.trades(None, "OPEN", 1, 1000)["rows"]
check("active trade view (status=OPEN) holds open trades only", all(r["status"] == "OPEN" for r in act)
      and not any(r["trade_id"] == "old-run" for r in act))
check("history keeps old records in the database", any(r["trade_id"] == "old-run" for r in lab.trades(None, "CLOSED", 1, 0)["rows"]))
check("current-run signal filter", all(r["ts"] >= lab.run_start for r in lab.lab_signals(since=lab.run_start)))
check("summary: per-book NIFTY/SENSEX CE/PE split and Lab breakdowns",
      all("split" in r and len(r["split"]) == 4 for r in summ["books"]) and set(summ["by_instrument_side"]) ==
      {"NIFTY CE", "NIFTY PE", "SENSEX CE", "SENSEX PE"})
settings.strategy_lab_rr_overrides = "ORB:3,EMA9_MOM:5"
check("R:R 1:2 default, 1:3 override, anything else falls back to 1:2", lab.rr("ORB") == 3 and lab.rr("EMA9_MOM") == 2 and lab.rr("FVG") == 2)
print("FAILURES:", fails)
raise SystemExit(1 if fails else 0)
