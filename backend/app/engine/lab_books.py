"""PAPER Option Buying Lab: one isolated ₹2.5L virtual book per catalogue strategy and
instrument (book ids ``L-<INSTRUMENT>-<STRATEGY_ID>``), forward-paper on the live feed.

* Inventory: ``lab_catalogue.csv`` — all 220 catalogue strategies on every instrument
  they apply to (405 rows). Rows with a book id get a book (265); every buildable row on
  NIFTY/SENSEX/CRUDEOIL with an implemented detector (``lab_rules.DETECTORS``) can trade,
  running Devin-chosen (C) details as experimental v1 defaults. WAITING FOR DATA and
  DETECTOR NOT IMPLEMENTED books stay visible and idle; DUPLICATE rows point to the row
  they share.
* Signals: completed 1-min (and 3-min) underlying bars of the session only.
* Entry (policy v1): nearest listed strike to the underlying reference price; option
  quote time >= the signal bar close and <= 5 s old; underlying <= 5 s old; bid > 0,
  ask >= bid, spread <= 5% of mid; buy at the ask; retried up to 90 s, else SKIPPED.
* Levels: option ATR(14) from actual option premium bars only (broker option candles,
  else 1-min bars built from live premium quotes); stop 2x ATR clamped to 6-12% of the
  entry (min 0.5), targets 3/5/8x ATR. No ATR -> SKIPPED (no underlying proxy).
* Size: the most lots whose stop loss plus round-trip charges is <= 1% of current book
  equity and whose cost plus charges fits the book's available cash; 0 -> SKIPPED.
* Exits: at the bid only, with the existing Paper Books trail (``paper_books.manage``);
  square-off 15:15 IST NSE/BSE, 23:15 IST CRUDEOIL. No day profit lock.

Ledger only (jr_book_trades / jr_book_signals / jr_book_daily with L- ids, plus
lab_* tables). No broker, no order path, no LIVE state. Off unless QT_LAB_BOOKS_ENABLED.
"""
from __future__ import annotations

import csv
import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from app.analysis import option_costs
from app.config import settings
from app.engine import lab_rules as R
from app.engine.paper_books import _POS_COLS, Book, PaperBooks, Pos, _hhmm, manage
from app.engine.strategy_books import _SB_DDL, StrategyBooks
from app.engine.syed_books import bars3
from app.journal.store import iso, session_date, stable_id
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

PREFIX = "L-"
CATALOGUE = Path(__file__).with_name("lab_catalogue.csv")
INSTRUMENTS = ("NIFTY", "SENSEX", "CRUDEOIL")
MIN_EVIDENCE = 30
POLICY = {
    "version": "lab-v1",
    "strike": "nearest listed strike to the underlying reference price",
    "max_option_quote_age_sec": 5.0, "max_underlying_age_sec": 5.0, "max_spread_pct": 5.0,
    "buy": "ask", "sell": "bid", "retry_sec": 90, "risk_pct": 1.0,
    "stop_atr_mult": 2.0, "stop_min_pct": 6.0, "stop_max_pct": 12.0, "stop_min_points": 0.5,
    "target_atr_mults": [3.0, 5.0, 8.0], "option_atr_period": 14,
    "squareoff_ist": {"NSE": "15:15", "BSE": "15:15", "MCX": "23:15"},
    "trail": "paper_books.manage (existing Paper Books staged trail)",
    "day_profit_lock": False,
    "risk_includes_round_trip_charges": True,
    "option_atr_bars": "1-min OHLC of the option's live premium, only from quotes <= 5 s old",
    "option_atr_max_span_min": 30,
    "partial_exits": False,
}
# Policy details chosen by Devin (C); the Lab trades nothing until each is approved via
# QT_LAB_APPROVED_PARAMS, exactly like the strategy-level items in lab_rules.PROVENANCE.
POLICY_PROVENANCE = [
    ("opt_atr_bars", "option ATR(14) from 1-min OHLC of observed live premiums (quotes <= 5 s old), "
     "persisted in lab_premium_bars and reused after a restart for the same contract only", "C"),
    ("opt_atr_span", "the last 15 premium bars must lie within 30 minutes of the same session and the "
     "latest bar must be the previous minute; missing minutes are not filled", "C"),
    ("once_open_position", "one open position per book; a new signal meanwhile is SKIPPED", "C"),
]


def experimental_policy() -> list[str]:
    return [n for n, _v, src in POLICY_PROVENANCE if src == "C"]


LAB_INSTRUMENTS = {"NIFTY", "SENSEX", "CRUDEOIL"}
BUILDABLE = {"ACTIVE PAPER", "WAITING FOR APPROVAL"}
NOT_IMPLEMENTED = {
    "F130": "needs a gamma ranking across expiries/strikes 'near expiry'; the chain carries only the nearest expiry's ATM window",
    **{k: "strike offset of a parent signal; the catalogue names no parent strategy"
       for k in ("F127", "F128", "CR42", "CR43")},
    **{k: "two-leg long-premium structure; the v1 engine holds one leg per book"
       for k in ("S1", "S2", "S3", "S6", "S7", "S12")},
    **{k: "WAITING FOR DATA: needs a scheduled-event calendar feed (none available)"
       for k in ("S8", "S9", "CR22", "CR35", "CR37", "F132")},
    "E107": "catalogue defines it as an exit/context rule, not an entry",
    "E120": "catalogue defines it as a framework (walk-forward parameter choice), not a signal",
    "F153": "catalogue defines it as an exit method, not an entry",
    "E125": "needs other instruments' bars in the same context; BANKNIFTY is excluded from the Lab",
}
_SQ = {k: _hhmm(v) for k, v in POLICY["squareoff_ist"].items()}
_OX = ("iv", "delta", "oi", "volume", "bid", "ask", "bid_size", "ask_size")


def _f(v) -> float:
    try:
        return float(v) if v is not None else float("nan")
    except (TypeError, ValueError):
        return float("nan")

