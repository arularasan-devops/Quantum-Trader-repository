"""PAPER Syed Lab books: rule sets from the Syed lessons, one virtual account each.

Books (``Y-<NAME>``), evaluated once per completed 3-minute bar of the engine's
1-minute futures series, NIFTY/SENSEX only (``QT_SYED_BOOKS_INSTRUMENTS``):

* PDH_PDL       3m close crosses above the previous day's high -> CE; below its low -> PE.
* PIVOT_R1S1    classical pivots from the previous day (P=(H+L+C)/3, R1=2P-L, S1=2P-H):
                close crosses above R1 -> CE, below S1 -> PE.
* GAP_ORB       gap >= ``syed_gap_min_pct`` vs the previous close and a 3m close beyond the
                first 3m bar's range in the gap direction.
* EMA_VWAP      close above VWAP and the 1m 200 MA with a rising 3m 20 EMA; the previous
                bar's low touched VWAP/EMA20 and this bar closes back above both on volume
                over its 20-bar average -> CE (mirror for PE).
* DONCHIAN_REV  a low touched the 20-bar (3m) Donchian low in the last 5 bars and the
                close is back above the channel mid -> CE (mirror for PE).

At most one entry per book, instrument and side per day. Buys the ATM option at the
ask; stop/targets from vol_levels() on the option's own 1-min ATR; exits at the bid
under the same book management as the strategy books. Not wired (need definitions or
data): "Vamp candle", the 3-reasons checklist, Fibonacci, India VIX, Greeks/IV filters.

Ledger only (jr_book_trades / jr_book_signals / jr_book_daily, book ids Y-*):
no broker, no order path, no LIVE state. Off unless ``QT_SYED_BOOKS_ENABLED=true``.
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np

from app.analysis import indicators as ind
from app.config import settings
from app.engine.decision import vol_levels
from app.engine.paper_books import Book, PaperBooks
from app.engine.strategy_books import _SB_DDL, RETRY_SEC, StrategyBooks, option_atr
from app.journal.store import session_date
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

STRATEGIES = ["PDH_PDL", "PIVOT_R1S1", "GAP_ORB", "EMA_VWAP", "DONCHIAN_REV"]
PREFIX = "Y-"
TF = 180

_DDL = ["""CREATE TABLE IF NOT EXISTS sy_day_levels (
    instrument TEXT NOT NULL, day TEXT NOT NULL, open DOUBLE PRECISION, high DOUBLE PRECISION,
    low DOUBLE PRECISION, close DOUBLE PRECISION, PRIMARY KEY (instrument, day))"""]


def book_id(s: str) -> str:
    return PREFIX + s


def instruments() -> set[str]:
    return {x.strip().upper() for x in str(settings.syed_books_instruments or "").split(",") if x.strip()}


def bars3(cs) -> list[tuple]:
    """Completed 1m candles -> 3m bars (start, o, h, l, c, v), only full 3-minute groups."""
    out, cur = [], None
    for c in cs:
        k = int(c.time) // TF * TF
        if cur is None or cur[0] != k:
            if cur is not None and cur[6] == 3:
                out.append(cur[:6])
            cur = [k, c.open, c.high, c.low, c.close, c.volume or 0.0, 1]
        else:
            cur[2], cur[3] = max(cur[2], c.high), min(cur[3], c.low)
            cur[4], cur[5], cur[6] = c.close, cur[5] + (c.volume or 0.0), cur[6] + 1
    if cur is not None and cur[6] == 3:
        out.append(cur[:6])
    return out


def signals(day_bars: list[tuple], b3: list[tuple], c1: np.ndarray, prev: dict | None,
            gap_min_pct: float) -> dict[str, str]:
    """{strategy: 'CE'|'PE'} for the last completed 3m bar. Pure; completed bars only."""
    out: dict[str, str] = {}
    if len(b3) < 2:
        return out
    _, _o, h, lo, c, v = b3[-1]
    pc = b3[-2][4]
    if prev:
        H, L, C = prev["high"], prev["low"], prev["close"]
        if pc <= H < c:
            out["PDH_PDL"] = "CE"
        elif pc >= L > c:
            out["PDH_PDL"] = "PE"
        P = (H + L + C) / 3.0
        r1, s1 = 2 * P - L, 2 * P - H
        if pc <= r1 < c:
            out["PIVOT_R1S1"] = "CE"
        elif pc >= s1 > c:
            out["PIVOT_R1S1"] = "PE"
        if day_bars and len(day_bars) >= 2 and C:
            gap = (day_bars[0][1] - C) / C * 100.0
            orh, orl = day_bars[0][2], day_bars[0][3]
            if gap >= gap_min_pct and c > orh:
                out["GAP_ORB"] = "CE"
            elif gap <= -gap_min_pct and c < orl:
                out["GAP_ORB"] = "PE"
    if day_bars and len(b3) >= 22 and len(c1) >= 200:
        hh = np.array([x[2] for x in day_bars]); ll = np.array([x[3] for x in day_bars])
        cc = np.array([x[4] for x in day_bars]); vv = np.array([x[5] for x in day_bars])
        vw = ind.vwap(hh, ll, cc, vv) if vv.sum() > 0 else None
        e = ind.ema_series(np.array([x[4] for x in b3]), 20)
        ma200 = float(c1[-200:].mean())
        vma = float(np.mean([x[5] for x in b3[-21:-1]]))
        if vw is not None and len(e) >= 2 and vma > 0 and v > vma:
            pl, ph = b3[-2][3], b3[-2][2]
            if c > vw and c > e[-1] > e[-2] and c > ma200 and pl <= max(vw, e[-1]):
                out["EMA_VWAP"] = "CE"
            elif c < vw and c < e[-1] < e[-2] and c < ma200 and ph >= min(vw, e[-1]):
                out["EMA_VWAP"] = "PE"
    if len(b3) >= 26:
        win = b3[-21:-1]
        dh, dl = max(x[2] for x in win), min(x[3] for x in win)
        mid = (dh + dl) / 2.0
        recent = b3[-6:-1]
        if min(x[3] for x in recent) <= dl + 1e-9 and pc <= mid < c:
            out["DONCHIAN_REV"] = "CE"
        elif max(x[2] for x in recent) >= dh - 1e-9 and pc >= mid > c:
            out["DONCHIAN_REV"] = "PE"
    return out


class SyedBooks(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'Y-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + _DDL:
            self.db.execute(ddl)
        cap = float(settings.syed_books_capital)
        self.books = [Book(book_id(s), cap, "RISK") for s in STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._gap_done: set = set()
        self._ign_bar: dict[str, int] = {}
        self._last_cs: dict[str, list] = {}
        self._bar3: dict[str, int] = {}
        self._done: set[tuple] = set()
        self._retry: dict[str, list] = {}
        self._load()
        for b in self.books:
            self._refresh_realized(b)

    def _enabled(self) -> bool:
        return bool(settings.syed_books_enabled)

    def _risk_pct(self) -> float:
        return float(settings.syed_books_risk_pct)

    # ---------------------------------------------------------------- levels
    def _save_levels(self, inst: str, day: str, cs) -> None:
        o, h, lo, c = cs[0].open, max(x.high for x in cs), min(x.low for x in cs), cs[-1].close
        self.db.execute(
            "INSERT INTO sy_day_levels (instrument, day, open, high, low, close) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT (instrument, day) DO UPDATE SET open = excluded.open, high = excluded.high, "
            "low = excluded.low, close = excluded.close", (inst, day, o, h, lo, c))

    def _prev_levels(self, st, inst: str, day: str) -> dict | None:
        r = self.db.query_one("SELECT * FROM sy_day_levels WHERE instrument = ? AND day < ? "
                              "ORDER BY day DESC LIMIT 1", (inst, day))
        if r:
            return dict(r)
        try:  # first run: seed from the app's stored 1-min history, if it has an earlier day
            from app import storage

            hist = storage.store.candles(getattr(st.provider, "_store_key", inst), 3000)
        except Exception:
            return None
        by_day: dict[str, list] = {}
        for c in hist:
            by_day.setdefault(session_date(float(c.time)), []).append(c)
        older = sorted(d for d in by_day if d < day)
        if not older:
            return None
        self._save_levels(inst, older[-1], by_day[older[-1]])
        return self._prev_levels(st, inst, day)

    # --------------------------------------------------------------- entries
    def _entries(self, st, d, quotes: dict, now: float) -> None:
        inst = st.instrument
        if inst.upper() not in instruments():
            return
        self._retry_syed(st, quotes, now)
        k = int(now) // TF * TF - TF          # start of the 3m bar that just closed
        if self._bar3.get(inst) == k:
            return
        try:
            cs = st.provider.futures_candles_live(450) or []
        except Exception:
            return
        cs = [c for c in cs if int(c.time) + 60 <= now]
        b3 = bars3(cs)
        if not b3 or b3[-1][0] != k:
            return
        self._bar3[inst] = k
        self._last_cs[inst] = cs
        day = session_date(now)
        today = [c for c in cs if session_date(float(c.time)) == day]
        if today:
            self._save_levels(inst, day, today)
        if self._past_cutoff(inst, now):
            return   # levels keep updating to the session close; no new entries
        day_bars = [x for x in b3 if session_date(float(x[0])) == day]
        prev = self._prev_levels(st, inst, day)
        sig = signals(day_bars, b3, np.array([c.close for c in cs], dtype=float), prev,
                      float(settings.syed_gap_min_pct))
        if not sig or not st._feed_ready():
            return
        d0 = time.mktime(time.strptime(day, "%Y-%m-%d")) - time.timezone - 19800
        for s, want in sig.items():
            item = (s, want, k + TF, d0)
            if self._try_syed(st, quotes, inst, item, now) == "stale":
                self._retry.setdefault(inst, []).append(item)

    def _retry_syed(self, st, quotes: dict, now: float) -> None:
        """Only the signals whose book was stale at their close; until RETRY_SEC has passed."""
        inst = st.instrument
        keep = []
        late = self._past_cutoff(inst, now)
        for item in self._retry.get(inst, []):
            s, want, t_close, _d0 = item
            if late or now > t_close + RETRY_SEC:
                why = "past the entry cutoff" if late else "no fresh bid/ask after the signal candle close"
                self._journal(self._by_id[book_id(s)], st, inst, None, f"{s} {want}", "SKIPPED", why,
                              min(now, t_close + RETRY_SEC))
            elif not st._feed_ready() or self._try_syed(st, quotes, inst, item, now) == "stale":
                keep.append(item)
        self._retry[inst] = keep

    def _try_syed(self, st, quotes: dict, inst: str, item: tuple, now: float) -> str | None:
        s, want, t_close, d0 = item
        b = self._by_id[book_id(s)]
        setup = f"{s} {want}"
        key = (b.id, inst, session_date(now), want)
        if key in self._done:
            return None
        q = self._atm(quotes, want)
        if q is None:
            return None
        if self._traded(b, inst, setup, d0):
            self._done.add(key)  # one entry per side per day, also across a restart
            return None
        bts = getattr(q, "book_ts", None)
        if bts is not None and float(bts) < t_close:
            return "stale"
        spec = get_spec(inst)
        entry = float(q.ask or q.premium or 0)
        atr, note = option_atr(st, q.symbol, self._last_cs.get(inst))
        lv = vol_levels(entry, atr, spec.exchange, int(spec.lot_size or 0)) if entry > 0 and atr else None
        if not lv:
            self._journal(b, st, inst, q, setup, "SKIPPED", "no option ATR for levels", now)
            return None
        self._open_long(b, st, inst, q, round(entry - lv[0], 2), round(entry + lv[1], 2),
                        round(entry + lv[2], 2), round(entry + lv[3], 2), setup, None, now, note)
        if self._traded(b, inst, setup, d0):
            self._done.add(key)  # only a real paper buy uses the day's slot
        return None

    def _traded(self, b, inst: str, setup: str, d0: float) -> bool:
        return bool(self.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ? AND "
                                      "instrument = ? AND setup = ? AND entry_ts >= ?",
                                      (b.id, inst, setup, d0))["n"])

    def summary(self) -> dict:
        out = super().summary()
        out["instruments"] = sorted(instruments())
        return out


_books: SyedBooks | None = None
_init_lock = threading.Lock()


def books() -> SyedBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = SyedBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.syed_books_enabled or st.instrument.upper() not in instruments():
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("syed books tick failed")


__all__ = ["STRATEGIES", "books", "on_tick", "signals", "bars3"]
