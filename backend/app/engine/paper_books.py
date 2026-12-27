"""Parallel PAPER comparison books.

Every book sees the same gated BUY signals as the main engine (TRENDING +
PULLBACK, confidence floor, fresh feed, two-sided quote, spread and structural
risk caps) but keeps its own capital, lot sizing, staged exits, day profit lock
and ledger (``jr_book_trades`` / ``jr_book_days``). It never calls the broker,
the provider order path or the main engine's position; it is a ledger only.

Fills: entry at the ask, exit at the bid (premium only when the feed has no
book, i.e. the simulated provider). Top-of-book size is recorded per entry
(``depth_note``) but never used to invent a fill: Angel's quantity units differ
by segment, so lots are not cut from it.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from app.analysis import option_costs
from app.config import settings
from app.engine.account_risk import (
    combined_lock, day_lock_level, entry_loss_budget, ist_minutes, lots_for_budget,
    reset_carry,
    session_reset_due,
)
from app.market.instruments import get_spec
from app.journal.store import iso, session_date, stable_id
from app.models import Signal
from app.research.db import Database

_log = logging.getLogger(__name__)

_DDL = [
    """CREATE TABLE IF NOT EXISTS jr_book_trades (
        trade_id TEXT PRIMARY KEY, book TEXT NOT NULL, capital DOUBLE PRECISION,
        sizing TEXT, instrument TEXT NOT NULL, option_symbol TEXT, lot_size INTEGER,
        lots INTEGER, capital_used DOUBLE PRECISION, risk_rupees DOUBLE PRECISION,
        entry_ts DOUBLE PRECISION NOT NULL, entry_ts_iso TEXT, entry_price DOUBLE PRECISION,
        initial_stop DOUBLE PRECISION, stop DOUBLE PRECISION, target1 DOUBLE PRECISION,
        target2 DOUBLE PRECISION, target3 DOUBLE PRECISION, peak DOUBLE PRECISION,
        floor DOUBLE PRECISION, mark DOUBLE PRECISION, setup TEXT, regime TEXT,
        confidence DOUBLE PRECISION, depth_note TEXT, status TEXT NOT NULL,
        exit_ts DOUBLE PRECISION, exit_ts_iso TEXT, exit_price DOUBLE PRECISION,
        exit_reason TEXT, gross_pnl DOUBLE PRECISION, costs DOUBLE PRECISION,
        net_pnl DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS ix_jr_book_trades_book ON jr_book_trades (book, status)",
    """CREATE TABLE IF NOT EXISTS jr_book_days (
        book TEXT NOT NULL, day TEXT NOT NULL, peak_equity DOUBLE PRECISION,
        locked INTEGER, lock_ts DOUBLE PRECISION, lock_level DOUBLE PRECISION,
        PRIMARY KEY (book, day))""",
]

_DAY_COLS = [("pause_until", "DOUBLE PRECISION"), ("resumes", "INTEGER"),
             ("lock_floor", "DOUBLE PRECISION"), ("lock_base", "DOUBLE PRECISION"),
             ("lock_carry", "DOUBLE PRECISION"), ("reset_done", "INTEGER")]

_TRADE_COLS = [("side", "TEXT"), ("leg", "TEXT"), ("margin", "DOUBLE PRECISION")]

_POS_COLS = ("stop", "peak", "floor", "mark")

# v3.5.35 research books: SELL = write the opposite option of the BUY signal (a bullish
# CE signal sells the PE, which falls when the move comes); STRADDLE = buy the CE and
# the PE at the signal's strike, each leg on its own stop, so the losing side is cut and
# the moving side rides the normal locks. Both are 1 lot, ledger-only.
ALT_MODES = ("SELL", "STRADDLE")


def _hhmm(raw: str) -> int | None:
    try:
        h, m = (int(x) for x in str(raw).split(":"))
    except ValueError:
        return None
    return h * 60 + m


def squareoff_min(instrument: str) -> int | None:
    """IST minute after which a book takes no new entry and flattens: the main
    engine's square-off time on MCX, five minutes before the NSE/BSE close."""
    exch = (get_spec(instrument).exchange or "").upper()
    close = _hhmm(settings.session_window_ist(exch)[1])
    cut = None if close is None else close - 5
    if exch == "MCX":
        sq = _hhmm(settings.auto_squareoff_ist)
        if sq is not None:
            cut = sq if cut is None else min(cut, sq)
    return cut