LAB_DDL = [
    """CREATE TABLE IF NOT EXISTS lab_signal_context (
        signal_id TEXT PRIMARY KEY, ts DOUBLE PRECISION, ts_iso TEXT, day TEXT, book TEXT NOT NULL,
        strategy_id TEXT, instrument TEXT, side TEXT, bar_ts DOUBLE PRECISION, action TEXT, reason TEXT,
        trend TEXT, adx DOUBLE PRECISION, vol_state TEXT, vol_trend TEXT, atr_1m DOUBLE PRECISION,
        tod_bucket TEXT, engine_regime TEXT, gap_pct DOUBLE PRECISION, minutes_from_open INTEGER,
        policy TEXT, features TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_lab_signal_context_book ON lab_signal_context (book, day)",
    """CREATE TABLE IF NOT EXISTS lab_trade_context (
        trade_id TEXT PRIMARY KEY, signal_id TEXT, book TEXT NOT NULL, strategy_id TEXT,
        instrument TEXT, side TEXT, option_symbol TEXT, strike DOUBLE PRECISION,
        spot_ref DOUBLE PRECISION, underlying_age_sec DOUBLE PRECISION, quote_age_sec DOUBLE PRECISION,
        bid DOUBLE PRECISION, ask DOUBLE PRECISION, spread_pct DOUBLE PRECISION,
        option_atr DOUBLE PRECISION, atr_source TEXT, iv DOUBLE PRECISION, delta DOUBLE PRECISION,
        oi DOUBLE PRECISION, risk_rupees DOUBLE PRECISION, equity_at_entry DOUBLE PRECISION,
        mfe DOUBLE PRECISION, mae DOUBLE PRECISION, exit_bid DOUBLE PRECISION,
        holding_sec DOUBLE PRECISION, policy TEXT)""",
    """CREATE TABLE IF NOT EXISTS lab_premium_bars (
        symbol TEXT NOT NULL, minute BIGINT NOT NULL, day TEXT, open DOUBLE PRECISION,
        high DOUBLE PRECISION, low DOUBLE PRECISION, close DOUBLE PRECISION, ticks INTEGER,
        PRIMARY KEY (symbol, minute))""",
    """CREATE TABLE IF NOT EXISTS lab_day_levels (
        instrument TEXT NOT NULL, day TEXT NOT NULL, open DOUBLE PRECISION, high DOUBLE PRECISION,
        low DOUBLE PRECISION, close DOUBLE PRECISION, bars INTEGER, feed_gap_min INTEGER,
        PRIMARY KEY (instrument, day))""",
]


# columns added after the first release of these tables (safe, idempotent)
_LAB_COLS = {"lab_trade_context": [("expiry", "TEXT"), ("exit_ask", "DOUBLE PRECISION"),
                                   ("entry_slip_pts", "DOUBLE PRECISION"), ("exit_slip_pts", "DOUBLE PRECISION"),
                                   ("charges_planned", "DOUBLE PRECISION"),
                                   ("loss_beyond_plan", "DOUBLE PRECISION"), ("lots", "INTEGER"),
                                   ("lot_size", "INTEGER"), ("capital_reserved", "DOUBLE PRECISION"),
                                   ("available_before", "DOUBLE PRECISION")],
             "lab_signal_context": [("rules_version", "TEXT")]}


def load_catalogue(path: Path = CATALOGUE) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def evidence(n: int, net: float, pf: float | None) -> str:
    if n < MIN_EVIDENCE:
        return "INSUFFICIENT EVIDENCE"
    if net > 0 and pf is not None and pf > 1.1:
        return "POSITIVE"
    if net < 0:
        return "LOSS-MAKING"
    return "NEUTRAL"


def levels(entry: float, atr: float) -> tuple[float, float, float, float] | None:
    """(stop, T1, T2, T3) premiums under policy v1; None when the stop can't sit below entry."""
    if entry <= 0 or atr <= 0:
        return None
    d = POLICY["stop_atr_mult"] * atr
    d = min(d, entry * POLICY["stop_max_pct"] / 100.0)
    d = max(d, entry * POLICY["stop_min_pct"] / 100.0, POLICY["stop_min_points"])
    if d >= entry:
        return None
    t = [entry + k * atr for k in POLICY["target_atr_mults"]]
    return round(entry - d, 2), round(t[0], 2), round(t[1], 2), round(t[2], 2)


class PremiumBars:
    """1-min OHLC of each option's live premium, built from the quotes the Lab sees."""

    def __init__(self, keep: int = 40) -> None:
        self.cur: dict[str, list] = {}
        self.done: dict[str, deque] = {}
        self.keep = keep

    def update(self, sym: str, prem: float, now: float) -> tuple | None:
        """Adds one observed premium; returns (minute, o, h, l, c, ticks) of a bar just finished."""
        if not sym or not prem or prem <= 0:
            return None
        m = int(now // 60)
        c = self.cur.get(sym)
        if c is None or c[0] != m:
            done = None
            if c is not None and c[0] < m:
                done = tuple(c)
                self._push(sym, done)
            self.cur[sym] = [m, prem, prem, prem, prem, 1]
            return done
        c[2], c[3], c[4], c[5] = max(c[2], prem), min(c[3], prem), prem, c[5] + 1
        return None

    def _push(self, sym: str, bar: tuple) -> None:
        dq = self.done.setdefault(sym, deque(maxlen=self.keep))
        if not dq or dq[-1][0] < bar[0]:
            dq.append(bar)

    def finish(self, now: float) -> list[tuple]:
        """Closes bars whose minute has ended even if no later quote arrived."""
        m = int(now // 60)
        out = []
        for sym, c in list(self.cur.items()):
            if c[0] < m:
                self._push(sym, tuple(c))
                out.append((sym, tuple(c)))
                del self.cur[sym]
        return out

    def atr(self, sym: str, n: int, now: float, span_min: int = 30) -> float | None:
        """ATR(n) of the contract's last n+1 observed bars: the latest must be the previous
        minute, all within ``span_min`` minutes and one IST session; gaps are not filled."""
        bars = list(self.done.get(sym) or [])[-(n + 1):]
        m = int(now // 60)
        if len(bars) < n + 1 or bars[-1][0] != m - 1 or m - 1 - bars[0][0] > span_min:
            return None
        if session_date(bars[0][0] * 60) != session_date(bars[-1][0] * 60):
            return None
        tr = [max(b[2] - b[3], abs(b[2] - a[4]), abs(b[3] - a[4])) for a, b in zip(bars, bars[1:])]
        v = sum(tr) / n
        return v if v > 0 else None


def size_lots(entry: float, stop: float, lot: int, budget: float, available: float,
              inst: str | None = None) -> tuple[int, float, float]:
    """(lots, risk ₹, charges ₹): the most lots whose loss at the stop PLUS round-trip charges
    stays within ``budget`` and whose premium plus charges fits ``available``. Never rounds up."""
    pts = entry - stop
    if lot <= 0 or pts <= 0 or entry <= 0:
        return 0, 0.0, 0.0
    lots = int(max(0.0, budget) // (pts * lot))
    while lots > 0:
        chg = option_costs.charges(entry, stop, lots * lot, inst).total
        risk = pts * lots * lot + chg
        if risk <= budget + 1e-6 and entry * lots * lot + chg <= available + 1e-6:
            return lots, round(risk, 2), round(chg, 2)
        lots -= 1
    return 0, 0.0, 0.0


def session_window(exchange: str) -> tuple[int, int]:
    w = settings.session_window_ist(exchange)
    o, c = _hhmm(w[0]), _hhmm(w[1])
    if o is None or c is None:
        o, c = (540, 1430) if exchange == "MCX" else (555, 930)
    return o, c


class LabBooks(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'L-'"

    def __init__(self, db=None, catalogue: list[dict] | None = None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + LAB_DDL:
            self.db.execute(ddl)
        for tbl, cols in _LAB_COLS.items():
            for col, typ in cols:
                try:
                    if self.db.is_postgres:
                        self.db.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {typ}")
                    else:
                        self.db.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {typ}")
                except Exception:  # sqlite: column already exists
                    pass
        self.catalogue = catalogue if catalogue is not None else load_catalogue()
        self.meta = {r["book_id"]: r for r in self.catalogue if r.get("book_id")}
        cap = float(settings.lab_books_capital)
        self.books = [Book(bid, cap, "RISK") for bid in self.meta]
        self._by_id = {b.id: b for b in self.books}
        self._inst_books: dict[str, list[str]] = {}
        for bid, r in self.meta.items():
            self._inst_books.setdefault(r["instrument"].upper(), []).append(bid)
        self.realized: dict[str, float] = {}
        self._bar: dict[str, int] = {}
        self._retry: dict[str, list] = {}
        self._pin: dict[tuple, str] = {}   # (book, bar, side) -> contract an option-series signal tested
        self._seen: set[str] = set()
        self._once: set[tuple] = set()
        self._prem = PremiumBars()
        self._prem_seen: dict[str, float] = {}
        self._ox: dict[str, dict[int, tuple]] = {}      # symbol -> minute -> last fresh fields
        self._oimax: dict[tuple, list] = {}              # (inst, day) -> [(minute, CE k, PE k)]
        self._mae: dict[str, float] = {}
        self._hist: dict[tuple, list] = {}
        self._prev_missing: dict[str, bool] = {}
        self._gap: dict[tuple, int] = {}
        self._load()
        for r in self.db.query("SELECT book, COALESCE(SUM(net_pnl), 0) AS n FROM jr_book_trades "
                               f"WHERE {self.scope_sql} AND status = 'CLOSED' GROUP BY book"):
            self.realized[r["book"]] = float(r["n"] or 0.0)
        since = int(time.time() // 60) - 120
        for r in self.db.query("SELECT * FROM lab_premium_bars WHERE minute >= ? ORDER BY minute", (since,)):
            self._prem._push(r["symbol"], (int(r["minute"]), float(r["open"]), float(r["high"]),
                                           float(r["low"]), float(r["close"]), int(r["ticks"] or 0)))
        for r in self.db.query("SELECT x.trade_id, x.mae, t.entry_price FROM lab_trade_context x "
                               "JOIN jr_book_trades t ON t.trade_id = x.trade_id "
                               "WHERE t.status = 'OPEN' AND x.mae IS NOT NULL"):
            self._mae[r["trade_id"]] = float(r["entry_price"]) + float(r["mae"])   # stored vs entry

    def _enabled(self) -> bool:
        return bool(settings.lab_books_enabled)

    def _risk_pct(self) -> float:
        return float(POLICY["risk_pct"])

    def active(self, bid: str) -> bool:
        """PAPER execution needs only a buildable catalogue row on an allowed instrument and
        an implemented detector. Devin-chosen (C) details run as experimental v1 defaults;
        they stay labelled C and are never shown as user-approved."""
        r = self.meta.get(bid) or {}
        return (not R.OVERRIDE_ERROR and r.get("lab_status") in BUILDABLE
                and r.get("instrument") in LAB_INSTRUMENTS and r.get("strategy_id") in R.DETECTORS)

    def effective_status(self, bid: str) -> tuple[str, str]:
        r = self.meta[bid]
        sid = r["strategy_id"]
        if r["lab_status"] in ("WAITING FOR DATA", "BLOCKED"):
            return "WAITING FOR DATA", r.get("reason_or_stage") or r.get("required_data") or ""
        if R.OVERRIDE_ERROR:
            return "WAITING FOR DATA", f"invalid QT_LAB_RULE_PARAMS, Lab idle: {R.OVERRIDE_ERROR}"
        if sid not in R.DETECTORS:
            why = NOT_IMPLEMENTED.get(sid, "detector not written yet")
            if why.startswith("WAITING FOR DATA: "):
                return "WAITING FOR DATA", why[len("WAITING FOR DATA: "):]
            return "DETECTOR NOT IMPLEMENTED", why
        exp = R.experimental_params(sid) + experimental_policy()
        why = "experimental v1 C defaults: " + ", ".join(exp) if exp else "rule details are A/B only"
        return ("RUNNING" if self._enabled() else "READY (LAB OFF)"), why

    @staticmethod
    def _past_cutoff(inst: str, now: float) -> bool:
        if settings.hours_ignored():
            return False
        ex = str(get_spec(inst).exchange or "").upper()
        cut = _SQ["MCX"] if ex == "MCX" else _SQ["NSE"] if ex in ("NFO", "NSE", "BFO", "BSE") else None
        return cut is not None and R.ist_min(now) >= cut

    def _profit_lock(self, b: Book, now: float) -> None:
        return None   # not part of Lab policy v1

    def equity(self, b: Book) -> float:
        return self.balance(b) + sum(p.unrealized() for p in b.positions.values())

    # ------------------------------------------------------------------ tick
    def on_tick(self, st, decision, chain, now: float) -> None:
        if not self._enabled():
            return
        inst = st.instrument.upper()
        if inst not in self._inst_books:
            return
        with self._lock:
            self._roll(now)
            quotes = {q.symbol: q for q in chain or []}
            self._premium_bars(chain or [], now)
            for bid in self._inst_books[inst]:
                b = self._by_id[bid]
                for p in list(b.positions.values()):
                    q = quotes.get(p.option)
                    bid_px = float(getattr(q, "bid", 0) or 0) if q is not None else 0.0
                    if bid_px <= 0:
                        continue   # exits only at a real bid
                    bts = getattr(q, "book_ts", None)
                    if str(settings.data_provider).lower() != "simulated" and (
                            bts is None or now - float(bts) > POLICY["max_option_quote_age_sec"]):
                        continue   # a carried-forward (stale) book is never an exit price
                    self._mae[p.trade_id] = min(self._mae.get(p.trade_id, p.entry), bid_px)
                    before = tuple(getattr(p, c) for c in _POS_COLS)
                    reason = self._session_exit(p, now) or manage(p, bid_px, b.capital)
                    if reason:
                        self._close(b, p, bid_px, reason, now)
                        ask_px = float(getattr(q, "ask", 0) or 0) or None
                        r = self.db.query_one("SELECT net_pnl FROM jr_book_trades WHERE trade_id = ?",
                                              (p.trade_id,)) or {}
                        x = self.db.query_one("SELECT risk_rupees FROM lab_trade_context WHERE trade_id = ?",
                                              (p.trade_id,)) or {}
                        over = None
                        if r.get("net_pnl") is not None and x.get("risk_rupees") is not None:
                            over = round(max(0.0, -float(r["net_pnl"]) - float(x["risk_rupees"])), 2)
                        self.db.execute(
                            "UPDATE lab_trade_context SET mfe = ?, mae = ?, exit_bid = ?, exit_ask = ?, "
                            "exit_slip_pts = ?, holding_sec = ?, loss_beyond_plan = ? WHERE trade_id = ?",
                            (round(p.peak - p.entry, 2), round(self._mae.pop(p.trade_id, bid_px) - p.entry, 2),
                             bid_px, ask_px, None if ask_px is None else round((ask_px - bid_px) / 2.0, 4),
                             round(now - p.entry_ts, 1), over, p.trade_id))
                    elif tuple(getattr(p, c) for c in _POS_COLS) != before:
                        self.db.execute("UPDATE jr_book_trades SET stop = ?, peak = ?, floor = ?, mark = ? "
                                        "WHERE trade_id = ?", (p.stop, p.peak, p.floor, bid_px, p.trade_id))
                        self.db.execute("UPDATE lab_trade_context SET mae = ? WHERE trade_id = ?",
                                        (round(self._mae[p.trade_id] - p.entry, 2), p.trade_id))
            self._entries(st, decision, quotes, now)

    def _premium_bars(self, chain, now: float) -> None:
        """Feeds PremiumBars with fresh quotes only and persists every finished bar."""
        sim = str(settings.data_provider).lower() == "simulated"
        rows = []
        for q in chain:
            bts = getattr(q, "book_ts", None)
            if not sim and (bts is None or now - float(bts) > POLICY["max_option_quote_age_sec"]):
                continue   # a stale quote never enters an option bar
            if not sim:
                if self._prem_seen.get(q.symbol) == float(bts):
                    continue   # the same cached quote is counted once, in the bar it arrived
                self._prem_seen[q.symbol] = float(bts)
            mx = int((now if sim else float(bts)) // 60)
            cur = self._prem.cur.get(q.symbol)
            was_open = cur is not None and cur[0] == mx
            done = self._prem.update(q.symbol, float(q.premium or 0), now if sim else float(bts))
            ox = self._ox.setdefault(q.symbol, {})
            vals = tuple(_f(getattr(q, k, None)) for k in _OX)
            if mx == int(now // 60):
                ox[mx] = vals
            elif was_open:
                # read after its minute closed: IV/Greeks (current underlying) and volume/OI
                # (refreshed by the cache) may be post-close, so keep the minute's earlier
                # samples; only the book that set this bar's close is taken
                old = ox.get(mx, (float("nan"),) * len(_OX))
                ox[mx] = old[:4] + vals[4:]
            if len(ox) > 50:
                for k in sorted(ox)[:-45]:
                    del ox[k]
            if done:
                rows.append((q.symbol, done))
        rows += self._prem.finish(now)
        for sym, (m, o, h, lo, c, n) in rows:
            self.db.execute(
                "INSERT INTO lab_premium_bars (symbol, minute, day, open, high, low, close, ticks) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (symbol, minute) DO NOTHING",
                (sym, int(m), session_date(m * 60), o, h, lo, c, int(n)))

    # --------------------------------------------------------------- history
    def _prev_days(self, st, inst: str, day: str, o: int, c: int) -> list:
        key = (inst, day)
        if key in self._hist:
            return self._hist[key]
        out: list = []
        try:
            from app import storage

            hist = storage.store.candles(getattr(st.provider, "_store_key", inst), 15000)
        except Exception:
            hist = []
        sim_days: set[str] = set()
        if str(settings.data_provider).lower() != "simulated":
            try:   # candles carry no feed tag: drop any day the simulator also wrote
                with storage.store._lock:
                    rows = storage.store._db.execute(
                        "SELECT DISTINCT date(ts + 19800, 'unixepoch') FROM chain_snapshots"
                        " WHERE instrument = ? AND source = 'SIMULATOR'",
                        (getattr(st.provider, "_store_key", inst),)).fetchall()
                sim_days = {str(r[0]) for r in rows}
            except Exception:
                sim_days = set()
        by_day: dict[str, list] = {}
        seen: set[str] = set()
        for x in hist:
            if o <= R.ist_min(float(x.time)) < c:
                seen.add(session_date(float(x.time)))
                if session_date(float(x.time)) not in sim_days:
                    by_day.setdefault(session_date(float(x.time)), []).append(x)
        for d in sorted(k for k in by_day if k < day):
            cs = by_day[d]
            # a completed session: bars from the first and the last 30 minutes are present
            if R.ist_min(float(cs[0].time)) <= o + 30 and R.ist_min(float(cs[-1].time)) >= c - 31:
                out.append((d, R.Bars.of(cs)))
        last = max((k for k in seen if k < day), default=None)
        # the latest session was simulated or incomplete: no older day stands in as "previous day"
        self._prev_missing[inst] = bool(last) and (not out or out[-1][0] != last)
        self._hist = {k: v for k, v in self._hist.items() if k[0] != inst}
        self._hist[key] = out
        return out

    def _opt_ctx(self, st, inst: str, day: str, bar: int, quotes: dict) -> dict | None:
        """Option series for lab_rules_opt: only built when a running book needs it."""
        from app.engine.lab_rules_opt import OptS

        books = [b for b in self._inst_books[inst] if self.active(b)]
        if not books:
            return None
        sids = {self.meta[b]["strategy_id"] for b in books}
        out: dict = {}
        if sids & {"F138", "CR48"}:
            try:
                exp = st.provider.nearest_expiry()
                out["expiry_today"] = bool(exp) and str(getattr(exp, "isoformat", lambda: exp)()) == day
            except Exception:
                out["expiry_today"] = False
        if not sids & R.OPT_NEEDED:
            return out
        m = bar // 60
        ce = {q.strike: q for q in quotes.values() if q.option_type.value == "CE" and q.strike and q.oi}
        pe = {q.strike: q for q in quotes.values() if q.option_type.value == "PE" and q.strike and q.oi}
        lst = self._oimax.setdefault((inst, day), [])
        if not lst or lst[-1][0] != m:
            lst.append((m, max(ce, key=lambda k: ce[k].oi) if ce else None,
                        max(pe, key=lambda k: pe[k].oi) if pe else None, frozenset(ce), frozenset(pe)))
            del lst[:-60]
        self._oimax = {k: v for k, v in self._oimax.items() if k[0] != inst or k[1] == day}
        out["oi_max"] = lst
        spot = float(getattr(st.provider, "_spot", 0) or 0)
        for side in ("CE", "PE"):
            qs = [q for q in quotes.values() if q.option_type.value == side and q.strike]
            if spot <= 0 or not qs:
                continue
            sym = min(qs, key=lambda x: (abs(float(x.strike) - spot), float(x.strike))).symbol
            out[side + "_sym"] = sym
            bars = list(self._prem.done.get(sym) or [])
            if not bars or bars[-1][0] != m:
                continue
            k = len(bars) - 1
            while k > 0 and bars[k - 1][0] == bars[k][0] - 1 and session_date(bars[k - 1][0] * 60) == day:
                k -= 1
            bars = bars[k:]
            ox = self._ox.get(sym, {})
            ex = [ox.get(b[0], (float("nan"),) * len(_OX)) for b in bars]
            col = lambda i: np.array([b[i] for b in bars], dtype=float)  # noqa: E731
            xc = lambda i: np.array([e[i] for e in ex], dtype=float)  # noqa: E731
            out[side] = OptS(col(0), col(1), col(2), col(3), col(4), *(xc(i) for i in range(len(_OX))))
        return out

    def _save_day(self, inst: str, day: str, cs: list) -> None:
        self.db.execute(
            "INSERT INTO lab_day_levels (instrument, day, open, high, low, close, bars, feed_gap_min) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (instrument, day) DO UPDATE SET open = excluded.open, "
            "high = excluded.high, low = excluded.low, close = excluded.close, bars = excluded.bars, "
            "feed_gap_min = excluded.feed_gap_min",
            (inst, day, cs[0].open, max(x.high for x in cs), min(x.low for x in cs), cs[-1].close,
             len(cs), self._gap.get((inst, day), 0)))

    # --------------------------------------------------------------- entries
    def _entries(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument.upper()
        self._retry_lab(st, d, quotes, now)
        bar = int(now // 60) * 60 - 60
        if self._bar.get(inst) == bar:
            return
        try:
            cs = st.provider.futures_candles_live(1500) or []   # a full MCX session is ~870 bars
        except Exception:
            return
        cs = [x for x in cs if int(x.time) + 60 <= now]
        if not cs or int(cs[-1].time) != bar:
            return
        self._bar[inst] = bar
        ex = str(get_spec(inst).exchange or "").upper()
        o, c = session_window(ex)
        day = session_date(now)
        insess = [x for x in cs if o <= R.ist_min(float(x.time)) < c]
        today = [x for x in insess if session_date(float(x.time)) == day]
        if not today or int(today[-1].time) != bar:
            return
        if not st._feed_ready():
            self._gap[(inst, day)] = self._gap.get((inst, day), 0) + 1
            self._save_day(inst, day, today)
            return
        self._save_day(inst, day, today)
        if self._past_cutoff(inst, now):
            return
        b3 = bars3(today)
        ctx = R.Ctx(inst, ex, o, R.Bars.of(today),
                    R.Bars(*(np.array([x[i] for x in b3], dtype=float) for i in range(6))),
                    bool(b3) and int(b3[-1][0]) + 180 == bar + 60,
                    self._prev_days(st, inst, day, o, c), R.Bars.of(insess),
                    prev_missing=self._prev_missing.get(inst, False))
        ctx.opt = self._opt_ctx(st, inst, day, bar, quotes)
        mkt = None
        for bid in self._inst_books[inst]:
            if not self.active(bid):
                continue
            sid = self.meta[bid]["strategy_id"]
            if sid in R.ONCE_PER_DAY and (bid, day) in self._once:
                continue
            if sid == "A2" and R.ist_min(bar) == o + R.P["drive_bars"] - 1:
                why = R.a2_skip_reason(ctx)
                if why:
                    self._once.add((bid, day))
                    self._final(st, [bid, sid, "-", bar, bar + 60, None, ""], "SKIPPED", why, now)
                    continue
            try:
                side = R.DETECTORS[sid](ctx)
            except Exception:  # noqa: BLE001
                _log.exception("lab rule %s failed", sid)
                continue
            if side not in ("CE", "PE"):
                continue
            if sid in R.ONCE_PER_DAY:
                self._once.add((bid, day))
            mkt = mkt or self._market(ctx, st, now)
            item = [bid, sid, side, bar, bar + 60, mkt, ""]
            pin = (ctx.opt or {}).get(side + "_sym") if sid in R.OPT_PINNED else None
            if pin:
                self._pin[(bid, bar, side)] = pin
            r = self._try(st, d, quotes, item, now)
            if r:
                item[6] = r
                self._retry.setdefault(inst, []).append(item)

    def _retry_lab(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument.upper()
        keep = []
        late = self._past_cutoff(inst, now)
        for item in self._retry.get(inst, []):
            if late or now > item[4] + POLICY["retry_sec"]:
                why = "past the square-off cutoff" if late else f"{item[6]} (no valid quote within 90 s)"
                self._final(st, item, "SKIPPED", why, min(now, item[4] + POLICY["retry_sec"]))
                continue
            if not st._feed_ready():
                keep.append(item)
                continue
            r = self._try(st, d, quotes, item, now)
            if r:
                item[6] = r
                keep.append(item)
        self._retry[inst] = keep

    def _sig_id(self, item) -> str:
        bid, _sid, side, bar = item[:4]
        return stable_id("lab", bid, int(bar), side)

    def _final(self, st, item, action: str, why: str, now: float, q=None, stop=None, t1=None) -> None:
        self._pin.pop((item[0], item[3], item[2]), None)
        """One journal row per signal (idempotent id), plus its market-condition record."""
        bid, sid, side, bar, _t, mkt, _r = item
        sig = self._sig_id(item)
        self._seen.add(sig)
        inst = self.meta[bid]["instrument"]
        self.db.execute(
            "INSERT INTO jr_book_signals (id, ts, ts_iso, day, book, instrument, option_symbol, setup, "
            "regime, confidence, bid, ask, stop, target1, action, reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
            (sig, now, iso(now), session_date(bar), bid, inst, getattr(q, "symbol", None), f"{sid} {side}",
             str(getattr(st, "_last_market_status", "") or ""), None,
             float(getattr(q, "bid", 0) or 0) or None, float(getattr(q, "ask", 0) or 0) or None,
             stop, t1, action, why))
        m = mkt or {}
        self.db.execute(
            "INSERT INTO lab_signal_context (signal_id, ts, ts_iso, day, book, strategy_id, instrument, side, "
            "bar_ts, action, reason, trend, adx, vol_state, vol_trend, atr_1m, tod_bucket, engine_regime, "
            "gap_pct, minutes_from_open, policy, features, rules_version) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (signal_id) DO NOTHING",
            (sig, now, iso(now), session_date(bar), bid, sid, inst, side, bar, action, why, m.get("trend"),
             m.get("adx"), m.get("vol_state"), m.get("vol_trend"), m.get("atr_1m"), m.get("tod_bucket"),
             m.get("engine_regime"), m.get("gap_pct"), m.get("minutes_from_open"), POLICY["version"],
             json.dumps(m, default=float), R.RULES_VERSION))
        self._daily(bid, session_date(bar), now)

    def _try(self, st, d, quotes: dict, item, now: float) -> str | None:
        """None when the signal is finished (taken or skipped); else the reason to retry."""
        bid, sid, side, bar, t_close, _m, _r = item
        b = self._by_id[bid]
        inst = self.meta[bid]["instrument"]
        sig = self._sig_id(item)
        tid = stable_id("labtrade", sig)
        if sig in self._seen:
            return None
        if self.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE trade_id = ?", (tid,))["n"]:
            self._seen.add(sig)   # already taken (e.g. before a restart)
            return None
        if b.positions:
            self._final(st, item, "SKIPPED", "already holding a position", now)
            return None
        sim = str(settings.data_provider).lower() == "simulated"
        # the provider's current underlying price, not the board decision's (it is
        # only rebuilt when the signal changes); freshness is checked just below
        spot = float(getattr(st.provider, "_spot", 0) or 0) or float(getattr(d, "spot_price", 0) or 0)
        if spot <= 0:
            return "no underlying reference price"
        ua = None
        try:
            ua = st._feed_health().underlying_age_sec
        except Exception:
            pass
        if not sim and (ua is None or ua > POLICY["max_underlying_age_sec"]):
            return "underlying quote older than 5 s"
        side_q = [q for q in quotes.values() if q.option_type.value == side and q.strike]
        pin = self._pin.get((item[0], item[3], side))
        if pin:   # an option-series signal buys only the contract whose series fired
            side_q = [q for q in side_q if q.symbol == pin]
            if not side_q:
                return "signal contract no longer quoted"
        if not side_q:
            return "no listed strike quoted"
        q = min(side_q, key=lambda x: (abs(float(x.strike) - spot), float(x.strike)))
        bts = getattr(q, "book_ts", None)
        qa = None if bts is None else round(now - float(bts), 2)
        if not sim:
            if bts is None:
                return "no option quote timestamp"
            if float(bts) < t_close:
                return "option quote older than the signal bar close"
            if qa > POLICY["max_option_quote_age_sec"]:
                return "option quote older than 5 s"
        bp, ap = float(q.bid or 0), float(q.ask or 0)
        if bp <= 0 or ap < bp:
            return "no valid two-sided quote"
        spread = (ap - bp) / ((ap + bp) / 2.0) * 100.0
        if spread > POLICY["max_spread_pct"]:
            return f"spread {spread:.1f}% > 5%"
        atr, src = self._option_atr(st, q.symbol, now)
        if not atr:
            self._final(st, item, "SKIPPED", "no option ATR from actual premium bars", now, q)
            return None
        lv = levels(ap, atr)
        if not lv:
            self._final(st, item, "SKIPPED", "premium too small for the policy stop", now, q)
            return None
        stop, t1, t2, t3 = lv
        lot = int(get_spec(inst).lot_size or 0)
        eq = self.equity(b)
        budget = eq * POLICY["risk_pct"] / 100.0
        avail = self.available(b)
        if lot <= 0 or ap - stop <= 0:
            self._final(st, item, "SKIPPED", "no lot size", now, q, stop, t1)
            return None
        lots, risk, chg = size_lots(ap, stop, lot, budget, avail, inst)
        if lots < 1:
            r1 = (ap - stop) * lot + option_costs.charges(ap, stop, lot, inst).total
            why = (f"1 lot risks ₹{r1:.0f} (stop + charges) > 1% of equity ₹{budget:.0f}"
                   if r1 > budget else "1 lot exceeds the book's available cash")
            self._final(st, item, "SKIPPED", why, now, q, stop, t1)
            return None
        p = Pos(tid, inst, q.symbol, lot, lots, ap, stop, t1, t2, t3, now, ap, mark=ap)

        class _D:
            entry_trigger = f"{sid} {side}"
            confidence = None
        try:
            exp = st.provider.nearest_expiry()
            exp = exp.isoformat() if hasattr(exp, "isoformat") else (str(exp) if exp else None)
        except Exception:
            exp = None
        self._open(b, st, _D, p, {"stop": stop, "t1": t1, "t2": t2, "t3": t3}, risk,
                   f"{sid} {side} · ask {ap:g} bid {bp:g} · ATR {atr:.2f} ({src}) · {POLICY['version']}", now)
        self.db.execute(
            "INSERT INTO lab_trade_context (trade_id, signal_id, book, strategy_id, instrument, side, "
            "option_symbol, strike, spot_ref, underlying_age_sec, quote_age_sec, bid, ask, spread_pct, "
            "option_atr, atr_source, iv, delta, oi, risk_rupees, equity_at_entry, mfe, mae, policy, "
            "expiry, entry_slip_pts, charges_planned, lots, lot_size, capital_reserved, available_before) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (trade_id) DO NOTHING",
            (tid, sig, bid, sid, inst, side, q.symbol, float(q.strike), spot, ua, qa, bp, ap,
             round(spread, 2), round(atr, 4), src, getattr(q, "iv", None), getattr(q, "delta", None),
             getattr(q, "oi", None), risk, round(eq, 2), 0.0, 0.0, f"{POLICY['version']}/{R.RULES_VERSION}",
             exp, round((ap - bp) / 2.0, 4), chg, lots, lot, round(ap * lots * lot, 2), round(avail, 2)))
        self._final(st, item, "TAKEN", f"{lots} lot(s) @ ask {ap:g}", now, q, stop, t1)
        return None

    def _option_atr(self, st, sym: str, now: float) -> tuple[float | None, str]:
        n = int(POLICY["option_atr_period"])
        a = None
        try:   # the option's own broker candles, with the Lab's fixed period (not vol_atr_period)
            cs = [c for c in (st.provider.option_candles(sym, limit=n + 30) or [])
                  if c.high and c.low and c.close and c.high >= c.low and int(c.time) + 60 <= now]
            if len(cs) >= n + 1:
                tr = [max(cs[i].high - cs[i].low, abs(cs[i].high - cs[i - 1].close),
                          abs(cs[i].low - cs[i - 1].close)) for i in range(len(cs) - n, len(cs))]
                a = sum(tr) / n or None
        except Exception:
            a = None
        if a:
            return float(a), "option 1m candles"
        a = self._prem.atr(sym, n, now, int(POLICY["option_atr_max_span_min"]))
        return (float(a), "live premium 1m bars") if a else (None, "")

    @staticmethod
    def _market(x: R.Ctx, st, now: float) -> dict:
        """Market-condition features at the signal, from the same completed bars."""
        from app.analysis import indicators as ind

        b = x.today
        out: dict = {"engine_regime": str(getattr(st, "_last_market_status", "") or "") or None,
                     "minutes_from_open": R.ist_min(now) - x.open_min}
        m = R.ist_min(now)
        k = x.open_min + (m - x.open_min) // 30 * 30
        out["tod_bucket"] = f"{k // 60:02d}:{k % 60:02d}"
        g = R._gap_pct(x)
        out["gap_pct"] = None if g is None else round(float(g), 3)
        if len(b) >= 50:
            e20, e50 = ind.ema_series(b.c, 20), ind.ema_series(b.c, 50)
            slope = e20[-1] - e20[-6]
            out["trend"] = "UP" if e20[-1] > e50[-1] and slope > 0 else \
                "DOWN" if e20[-1] < e50[-1] and slope < 0 else "SIDEWAYS"
            adx = ind.adx(b.h, b.l, b.c, 14)
            out["adx"] = None if adx is None else round(float(adx), 2)
        if len(b) >= 34:
            tr = ind.true_range(b.h, b.l, b.c)
            roll = np.convolve(tr, np.ones(14) / 14, mode="valid")
            if len(roll) >= 6 and np.median(roll) > 0:
                ratio = roll[-1] / np.median(roll)
                out["atr_1m"] = round(float(roll[-1]), 4)
                out["vol_state"] = "HIGH" if ratio >= 1.3 else "LOW" if ratio <= 0.7 else "NORMAL"
                out["vol_trend"] = "EXPANDING" if roll[-1] > 1.1 * roll[-6] else \
                    "CONTRACTING" if roll[-1] < 0.9 * roll[-6] else "STEADY"
        return out

    # --------------------------------------------------------------- reports
    def _closed(self) -> list[dict]:
        return self.db.query(
            "SELECT t.book, t.instrument, t.net_pnl, t.costs, t.exit_ts, t.lots, t.lot_size, x.strategy_id, x.side, "
            "x.mfe, x.mae, x.holding_sec, x.entry_slip_pts, x.exit_slip_pts, x.loss_beyond_plan, "
            "c.trend, c.vol_state, c.vol_trend, c.tod_bucket, c.engine_regime FROM jr_book_trades t "
            "LEFT JOIN lab_trade_context x ON x.trade_id = t.trade_id "
            "LEFT JOIN lab_signal_context c ON c.signal_id = x.signal_id "
            "WHERE substr(t.book, 1, 2) = 'L-' AND t.status = 'CLOSED' AND c.rules_version = ? "
            "ORDER BY t.exit_ts", (R.RULES_VERSION,))   # evidence is never pooled across rule versions

    @staticmethod
    def metrics(rows: list[dict]) -> dict:
        """Performance of closed trades (net of charges), in exit order."""
        nets = [float(r["net_pnl"] or 0) for r in rows]
        n = len(nets)
        w = [x for x in nets if x > 0]
        lo = [x for x in nets if x <= 0]
        pf = round(sum(w) / -sum(lo), 2) if lo and sum(lo) < 0 else None
        cum = peak = dd = 0.0
        streak = worst = 0
        for x in nets:
            cum += x
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
            streak = streak + 1 if x <= 0 else 0
            worst = max(worst, streak)
        avg = lambda k, f=1.0: (round(sum(float(r[k]) * f for r in rows if r.get(k) is not None)  # noqa: E731
                                      / max(1, sum(1 for r in rows if r.get(k) is not None)), 2)
                                if any(r.get(k) is not None for r in rows) else None)
        qty = lambda r: int(r.get("lots") or 0) * int(r.get("lot_size") or 0)  # noqa: E731
        slip = lambda k: (round(sum(float(r[k]) * qty(r) for r in rows if r.get(k) is not None)  # noqa: E731
                                / max(1, sum(1 for r in rows if r.get(k) is not None)), 2)
                          if any(r.get(k) is not None for r in rows) else None)
        net = sum(nets)
        return {"trades": n, "wins": len(w), "losses": len(lo),
                "win_rate": round(len(w) / n * 100, 1) if n else None,
                "net_pnl": round(net, 2), "costs": round(sum(float(r.get("costs") or 0) for r in rows), 2),
                "profit_factor": pf, "expectancy": round(net / n, 2) if n else None,
                "avg_win": round(sum(w) / len(w), 2) if w else None,
                "avg_loss": round(sum(lo) / len(lo), 2) if lo else None,
                "max_drawdown": round(dd, 2), "max_consec_losses": worst,
                "avg_mfe_pts": avg("mfe"), "avg_mae_pts": avg("mae"),
                "avg_hold_min": avg("holding_sec", 1 / 60.0),
                "avg_entry_slip_rs": slip("entry_slip_pts"), "avg_exit_slip_rs": slip("exit_slip_pts"),
                "loss_beyond_plan_rs": round(sum(float(r.get("loss_beyond_plan") or 0) for r in rows), 2),
                "evidence": evidence(n, net, pf)}

    def summary(self) -> dict:
        closed = self._closed()
        by_book: dict[str, list] = {}
        for r in closed:
            by_book.setdefault(r["book"], []).append(r)
        sigs = {r["book"]: r for r in self.db.query(
            "SELECT book, COUNT(*) AS n, SUM(CASE WHEN action = 'TAKEN' THEN 1 ELSE 0 END) AS tk, "
            "SUM(CASE WHEN action = 'SKIPPED' AND (reason LIKE '%%lot%%' OR reason LIKE '%%risk%%' "
            "OR reason LIKE '%%capital%%' OR reason LIKE '%%cash%%') THEN 1 ELSE 0 END) AS rk "
            f"FROM jr_book_signals WHERE {self.scope_sql} GROUP BY book")}
        rows = []
        with self._lock:
            for b in self.books:
                m, g = self.meta[b.id], sigs.get(b.id) or {}
                status, reason = self.effective_status(b.id)
                row = {
                    "book": b.id, "strategy_id": m["strategy_id"], "strategy": m["strategy"],
                    "instrument": m["instrument"], "status": status, "catalogue_status": m["lab_status"],
                    "has_detector": m["strategy_id"] in R.DETECTORS, "can_trade": self.active(b.id),
                    "experimental_params": R.experimental_params(m["strategy_id"]), "reason": reason,
                    "capital": b.capital, "balance": round(self.balance(b), 2),
                    "available": round(self.available(b), 2), "used_margin": round(b.deployed(), 2),
                    "realized_pnl": round(self.realized.get(b.id, 0.0), 2),
                    "unrealized_pnl": round(sum(p.unrealized() for p in b.positions.values()), 2),
                    "signals": int(g.get("n") or 0), "taken": int(g.get("tk") or 0),
                    "open": [{"instrument": p.instrument, "option": p.option, "lots": p.lots,
                              "entry": p.entry, "mark": p.mark, "stop": p.stop, "floor": p.floor,
                              "unrealized": round(p.unrealized(), 2)} for p in b.positions.values()],
                }
                bk = by_book.get(b.id, [])
                row.update(self.metrics(bk))
                if not self.active(b.id):
                    row["activity"] = ""
                elif row["trades"] >= MIN_EVIDENCE:
                    row["activity"] = "TRADE EXECUTED"
                elif int(g.get("tk") or 0) or b.positions:
                    row["activity"] = "TRADE EXECUTED · INSUFFICIENT EVIDENCE"
                elif int(g.get("rk") or 0):
                    row["activity"] = "BLOCKED BY RISK"
                else:
                    row["activity"] = "NO SIGNAL"
                for sd in ("CE", "PE"):
                    mm = self.metrics([r for r in bk if r.get("side") == sd])
                    row[f"{sd.lower()}_trades"], row[f"{sd.lower()}_net"] = mm["trades"], mm["net_pnl"]
                rows.append(row)
        counts: dict[str, int] = {}
        for r in self.catalogue:
            counts[r["lab_status"]] = counts.get(r["lab_status"], 0) + 1
        eff: dict[str, int] = {}
        for r in rows:
            eff[r["status"]] = eff.get(r["status"], 0) + 1
        return {"enabled": self._enabled(), "policy": POLICY, "rules_version": R.RULES_VERSION,
                "rule_params": R.P, "min_evidence_trades": MIN_EVIDENCE,
                "provenance": [{"name": n, "value": v, "source": src, "strategies": u, "note": note,
                                "experimental": src == "C"}
                               for n, v, src, u, note in R.PROVENANCE],
                "policy_provenance": [{"name": n, "value": v, "source": src,
                                       "experimental": src == "C"}
                                      for n, v, src in POLICY_PROVENANCE],
                "total_capital": sum(b.capital for b in self.books), "books": rows,
                "catalogue_counts": counts, "book_status_counts": eff,
                "tradable_books": sum(1 for r in rows if r["can_trade"]),
                "catalogue_rows": len(self.catalogue),
                "strategies": len({r["strategy_id"] for r in self.catalogue}),
                "shared": [{"key": r["key"], "strategy_id": r["strategy_id"], "strategy": r["strategy"],
                            "instrument": r["instrument"], "points_to": r["reason_or_stage"]}
                           for r in self.catalogue if not r.get("book_id")]}

    DIMS = ("strategy", "instrument", "side", "trend", "vol_state", "vol_trend", "tod_bucket", "engine_regime")

    def analytics(self, by: str = "strategy") -> dict:
        if by not in self.DIMS:
            raise ValueError(f"by must be one of {list(self.DIMS)}")
        g: dict[tuple, list] = {}
        for r in self._closed():
            k = (r.get("strategy_id"), r["instrument"]) if by == "strategy" else (r.get(by) or "UNAVAILABLE",)
            g.setdefault(k, []).append(r)
        out = [{"key": [str(x) for x in k], **self.metrics(v)} for k, v in g.items()]
        out.sort(key=lambda r: -r["net_pnl"])
        return {"by": by, "groups": out, "min_evidence_trades": MIN_EVIDENCE}

_books: LabBooks | None = None
_init_lock = threading.Lock()


def books() -> LabBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = LabBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.lab_books_enabled or st.instrument.upper() not in INSTRUMENTS:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("lab books tick failed")


__all__ = ["books", "on_tick", "load_catalogue", "levels", "evidence", "POLICY", "LabBooks"]
