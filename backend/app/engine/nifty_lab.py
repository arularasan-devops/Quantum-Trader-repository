"""PAPER NIFTY Option Buying Lab (``N-*``): NIFTY-only research strategies, run forward on the
live feed with the research rules unchanged. One book per strategy, each with its own capital
(``nifty_lab_capital``, default ₹2,50,000), P&L, journal and CSV; nothing is shared with any
other book family (Paper Books, S-/Y-/L-/R-/E- books) or with LIVE.

* N-EMA20_PB_PE  EMA20 pullback bounce, PE (research report 15 Dec 2026, NIFTY rank #1):
                 on a completed 5-minute NIFTY bar that ends 09:20-14:40, with EMA20 < EMA50,
                 bar high >= EMA20 - 0.1 x ATR(14), close < EMA20 and close < open, and the
                 previous session closed below its open. Only the day's FIRST such bar counts.
                 Buy 1 lot of the ATM PE. Stop: NIFTY >= signal-bar high + 0.1 x ATR.
                 Target: NIFTY <= entry spot - 10 points. Time exit 15:20.

Underlying: the provider's NIFTY futures 1-minute candles (the feed has no index candles), 5-min
bars aligned to 09:15 and built only from complete minutes, EMAs/ATR (Wilder) carried across the
~4 sessions of history the feed keeps. Stop/target are checked on every tick of the futures LTP.
ATM strike: put-call parity at the strike nearest the futures price (synthetic spot = K + CE mid
- PE mid), so the futures basis does not shift the strike; nearest-futures strike as fallback.

Fills: the ask of the first fresh quote (<= 5 s old, after the bar close) plus
``nifty_lab_slippage`` per unit; exits at the first fresh bid minus the same slippage. Spread,
slippage, quote age and charges are recorded per trade (nl_exec). Max one trade per day per
strategy: a missed or unfillable first signal uses up the day.

Ledger only (jr_book_trades / jr_book_signals / jr_book_daily with book ids N-*, plus nl_exec /
nl_days): no broker, no order path, no LIVE state. Off unless ``QT_NIFTY_LAB_ENABLED=true``.
"""
from __future__ import annotations

import logging
import threading
import time

from app.config import settings
from app.engine.account_risk import ist_minutes
from app.engine.paper_books import Book, PaperBooks, Pos
from app.engine.strategy_books import _SB_DDL, RETRY_SEC, StrategyBooks
from app.journal.store import iso, session_date, stable_id
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

PREFIX = "N-"
INSTRUMENT = "NIFTY"
O915, SESSION_END, TIME_EXIT = 9 * 60 + 15, 15 * 60 + 30, 15 * 60 + 20
WIN_FROM, WIN_TO = 9 * 60 + 20, 14 * 60 + 45   # signal-bar end minute in [WIN_FROM, WIN_TO)
MAX_QUOTE_AGE = 5.0
CANDLES = 2000
STRATEGIES: dict[str, dict] = {
    "EMA20_PB_PE": {"dirn": -1, "type": "PE", "target_pts": 10.0, "stop_atr": 0.1,
                    "label": "EMA20 pullback bounce PE",
                    "rules": "5m bar ending 09:20-14:40: EMA20<EMA50, high>=EMA20-0.1ATR, close<EMA20, "
                             "red bar, previous session red; first signal of the day only; ATM PE, 1 lot; "
                             "stop NIFTY>=bar high+0.1ATR; target NIFTY<=entry-10 pts; exit 15:20"},
}
_DDL = [
    """CREATE TABLE IF NOT EXISTS nl_exec (
        trade_id TEXT PRIMARY KEY, book TEXT NOT NULL, day TEXT, signal_bar_end TEXT,
        signal_close DOUBLE PRECISION, signal_high DOUBLE PRECISION, signal_low DOUBLE PRECISION,
        signal_atr DOUBLE PRECISION, ema20 DOUBLE PRECISION, ema50 DOUBLE PRECISION, prev_day_dir INTEGER,
        entry_spot DOUBLE PRECISION, stop_spot DOUBLE PRECISION, target_spot DOUBLE PRECISION,
        strike DOUBLE PRECISION, atm_source TEXT, synth_spot DOUBLE PRECISION,
        entry_bid DOUBLE PRECISION, entry_ask DOUBLE PRECISION, entry_spread_pct DOUBLE PRECISION,
        entry_quote_age DOUBLE PRECISION, entry_fill DOUBLE PRECISION, slippage DOUBLE PRECISION,
        exit_trigger TEXT, exit_trigger_spot DOUBLE PRECISION, exit_trigger_ts DOUBLE PRECISION,
        exit_bid DOUBLE PRECISION, exit_ask DOUBLE PRECISION, exit_spread_pct DOUBLE PRECISION,
        exit_quote_age DOUBLE PRECISION, exit_fill DOUBLE PRECISION, exit_spot DOUBLE PRECISION,
        exit_ts_iso TEXT, spread_cost DOUBLE PRECISION, slippage_cost DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS nl_days (
        book TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
        ts DOUBLE PRECISION, PRIMARY KEY (book, day))""",
]


