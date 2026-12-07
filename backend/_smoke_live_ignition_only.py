"""Smoke: QT_LIVE_AUTO_STRATEGIES (LIVE strategy allowlist, fail closed), QT_AUTO_TRADE_OPEN_BLOCK_INSTRUMENTS
(first-15-minute block per instrument, also with the pullback engine) and the Option Lab summary SQL.
No broker: buy() is replaced by a recorder. Run: cd backend && python _smoke_live_ignition_only.py"""
import calendar
import os
import re
import tempfile

os.environ["QT_DATA_DIR"] = tempfile.mkdtemp(prefix="qt_live_ign_")
os.environ.pop("QT_DB_URL", None)
# Never a real feed or order, even when run inside a LIVE container.
os.environ.update(QT_TRADE_MODE="paper", QT_PAPER_MODE="true", QT_DATA_PROVIDER="simulated",
                  QT_AUTO_TRADE_ENABLED="false", QT_AUTO_TRADE_ALLOW_LIVE="false")

from app.config import settings  # noqa: E402
from app.models import Decision, OptionType, OrderResult, Signal  # noqa: E402
from app.state import AppState  # noqa: E402

FAIL = []


def check(name, cond, info=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f" — {info}"))
    if not cond:
        FAIL.append(name)


def ist(h, mi):
    return calendar.timegm((2026, 12, 7, h, mi, 0)) - 19800


def dec(sym, prem, trig, trigs=()):
    return Decision(signal=Signal.BUY, confidence=90.0, signal_strength=90.0, trade_quality="A",
                    recommended_option=sym, option_type=OptionType.CALL, current_premium=prem,
                    spot_price=7900.0, stop_loss=prem * 0.92, target1=prem * 1.11, target2=prem * 1.2,
                    target3=prem * 1.3, entry_trigger=trig, entry_triggers=list(trigs) or [trig],
                    premium_momentum=1.0, buy_trap_prob=0.0, premium_health="HEALTHY", reasons=["smoke"])


f = type(settings).model_fields
check("allowlist default off", f["live_auto_strategies"].default == "")
check("open-block list default empty", f["auto_trade_open_block_instruments"].default == "")

st = AppState(instrument="CRUDEOIL")
if type(st.provider).__name__ != "SimulatedProvider" or settings.auto_trade_allow_live:
    raise SystemExit(f"refusing to run: provider {type(st.provider).__name__} is not simulated")
st.tick()
blk = st._live_strategy_block
settings.live_auto_strategies = ""
check("empty allowlist: nothing blocked", blk(["MOMENTUM"]) is None)
settings.live_auto_strategies = "IGNITION"
check("IGNITION allowed", blk(["IGNITION"]) is None)
check("IGNITION among several triggers allowed", blk(["PULLBACK", "IGNITION"]) is None)
check("MOMENTUM blocked", blk(["MOMENTUM"]) is not None)
check("no trigger blocked", blk([]) is not None)
check("GAPUP blocked unless listed", blk(["GAPUP"]) is not None)
check("ZERO_TO_HERO blocked unless listed", blk(["ZERO_TO_HERO"]) is not None)
settings.live_auto_strategies = "IGNITON"
check("typo fails closed (even IGNITION blocked)", blk(["IGNITION"]) is not None)
settings.live_auto_strategies = " , "
check("blank list fails closed", blk(["IGNITION"]) is not None)

# --- _auto_trade wiring, LIVE armed but buy() replaced: nothing can reach Angel
settings.auto_trade_min_confidence = 0.0
settings.auto_trade_strategy_gate = False
settings.opportunity_gate_enabled = False
settings.late_entry_mode = "off"
calls = []


def fake_buy(sym, lots=1, confirm=False, manual=False, **kw):
    calls.append((sym, lots, confirm))
    return OrderResult(ok=False, mode="paper", side="BUY", option_symbol=sym, lots=lots, message="smoke")


