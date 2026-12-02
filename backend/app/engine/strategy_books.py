"""PAPER strategy books: one virtual account per entry strategy.

Each book has its own capital (``strategy_books_capital``, default ₹2,50,000),
its own balance (capital + its realised P&L), used margin, open positions,
day lock and ledger rows (``jr_book_trades`` with book id ``S-<STRATEGY>``).
A book only takes signals of its own strategy, and nothing is shared between
books: one book's profit or loss never changes another book's capital.

Ledger only: no broker, provider order path, LIVE position, LIVE sizing or
LIVE risk state is touched. Off unless ``QT_STRATEGY_BOOKS_ENABLED=true``.

Fills: entry at the ask, exit at the bid, net of option charges.
"""
from __future__ import annotations

import logging
import threading
import time

from app.config import settings
from app.analysis import structure as stx
from app.engine import gapup
from app.engine.decision import vol_levels
from app.engine.paper_books import Book, PaperBooks, Pos
from app.journal.store import iso, session_date, stable_id
from app.market.instruments import get_spec
from app.models import Signal

_log = logging.getLogger(__name__)

DECISION_STRATEGIES = ["PULLBACK", "BREAKOUT_RETEST", "MOMENTUM", "IGNITION", "REVERSAL",
                       "SUPERTREND", "PATTERN"]
# Paper-only SuperTrend-flip books, by the engine's market regime at the flip.
ST_REGIME_BOOKS = {"TRENDING": "TRENDING_SUPERTREND", "BREAKOUT_MODE": "BREAKOUT_SUPERTREND"}
STRATEGIES = DECISION_STRATEGIES + ["GAPUP", "BASE_BREAKOUT", "IGNITION_CLOSE",
                                    "TRENDING_SUPERTREND", "BREAKOUT_SUPERTREND"]
PREFIX = "S-"
RETRY_SEC = 90   # how long after a signal close a stale bid/ask is retried