@dataclass
class Pos:
    trade_id: str
    instrument: str
    option: str
    lot_size: int
    lots: int
    entry: float
    stop: float
    t1: float | None
    t2: float | None
    t3: float | None
    entry_ts: float
    peak: float
    floor: float | None = None
    mark: float | None = None
    armed: bool = False
    # SHORT legs are managed in a mirrored price space (x' = 2*entry - x), so a falling
    # premium looks like a rising one to manage(); _real() converts back for storage.
    side: str = "LONG"
    leg: str = ""
    margin: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.instrument}#{self.leg}" if self.leg else self.instrument

    @property
    def qty(self) -> int:
        return self.lot_size * self.lots

    def unrealized(self) -> float:
        return ((self.mark if self.mark is not None else self.entry) - self.entry) * self.qty


@dataclass
class Book:
    id: str
    capital: float
    sizing: str  # FULL | RISK
    positions: dict[str, Pos] = field(default_factory=dict)
    last_key: dict[str, str] = field(default_factory=dict)
    day: str = ""
    day_realized: float = 0.0
    day_peak: float = 0.0
    locked: bool = False
    pause_until: float = 0.0
    resumes: int = 0
    floor: float | None = None
    base: float = 0.0
    carry: float | None = None
    reset_done: bool = False

    def lock_level(self) -> float | None:
        return combined_lock(self.day_peak, self.base, self.floor, self.carry)

    def deployed(self) -> float:
        return sum(p.margin if p.side == "SHORT" else p.entry * p.qty
                   for p in self.positions.values())

    def equity(self) -> float:
        return self.day_realized + sum(p.unrealized() for p in self.positions.values())


def parse_books(specs: list[str]) -> list[Book]:
    out: list[Book] = []
    for raw in specs:
        cap_s, _, mode = str(raw).partition(":")
        cap = float(cap_s)
        mode = (mode or "FULL").strip().upper()
        if mode not in ("FULL", "RISK") + ALT_MODES or cap <= 0:
            raise ValueError(f"bad paper book spec {raw!r}")
        lakh = cap / 100000.0
        out.append(Book(f"{lakh:g}L-{mode}", cap, mode))
    return out