def run(trig, trigs=(), inst="CRUDEOIL", now=None, live=True, late=None):
    s = AppState(instrument=inst)
    assert type(s.provider).__name__ == "SimulatedProvider"
    s.buy = fake_buy
    if late is not None:
        s._late_entry_check = lambda d, o: {"late": late, "reasons": ["LOW_REWARD_RISK: 0.63 < 1"]}
    settings.auto_trade_enabled = False
    s.tick()
    settings.auto_trade_enabled = True
    q = min((o for o in s.provider.option_chain() if o.premium >= 30), key=lambda o: o.premium)
    s._auto_live_armed = lambda: live
    calls.clear()
    s._auto_trade(dec(q.symbol, q.premium, trig, trigs), False, int(now or ist(12, 0)))
    return s


settings.live_auto_strategies = "IGNITION"
s = run("MOMENTUM")
check("LIVE MOMENTUM never reaches buy()", not calls and "QT_LIVE_AUTO_STRATEGIES" in (s._auto_last_action or ""),
      s._auto_last_action)
check("rejected MOMENTUM does not consume the episode", s._auto_last_key is None, str(s._auto_last_key))
s = run("PULLBACK", ["PULLBACK", "MOMENTUM"])
check("LIVE PULLBACK/MOMENTUM never reaches buy()", not calls, s._auto_last_action)
s = run("SUPERTREND", ["SUPERTREND", "IGNITION"])
check("LIVE: SUPERTREND top setup with IGNITION co-firing never reaches buy()", not calls
      and "QT_LIVE_AUTO_STRATEGIES" in (s._auto_last_action or ""), s._auto_last_action)
s = run("IGNITION", ["IGNITION", "SUPERTREND"])
check("LIVE: IGNITION top setup with SUPERTREND co-firing is allowed",
      "QT_LIVE_AUTO_STRATEGIES" not in (s._auto_last_action or ""), s._auto_last_action)
def run_held(plan_trig, tick_trig, trigs=None):
    s = AppState(instrument="CRUDEOIL")
    s.buy = fake_buy
    settings.auto_trade_enabled = False
    s.tick()
    settings.auto_trade_enabled = True
    q = min((o for o in s.provider.option_chain() if o.premium >= 30), key=lambda o: o.premium)
    s._auto_live_armed = lambda: True
    d = dec(q.symbol, q.premium, tick_trig, [tick_trig, plan_trig] if trigs is None else trigs)
    s._committed, s._plan_trigger = d, plan_trig
    calls.clear()
    s._auto_trade(d, False, int(ist(12, 0)))
    return s


s = run_held("SUPERTREND", "IGNITION")
check("LIVE: held SUPERTREND plan relabelled IGNITION never reaches buy()", not calls
      and "QT_LIVE_AUTO_STRATEGIES" in (s._auto_last_action or ""), s._auto_last_action)
s = run_held("IGNITION", "SUPERTREND")
check("LIVE: held IGNITION plan relabelled SUPERTREND is allowed",
      "QT_LIVE_AUTO_STRATEGIES" not in (s._auto_last_action or ""), s._auto_last_action)
s = run_held("IGNITION", "SUPERTREND", ["SUPERTREND"])
check("LIVE: held IGNITION plan whose setup stopped firing never reaches buy()", not calls
      and "no longer fires" in (s._auto_last_action or ""), s._auto_last_action)
def run_replan(plan_trig, tick_trig, live=True):
    s = AppState(instrument="CRUDEOIL")
    settings.auto_trade_enabled = False
    s.tick()
    q = min((o for o in s.provider.option_chain() if o.premium >= 30), key=lambda o: o.premium)
    s._auto_live_armed = lambda: live
    s._committed, s._plan_trigger = dec(q.symbol, q.premium, plan_trig), plan_trig
    s._committed_at = 0.0
    raw = dec(q.symbol, q.premium, tick_trig, [tick_trig, plan_trig])
    raw.stop_loss = round(q.premium * 0.95, 2)
    out = s._stabilize(raw, False, 1000.0)
    settings.auto_trade_enabled = True
    return s, out, raw


s, out, raw = run_replan("PULLBACK", "IGNITION")
check("LIVE: held PULLBACK plan is replaced by a fresh IGNITION-led plan",
      s._plan_trigger == "IGNITION" and out.stop_loss == raw.stop_loss, (s._plan_trigger, out.stop_loss))
