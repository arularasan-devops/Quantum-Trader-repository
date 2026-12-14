"""PAPER EMA books (``E-*``): two EMA setups on the 5-minute option-premium chart of the
nearest-ATM CE/PE, one book per setup and instrument (NIFTY, SENSEX, CRUDEOIL), 1 lot.

* E-EMA820_<INST>  8/20 EMA breakout: the 3 completed bars before the signal all close above the
                   20 EMA in a box no taller than 1.5 x ATR(14); the signal bar is green, closes
                   above the box and the 8 EMA is above the 20 EMA. Stop = signal-bar low,
                   target = entry + 2R.
* E-EMA921_<INST>  9/21 EMA crossover: the 9 EMA crosses above the 21 EMA on a completed bar.
                   Stop = entry - 10%, target = entry + 10% (1R).

Bars: each 1-minute close is the last LTP the feed delivered in that minute (a contract the
feed has not refreshed for 60 s records nothing, never its carried price); a 5-minute bar
(aligned to the session open) needs at least 3 of its minutes and is used only once complete.
EMAs/ATR restart each session (and after a backend restart), so no signal before the 7th bar.
Entry at the ask of the first fresh quote after the bar close (spread <= 5%), one trade at a
time per book, no entry in the last 30 minutes. Exits at a fresh bid: stop, target, or
square-off (15:15 NSE/BSE, the engine square-off but no later than 23:00 MCX). Charges from
option_costs. Same rules as the read-only bid/ask backtest (12 Oct - 14 Dec 2026).

Ledger only (jr_book_trades / jr_book_signals / jr_book_daily, book ids E-*): no broker, no
order path, no LIVE state. Off unless ``QT_EMA_BOOKS_ENABLED=true``.
"""
from __future__ import annotations

import math

import logging
import threading

from app.config import settings
from app.engine.account_risk import ist_minutes
from app.engine.paper_books import Book, PaperBooks, squareoff_min
from app.engine.strategy_books import _SB_DDL, RETRY_SEC, StrategyBooks
from app.journal.store import session_date
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

PREFIX = "E-"
MAX_QUOTE_AGE = 5.0   # seconds: an older bid/ask is never used as a fill
MAX_SPREAD = 0.05
MIN_BAR_MINUTES = 3
MAX_TICK_AGE = 60.0   # seconds: a premium the feed has not refreshed is a carried price, not a minute close
SETUPS = ("EMA820", "EMA921")
INSTRUMENTS = ("NIFTY", "SENSEX", "CRUDEOIL")
STRATEGIES = [f"{s}_{i}" for s in SETUPS for i in INSTRUMENTS]


def session(inst: str) -> tuple[int, int, int]:
    """(open, square-off, last entry) as IST minutes."""
    if (get_spec(inst).exchange or "").upper() == "MCX":
        sq = min(23 * 60, squareoff_min(inst) or 23 * 60)
        return 9 * 60, sq, sq - 30
    return 9 * 60 + 15, 15 * 60 + 15, 14 * 60 + 45


def _ema(prev, x, n):
    return x if prev is None else prev + 2 / (n + 1) * (x - prev)