def _ema(prev, x, n):
    return x if prev is None else prev + 2 / (n + 1) * (x - prev)


def bars5(candles: list) -> list[dict]:
    """1-minute candles (any sessions) -> complete 5m bars aligned to 09:15 with EMA20/EMA50 and
    Wilder ATR(14) carried across sessions. A bar with a missing minute is skipped, never filled."""
    by_day: dict[str, dict[int, tuple]] = {}
    for c in candles:
        t = float(c.time)
        m = ist_minutes(t)
        if O915 <= m < SESSION_END:
            by_day.setdefault(session_date(t), {})[m] = (float(c.open), float(c.high), float(c.low),
                                                        float(c.close))
    out: list[dict] = []
    for day in sorted(by_day):
        m1 = by_day[day]
        for s in range(O915, SESSION_END, 5):
            mins = [s + k for k in range(5)]
            if all(x in m1 for x in mins):
                out.append(dict(day=day, s=s, end=s + 5, o=m1[mins[0]][0], h=max(m1[x][1] for x in mins),
                                l=min(m1[x][2] for x in mins), c=m1[mins[-1]][3]))
    e20 = e50 = atr = None
    for i, b in enumerate(out):
        e20, e50 = _ema(e20, b["c"], 20), _ema(e50, b["c"], 50)
        tr = b["h"] - b["l"] if i == 0 else max(b["h"] - b["l"], abs(b["h"] - out[i - 1]["c"]),
                                                abs(b["l"] - out[i - 1]["c"]))
        atr = tr if atr is None else atr + (tr - atr) / 14
        b.update(e20=e20, e50=e50, atr=atr, n=i + 1)
    return out


def prev_day_dir(candles: list, day: str) -> int | None:
    """Sign of (close - open) of the last session before ``day``; None when not in the history."""
    sess: dict[str, list] = {}
    for c in candles:
        t = float(c.time)
        d = session_date(t)
        if d < day and O915 <= ist_minutes(t) < SESSION_END:
            sess.setdefault(d, []).append(c)
    if not sess:
        return None
    cs = sorted(sess[max(sess)], key=lambda c: float(c.time))
    diff = float(cs[-1].close) - float(cs[0].open)
    return (diff > 0) - (diff < 0)


def is_signal(strategy: str, b: dict) -> bool:
    """The strategy's bar condition (direction filters applied separately)."""
    if strategy == "EMA20_PB_PE":
        return (b["e20"] < b["e50"] and b["h"] >= b["e20"] - 0.1 * b["atr"]
                and b["c"] < b["e20"] and b["c"] < b["o"])
    return False


def first_signal(strategy: str, bars: list[dict], day: str, pd_dir: int | None) -> dict | None:
    """The day's first qualifying bar (end in the entry window), or None."""
    cfg = STRATEGIES[strategy]
    if pd_dir != cfg["dirn"]:
        return None
    for b in bars:
        if b["day"] == day and WIN_FROM <= b["end"] < WIN_TO and b["n"] >= 2 and is_signal(strategy, b):
            return b
    return None


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


