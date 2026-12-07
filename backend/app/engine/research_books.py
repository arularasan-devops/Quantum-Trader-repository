"""PAPER research-candidate books (``R-*``): the four uncapped NIFTY/SENSEX candidates from
the bid/ask replay (6 Nov - 3 Dec), run forward on the live feed with the replay rules unchanged.

* R-TREND_CONT_SENSEX  Trend Continuation on SENSEX, structural spot stop, hold to 15:15.
* R-BRK_RETEST_SENSEX  Breakout Retest on SENSEX, structural spot stop, hold to 15:15.
* R-ORB_NIFTY          ORB on NIFTY, premium stop 20% of the ask; once the bid is 10% up the
                       stop trails to keep 65% of the peak gain.
* R-EMA_PB_NIFTY       EMA Pullback on NIFTY, structural spot stop; once spot has moved one
                       risk unit the stop goes to entry spot, then trails one risk unit behind.

Signals come from completed 5-minute bars built from complete 1-minute futures candles (a bar
with a missing minute is skipped, never filled). Entry: 1 lot of the strike nearest spot at the
ask, only if ask >= 20 and spread <= 3%, at most 2 entries per book per day, one at a time, no
entry after 14:30. Exits at the bid, charges from option_costs, square-off 15:15. Not validated:
every candidate had fewer than 30 replay trades.

Ledger only (jr_book_trades / jr_book_signals / jr_book_daily, book ids R-*): no broker, no
order path, no LIVE state. Off unless ``QT_RESEARCH_BOOKS_ENABLED=true``.
"""
from __future__ import annotations

import json
import logging
import math
import threading

from app.config import settings
from app.engine.account_risk import ist_minutes
from app.engine.paper_books import Book, PaperBooks
from app.engine.strategy_books import _SB_DDL, RETRY_SEC, StrategyBooks
from app.journal.store import session_date
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

PREFIX = "R-"
MAX_QUOTE_AGE = 5.0   # seconds: an older bid/ask is never used as a fill
O915, SQ, LAST_ENTRY = 9 * 60 + 15, 15 * 60 + 15, 14 * 60 + 30
MIN_ASK, MAX_SPREAD, MAX_PER_DAY = 20.0, 0.03, 2
BOOKS = {  # book -> (instrument, strategy, exit)
    "TREND_CONT_SENSEX": ("SENSEX", "TREND_CONTINUATION", "EOD"),
    "BRK_RETEST_SENSEX": ("SENSEX", "BREAKOUT_RETEST", "EOD"),
    "ORB_NIFTY": ("NIFTY", "ORB", "PEAK35"),
    "EMA_PB_NIFTY": ("NIFTY", "EMA_PULLBACK", "FAST"),
}
STRATEGIES = list(BOOKS)
INSTRUMENTS = {v[0] for v in BOOKS.values()}
_DDL = ["CREATE TABLE IF NOT EXISTS rs_pos_meta (trade_id TEXT PRIMARY KEY, meta TEXT NOT NULL)"]


def _ema(prev, x, n):
    return x if prev is None else prev + 2 / (n + 1) * (x - prev)


def bars5(m1: dict) -> list[dict]:
    """{IST minute: (o, h, l, c)} -> completed 5m bars with indicators (completed bars only)."""
    out = []
    for s in range(O915, 15 * 60 + 30, 5):
        mins = [s + k for k in range(5)]
        if all(x in m1 for x in mins):
            out.append(dict(s=s, end=s + 5, o=m1[mins[0]][0], h=max(m1[x][1] for x in mins),
                            l=min(m1[x][2] for x in mins), c=m1[mins[-1]][3]))
    e9 = e21 = None
    trs, tp, closes = [], [], []
    for i, b in enumerate(out):
        e9, e21 = _ema(e9, b["c"], 9), _ema(e21, b["c"], 21)
        pc = out[i - 1]["c"] if i else b["o"]
        trs.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
        tp.append((b["h"] + b["l"] + b["c"]) / 3)
        closes.append(b["c"])
        w = closes[-20:]
        mu = sum(w) / len(w)
        sd = math.sqrt(sum((x - mu) ** 2 for x in w) / len(w))
        b.update(e9=e9, e21=e21, atr=sum(trs[-14:]) / len(trs[-14:]), vwap=sum(tp) / len(tp),
                 bbu=mu + 2 * sd, bbl=mu - 2 * sd, bw=(4 * sd / mu) if len(w) >= 20 else None, n=i + 1)
    return out