def size_lots(book: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
    """(lots, risk ₹). FULL: every lot free capital buys. RISK: lots whose
    entry->stop loss fits paper_books_risk_pct of the book, capped by capital."""
    if entry <= 0 or lot_size <= 0:
        return 0, 0.0
    affordable = int(max(0.0, book.capital - book.deployed()) // (entry * lot_size))
    lots = affordable
    if book.sizing == "RISK":
        per_lot = (entry - stop) * lot_size
        if per_lot <= 0:
            return 0, 0.0
        budget = book.capital * settings.paper_books_risk_pct / 100.0
        lots = min(affordable, max(1, int(budget // per_lot)) if affordable else 0)
    return lots, round(max(0.0, (entry - stop)) * lot_size * lots, 2)


def manage(pos: Pos, mark: float, capital: float) -> str | None:
    """Staged exit of one book position at ``mark`` (the bid). Mirrors the main
    engine: hard stop / PRE-T1 peak trail (break-even once armed) / T1 lock /
    T1->T2, T2->T3 trails / post-T3 runner. Floors never step down. The rupee
    arm scales with book capital (₹10k on ₹5L -> ₹30k on ₹15L)."""
    pos.mark = mark
    pos.peak = max(pos.peak, mark)
    e, pk, t1, t2, t3 = pos.entry, pos.peak, pos.t1, pos.t2, pos.t3
    floor = None
    if t3 is not None and mark >= t3:
        floor = max(t3, pk * (1.0 - settings.tier_t3_runner_trail_pct / 100.0))
    elif t2 is not None and mark >= t2:
        floor = max(t2, pk - (pk - (t1 or t2)) * settings.tier_t2_giveback_pct / 100.0)
    elif t1 is not None and mark >= t1:
        floor = t1
        if pos.floor is not None:
            floor = max(t1, pk - (pk - t1) * settings.tier_t1_giveback_pct / 100.0)
    if floor is not None and (pos.floor is None or floor > pos.floor):
        pos.floor = floor
    if pos.floor is not None:
        if mark < pos.floor - 1e-9 or (floor is None and mark <= pos.floor + 1e-9):
            if t3 is not None and pos.floor >= t3:
                return "T3 RUNNER TRAIL"
            if t2 is not None and pos.floor >= t2:
                return "T2 TRAIL"
            return "T1 LOCK"
        return None
    if settings.auto_trade_pre_t1_trail and pos.lots >= max(1, settings.auto_trade_pre_t1_trail_min_lots):
        arm_rs = settings.auto_trade_pre_t1_trail_arm_rupees * capital / max(1.0, settings.paper_capital)
        armed = (
            (t1 is not None and t1 > e
             and pk >= e + (t1 - e) * settings.auto_trade_pre_t1_trail_arm_pct / 100.0)
            or pk >= e * (1.0 + settings.auto_trade_pre_t1_trail_arm_profit_pct / 100.0)
            or (arm_rs > 0 and (pk - e) * pos.qty >= arm_rs)
        )
        if armed:
            pos.armed = True
            if settings.auto_trade_breakeven_after_arm and pos.stop < e:
                pos.stop = e
            gb = max((pk - e) * settings.auto_trade_pre_t1_trail_giveback_pct / 100.0,
                     pk * settings.auto_trade_pre_t1_trail_min_giveback_pct / 100.0)
            trail = pk - gb
            if trail > pos.stop:
                pos.stop = trail
    if mark <= pos.stop:
        return "PRE-T1 PEAK TRAIL" if pos.armed else "STOP LOSS"
    return None


def entry_block(instrument: str, entry: float, bid: float, ask: float,
                stop: float | None, now: float) -> str | None:
    """Spread and structural-risk checks of the pullback engine; None = ok."""
    if bid > 0 and ask >= bid:
        spread = (ask - bid) / ((ask + bid) / 2.0) * 100.0
        if spread > settings.auto_trade_max_spread_pct:
            return f"spread {spread:.1f}%"
    if entry <= 0 or stop is None or stop >= entry:
        return "invalid stop"
    risk_pct = (entry - stop) / entry * 100.0
    metals = {m.upper() for m in settings.auto_trade_metal_roots}
    if instrument.upper() in metals and settings.auto_trade_metal_risk_caps:
        caps = settings.auto_trade_metal_risk_caps
        cap = float(caps[int(now // 60) % len(caps)])
    else:
        cap = float(settings.auto_trade_max_structural_risk_pct)
    if cap > 0 and risk_pct > cap:
        return f"structural risk {risk_pct:.1f}% > {cap:g}%"
    return None


class PaperBooks:
    # strategy (S-*), Syed (Y-*), Option Lab (L-*), research (R-*), EMA (E-*), NIFTY Lab (N-*), Regime Lab (M-*)
    # and Strategy Lab (X-*) books have their own boards
    scope_sql = "substr(book, 1, 2) NOT IN ('S-', 'Y-', 'L-', 'R-', 'E-', 'N-', 'M-', 'X-')"

    def __init__(self, db: Database | None = None, specs: list[str] | None = None) -> None:
        self.db = db or Database()
        for ddl in _DDL:
            self.db.execute(ddl)
        for col, typ in _DAY_COLS:
            try:
                if self.db.is_postgres:
                    self.db.execute(f"ALTER TABLE jr_book_days ADD COLUMN IF NOT EXISTS {col} {typ}")
                else:
                    self.db.execute(f"ALTER TABLE jr_book_days ADD COLUMN {col} {typ}")
            except Exception:  # sqlite: column already exists
                pass
        for col, typ in _TRADE_COLS:
            try:
                if self.db.is_postgres:
                    self.db.execute(f"ALTER TABLE jr_book_trades ADD COLUMN IF NOT EXISTS {col} {typ}")
                else:
                    self.db.execute(f"ALTER TABLE jr_book_trades ADD COLUMN {col} {typ}")
            except Exception:  # sqlite: column already exists
                pass
        self.books = parse_books(specs if specs is not None else settings.paper_books)
        self._lock = threading.Lock()
        self.last_skip: dict[str, str] = {}
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        by_id = {b.id: b for b in self.books}
        for r in self.db.query("SELECT * FROM jr_book_trades WHERE status = 'OPEN'"):
            b = by_id.get(r["book"])
            if b is None:
                continue
            side = str(r.get("side") or "LONG").upper()
            e = float(r["entry_price"])
            m = (lambda v: v) if side != "SHORT" else (lambda v: None if v is None else 2 * e - float(v))
            p = Pos(
                r["trade_id"], r["instrument"], r["option_symbol"], int(r["lot_size"]),
                int(r["lots"]), e, m(float(r["stop"])),
                m(r["target1"]), m(r["target2"]), m(r["target3"]), float(r["entry_ts"]),
                m(float(r["peak"] or e)), m(r["floor"]), m(r["mark"]),
                side=side, leg=str(r.get("leg") or ""), margin=float(r.get("margin") or 0.0))
            p.armed = p.stop >= e
            b.positions[p.key] = p
        self._roll(time.time(), force=True)

    def _roll(self, now: float, force: bool = False) -> None:
        day = session_date(now)
        for b in self.books:
            if b.day == day and not force:
                continue
            b.day = day
            row = self.db.query_one(
                "SELECT * FROM jr_book_days WHERE book = ? AND day = ?",
                (b.id, day))
            row = dict(row) if row else {}
            b.day_peak = float(row.get("peak_equity") or 0.0)
            b.locked = bool(row.get("locked"))
            b.pause_until = float(row.get("pause_until") or 0.0)
            b.resumes = int(row.get("resumes") or 0)
            b.floor = float(row["lock_floor"]) if row.get("lock_floor") is not None else None
            b.base = float(row.get("lock_base") or 0.0)
            b.carry = float(row["lock_carry"]) if row.get("lock_carry") is not None else None
            b.reset_done = bool(row.get("reset_done"))
            b.day_realized = 0.0
            for r in self.db.query(
                    "SELECT net_pnl, exit_ts FROM jr_book_trades WHERE book = ? AND status = 'CLOSED'",
                    (b.id,)):
                if r["exit_ts"] is not None and session_date(float(r["exit_ts"])) == day:
                    b.day_realized += float(r["net_pnl"] or 0.0)

    def _save_day(self, b: Book, now: float) -> None:
        self.db.execute(
            "INSERT INTO jr_book_days (book, day, peak_equity, locked, lock_ts, lock_level, "
            "pause_until, resumes, lock_floor, lock_base, lock_carry, reset_done) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (book, day) DO UPDATE SET "
            "peak_equity = excluded.peak_equity, locked = excluded.locked, "
            "lock_ts = excluded.lock_ts, lock_level = excluded.lock_level, "
            "pause_until = excluded.pause_until, resumes = excluded.resumes, "
            "lock_floor = excluded.lock_floor, lock_base = excluded.lock_base, "
            "lock_carry = excluded.lock_carry, reset_done = excluded.reset_done",
            (b.id, b.day, b.day_peak, int(b.locked), now if b.locked else None,
             b.lock_level(), b.pause_until, b.resumes, b.floor, b.base, b.carry,
             int(b.reset_done)))

    @staticmethod
    def _real(p: Pos, v: float | None) -> float | None:
        """Mirrored (manage) price <-> real premium; identity for LONG."""
        return v if v is None or p.side != "SHORT" else 2 * p.entry - v

    def _close(self, b: Book, p: Pos, price: float, reason: str, now: float) -> None:
        """``price`` is the REAL premium (bid for a long, ask to buy a short back)."""
        if p.side == "SHORT":
            gross = (p.entry - price) * p.qty
            costs = option_costs.charges(price, p.entry, p.qty, p.instrument).total
        else:
            gross = (price - p.entry) * p.qty
            costs = option_costs.charges(p.entry, price, p.qty, p.instrument).total
        net = gross - costs
        self.db.execute(
            "UPDATE jr_book_trades SET status = 'CLOSED', exit_ts = ?, exit_ts_iso = ?, "
            "exit_price = ?, exit_reason = ?, gross_pnl = ?, costs = ?, net_pnl = ?, "
            "stop = ?, peak = ?, floor = ?, mark = ? WHERE trade_id = ?",
            (now, iso(now), price, reason, round(gross, 2), round(costs, 2), round(net, 2),
             self._real(p, p.stop), self._real(p, p.peak), self._real(p, p.floor), price,
             p.trade_id))
        b.positions.pop(p.key, None)
        b.day_realized += net
        _log.info("BOOK %s EXIT %s @ %.2f · %s · net ₹%.0f", b.id, p.option, price, reason, net)

    # ------------------------------------------------------------ lifecycle
    def _enabled(self) -> bool:
        return bool(settings.paper_books_enabled)

    def on_tick(self, st, decision, chain, now: float) -> None:
        if not self._enabled():
            return
        with self._lock:
            self._roll(now)
            inst = st.instrument
            quotes = {q.symbol: q for q in chain or []}
            for b in self.books:
                for p in [x for x in b.positions.values() if x.instrument == inst]:
                    q = quotes.get(p.option)
                    if q is None:
                        continue
                    if p.side == "SHORT":  # a short is closed by buying at the ask
                        real = float(q.ask or 0) if q.ask else float(q.premium or 0)
                    else:
                        real = float(q.bid or 0) if q.bid else float(q.premium or 0)
                    if real <= 0:
                        continue
                    before = tuple(getattr(p, c) for c in _POS_COLS)
                    reason = self._session_exit(p, now) or manage(p, self._real(p, real), b.capital)
                    if reason:
                        self._close(b, p, real, reason, now)
                    elif tuple(getattr(p, c) for c in _POS_COLS) != before:
                        self.db.execute(
                            "UPDATE jr_book_trades SET stop = ?, peak = ?, floor = ?, mark = ? "
                            "WHERE trade_id = ?", (self._real(p, p.stop), self._real(p, p.peak),
                                                   self._real(p, p.floor), real, p.trade_id))
            for b in self.books:
                self._profit_lock(b, now)
            self._entries(st, decision, quotes, now)

    @staticmethod
    def _past_cutoff(inst: str, now: float) -> bool:
        if settings.hours_ignored():
            return False
        cut = squareoff_min(inst)
        return cut is not None and ist_minutes(now) >= cut

    def _session_exit(self, p: Pos, now: float) -> str | None:
        """Books are intraday like the main engine: flat at the square-off
        time, and a position left open from an earlier session closes at once."""
        if settings.hours_ignored():
            return None
        if session_date(p.entry_ts) != session_date(now):
            return "SQUARE-OFF (carried)"
        return "SQUARE-OFF" if self._past_cutoff(p.instrument, now) else None

    def _profit_lock(self, b: Book, now: float) -> None:
        eq = b.equity()
        changed = False
        room = max(0.0, settings.daily_lock_resume_room)
        if not b.reset_done and session_reset_due(now, "", b.day):
            b.carry = reset_carry(b.lock_level(), eq)
            b.base, b.day_peak = eq, eq
            b.locked, b.pause_until, b.resumes, b.floor = False, 0.0, 0, None
            b.reset_done = True
            changed = True
        if eq > b.day_peak:
            b.day_peak = eq
            changed = True
        if b.floor is not None and not b.locked and eq - room > b.floor + 1e-6:
            b.floor = eq - room
            changed = True
        lvl = b.lock_level()
        if b.locked and b.pause_until > 0 and now >= b.pause_until:
            b.locked, b.pause_until = False, 0.0
            b.resumes += 1
            b.floor = eq - room
            changed = True
            _log.warning("BOOK %s PROFIT_LOCK: pause over — resumes under floor ₹%.0f",
                         b.id, b.floor)
        elif not b.locked and lvl is not None and eq < lvl - 1e-6:
            b.locked = True
            changed = True
            pause = settings.daily_lock_pause_sec
            b.pause_until = (now + pause if pause > 0
                             and b.resumes < max(0, settings.daily_lock_max_resumes) else 0.0)
            _log.warning("BOOK %s PROFIT_LOCK: equity ₹%.0f under lock ₹%.0f (peak ₹%.0f)",
                         b.id, eq, lvl, b.day_peak)
            if settings.profit_lock_flatten:
                for p in list(b.positions.values()):
                    self._close(b, p, self._real(p, p.mark if p.mark is not None else p.entry),
                                "PROFIT LOCK", now)
        if changed:
            self._save_day(b, now)

    def _skip(self, inst: str, why: str) -> None:
        self.last_skip[inst] = why

    def _entries(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument
        opt = d.recommended_option
        if d.signal != Signal.BUY or not opt:
            for b in self.books:
                b.last_key.pop(inst, None)
            return
        if settings.auto_trade_strategy_gate:
            trig = (d.entry_trigger or "").upper()
            regime = (getattr(st, "_last_market_status", "") or "").upper()
            if trig not in {t.upper() for t in settings.auto_trade_allowed_triggers}:
                return self._skip(inst, f"trigger {trig or '-'}")
            if regime not in {r.upper() for r in settings.auto_trade_allowed_regimes}:
                return self._skip(inst, f"regime {regime or '-'}")
        if d.confidence < settings.auto_trade_min_confidence:
            return self._skip(inst, f"confidence {d.confidence:.0f}")
        if not st._feed_ready():
            return self._skip(inst, "feed not ready")
        if self._past_cutoff(inst, now):
            return self._skip(inst, "past square-off time")
        q = quotes.get(opt)
        if q is None:
            return self._skip(inst, "no quote")
        bid, ask = float(q.bid or 0), float(q.ask or 0)
        simulated = str(settings.data_provider).lower() == "simulated"
        if not simulated and (bid <= 0 or ask < bid):
            return self._skip(inst, "no two-sided quote")
        entry = ask if ask > 0 else float(q.premium or 0)
        why = entry_block(inst, entry, bid, ask, d.stop_loss, now)
        if why:
            return self._skip(inst, why)
        stop = float(d.stop_loss)
        risk_frac = (entry - stop) / entry
        pts = float(settings.auto_trade_stop_points.get(inst) or 0.0)
        if 0 < pts < entry:  # the per-instrument point stop the engine applies after fill
            stop = entry - pts
        key = f"{opt}|{d.option_type.value if d.option_type else ''}"
        lot_size = int(get_spec(inst).lot_size or 0)
        for b in self.books:
            if (b.locked or any(x.instrument == inst for x in b.positions.values())
                    or b.last_key.get(inst) == key):
                continue
            b.last_key[inst] = key
            if b.sizing in ALT_MODES:
                self._alt_entry(b, st, d, q, quotes, entry, risk_frac, pts, lot_size, now)
                continue
            lots, risk = size_lots(b, entry, stop, lot_size)
            if lots < 1:
                self._skip(inst, f"{b.id}: capital")
                continue
            room = entry_loss_budget(b.day_peak, b.equity(), lock=b.lock_level())
            if room is not None:
                fit = lots_for_budget(room, entry, stop, lot_size)
                if fit < 1:
                    self._skip(inst, f"{b.id}: 1 lot risks more than the lock room ₹{room:,.0f}")
                    continue
                if fit < lots:
                    lots = fit
                    risk = round(max(0.0, entry - stop) * lot_size * lots, 2)
            depth = (f"needs {lots * lot_size}, top ask shows {q.ask_size}"
                     if q.ask_size else "top ask size n/a")
            tid = stable_id("book", b.id, inst, opt, int(now))
            self.db.execute(
                "INSERT INTO jr_book_trades (trade_id, book, capital, sizing, instrument, "
                "option_symbol, lot_size, lots, capital_used, risk_rupees, entry_ts, "
                "entry_ts_iso, entry_price, initial_stop, stop, target1, target2, target3, "
                "peak, floor, mark, setup, regime, confidence, depth_note, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT (trade_id) DO NOTHING",
                (tid, b.id, b.capital, b.sizing, inst, opt, lot_size, lots,
                 round(entry * lot_size * lots, 2), risk, now, iso(now), entry, stop, stop,
                 d.target1, d.target2, d.target3, entry, None, entry, d.entry_trigger,
                 getattr(st, "_last_market_status", None), d.confidence, depth, "OPEN"))
            b.positions[inst] = Pos(tid, inst, opt, lot_size, lots, entry, stop,
                                    d.target1, d.target2, d.target3, now, entry, mark=entry)
            _log.info("BOOK %s BUY %s x%d @ %.2f (stop %.2f, risk ₹%.0f)",
                      b.id, opt, lots, entry, stop, risk)

    def _open(self, b: Book, st, d, p: Pos, real: dict, risk: float, depth: str,
              now: float) -> None:
        self.db.execute(
            "INSERT INTO jr_book_trades (trade_id, book, capital, sizing, instrument, "
            "option_symbol, lot_size, lots, capital_used, risk_rupees, entry_ts, "
            "entry_ts_iso, entry_price, initial_stop, stop, target1, target2, target3, "
            "peak, floor, mark, setup, regime, confidence, depth_note, status, side, leg, margin) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (trade_id) DO NOTHING",
            (p.trade_id, b.id, b.capital, b.sizing, p.instrument, p.option, p.lot_size, p.lots,
             round(p.margin if p.side == "SHORT" else p.entry * p.qty, 2), risk, now, iso(now),
             p.entry, real["stop"], real["stop"], real["t1"], real["t2"], real["t3"],
             p.entry, None, p.entry, d.entry_trigger, getattr(st, "_last_market_status", None),
             d.confidence, depth, "OPEN", p.side, p.leg or None, p.margin))
        b.positions[p.key] = p
        _log.info("BOOK %s %s %s x%d @ %.2f (stop %.2f, risk ₹%.0f)", b.id,
                  "SELL" if p.side == "SHORT" else "BUY", p.option, p.lots, p.entry,
                  real["stop"], risk)

    def _alt_entry(self, b: Book, st, d, q, quotes: dict, sig_entry: float, risk_frac: float,
                   pts: float, lot_size: int, now: float) -> None:
        """SELL / STRADDLE research entry on the same gated BUY signal; 1 lot."""
        inst = st.instrument
        other_type = "PE" if q.option_type.value == "CE" else "CE"
        o = next((x for x in quotes.values() if x.strike == q.strike
                  and x.option_type.value == other_type), None)
        if o is None:
            return self._skip(inst, f"{b.id}: no {other_type} at strike {q.strike:g}")
        simulated = str(settings.data_provider).lower() == "simulated"
        gains = [None if t is None else (float(t) - sig_entry) / sig_entry
                 for t in (d.target1, d.target2, d.target3)]
        tid = lambda sym: stable_id("book", b.id, inst, sym, int(now))  # noqa: E731
        if b.sizing == "SELL":
            bid, ask = float(o.bid or 0), float(o.ask or 0)
            if not simulated and (bid <= 0 or ask < bid):
                return self._skip(inst, f"{b.id}: no two-sided quote on {o.symbol}")
            e = bid if bid > 0 else float(o.premium or 0)
            if e <= 0:
                return self._skip(inst, f"{b.id}: no premium on {o.symbol}")
            margin = float(q.strike) * lot_size * settings.paper_sell_margin_pct / 100.0
            if b.capital - b.deployed() < margin:
                return self._skip(inst, f"{b.id}: margin")
            stop_real = e + pts if pts > 0 else e * (1.0 + risk_frac)
            tg_real = [None if g is None or g >= 0.95 else e * (1.0 - g) for g in gains]
            p = Pos(tid(o.symbol), inst, o.symbol, lot_size, 1, e, 2 * e - stop_real,
                    *[None if t is None else 2 * e - t for t in tg_real], now, e, mark=e,
                    side="SHORT", margin=round(margin, 2))
            self._open(b, st, d, p, {"stop": stop_real, "t1": tg_real[0], "t2": tg_real[1],
                                     "t3": tg_real[2]},
                       round((stop_real - e) * lot_size, 2), f"margin est ₹{margin:,.0f}", now)
            return
        legs = []
        for x in (q, o):
            bid, ask = float(x.bid or 0), float(x.ask or 0)
            if not simulated and (bid <= 0 or ask < bid):
                return self._skip(inst, f"{b.id}: no two-sided quote on {x.symbol}")
            e = ask if ask > 0 else float(x.premium or 0)
            if e <= 0:
                return self._skip(inst, f"{b.id}: no premium on {x.symbol}")
            legs.append((x, e))
        if b.capital - b.deployed() < sum(e for _, e in legs) * lot_size:
            return self._skip(inst, f"{b.id}: capital")
        for x, e in legs:
            stop = max(0.05, e - pts) if 0 < pts < e else e * (1.0 - risk_frac)
            tg = [None if g is None else e * (1.0 + g) for g in gains]
            p = Pos(tid(x.symbol), inst, x.symbol, lot_size, 1, e, stop, *tg, now, e, mark=e,
                    leg=x.option_type.value)
            self._open(b, st, d, p, {"stop": stop, "t1": tg[0], "t2": tg[1], "t3": tg[2]},
                       round((e - stop) * lot_size, 2), "straddle leg", now)

    # ------------------------------------------------------------ read API
    def summary(self) -> dict:
        with self._lock:
            self._roll(time.time())
            out = []
            for b in self.books:
                rows = self.db.query(
                    "SELECT net_pnl, costs, exit_ts, depth_note, lot_size, lots FROM jr_book_trades "
                    "WHERE book = ? AND status = 'CLOSED' ORDER BY exit_ts", (b.id,))
                nets = [float(r["net_pnl"] or 0.0) for r in rows]
                wins = [n for n in nets if n > 0]
                losses = [n for n in nets if n <= 0]
                cum = peak = dd = 0.0
                for n in nets:
                    cum += n
                    peak = max(peak, cum)
                    dd = max(dd, peak - cum)
                out.append({
                    "book": b.id, "capital": b.capital, "sizing": b.sizing,
                    "trades": len(nets), "wins": len(wins),
                    "win_rate": round(len(wins) / len(nets) * 100, 1) if nets else None,
                    "net_pnl": round(sum(nets), 2),
                    "costs": round(sum(float(r["costs"] or 0) for r in rows), 2),
                    "profit_factor": (round(sum(wins) / -sum(losses), 2)
                                      if losses and sum(losses) < 0 else None),
                    "max_drawdown": round(dd, 2),
                    "worst_trade": round(min(nets), 2) if nets else None,
                    "best_trade": round(max(nets), 2) if nets else None,
                    "return_pct": round(sum(nets) / b.capital * 100, 2),
                    "today_realized": round(b.day_realized, 2),
                    "today_equity": round(b.equity(), 2),
                    "day_peak": round(b.day_peak, 2),
                    "lock_level": b.lock_level(),
                    "pause_sec_left": max(0, int(b.pause_until - time.time())) if b.locked else 0,
                    "locked": b.locked,
                    "deployed": round(b.deployed(), 2),
                    "open": [{"instrument": p.instrument, "option": p.option, "lots": p.lots,
                              "side": p.side, "entry": p.entry,
                              "mark": self._real(p, p.mark), "stop": self._real(p, p.stop),
                              "floor": self._real(p, p.floor),
                              "unrealized": round(p.unrealized(), 2)}
                             for p in b.positions.values()],
                })
            return {"enabled": settings.paper_books_enabled,
                    "risk_pct": settings.paper_books_risk_pct,
                    "lock_keep_pct": settings.daily_lock_keep_pct,
                    "profit_target": settings.daily_profit_target,
                    "books": out, "last_skip": dict(self.last_skip)}

    def trades(self, book: str | None = None, status: str | None = None,
               page: int = 1, page_size: int = 50, since: float | None = None,
               until: float | None = None) -> dict:
        where, args = [self.scope_sql], []
        if since is not None:
            where.append("entry_ts >= ?")
            args.append(float(since))
        if until is not None:
            where.append("entry_ts < ?")
            args.append(float(until))
        if book:
            where.append("book = ?")
            args.append(book)
        if status:
            where.append("status = ?")
            args.append(status.upper())
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.db.query_one(f"SELECT COUNT(*) AS n FROM jr_book_trades{w}", tuple(args))
        if page_size <= 0:  # export: every matching row, oldest first
            rows = self.db.query(f"SELECT * FROM jr_book_trades{w} ORDER BY entry_ts ASC", tuple(args))
            return {"total": len(rows), "page": 1, "rows": rows}
        rows = self.db.query(
            f"SELECT * FROM jr_book_trades{w} ORDER BY entry_ts DESC LIMIT ? OFFSET ?",
            tuple(args) + (page_size, (page - 1) * page_size))
        return {"total": int(total["n"]) if total else 0, "page": page, "rows": rows}


_books: PaperBooks | None = None
_init_lock = threading.Lock()


def books() -> PaperBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = PaperBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    """Never lets a book error reach the trading loop."""
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("paper books tick failed")