class NiftyLab(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'N-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + _DDL:
            self.db.execute(ddl)
        cap = float(settings.nifty_lab_capital)
        self.books = [Book(PREFIX + s, cap, "RISK") for s in STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._pending: dict[str, dict] = {}
        self._cache: tuple | None = None
        self._load()
        self._exec = {r["trade_id"]: dict(r) for r in self.db.query("SELECT * FROM nl_exec")}
        for b in self.books:
            self._refresh_realized(b)

    def _enabled(self) -> bool:
        return bool(settings.nifty_lab_enabled)

    def _risk_pct(self) -> float:
        return 0.0

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Always 1 lot, if this book's own cash covers it."""
        if entry <= 0 or lot_size <= 0 or self.available(b) < entry * lot_size:
            return 0, 0.0
        return 1, 0.0

    @staticmethod
    def _slip() -> float:
        return max(0.0, float(settings.nifty_lab_slippage))

    def _candles(self, st, now: float) -> list:
        key = int(now) // 60
        if self._cache and self._cache[0] == key:
            return self._cache[1]
        try:
            cs = st.provider.futures_candles_live(CANDLES) or []
        except Exception:  # noqa: BLE001
            cs = []
        cs = [c for c in cs if float(c.time) + 60 <= now]
        self._cache = (key, cs)
        return cs

    def _save_exec(self, tid: str, **kw) -> None:
        row = self._exec.setdefault(tid, {"trade_id": tid})
        row.update(kw)
        cols = list(row)
        self.db.execute(
            f"INSERT INTO nl_exec ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT (trade_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols if c != 'trade_id')}",
            tuple(row[c] for c in cols))

    def _day_used(self, b: Book, day: str) -> bool:
        r = self.db.query_one("SELECT status FROM nl_days WHERE book = ? AND day = ?", (b.id, day))
        if r:
            return True
        t = self.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ? "
                              "AND substr(entry_ts_iso, 1, 10) = ?", (b.id, day))
        return int((t or {}).get("n") or 0) > 0

    def _use_day(self, b: Book, day: str, status: str, reason: str, now: float) -> None:
        self.db.execute("INSERT INTO nl_days (book, day, status, reason, ts) VALUES (?,?,?,?,?) "
                        "ON CONFLICT (book, day) DO NOTHING", (b.id, day, status, reason, now))

    # ---------------------------------------------------------------- ticks
    def on_tick(self, st, decision, chain, now: float) -> None:
        if not self._enabled() or st.instrument.upper() != INSTRUMENT:
            return
        with self._lock:
            self._roll(now)
            quotes = {q.symbol: q for q in chain or []}
            spot = float(getattr(st.provider, "_spot", 0) or 0)
            self._exits(st, quotes, spot, now)
            self._entries(st, quotes, spot, now)

    @staticmethod
    def _fresh(q, now: float, after: float | None = None) -> bool:
        bts = getattr(q, "book_ts", None)
        if bts is None:
            return str(settings.data_provider).lower() == "simulated"
        return now - float(bts) <= MAX_QUOTE_AGE and (after is None or float(bts) >= after)

    def _exits(self, st, quotes: dict, spot: float, now: float) -> None:
        m = ist_minutes(now)
        for b in self.books:
            for p in [x for x in b.positions.values() if x.instrument == INSTRUMENT]:
                ex = self._exec.get(p.trade_id) or {}
                trig = ex.get("exit_trigger")
                if not trig:
                    if not settings.hours_ignored() and session_date(p.entry_ts) != session_date(now):
                        trig = "SQUARE-OFF (carried)"
                    elif not settings.hours_ignored() and m >= TIME_EXIT:
                        trig = f"TIME EXIT {_hhmm(TIME_EXIT)}"
                    elif spot > 0 and st._feed_ready() and ex.get("stop_spot") is not None:
                        dirn = STRATEGIES[b.id[len(PREFIX):]]["dirn"]
                        if dirn * (spot - float(ex["stop_spot"])) <= 0:
                            trig = "STOP LOSS (NIFTY at stop)"
                        elif dirn * (spot - float(ex["target_spot"])) >= 0:
                            trig = f"TARGET {STRATEGIES[b.id[len(PREFIX):]]['target_pts']:g} pts"
                    if trig:
                        self._save_exec(p.trade_id, exit_trigger=trig, exit_trigger_spot=spot or None,
                                        exit_trigger_ts=now)
                q = quotes.get(p.option)
                bid = float(getattr(q, "bid", 0) or 0) if q is not None else 0.0
                if bid > 0 and self._fresh(q, now):
                    p.mark = bid
                    p.peak = max(p.peak, bid)
                if not trig:
                    continue
                if bid <= 0 or not self._fresh(q, now):
                    continue   # a stale or missing bid is never an exit price; retried next tick
                ask = float(getattr(q, "ask", 0) or 0)
                fill = round(max(0.05, bid - self._slip()), 2)
                mid = (bid + ask) / 2 if ask >= bid > 0 else bid
                bts = getattr(q, "book_ts", None)
                ent = self._exec.get(p.trade_id, {})
                ea, eb = float(ent.get("entry_ask") or 0), float(ent.get("entry_bid") or 0)
                spread_cost = ((ea - eb) / 2 + (mid - bid)) * p.qty
                self._close(b, p, fill, trig, now)
                self._save_exec(p.trade_id, exit_bid=bid, exit_ask=ask or None,
                                exit_spread_pct=round((ask - bid) / ask * 100, 3) if ask > 0 else None,
                                exit_quote_age=round(now - float(bts), 2) if bts is not None else None,
                                exit_fill=fill, exit_spot=spot or None, exit_ts_iso=iso(now),
                                spread_cost=round(spread_cost, 2),
                                slippage_cost=round((float(ent.get("slippage") or 0) + (bid - fill)) * p.qty, 2))

    # -------------------------------------------------------------- entries
    def _entries(self, st, quotes: dict, spot: float, now: float) -> None:
        day = session_date(now)
        m = ist_minutes(now)
        if not settings.hours_ignored() and not (WIN_FROM <= m < WIN_TO + 2):
            if self._pending and m >= WIN_TO + 2:
                self._pending.clear()
            return
        cs = self._candles(st, now)
        if not cs:
            return
        bars = self._bars_cache(cs)
        pd_dir = prev_day_dir(cs, day)
        for name in STRATEGIES:
            b = self._by_id[PREFIX + name]
            item = self._pending.get(b.id)
            if item is not None:
                if item["day"] != day:
                    self._pending.pop(b.id, None)
                    continue
                self._attempt(st, b, name, quotes, spot, item, now)
                continue
            if self._day_used(b, day):
                continue
            sig = first_signal(name, bars, day, pd_dir)
            if sig is None:
                continue
            setup = f"{STRATEGIES[name]['label']} · bar {_hhmm(sig['s'])}-{_hhmm(sig['end'])}"
            if m > sig["end"] + 1:
                why = f"first signal ({_hhmm(sig['end'])} bar close) was missed: the Lab was not running then"
                self._journal(b, st, INSTRUMENT, None, setup, "SKIPPED", why, now)
                self._use_day(b, day, "MISSED", why, now)
                continue
            t_close = (int(now) // 60 - (m - sig["end"])) * 60
            item = dict(day=day, sig=sig, pd_dir=pd_dir, t_close=t_close, setup=setup)
            self._pending[b.id] = item
            self._attempt(st, b, name, quotes, spot, item, now)

    def _bars_cache(self, cs: list) -> list[dict]:
        key = (len(cs), float(cs[-1].time))
        if getattr(self, "_bars_key", None) != key:
            self._bars_key, self._bars = key, bars5(cs)
        return self._bars

    def _atm(self, quotes: dict, spot: float, typ: str, now: float):
        step = float(get_spec(INSTRUMENT).strike_step or 50)
        ks = sorted({float(q.strike) for q in quotes.values() if float(q.strike or 0) > 0})
        if not ks or spot <= 0:
            return None, None, "none"
        k0 = min(ks, key=lambda k: (abs(k - spot), k))
        ce = next((q for q in quotes.values() if float(q.strike or 0) == k0 and q.option_type.value == "CE"), None)
        pe = next((q for q in quotes.values() if float(q.strike or 0) == k0 and q.option_type.value == "PE"), None)
        synth, src = None, "futures"
        if ce is not None and pe is not None and all(
                float(x.bid or 0) > 0 and float(x.ask or 0) >= float(x.bid or 0) and self._fresh(x, now) for x in (ce, pe)):
            synth = k0 + (float(ce.bid) + float(ce.ask)) / 2 - (float(pe.bid) + float(pe.ask)) / 2
            src = "parity"
        k = round((synth if synth is not None else spot) / step) * step
        q = next((x for x in quotes.values() if abs(float(x.strike or 0) - k) < 1e-6 and x.option_type.value == typ), None)
        return q, synth, src

    def _attempt(self, st, b: Book, name: str, quotes: dict, spot: float, item: dict, now: float) -> None:
        cfg, sig = STRATEGIES[name], item["sig"]
        day = item["day"]

        def done(status: str, why: str, q=None) -> None:
            self._pending.pop(b.id, None)
            self._journal(b, st, INSTRUMENT, q, item["setup"], "SKIPPED", why, now)
            self._use_day(b, day, status, why, now)

        if now > item["t_close"] + RETRY_SEC:
            return done("NO_QUOTE", "no fresh bid/ask within 90 s of the signal bar close")
        if any(x.instrument == INSTRUMENT for x in b.positions.values()):
            return done("SKIPPED", "already holding")
        if not st._feed_ready() or spot <= 0:
            return
        q, synth, src = self._atm(quotes, spot, cfg["type"], now)
        if q is None:
            return
        if not self._fresh(q, now, after=item["t_close"]):
            return
        bid, ask = float(q.bid or 0), float(q.ask or 0)
        if bid <= 0 or ask < bid:
            return
        stop_spot = round(sig["h"] + cfg["stop_atr"] * sig["atr"], 2) if cfg["dirn"] < 0 else \
            round(sig["l"] - cfg["stop_atr"] * sig["atr"], 2)
        if cfg["dirn"] * (spot - stop_spot) <= 0:
            return done("SKIPPED", f"NIFTY {spot:g} already at/through the stop {stop_spot:g}", q)
        target_spot = round(spot + cfg["dirn"] * cfg["target_pts"], 2)
        fill = round(ask + self._slip(), 2)
        lot_size = int(get_spec(INSTRUMENT).lot_size or 0)
        lots, _ = self.size(b, fill, 0.0, lot_size)
        if lots < 1:
            return done("SKIPPED", "own capital allows 0 lots", q)
        tid = stable_id("nlab", b.id, q.symbol, int(now))
        p = Pos(tid, INSTRUMENT, q.symbol, lot_size, lots, fill, 0.0, None, None, None, now, fill, mark=bid)
        risk_pts = abs(stop_spot - spot)

        class _D:
            entry_trigger = item["setup"]
            confidence = None
        note = (f"ask {ask:g} bid {bid:g} +slip {self._slip():g} · NIFTY {spot:g} · stop {stop_spot:g} "
                f"({risk_pts:.1f} pts) · target {target_spot:g} · ATM {src}")
        self._open(b, st, _D, p, {"stop": 0.0, "t1": None, "t2": None, "t3": None}, 0.0, note, now)
        bts = getattr(q, "book_ts", None)
        self._save_exec(tid, book=b.id, day=day, signal_bar_end=_hhmm(sig["end"]), signal_close=sig["c"],
                        signal_high=sig["h"], signal_low=sig["l"], signal_atr=round(sig["atr"], 4),
                        ema20=round(sig["e20"], 2), ema50=round(sig["e50"], 2), prev_day_dir=item["pd_dir"],
                        entry_spot=spot, stop_spot=stop_spot, target_spot=target_spot,
                        strike=float(q.strike), atm_source=src, synth_spot=round(synth, 2) if synth else None,
                        entry_bid=bid, entry_ask=ask, entry_spread_pct=round((ask - bid) / ask * 100, 3),
                        entry_quote_age=round(now - float(bts), 2) if bts is not None else None,
                        entry_fill=fill, slippage=self._slip())
        self._journal(b, st, INSTRUMENT, q, item["setup"], "TAKEN", f"1 lot @ {fill:g} · {note}", now)
        self._use_day(b, day, "TAKEN", note, now)
        self._pending.pop(b.id, None)

    # -------------------------------------------------------------- reports
    def summary(self) -> dict:
        out = super().summary()
        for row in out["books"]:
            name = row["book"][len(PREFIX):]
            cfg = STRATEGIES.get(name, {})
            rows = self.db.query(
                "SELECT t.net_pnl, t.exit_reason, e.entry_spread_pct, e.exit_spread_pct, e.spread_cost, "
                "e.slippage_cost, e.entry_quote_age, e.exit_quote_age, t.costs FROM jr_book_trades t "
                "LEFT JOIN nl_exec e ON e.trade_id = t.trade_id WHERE t.book = ? AND t.status = 'CLOSED'",
                (row["book"],))
            nets = [float(r["net_pnl"] or 0) for r in rows]
            avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
            col = lambda c: [float(r[c]) for r in rows if r[c] is not None]  # noqa: E731
            why = [str(r["exit_reason"] or "") for r in rows]
            row.update(
                strategy=cfg.get("label", name), rules=cfg.get("rules"),
                sl_count=sum(w.startswith("STOP") for w in why),
                target_count=sum(w.startswith("TARGET") for w in why),
                time_exit_count=sum(w.startswith(("TIME", "SQUARE")) for w in why),
                avg_win=avg([n for n in nets if n > 0]), avg_loss=avg([n for n in nets if n <= 0]),
                avg_entry_spread_pct=avg(col("entry_spread_pct")), avg_exit_spread_pct=avg(col("exit_spread_pct")),
                spread_cost=round(sum(col("spread_cost")), 2), slippage_cost=round(sum(col("slippage_cost")), 2),
                avg_entry_quote_age=avg(col("entry_quote_age")), avg_exit_quote_age=avg(col("exit_quote_age")))
            for o in row.get("open", []):
                tid = next((p.trade_id for p in self._by_id[row["book"]].positions.values()
                            if p.option == o["option"]), None)
                ex = self._exec.get(tid or "", {})
                o.update(entry_spot=ex.get("entry_spot"), stop_spot=ex.get("stop_spot"),
                         target_spot=ex.get("target_spot"), exit_trigger=ex.get("exit_trigger"))
        out.update(instruments=[INSTRUMENT], slippage=self._slip(),
                   used_days={r["book"]: r["status"] for r in self.db.query(
                       "SELECT book, status FROM nl_days WHERE day = ?", (session_date(time.time()),))})
        return out

    def execution(self, book: str | None = None, limit: int = 500) -> list[dict]:
        where, args = ("WHERE book = ?", (book,)) if book else ("", ())
        return self.db.query(f"SELECT * FROM nl_exec {where} ORDER BY day DESC LIMIT ?",
                             (*args, max(1, min(limit, 5000))))


_books: NiftyLab | None = None
_init_lock = threading.Lock()


def books() -> NiftyLab:
    global _books
    with _init_lock:
        if _books is None:
            _books = NiftyLab()
        return _books


def holds(inst: str) -> bool:
    """Whether a Lab book holds a paper position on ``inst`` (the hub then ticks it every cycle)."""
    return _books is not None and any(p.instrument == str(inst).upper()
                                      for b in _books.books for p in b.positions.values())


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.nifty_lab_enabled or str(getattr(st, "instrument", "")).upper() != INSTRUMENT:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("nifty lab tick failed")


__all__ = ["STRATEGIES", "books", "holds", "on_tick", "bars5", "first_signal", "prev_day_dir", "is_signal"]