_SB_DDL = [
    """CREATE TABLE IF NOT EXISTS jr_book_signals (
        id TEXT PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, ts_iso TEXT, day TEXT, book TEXT NOT NULL,
        instrument TEXT, option_symbol TEXT, setup TEXT, regime TEXT, confidence DOUBLE PRECISION,
        bid DOUBLE PRECISION, ask DOUBLE PRECISION, stop DOUBLE PRECISION, target1 DOUBLE PRECISION,
        action TEXT NOT NULL, reason TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_jr_book_signals_book ON jr_book_signals (book, day)",
    """CREATE TABLE IF NOT EXISTS jr_book_daily (
        book TEXT NOT NULL, day TEXT NOT NULL, trades INTEGER, wins INTEGER, losses INTEGER,
        gross_pnl DOUBLE PRECISION, costs DOUBLE PRECISION, net_pnl DOUBLE PRECISION,
        signals INTEGER, taken INTEGER, skipped INTEGER, updated_ts DOUBLE PRECISION,
        PRIMARY KEY (book, day))""",
]


def option_atr(st, symbol: str, cs) -> tuple[float | None, str]:
    """The option's own 1-min ATR; without option candles, an estimate of half the
    underlying's 14-bar 1-min ATR (ATM delta ~0.5), labelled so it is never hidden."""
    atr = st._option_atr(symbol) if hasattr(st, "_option_atr") else None
    if atr:
        return float(atr), ""
    cs = [c for c in (cs or []) if c.high and c.low and c.close]
    if cs:  # this session only: the overnight gap is not one minute of movement
        day = session_date(float(cs[-1].time))
        cs = [c for c in cs if session_date(float(c.time)) == day]
    if len(cs) < 15:
        return None, ""
    tr = [max(cs[i].high - cs[i].low, abs(cs[i].high - cs[i - 1].close), abs(cs[i].low - cs[i - 1].close))
          for i in range(len(cs) - 14, len(cs))]
    est = 0.5 * sum(tr) / 14
    return (round(est, 4), " · ATR est 0.5x underlying") if est > 0 else (None, "")


def book_id(strategy: str) -> str:
    return PREFIX + strategy


class StrategyBooks(PaperBooks):
    scope_sql = "substr(book, 1, 2) = 'S-'"

    def __init__(self, db=None) -> None:
        super().__init__(db, specs=[])
        for ddl in _SB_DDL:
            self.db.execute(ddl)
        self._ign_bar: dict[str, int] = {}
        self._last_cs: dict[str, list] = {}
        self._retry: dict[str, list] = {}
        cap = float(settings.strategy_books_capital)
        self.books = [Book(book_id(s), cap, "RISK") for s in STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._gap_done: set[tuple[str, str]] = set()
        self._load()
        for b in self.books:
            self._refresh_realized(b)

    def _enabled(self) -> bool:
        return bool(settings.strategy_books_enabled)

    def _risk_pct(self) -> float:
        return float(settings.strategy_books_risk_pct)

    # ---------------------------------------------------------------- money
    def _refresh_realized(self, b: Book) -> None:
        r = self.db.query_one("SELECT COALESCE(SUM(net_pnl), 0) AS n FROM jr_book_trades "
                              "WHERE book = ? AND status = 'CLOSED'", (b.id,))
        self.realized[b.id] = float((r or {}).get("n") or 0.0)

    def balance(self, b: Book) -> float:
        return b.capital + self.realized.get(b.id, 0.0)

    def available(self, b: Book) -> float:
        return self.balance(b) - b.deployed()

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Lots this book alone can carry: its own available cash at the ask, and
        a stop loss within ``strategy_books_risk_pct`` of its own capital."""
        if entry <= 0 or lot_size <= 0 or stop >= entry:
            return 0, 0.0
        affordable = int(max(0.0, self.available(b)) // (entry * lot_size))
        per_lot = (entry - stop) * lot_size
        budget = b.capital * self._risk_pct() / 100.0
        lots = min(affordable, int((budget + 1e-6) // per_lot))  # tolerate float noise at the cap
        return lots, round(per_lot * lots, 2)

    def _close(self, b, p, price, reason, now) -> None:
        super()._close(b, p, price, reason, now)
        self._refresh_realized(b)
        self._daily(b.id, session_date(now), now)

    # -------------------------------------------------------------- journal
    def _journal(self, b: Book, st, inst: str, q, setup: str, action: str, reason: str,
                 now: float, stop=None, t1=None, confidence=None) -> None:
        """Every signal a book sees, taken or skipped (with the reason), in PostgreSQL."""
        sym = getattr(q, "symbol", None)
        self.db.execute(
            "INSERT INTO jr_book_signals (id, ts, ts_iso, day, book, instrument, option_symbol, setup, "
            "regime, confidence, bid, ask, stop, target1, action, reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
            (stable_id("sbsig", b.id, inst, sym, setup, action, int(now)), now, iso(now), session_date(now),
             b.id, inst, sym, setup, str(getattr(st, "_last_market_status", "") or ""), confidence,
             float(getattr(q, "bid", 0) or 0) or None, float(getattr(q, "ask", 0) or 0) or None,
             stop, t1, action, reason))
        self._daily(b.id, session_date(now), now)

    def _daily(self, book: str, day: str, now: float) -> None:
        """Daily report row per book (jr_book_daily), rebuilt from the ledger and journal."""
        t = self.db.query_one(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS w, "
            "SUM(CASE WHEN net_pnl <= 0 THEN 1 ELSE 0 END) AS l, COALESCE(SUM(gross_pnl), 0) AS g, "
            "COALESCE(SUM(costs), 0) AS c, COALESCE(SUM(net_pnl), 0) AS net FROM jr_book_trades "
            "WHERE book = ? AND status = 'CLOSED' AND substr(exit_ts_iso, 1, 10) = ?", (book, day)) or {}
        g = self.db.query_one(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN action = 'TAKEN' THEN 1 ELSE 0 END) AS tk "
            "FROM jr_book_signals WHERE book = ? AND day = ?", (book, day)) or {}
        n, tk = int(g.get("n") or 0), int(g.get("tk") or 0)
        self.db.execute(
            "INSERT INTO jr_book_daily (book, day, trades, wins, losses, gross_pnl, costs, net_pnl, "
            "signals, taken, skipped, updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (book, day) DO UPDATE SET trades = excluded.trades, wins = excluded.wins, "
            "losses = excluded.losses, gross_pnl = excluded.gross_pnl, costs = excluded.costs, "
            "net_pnl = excluded.net_pnl, signals = excluded.signals, taken = excluded.taken, "
            "skipped = excluded.skipped, updated_ts = excluded.updated_ts",
            (book, day, int(t.get("n") or 0), int(t.get("w") or 0), int(t.get("l") or 0),
             round(float(t.get("g") or 0), 2), round(float(t.get("c") or 0), 2),
             round(float(t.get("net") or 0), 2), n, tk, n - tk, now))

    def daily(self, book: str | None = None, days: int = 60) -> list[dict]:
        where, args = ("WHERE book = ?", (book,)) if book else (f"WHERE {self.scope_sql}", ())
        return self.db.query(f"SELECT * FROM jr_book_daily {where} ORDER BY day DESC, book LIMIT ?",
                             (*args, max(1, days) * len(self.books)))

    def signals(self, book: str | None = None, limit: int = 200) -> list[dict]:
        where, args = ("WHERE book = ?", (book,)) if book else (f"WHERE {self.scope_sql}", ())
        return self.db.query(f"SELECT * FROM jr_book_signals {where} ORDER BY ts DESC LIMIT ?",
                             (*args, max(1, min(limit, 2000))))

    # -------------------------------------------------------------- entries
    def _open_long(self, b: Book, st, inst: str, q, stop: float, t1, t2, t3, setup: str,
                   confidence: float | None, now: float, note: str = "") -> None:
        def skip(why: str) -> None:
            self._skip(inst, f"{b.id}: {why}")
            self._journal(b, st, inst, q, setup, "SKIPPED", why, now, stop, t1, confidence)
        if b.locked:
            return skip("book day-locked")
        if any(x.instrument == inst for x in b.positions.values()):
            return skip("already holding this instrument")
        bid, ask = float(q.bid or 0), float(q.ask or 0)
        simulated = str(settings.data_provider).lower() == "simulated"
        if not simulated and (bid <= 0 or ask < bid):
            return skip("no two-sided quote")
        entry = ask if ask > 0 else float(q.premium or 0)
        lot_size = int(get_spec(inst).lot_size or 0)
        lots, risk = self.size(b, entry, float(stop), lot_size)
        if lots < 1:
            return skip("own capital/risk allows 0 lots")
        tid = stable_id("sbook", b.id, inst, q.symbol, int(now))
        p = Pos(tid, inst, q.symbol, lot_size, lots, entry, float(stop), t1, t2, t3, now, entry,
                mark=entry)
        real = {"stop": float(stop), "t1": t1, "t2": t2, "t3": t3}

        class _D:  # what _open() records for setup / confidence
            entry_trigger = setup
        _D.confidence = confidence
        self._open(b, st, _D, p, real, risk, f"{setup} · ask {ask:g} bid {bid:g}{note}", now)
        self._journal(b, st, inst, q, setup, "TAKEN", f"{lots} lot(s) @ ask {entry:g}{note}", now,
                      float(stop), t1, confidence)

    def _entries(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument
        if self._past_cutoff(inst, now):
            self._retry_pending(st, d, quotes, now)  # past cutoff: queued signals are closed out today
            return
        self._gapup_entry(st, quotes, now)
        self._ignition_close_entry(st, d, quotes, now)
        opt = d.recommended_option
        if d.signal != Signal.BUY or not opt or d.stop_loss is None:
            for b in self.books:
                b.last_key.pop(inst, None)
            return
        if d.confidence < settings.auto_trade_min_confidence or not st._feed_ready():
            return
        q = quotes.get(opt)
        if q is None:
            return
        trigs = {str(t).upper() for t in (d.entry_triggers or [])}
        if d.entry_trigger:
            trigs.add(str(d.entry_trigger).upper())
        key = f"{opt}|{d.option_type.value if d.option_type else ''}"
        for s in DECISION_STRATEGIES:
            b = self._by_id[book_id(s)]
            if s not in trigs or b.last_key.get(inst) == key:
                continue
            b.last_key[inst] = key
            self._open_long(b, st, inst, q, float(d.stop_loss), d.target1, d.target2,
                            d.target3, s, d.confidence, now)

    def _ignition_close_entry(self, st, d, quotes: dict, now: float) -> None:
        """Paper-only per-bar books, independent of the LIVE entry flags, on the 1-min
        futures bar that just closed:

        * IGNITION_CLOSE: the backend's ignition() (engine body/volume factors).
        * TRENDING_SUPERTREND / BREAKOUT_SUPERTREND: the backend's supertrend_flip()
          (engine period/multiplier/confirm bars) while the engine's market regime is
          TRENDING / BREAKOUT_MODE.

        Bought at the next ask; stop/targets from vol_levels() on the option's own ATR."""
        inst = st.instrument
        bar = int(now // 60) * 60 - 60          # start of the bar that just closed
        self._retry_pending(st, d, quotes, now)
        if self._ign_bar.get(inst) == bar:
            return
        self._ign_bar[inst] = bar
        try:
            cs = st.provider.futures_candles_live(300) or []
        except Exception:
            return
        cs = [c for c in cs if int(c.time) + 60 <= now]
        self._last_cs[inst] = cs
        if len(cs) < 15 or int(cs[-1].time) != bar or not st._feed_ready():
            return
        import numpy as np

        from app.analysis import indicators as ind
        o, h, lo, c, v = (np.array([getattr(x, k) for x in cs], dtype=float)
                          for k in ("open", "high", "low", "close", "volume"))
        sig = stx.ignition(o, h, lo, c, v, body_factor=settings.ignition_body_factor,
                           volume_factor=settings.ignition_volume_factor)
        todo = []
        if sig in ("IGNITION_UP", "IGNITION_DOWN"):
            todo.append(("IGNITION_CLOSE", "CE" if sig == "IGNITION_UP" else "PE"))
        split = ST_REGIME_BOOKS.get(str(getattr(st, "_last_market_status", "") or "").upper())
        if split:
            flip = ind.supertrend_flip(h, lo, c, settings.supertrend_period,
                                       settings.supertrend_multiplier, settings.supertrend_confirm_bars)
            if flip in ("FLIP_UP", "FLIP_DOWN"):
                todo.append((split, "CE" if flip == "FLIP_UP" else "PE"))
        for strat, want in todo:
            if self._bar_buy(st, d, quotes, strat, want, now, bar + 60) == "stale":
                self._retry.setdefault(inst, []).append((strat, want, bar + 60))

    def _retry_pending(self, st, d, quotes: dict, now: float) -> None:
        """Signals whose option book was older than their candle close: retried on every
        tick (feed ready) until a post-close bid/ask arrives or RETRY_SEC has passed."""
        inst = st.instrument
        keep = []
        late = self._past_cutoff(inst, now)
        for strat, want, t_close in self._retry.get(inst, []):
            if late or now > t_close + RETRY_SEC:
                b = self._by_id[book_id(strat)]
                why = "past the entry cutoff" if late else "no fresh bid/ask after the signal candle close"
                self._skip(inst, f"{b.id}: {why}")
                self._journal(b, st, inst, None, strat, "SKIPPED", why, min(now, t_close + RETRY_SEC))
            elif not st._feed_ready() or self._bar_buy(st, d, quotes, strat, want, now, t_close) == "stale":
                keep.append((strat, want, t_close))
        self._retry[inst] = keep

    def _bar_buy(self, st, d, quotes: dict, strategy: str, want: str, now: float,
                 t_close: float | None = None) -> str | None:
        inst = st.instrument
        b = self._by_id[book_id(strategy)]
        rec = quotes.get(getattr(d, "recommended_option", None) or "")
        q = rec if rec is not None and rec.option_type.value == want else self._atm(quotes, want)
        if q is None:
            return
        bts = getattr(q, "book_ts", None)
        if t_close is not None and bts is not None and float(bts) < t_close:
            return "stale"   # queued; retried on the next ticks until a post-close book arrives
        entry = float(q.ask or q.premium or 0)
        spec = get_spec(inst)
        atr, note = option_atr(st, q.symbol, self._last_cs.get(inst))
        lv = vol_levels(entry, atr, spec.exchange, int(spec.lot_size or 0)) if entry > 0 and atr else None
        if not lv:
            self._skip(inst, f"{b.id}: no option ATR for levels")
            return self._journal(b, st, inst, q, strategy, "SKIPPED", "no option ATR for levels", now)
        self._open_long(b, st, inst, q, round(entry - lv[0], 2), round(entry + lv[1], 2),
                        round(entry + lv[2], 2), round(entry + lv[3], 2), strategy, None, now, note)

    @staticmethod
    def _atm(quotes: dict, want: str):
        ces = {q.strike: q for q in quotes.values() if q.option_type.value == "CE"}
        pes = {q.strike: q for q in quotes.values() if q.option_type.value == "PE"}
        both = [k for k in ces if k in pes and ces[k].premium and pes[k].premium]
        if not both:
            return None
        atm = min(both, key=lambda k: abs(float(ces[k].premium) - float(pes[k].premium)))
        return (ces if want == "CE" else pes)[atm]

    def _gapup_entry(self, st, quotes: dict, now: float) -> None:
        """GAPUP rules (engine/gapup.py) on paper: first window tick with a qualifying
        gap buys the ATM CE (gap-down: PE); one entry per instrument per day."""
        inst = st.instrument
        b = self._by_id[book_id("GAPUP")]
        day = session_date(now)
        if (inst, day) in self._gap_done:
            return
        try:
            spec = get_spec(inst)
            if not gapup.in_window(spec.exchange, now) or not st._feed_ready():
                return
            ohlc = st.provider.day_ohlc() or {}
        except Exception:
            return
        side = gapup.gap_side(gapup.gap_pct(ohlc.get("open"), ohlc.get("prev_close")))
        if side is None:
            return
        d0 = time.mktime(time.strptime(day, "%Y-%m-%d")) - time.timezone - 19800
        if self.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ? AND "
                             "instrument = ? AND entry_ts >= ?", (b.id, inst, d0))["n"]:
            self._gap_done.add((inst, day))  # already traded today (e.g. before a restart)
            return
        want = "CE" if side.upper() in ("UP", "CE", "CALL") else "PE"
        ces = {q.strike: q for q in quotes.values() if q.option_type.value == "CE"}
        pes = {q.strike: q for q in quotes.values() if q.option_type.value == "PE"}
        both = [k for k in ces if k in pes and ces[k].premium and pes[k].premium]
        if not both:
            return
        atm = min(both, key=lambda k: abs(float(ces[k].premium) - float(pes[k].premium)))
        q = (ces if want == "CE" else pes)[atm]
        self._gap_done.add((inst, day))
        lot_size = int(spec.lot_size or 0)
        entry = float(q.ask or q.premium or 0)
        if entry <= 0:
            return
        stop = gapup.stop_price(entry, lot_size)
        self._open_long(b, st, inst, q, stop, round(entry + gapup.target_points(lot_size), 2),
                        None, None, "GAPUP", None, now)

    def on_breakout(self, st, row: dict, chain, now: float) -> None:
        """BASE_BREAKOUT book from the shadow detector row. Premium stop = entry minus
        half the underlying R (ATM delta ~0.5), targets 1R / 2R / 3R."""
        if not self._enabled():
            return
        with self._lock:
            self._roll(now)
            inst = st.instrument
            q = next((x for x in chain or [] if x.symbol == row.get("option")), None)
            if q is None or self._past_cutoff(inst, now):
                return
            entry = float(q.ask or q.premium or 0)
            r = 0.5 * float(row.get("r_pts") or 0)
            if entry <= 0 or r <= 0 or r >= entry:
                return
            self._open_long(self._by_id[book_id("BASE_BREAKOUT")], st, inst, q,
                            round(entry - r, 2), round(entry + r, 2), round(entry + 2 * r, 2),
                            round(entry + 3 * r, 2), "BASE_BREAKOUT", None, now)

    # -------------------------------------------------------------- reports
    def summary(self) -> dict:
        out = super().summary()
        for row in out["books"]:
            b = self._by_id.get(row["book"])
            if b is None:
                continue
            row["strategy"] = b.id[len(PREFIX):]
            row["balance"] = round(self.balance(b), 2)
            row["used_margin"] = round(b.deployed(), 2)
            row["available"] = round(self.available(b), 2)
            row["realized_pnl"] = round(self.realized.get(b.id, 0.0), 2)
            row["unrealized_pnl"] = round(sum(p.unrealized() for p in b.positions.values()), 2)
        out.update(enabled=self._enabled(), risk_pct=self._risk_pct(),
                   total_capital=sum(b.capital for b in self.books))
        return out


_books: StrategyBooks | None = None
_init_lock = threading.Lock()


def books() -> StrategyBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = StrategyBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.strategy_books_enabled:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("strategy books tick failed")


def on_breakout(st, row: dict, chain, now: float) -> None:
    if not settings.strategy_books_enabled:
        return
    try:
        books().on_breakout(st, row, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("strategy books breakout failed")


__all__ = ["STRATEGIES", "books", "on_tick", "on_breakout", "iso"]
