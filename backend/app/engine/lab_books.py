"""PAPER Option Buying Lab: one isolated ₹2.5L virtual book per catalogue strategy and
instrument (book ids ``L-<INSTRUMENT>-<STRATEGY_ID>``), forward-paper on the live feed.

* Inventory: ``lab_catalogue.csv`` — all 220 catalogue strategies on every instrument
  they apply to (405 rows). Rows with a book id get a book (265); only ACTIVE PAPER rows
  with a v1 detector (``lab_rules.DETECTORS``) can trade. WAITING FOR APPROVAL / DATA and
  BLOCKED books stay visible and idle; DUPLICATE rows point to the row they share.
* Signals: completed 1-min (and 3-min) underlying bars of the session only.
* Entry (policy v1): nearest listed strike to the underlying reference price; option
  quote time >= the signal bar close and <= 5 s old; underlying <= 5 s old; bid > 0,
  ask >= bid, spread <= 5% of mid; buy at the ask; retried up to 90 s, else SKIPPED.
* Levels: option ATR(14) from actual option premium bars only (broker option candles,
  else 1-min bars built from live premium quotes); stop 2x ATR clamped to 6-12% of the
  entry (min 0.5), targets 3/5/8x ATR. No ATR -> SKIPPED (no underlying proxy).
* Size: lots = floor(1% of current book equity / stop risk per lot), capped by the
  book's own available cash; 0 -> SKIPPED.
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
from collections import deque
from pathlib import Path

import numpy as np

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
}
_SQ = {k: _hhmm(v) for k, v in POLICY["squareoff_ist"].items()}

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
    """CREATE TABLE IF NOT EXISTS lab_day_levels (
        instrument TEXT NOT NULL, day TEXT NOT NULL, open DOUBLE PRECISION, high DOUBLE PRECISION,
        low DOUBLE PRECISION, close DOUBLE PRECISION, bars INTEGER, feed_gap_min INTEGER,
        PRIMARY KEY (instrument, day))""",
]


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

    def update(self, sym: str, prem: float, now: float) -> None:
        if not sym or not prem or prem <= 0:
            return
        m = int(now // 60)
        c = self.cur.get(sym)
        if c is None or c[0] != m:
            if c is not None:
                self.done.setdefault(sym, deque(maxlen=self.keep)).append(tuple(c))
            self.cur[sym] = [m, prem, prem, prem, prem]
        else:
            c[2], c[3], c[4] = max(c[2], prem), min(c[3], prem), prem

    def atr(self, sym: str, n: int, now: float) -> float | None:
        bars = list(self.done.get(sym) or [])[-(n + 1):]
        if len(bars) < n + 1 or bars[-1][0] != int(now // 60) - 1:
            return None
        if any(bars[i][0] - bars[i - 1][0] != 1 for i in range(1, len(bars))):
            return None   # a minute without a quote: not a complete premium series
        tr = [max(b[2] - b[3], abs(b[2] - a[4]), abs(b[3] - a[4])) for a, b in zip(bars, bars[1:])]
        v = sum(tr) / n
        return v if v > 0 else None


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
        self._seen: set[str] = set()
        self._once: set[tuple] = set()
        self._prem = PremiumBars()
        self._mae: dict[str, float] = {}
        self._hist: dict[tuple, list] = {}
        self._gap: dict[tuple, int] = {}
        self._load()
        for r in self.db.query("SELECT book, COALESCE(SUM(net_pnl), 0) AS n FROM jr_book_trades "
                               f"WHERE {self.scope_sql} AND status = 'CLOSED' GROUP BY book"):
            self.realized[r["book"]] = float(r["n"] or 0.0)
        for r in self.db.query("SELECT x.trade_id, x.mae, t.entry_price FROM lab_trade_context x "
                               "JOIN jr_book_trades t ON t.trade_id = x.trade_id "
                               "WHERE t.status = 'OPEN' AND x.mae IS NOT NULL"):
            self._mae[r["trade_id"]] = float(r["entry_price"]) + float(r["mae"])   # stored vs entry

    def _enabled(self) -> bool:
        return bool(settings.lab_books_enabled)

    def _risk_pct(self) -> float:
        return float(POLICY["risk_pct"])

    def active(self, bid: str) -> bool:
        r = self.meta.get(bid) or {}
        return r.get("lab_status") == "ACTIVE PAPER" and r.get("strategy_id") in R.DETECTORS

    @staticmethod
    def _past_cutoff(inst: str, now: float) -> bool:
        if settings.hours_ignored():
            return False
        cut = _SQ.get(str(get_spec(inst).exchange or "").upper())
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
            for q in chain or []:
                self._prem.update(q.symbol, float(q.premium or 0), now)
            for bid in self._inst_books[inst]:
                b = self._by_id[bid]
                for p in list(b.positions.values()):
                    q = quotes.get(p.option)
                    bid_px = float(getattr(q, "bid", 0) or 0) if q is not None else 0.0
                    if bid_px <= 0:
                        continue   # exits only at a real bid
                    self._mae[p.trade_id] = min(self._mae.get(p.trade_id, p.entry), bid_px)
                    before = tuple(getattr(p, c) for c in _POS_COLS)
                    reason = self._session_exit(p, now) or manage(p, bid_px, b.capital)
                    if reason:
                        self._close(b, p, bid_px, reason, now)
                        self.db.execute(
                            "UPDATE lab_trade_context SET mfe = ?, mae = ?, exit_bid = ?, holding_sec = ? "
                            "WHERE trade_id = ?", (round(p.peak - p.entry, 2),
                                                   round(self._mae.pop(p.trade_id, bid_px) - p.entry, 2),
                                                   bid_px, round(now - p.entry_ts, 1), p.trade_id))
                    elif tuple(getattr(p, c) for c in _POS_COLS) != before:
                        self.db.execute("UPDATE jr_book_trades SET stop = ?, peak = ?, floor = ?, mark = ? "
                                        "WHERE trade_id = ?", (p.stop, p.peak, p.floor, bid_px, p.trade_id))
                        self.db.execute("UPDATE lab_trade_context SET mae = ? WHERE trade_id = ?",
                                        (round(self._mae[p.trade_id] - p.entry, 2), p.trade_id))
            self._entries(st, decision, quotes, now)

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
        by_day: dict[str, list] = {}
        for x in hist:
            if o <= R.ist_min(float(x.time)) < c:
                by_day.setdefault(session_date(float(x.time)), []).append(x)
        for d in sorted(k for k in by_day if k < day):
            cs = by_day[d]
            # a completed session: bars from the first and the last 30 minutes are present
            if R.ist_min(float(cs[0].time)) <= o + 30 and R.ist_min(float(cs[-1].time)) >= c - 31:
                out.append((d, R.Bars.of(cs)))
        self._hist = {k: v for k, v in self._hist.items() if k[0] != inst}
        self._hist[key] = out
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
            cs = st.provider.futures_candles_live(600) or []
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
                    self._prev_days(st, inst, day, o, c), R.Bars.of(insess))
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
            "gap_pct, minutes_from_open, policy, features) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (signal_id) DO NOTHING",
            (sig, now, iso(now), session_date(bar), bid, sid, inst, side, bar, action, why, m.get("trend"),
             m.get("adx"), m.get("vol_state"), m.get("vol_trend"), m.get("atr_1m"), m.get("tod_bucket"),
             m.get("engine_regime"), m.get("gap_pct"), m.get("minutes_from_open"), POLICY["version"],
             json.dumps(m, default=float)))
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
        spot = float(getattr(d, "spot_price", 0) or 0)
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
        per_lot = (ap - stop) * lot
        if lot <= 0 or per_lot <= 0:
            self._final(st, item, "SKIPPED", "no lot size", now, q, stop, t1)
            return None
        lots = int((budget + 1e-6) // per_lot)
        if lots < 1:
            self._final(st, item, "SKIPPED", f"1 lot risks ₹{per_lot:.0f} > 1% of equity ₹{budget:.0f}",
                        now, q, stop, t1)
            return None
        lots = min(lots, int(max(0.0, self.available(b)) // (ap * lot)))
        if lots < 1:
            self._final(st, item, "SKIPPED", "1 lot exceeds the book's available cash", now, q, stop, t1)
            return None
        p = Pos(tid, inst, q.symbol, lot, lots, ap, stop, t1, t2, t3, now, ap, mark=ap)

        class _D:
            entry_trigger = f"{sid} {side}"
            confidence = None
        risk = round(per_lot * lots, 2)
        self._open(b, st, _D, p, {"stop": stop, "t1": t1, "t2": t2, "t3": t3}, risk,
                   f"{sid} {side} · ask {ap:g} bid {bp:g} · ATR {atr:.2f} ({src}) · {POLICY['version']}", now)
        self.db.execute(
            "INSERT INTO lab_trade_context (trade_id, signal_id, book, strategy_id, instrument, side, "
            "option_symbol, strike, spot_ref, underlying_age_sec, quote_age_sec, bid, ask, spread_pct, "
            "option_atr, atr_source, iv, delta, oi, risk_rupees, equity_at_entry, mfe, mae, policy) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (trade_id) DO NOTHING",
            (tid, sig, bid, sid, inst, side, q.symbol, float(q.strike), spot, ua, qa, bp, ap,
             round(spread, 2), round(atr, 4), src, getattr(q, "iv", None), getattr(q, "delta", None),
             getattr(q, "oi", None), risk, round(eq, 2), 0.0, 0.0, POLICY["version"]))
        self._final(st, item, "TAKEN", f"{lots} lot(s) @ ask {ap:g}", now, q, stop, t1)
        return None

    def _option_atr(self, st, sym: str, now: float) -> tuple[float | None, str]:
        n = int(POLICY["option_atr_period"])
        try:
            a = st._option_atr(sym) if hasattr(st, "_option_atr") else None
        except Exception:
            a = None
        if a:
            return float(a), "option 1m candles"
        a = self._prem.atr(sym, n, now)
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
    def summary(self) -> dict:
        stats = {r["book"]: r for r in self.db.query(
            "SELECT book, COUNT(*) AS n, SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS w, "
            "COALESCE(SUM(net_pnl), 0) AS net, COALESCE(SUM(costs), 0) AS costs, "
            "COALESCE(SUM(CASE WHEN net_pnl > 0 THEN net_pnl ELSE 0 END), 0) AS gw, "
            "COALESCE(SUM(CASE WHEN net_pnl <= 0 THEN net_pnl ELSE 0 END), 0) AS gl "
            f"FROM jr_book_trades WHERE {self.scope_sql} AND status = 'CLOSED' GROUP BY book")}
        sigs = {r["book"]: r for r in self.db.query(
            "SELECT book, COUNT(*) AS n, SUM(CASE WHEN action = 'TAKEN' THEN 1 ELSE 0 END) AS tk "
            f"FROM jr_book_signals WHERE {self.scope_sql} GROUP BY book")}
        dd: dict[str, float] = {}
        cum: dict[str, list] = {}
        for r in self.db.query(f"SELECT book, net_pnl FROM jr_book_trades WHERE {self.scope_sql} "
                               "AND status = 'CLOSED' ORDER BY exit_ts"):
            c = cum.setdefault(r["book"], [0.0, 0.0])
            c[0] += float(r["net_pnl"] or 0)
            c[1] = max(c[1], c[0])
            dd[r["book"]] = max(dd.get(r["book"], 0.0), c[1] - c[0])
        rows = []
        with self._lock:
            for b in self.books:
                m, s, g = self.meta[b.id], stats.get(b.id) or {}, sigs.get(b.id) or {}
                n, net = int(s.get("n") or 0), float(s.get("net") or 0)
                gl = float(s.get("gl") or 0)
                pf = round(float(s.get("gw") or 0) / -gl, 2) if gl < 0 else None
                rows.append({
                    "book": b.id, "strategy_id": m["strategy_id"], "strategy": m["strategy"],
                    "instrument": m["instrument"], "status": m["lab_status"],
                    "can_trade": self.active(b.id), "reason": m.get("reason_or_stage"),
                    "capital": b.capital, "balance": round(self.balance(b), 2),
                    "available": round(self.available(b), 2), "used_margin": round(b.deployed(), 2),
                    "realized_pnl": round(self.realized.get(b.id, 0.0), 2),
                    "unrealized_pnl": round(sum(p.unrealized() for p in b.positions.values()), 2),
                    "trades": n, "wins": int(s.get("w") or 0),
                    "win_rate": round(int(s.get("w") or 0) / n * 100, 1) if n else None,
                    "net_pnl": round(net, 2), "costs": round(float(s.get("costs") or 0), 2),
                    "profit_factor": pf, "expectancy": round(net / n, 2) if n else None,
                    "max_drawdown": round(dd.get(b.id, 0.0), 2),
                    "signals": int(g.get("n") or 0), "taken": int(g.get("tk") or 0),
                    "evidence": evidence(n, net, pf),
                    "open": [{"instrument": p.instrument, "option": p.option, "lots": p.lots,
                              "entry": p.entry, "mark": p.mark, "stop": p.stop, "floor": p.floor,
                              "unrealized": round(p.unrealized(), 2)} for p in b.positions.values()],
                })
        counts: dict[str, int] = {}
        for r in self.catalogue:
            counts[r["lab_status"]] = counts.get(r["lab_status"], 0) + 1
        return {"enabled": self._enabled(), "policy": POLICY, "rules_version": R.RULES_VERSION,
                "rule_params": R.P, "min_evidence_trades": MIN_EVIDENCE,
                "total_capital": sum(b.capital for b in self.books), "books": rows,
                "catalogue_counts": counts, "catalogue_rows": len(self.catalogue),
                "strategies": len({r["strategy_id"] for r in self.catalogue}),
                "shared": [{"key": r["key"], "strategy_id": r["strategy_id"], "strategy": r["strategy"],
                            "instrument": r["instrument"], "points_to": r["reason_or_stage"]}
                           for r in self.catalogue if not r.get("book_id")]}

    def analytics(self, by: str = "strategy") -> dict:
        dims = {"strategy": None, "instrument": "instrument", "trend": "trend", "vol_state": "vol_state",
                "vol_trend": "vol_trend", "tod_bucket": "tod_bucket", "engine_regime": "engine_regime"}
        if by not in dims:
            raise ValueError(f"by must be one of {sorted(dims)}")
        rows = self.db.query(
            "SELECT t.book, t.instrument, t.net_pnl, x.strategy_id, c.trend, c.vol_state, c.vol_trend, "
            "c.tod_bucket, c.engine_regime FROM jr_book_trades t "
            "JOIN lab_trade_context x ON x.trade_id = t.trade_id "
            "LEFT JOIN lab_signal_context c ON c.signal_id = x.signal_id "
            "WHERE substr(t.book, 1, 2) = 'L-' AND t.status = 'CLOSED'")
        g: dict[tuple, list] = {}
        for r in rows:
            k = (r["strategy_id"], r["instrument"]) if by == "strategy" else (r.get(dims[by]) or "UNAVAILABLE",)
            g.setdefault(k, []).append(float(r["net_pnl"] or 0))
        out = []
        for k, nets in g.items():
            w = [x for x in nets if x > 0]
            lo = -sum(x for x in nets if x <= 0)
            pf = round(sum(w) / lo, 2) if lo > 0 else None
            out.append({"key": list(k), "trades": len(nets), "wins": len(w),
                        "win_rate": round(len(w) / len(nets) * 100, 1), "net_pnl": round(sum(nets), 2),
                        "expectancy": round(sum(nets) / len(nets), 2), "profit_factor": pf,
                        "evidence": evidence(len(nets), sum(nets), pf)})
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