def signals(bs: list[dict]):
    """Yield (bar_index, +1 CE / -1 PE, strategy, structural spot stop). Same rules as the replay."""
    orb = [b for b in bs if b["s"] < O915 + 15]
    have_or = len(orb) == 3 and orb[-1]["s"] == O915 + 10
    orh = max(b["h"] for b in orb) if have_or else None
    orl = min(b["l"] for b in orb) if have_or else None
    broke = {1: False, -1: False}
    for i, b in enumerate(bs):
        if i == 0 or b["n"] < 5:
            continue
        p = bs[i - 1]
        if have_or and b["s"] >= O915 + 15:
            if b["c"] > orh and p["c"] <= orh:
                yield i, 1, "ORB", b["l"]
            if b["c"] < orl and p["c"] >= orl:
                yield i, -1, "ORB", b["h"]
            if broke[1] and b["l"] <= orh + 0.1 * b["atr"] and b["c"] > orh and b["c"] > b["o"]:
                yield i, 1, "BREAKOUT_RETEST", min(b["l"], orh - 0.1 * b["atr"])
            if broke[-1] and b["h"] >= orl - 0.1 * b["atr"] and b["c"] < orl and b["c"] < b["o"]:
                yield i, -1, "BREAKOUT_RETEST", max(b["h"], orl + 0.1 * b["atr"])
            if b["c"] > orh:
                broke[1] = True
            if b["c"] < orl:
                broke[-1] = True
        if (b["e9"] > b["e21"] and b["c"] > b["e21"] and b["l"] <= b["e9"] < b["c"] and b["c"] > b["o"]
                and p["l"] > p["e9"]):
            yield i, 1, "EMA_PULLBACK", b["l"]
        if (b["e9"] < b["e21"] and b["c"] < b["e21"] and b["h"] >= b["e9"] > b["c"] and b["c"] < b["o"]
                and p["h"] < p["e9"]):
            yield i, -1, "EMA_PULLBACK", b["h"]
        if i >= 6:
            w = bs[i - 6:i]
            if all(x["e9"] > x["e21"] and x["c"] > x["e21"] for x in w + [b]) and b["c"] > max(x["h"] for x in w):
                yield i, 1, "TREND_CONTINUATION", min(x["l"] for x in bs[i - 3:i + 1])
            if all(x["e9"] < x["e21"] and x["c"] < x["e21"] for x in w + [b]) and b["c"] < min(x["l"] for x in w):
                yield i, -1, "TREND_CONTINUATION", max(x["h"] for x in bs[i - 3:i + 1])