def bars5(m1: dict, op: int, upto: int) -> list[dict]:
    """{IST minute: close} -> 5m bars that ended by ``upto`` (>= 3 minutes each), with indicators."""
    buckets: dict[int, list] = {}
    for m in sorted(m1):
        if m >= op:
            buckets.setdefault((m - op) // 5, []).append(m1[m])
    out = []
    for b in sorted(buckets):
        cl = buckets[b]
        end = op + 5 * b + 5
        if end > upto or len(cl) < MIN_BAR_MINUTES:
            continue
        out.append(dict(b=b, end=end, o=cl[0], h=max(cl), l=min(cl), c=cl[-1]))
    e8 = e20 = e9 = e21 = None
    trs: list[float] = []
    for i, x in enumerate(out):
        e8, e20, e9, e21 = (_ema(e8, x["c"], 8), _ema(e20, x["c"], 20), _ema(e9, x["c"], 9),
                            _ema(e21, x["c"], 21))
        if i:
            pc = out[i - 1]["c"]
            trs.append(max(x["h"] - x["l"], abs(x["h"] - pc), abs(x["l"] - pc)))
        w = trs[-14:]
        x.update(e8=e8, e20=e20, e9=e9, e21=e21, atr=(sum(w) / len(w)) if len(w) >= 3 else None)
    return out


def signal(setup: str, bs: list[dict]) -> float | None:
    """Stop price if the LAST bar of ``bs`` signals ``setup`` (0.0 = premium-% stop), else None."""
    i = len(bs) - 1
    if i < 6:
        return None
    cur = bs[i]
    if setup == "EMA820":
        box = bs[i - 3:i]
        atr = bs[i - 1]["atr"]
        if atr is None or not all(x["c"] > x["e20"] for x in box) or cur["e8"] <= cur["e20"]:
            return None
        bh, bl = max(x["h"] for x in box), min(x["l"] for x in box)
        if bh - bl > 1.5 * atr or not (cur["c"] > cur["o"] and cur["c"] > bh):
            return None
        return cur["l"]
    p = bs[i - 1]
    return 0.0 if cur["e9"] > cur["e21"] and p["e9"] <= p["e21"] else None


class EmaBooks(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'E-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL:
            self.db.execute(ddl)
        cap = float(settings.ema_books_capital)
        self.books = [Book(PREFIX + s, cap, "RISK") for s in STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._m1: dict[str, dict[str, dict[int, float]]] = {}   # inst -> symbol -> minute -> close
        self._day: dict[str, str] = {}
        self._tok: dict[str, tuple] = {}
        self._bar: dict[str, tuple] = {}
        self._pending: dict[str, list] = {}
        self._load()
        for b in self.books:
            self._refresh_realized(b)

    def _enabled(self) -> bool:
        return bool(settings.ema_books_enabled)

    def _risk_pct(self) -> float:
        return 0.0

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Always 1 lot, as in the backtest, if the book's own cash covers it."""
        if entry <= 0 or lot_size <= 0 or self.available(b) < entry * lot_size:
            return 0, 0.0
        return 1, round(max(0.0, entry - stop) * lot_size, 2) if stop > 0 else 0.0

    def _book(self, setup: str, inst: str) -> Book:
        return self._by_id[f"{PREFIX}{setup}_{inst}"]

    # ---------------------------------------------------------------- ticks
    def on_tick(self, st, decision, chain, now: float) -> None:
        inst = st.instrument.upper()
        if not self._enabled() or inst not in INSTRUMENTS:
            return
        with self._lock:
            self._roll(now)
            quotes = {q.symbol: q for q in chain or []}
            self._record(st, inst, quotes, now)
            self._exits(inst, quotes, now)
            self._entries(st, decision, quotes, now)

    def _tick_age(self, st, inst: str, symbol: str, now: float) -> float | None:
        """Seconds since the feed last refreshed this contract; None when the provider has no clock."""
        pv = getattr(st, "provider", None)
        age = getattr(pv, "_token_age", None)
        opts = getattr(pv, "_options", None)
        if age is None or not opts:
            return None
        key = (id(opts), len(opts))
        if self._tok.get(inst, (None,))[0] != key:
            self._tok[inst] = (key, {o.symbol: o.token for o in opts})
        tok = self._tok[inst][1].get(symbol)
        return age(tok, now) if tok else None

    def _record(self, st, inst: str, quotes: dict, now: float) -> None:
        day = session_date(now)
        if self._day.get(inst) != day:
            self._day[inst], self._m1[inst] = day, {}
        m, series = ist_minutes(now), self._m1[inst]
        for q in quotes.values():
            px = float(getattr(q, "premium", 0) or 0)
            if not math.isfinite(px) or px <= 0:
                continue
            age = self._tick_age(st, inst, q.symbol, now)
            if age is None and getattr(getattr(st, "provider", None), "_token_age", None) is not None:
                continue   # the feed clock exists but has never seen this contract
            if age is not None and age > MAX_TICK_AGE:
                continue
            series.setdefault(q.symbol, {})[m] = px

    def _exits(self, inst: str, quotes: dict, now: float) -> None:
        _, sq, _ = session(inst)
        for b in self.books:
            for p in [x for x in b.positions.values() if x.instrument == inst]:
                q = quotes.get(p.option)
                bid = float(getattr(q, "bid", 0) or 0) if q is not None else 0.0
                bts = getattr(q, "book_ts", None)
                if bid <= 0 or (bts is not None and now - float(bts) > MAX_QUOTE_AGE):
                    continue   # a stale book is never an exit price; retried next tick
                p.mark, p.peak = bid, max(p.peak, bid)
                reason = None
                if not settings.hours_ignored():
                    if session_date(p.entry_ts) != session_date(now):
                        reason = "SQUARE-OFF (carried)"
                    elif ist_minutes(now) >= sq:
                        reason = f"SQUARE-OFF {sq // 60:02d}:{sq % 60:02d}"
                if reason is None and bid <= p.stop:
                    reason = "STOP LOSS"
                if reason is None and p.t1 is not None and bid >= float(p.t1):
                    reason = "TARGET 2R" if b.id.startswith(PREFIX + "EMA820") else "TARGET 1R (+10%)"
                if reason:
                    self._close(b, p, bid, reason, now)

    # -------------------------------------------------------------- entries
    def _entries(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument.upper()
        self._retry_ema(st, inst, quotes, now)
        op, _, last_entry = session(inst)
        m = ist_minutes(now)
        if m < op:
            return
        end = op + (m - op) // 5 * 5   # the latest bar boundary already passed
        day = session_date(now)
        if end <= op or self._bar.get(inst) == (day, end):
            return
        self._bar[inst] = (day, end)
        if m > end + 1:
            return   # an old bar (restart / gap): act only at the bar's own close
        spot = float(getattr(st.provider, "_spot", 0) or 0) or float(getattr(d, "spot_price", 0) or 0)
        if spot <= 0:
            return
        t_close = int(now) // 60 * 60 - (m - end) * 60
        for typ in ("CE", "PE"):
            side = [q for q in quotes.values() if q.option_type.value == typ and float(q.strike or 0) > 0]
            if not side:
                continue
            atm = min(side, key=lambda x: (abs(float(x.strike) - spot), float(x.strike)))
            bs = bars5(self._m1.get(inst, {}).get(atm.symbol, {}), op, end)
            if not bs or bs[-1]["end"] != end:
                continue
            for setup in SETUPS:
                ssl = signal(setup, bs)
                if ssl is None:
                    continue
                item = dict(book=f"{PREFIX}{setup}_{inst}", setup=f"{setup} {typ}", sym=atm.symbol,
                            ssl=ssl, end=end, t_close=t_close, kind=setup)
                if end > last_entry:
                    self._journal(self._by_id[item["book"]], st, inst, atm, item["setup"], "SKIPPED",
                                  f"after {last_entry // 60:02d}:{last_entry % 60:02d}", now)
                elif self._try(st, inst, quotes, item, now) == "stale":
                    self._pending.setdefault(inst, []).append(item)

    def _retry_ema(self, st, inst: str, quotes: dict, now: float) -> None:
        keep = []
        for item in self._pending.get(inst, []):
            if now > item["t_close"] + RETRY_SEC:
                self._journal(self._by_id[item["book"]], st, inst, None, item["setup"], "SKIPPED",
                              "no fresh bid/ask after the signal candle close", now)
            elif self._try(st, inst, quotes, item, now) == "stale":
                keep.append(item)
        self._pending[inst] = keep

    def _try(self, st, inst: str, quotes: dict, item: dict, now: float) -> str | None:
        b = self._by_id[item["book"]]
        q = quotes.get(item["sym"])

        def skip(why: str) -> None:
            self._journal(b, st, inst, q, item["setup"], "SKIPPED", why, now)

        if any(x.instrument == inst for x in b.positions.values()):
            return skip("already holding (one trade at a time)")
        if not st._feed_ready():
            return "stale"
        if q is None:
            return skip("signal contract left the chain")
        bts = getattr(q, "book_ts", None)
        if bts is not None and (float(bts) < item["t_close"] or now - float(bts) > MAX_QUOTE_AGE):
            return "stale"
        bid, ask = float(q.bid or 0), float(q.ask or 0)
        if ask <= 0 or bid <= 0 or ask < bid or (ask - bid) / ask > MAX_SPREAD:
            return skip(f"bid {bid:g} / ask {ask:g}: needs a two-sided quote with spread <= 5%")
        if item["kind"] == "EMA820":
            stop = float(item["ssl"])
            if ask - stop <= 0:
                return skip(f"ask {ask:g} is not above the candle-low stop {stop:g}")
            t1, note = round(ask + 2 * (ask - stop), 2), f" · candle stop {stop:g}, 2R target"
        else:
            stop, t1, note = round(ask * 0.9, 2), round(ask * 1.1, 2), " · stop -10%, target +10%"
        self._open_long(b, st, inst, q, stop, t1, None, None, item["setup"], None, now, note)
        return None

    def summary(self) -> dict:
        out = super().summary()
        out["instruments"] = list(INSTRUMENTS)
        return out


_books: EmaBooks | None = None
_init_lock = threading.Lock()


def books() -> EmaBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = EmaBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.ema_books_enabled or st.instrument.upper() not in INSTRUMENTS:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("ema books tick failed")


__all__ = ["STRATEGIES", "books", "on_tick", "signal", "bars5", "session"]