s, out, raw = run_replan("PULLBACK", "IGNITION", live=False)
check("PAPER: held PULLBACK plan kept (unchanged)", s._plan_trigger == "PULLBACK" and out.stop_loss != raw.stop_loss,
      (s._plan_trigger, out.stop_loss))
s, out, raw = run_replan("IGNITION", "SUPERTREND")
check("LIVE: held IGNITION plan is not replaced by a SUPERTREND-led one", s._plan_trigger == "IGNITION",
      s._plan_trigger)
s = run("IGNITION")
check("LIVE IGNITION is not stopped by the allowlist", "QT_LIVE_AUTO_STRATEGIES" not in (s._auto_last_action or ""),
      s._auto_last_action)
s = run("MOMENTUM", live=False)
check("PAPER is not affected by the LIVE allowlist", "QT_LIVE_AUTO_STRATEGIES" not in (s._auto_last_action or ""),
      s._auto_last_action)
settings.live_auto_strategies = "IGNITON"
s = run("IGNITION")
check("typo: LIVE IGNITION blocked too", not calls, s._auto_last_action)
settings.live_auto_strategies = "IGNITION"

# --- late entry: an enforced skip never consumes the episode; LIVE log-only still buys
settings.late_entry_mode = "enforce"
settings.late_entry_live = True
s = run("IGNITION", late=True)
check("LIVE late entry (enforce) skips the buy", not calls and "late entry" in (s._auto_last_action or ""),
      s._auto_last_action)
check("late-entry skip does not consume the episode", s._auto_last_key is None, str(s._auto_last_key))
s = run("IGNITION", late=True, live=False)
check("PAPER late-entry skip does not consume the episode", s._auto_last_key is None, str(s._auto_last_key))
settings.late_entry_live = False
s = run("IGNITION", late=True)
check("QT_LATE_ENTRY_LIVE=false: LIVE late entry is log-only (buy reached)", len(calls) == 1,
      s._auto_last_action)
settings.late_entry_mode = "off"

# --- first-15-minute block (pullback engine on, as in LIVE defaults)
settings.auto_trade_pullback_engine = True
settings.auto_trade_live_pullback_engine = True
settings.auto_trade_no_entry_open_minutes = 15.0
settings.auto_trade_open_block_instruments = "SENSEX,CRUDEOIL"
s = run("IGNITION", now=ist(9, 5))
check("CRUDEOIL 09:05 (MCX open 09:00) blocked", not calls and "first 15" in (s._auto_last_action or ""),
      s._auto_last_action)
s = run("IGNITION", now=ist(9, 15))
check("CRUDEOIL 09:15 not blocked by the opening window", "first 15" not in (s._auto_last_action or ""),
      s._auto_last_action)
s = run("IGNITION", inst="NIFTY", now=ist(9, 20))
check("NIFTY 09:20 not in list: not blocked", "first 15" not in (s._auto_last_action or ""), s._auto_last_action)
s = run("IGNITION", inst="SENSEX", now=ist(9, 20))
check("SENSEX 09:20 blocked", not calls and "first 15" in (s._auto_last_action or ""), s._auto_last_action)
s = run("IGNITION", inst="SENSEX", now=ist(9, 30))
check("SENSEX 09:30 free", "first 15" not in (s._auto_last_action or ""), s._auto_last_action)
settings.auto_trade_open_block_instruments = ""
s = run("IGNITION", now=ist(9, 5))
check("empty list: engine path unchanged (no opening block)", "first 15" not in (s._auto_last_action or ""),
      s._auto_last_action)

# --- Option Lab summary SQL: no bare % (psycopg rejected '%l' -> HTTP 500 -> 'Failed to fetch')
src = open("app/engine/lab_books.py").read()
i = src.index("def summary(")
body = src[i:src.index("rows = []", i)]
check("lab summary SQL has no bare % placeholder", not re.search(r"%(?![%sbt])", body.replace("%%", "")),
      re.findall(r"%.", body)[:5])

print("ALL PASS" if not FAIL else f"{len(FAIL)} FAIL: {FAIL}")
raise SystemExit(1 if FAIL else 0)