class ResearchBooks(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'R-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + _DDL:
            self.db.execute(ddl)
        cap = float(settings.research_books_capital)
        self.books = [Book(PREFIX + s, cap, "RISK") for s in STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._bar: dict[str, tuple] = {}
        self._pending: dict[str, list] = {}
        self._load()
        self._meta = {r["trade_id"]: json.loads(r["meta"]) for r in self.db.query("SELECT * FROM rs_pos_meta")}
        for b in self.books:
            self._refresh_realized(b)

    def _enabled(self) -> bool:
        return bool(settings.research_books_enabled)

    def _risk_pct(self) -> float:
        return 0.0

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Always 1 lot, as in the replay, if the book's own cash covers it."""
        if entry <= 0 or lot_size <= 0 or self.available(b) < entry * lot_size:
            return 0, 0.0
        return 1, round(max(0.0, entry - stop) * lot_size, 2) if stop > 0 else 0.0

    def _session_exit(self, p, now: float) -> str | None:
        if settings.hours_ignored():
            return None
        if session_date(p.entry_ts) != session_date(now):
            return "SQUARE-OFF (carried)"
        return "SQUARE-OFF 15:15" if ist_minutes(now) >= SQ else None

    @staticmethod
    def _candles(st, now: float) -> list:
        try:
            cs = st.provider.futures_candles_live(450) or []
        except Exception:
            return []
        day = session_date(now)
        return [c for c in cs if int(c.time) + 60 <= now and session_date(float(c.time)) == day]

    def _save(self, p, m: dict) -> None:
        self.db.execute("UPDATE jr_book_trades SET stop = ?, peak = ?, mark = ? WHERE trade_id = ?",
                        (p.stop, p.peak, p.mark, p.trade_id))
        self.db.execute("INSERT INTO rs_pos_meta (trade_id, meta) VALUES (?, ?) ON CONFLICT (trade_id) "
                        "DO UPDATE SET meta = excluded.meta", (p.trade_id, json.dumps(m)))
        self._meta[p.trade_id] = m

    # ---------------------------------------------------------------- exits
    def on_tick(self, st, decision, chain, now: float) -> None:
        if not self._enabled() or st.instrument.upper() not in INSTRUMENTS:
            return
        with self._lock:
            self._roll(now)
            inst = st.instrument.upper()
            quotes = {q.symbol: q for q in chain or []}
            cs = self._candles(st, now)
            for b in self.books:
                for p in [x for x in b.positions.values() if x.instrument == inst]:
                    q = quotes.get(p.option)
                    bid = float(getattr(q, "bid", 0) or 0) if q is not None else 0.0
                    bts = getattr(q, "book_ts", None)
                    if bid <= 0 or (bts is not None and now - float(bts) > MAX_QUOTE_AGE):
                        continue   # a stale book is never an exit price; retried next tick
                    reason = self._session_exit(p, now) or self._manage(p, bid, cs, now)
                    if reason:
                        self._close(b, p, bid, reason, now)
                        self.db.execute("DELETE FROM rs_pos_meta WHERE trade_id = ?", (p.trade_id,))
                        self._meta.pop(p.trade_id, None)
            self._entries(st, decision, quotes, now, cs)

    def _manage(self, p, bid: float, cs: list, now: float) -> str | None:
        m = self._meta.get(p.trade_id)
        if not m:
            return None
        p.mark = bid
        if m["exit"] == "PEAK35":   # premium rule, one bid per minute as in the replay
            minute = int(now) // 60
            if m.get("last_min") == minute:
                return None
            m["last_min"] = minute
            p.peak = max(p.peak, bid)
            if bid > p.stop and p.peak >= p.entry * 1.10:
                new = round(max(p.stop, p.peak - 0.35 * (p.peak - p.entry)), 2)
                if new > p.stop:
                    p.stop = new
                    m["trailing"] = True
                    self._save(p, m)
            if bid <= p.stop:
                return "PEAK TRAIL (kept 65%)" if m.get("trailing") else "STOP LOSS (20% premium)"
            return None
        p.peak = max(p.peak, bid)
        dirn, spot, risk = m["dirn"], m["spot"], m["risk"]
        stop, best, moved, reason = m["sstop"], m.get("best", m["spot"]), False, None
        for c in cs:   # spot rules on each completed 1-minute candle since entry
            t = int(c.time)
            if t < m["from_t"] or t <= m.get("last_t", -1) or ist_minutes(t) >= SQ:
                continue
            m["last_t"], moved = t, True
            if (float(c.low) <= stop) if dirn > 0 else (float(c.high) >= stop):
                reason = "SPOT TRAIL" if m.get("be") else "SPOT STOP"
                break
            if m["exit"] == "FAST":
                best = max(best, float(c.high)) if dirn > 0 else min(best, float(c.low))
                if dirn * (best - spot) >= risk:
                    m["be"] = True
                    stop = max(stop, spot, best - risk) if dirn > 0 else min(stop, spot, best + risk)
        if moved:
            m["sstop"], m["best"] = stop, best
            self._save(p, m)
        return reason

    # -------------------------------------------------------------- entries
    def _entries(self, st, d, quotes: dict, now: float, cs: list | None = None) -> None:
        inst = st.instrument.upper()
        self._retry_research(st, inst, quotes, now)
        cs = self._candles(st, now) if cs is None else cs
        m1, tmap = {}, {}
        for c in cs:
            mm = ist_minutes(float(c.time))
            if O915 <= mm < 15 * 60 + 30:
                m1[mm] = (float(c.open), float(c.high), float(c.low), float(c.close))
                tmap[mm] = int(c.time)
        bs = bars5(m1)
        if not bs:
            return
        last, day = bs[-1], session_date(now)
        if self._bar.get(inst) == (day, last["end"]):
            return
        self._bar[inst] = (day, last["end"])
        if ist_minutes(now) > last["end"] + 1:
            return   # an old bar (restart / gap): act only at the bar's own close
        t_close = tmap[last["end"] - 1] + 60
        sigs = [(dirn, s, ssl) for i, dirn, s, ssl in signals(bs) if i == len(bs) - 1]
        for name, (binst, strat, ex) in BOOKS.items():
            if binst != inst:
                continue
            for dirn, s, ssl in sigs:
                if s != strat:
                    continue
                item = dict(book=PREFIX + name, dirn=dirn, ssl=ssl, spot=last["c"], end=last["end"],
                            t_close=t_close, exit=ex, setup=f"{s} {'CE' if dirn > 0 else 'PE'}")
                if self._try(st, inst, quotes, item, now) == "stale":
                    self._pending.setdefault(inst, []).append(item)

    def _retry_research(self, st, inst: str, quotes: dict, now: float) -> None:
        keep = []
        for item in self._pending.get(inst, []):
            if now > item["t_close"] + RETRY_SEC:
                self._journal(self._by_id[item["book"]], st, inst, None, item["setup"], "SKIPPED",
                              "no fresh bid/ask after the signal candle close", now)
            elif self._try(st, inst, quotes, item, now) == "stale":
                keep.append(item)
        self._pending[inst] = keep

    def _today(self, b: Book, inst: str, now: float) -> int:
        r = self.db.query_one("SELECT COUNT(*) AS n FROM jr_book_trades WHERE book = ? AND instrument = ? "
                              "AND substr(entry_ts_iso, 1, 10) = ?", (b.id, inst, session_date(now)))
        return int((r or {}).get("n") or 0)

    def _try(self, st, inst: str, quotes: dict, item: dict, now: float) -> str | None:
        b = self._by_id[item["book"]]
        want = "CE" if item["dirn"] > 0 else "PE"
        q = None

        def skip(why: str) -> None:
            self._journal(b, st, inst, q, item["setup"], "SKIPPED", why, now)

        if item["end"] > LAST_ENTRY:
            return skip("after 14:30")
        if any(x.instrument == inst for x in b.positions.values()):
            return skip("already holding (one trade at a time)")
        if self._today(b, inst, now) >= MAX_PER_DAY:
            return skip("2 entries already today")
        if not st._feed_ready():
            return "stale"
        step = float(get_spec(inst).strike_step or 0)
        k = round(item["spot"] / step) * step if step > 0 else 0.0
        q = next((x for x in quotes.values() if x.option_type.value == want
                  and abs(float(x.strike or 0) - k) < 1e-6), None)
        if q is None:
            return skip(f"no {want} quote at strike {k:g}")
        bts = getattr(q, "book_ts", None)
        if bts is not None and (float(bts) < item["t_close"] or now - float(bts) > MAX_QUOTE_AGE):
            return "stale"
        bid, ask = float(q.bid or 0), float(q.ask or 0)
        if ask < MIN_ASK or bid <= 0 or (ask - bid) / ask > MAX_SPREAD:
            return skip(f"bid {bid:g} / ask {ask:g}: needs ask >= 20 and spread <= 3%")
        if item["exit"] == "PEAK35":
            stop, meta, note = round(ask * 0.8, 2), {"exit": "PEAK35"}, " · stop 20% of premium"
        else:
            risk = item["dirn"] * (item["spot"] - item["ssl"])
            if risk <= 0:
                return skip("structural stop is not beyond spot")
            stop = 0.0
            meta = {"exit": item["exit"], "dirn": item["dirn"], "spot": item["spot"], "sstop": item["ssl"],
                    "risk": risk, "from_t": max(item["t_close"], int(now) // 60 * 60)}
            note = f" · spot {item['spot']:g}, spot stop {item['ssl']:g}"
        self._open_long(b, st, inst, q, stop, None, None, None, item["setup"], None, now, note)
        p = next((x for x in b.positions.values() if x.instrument == inst), None)
        if p is not None and p.trade_id not in self._meta:
            self._save(p, meta)
        return None

    def summary(self) -> dict:
        out = super().summary()
        out["instruments"] = sorted(INSTRUMENTS)
        return out


_books: ResearchBooks | None = None
_init_lock = threading.Lock()


def books() -> ResearchBooks:
    global _books
    with _init_lock:
        if _books is None:
            _books = ResearchBooks()
        return _books


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.research_books_enabled or st.instrument.upper() not in INSTRUMENTS:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("research books tick failed")


__all__ = ["STRATEGIES", "BOOKS", "books", "on_tick", "signals", "bars5"]
