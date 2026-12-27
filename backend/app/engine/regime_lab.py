"""PAPER NIFTY/SENSEX Regime Lab: 6 strategies x 2 instruments = 12 independent M-* books.

Books ``M-<INSTRUMENT>-<STRATEGY>`` (strategies in analysis/regime_lab_core.STRATEGIES):
each has its own ₹2,50,000 (``regime_lab_capital``), balance, open position (one at most),
P&L, charges, ledger rows (``jr_book_trades``), signal journal, daily report, execution
detail (``ml_exec``) and CSVs. Exactly one lot per trade, lot size from the instrument
master. No profit lock, loss lock, averaging, pyramiding or dynamic sizing.

Signals: completed 5-minute futures bars only (the live index has no candles or volume in
this feed); 09:15-09:30 is observation (opening range), entries only after 09:30 and only
in the strategy's own regime; UNCERTAIN never trades. Every completed bar writes a Market
Intelligence snapshot (``ml_intel``) that the signal and trade rows link to.

Execution: the ATM option of the signal side at a FRESH ask + slippage (entry) and a FRESH
bid - slippage (exit); a stale, missing, crossed, too-wide or too-thin book is refused and
the reason journalled. Stops/targets/trails are on the underlying; the option bid carries
an emergency stop. Ledger only: no broker, no order path, no LIVE state is read or written.
Off unless ``QT_REGIME_LAB_ENABLED=true``.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from types import SimpleNamespace

from app.analysis import regime_lab_core as C
from app.config import settings
from app.engine.paper_books import Book, PaperBooks, Pos
from app.engine.strategy_books import _SB_DDL, StrategyBooks
from app.journal.store import iso, session_date, stable_id
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

PREFIX = "M-"
INSTRUMENTS = C.INSTRUMENTS
CANDLES = 3000          # 1-minute futures candles (~8 sessions) for EMA50/ADX warm-up and RVOL
RETRY_SEC = 90          # a signal whose fresh executable quote does not arrive in 90 s is skipped
BAR_POLL_SEC = 10       # candle re-read cadence; a late REST candle is seen within 10 s
THIN_BID_WAIT = 30      # s to wait for a top bid that carries a full lot before filling the lot anyway (flagged)
LATE_R = 0.5            # refuse when the underlying already moved > 0.5R from the signal close

_DDL = [
    """CREATE TABLE IF NOT EXISTS ml_exec (
        trade_id TEXT PRIMARY KEY, book TEXT, instrument TEXT, strategy TEXT, day TEXT, side TEXT,
        signal_id TEXT, intel_id TEXT, signal_ts DOUBLE PRECISION, signal_bar_end TEXT, regime TEXT,
        regime_reason TEXT, setup_reason TEXT, stop_method TEXT, exit_mode TEXT,
        signal_close DOUBLE PRECISION, atr DOUBLE PRECISION, entry_ts DOUBLE PRECISION, entry_ts_iso TEXT,
        entry_spot DOUBLE PRECISION, initial_stop_spot DOUBLE PRECISION, stop_spot DOUBLE PRECISION,
        target_spot DOUBLE PRECISION, expiry TEXT, strike DOUBLE PRECISION, option_symbol TEXT,
        lot_size INTEGER, entry_bid DOUBLE PRECISION, entry_ask DOUBLE PRECISION,
        entry_spread_pct DOUBLE PRECISION, entry_bid_size INTEGER, entry_ask_size INTEGER,
        entry_quote_age DOUBLE PRECISION, entry_fill DOUBLE PRECISION, slippage DOUBLE PRECISION,
        signal_to_entry_sec DOUBLE PRECISION, trail_json TEXT, trade_state TEXT,
        mfe_spot DOUBLE PRECISION, mae_spot DOUBLE PRECISION, mfe_premium DOUBLE PRECISION,
        mae_premium DOUBLE PRECISION, exit_trigger TEXT, exit_trigger_spot DOUBLE PRECISION,
        exit_trigger_ts DOUBLE PRECISION, exit_bid DOUBLE PRECISION, exit_ask DOUBLE PRECISION,
        exit_spread_pct DOUBLE PRECISION, exit_quote_age DOUBLE PRECISION, exit_fill DOUBLE PRECISION,
        exit_spot DOUBLE PRECISION, exit_ts_iso TEXT, gross_pnl DOUBLE PRECISION, charges DOUBLE PRECISION,
        net_pnl DOUBLE PRECISION, spread_cost DOUBLE PRECISION, slippage_cost DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS ml_intel (
        id TEXT PRIMARY KEY, ts DOUBLE PRECISION, day TEXT, instrument TEXT, bar_end TEXT,
        regime TEXT, regime_reason TEXT, data_quality TEXT, data TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_ml_intel_inst ON ml_intel (instrument, day)",
    """CREATE TABLE IF NOT EXISTS ml_seen (
        book TEXT NOT NULL, signal_id TEXT NOT NULL, ts DOUBLE PRECISION, status TEXT,
        PRIMARY KEY (book, signal_id))""",
]

NA = "NOT AVAILABLE"
# Fields the Angel feed carries but this provider does not keep yet, or that no source gives.
_NOT_CAPTURED = {
    "index_spot_live": "index token not subscribed; futures used for analysis",
    "total_buy_sell_qty": "in SNAP_QUOTE but dropped by the provider (probe pending)",
    "depth_levels_2_5": "in SNAP_QUOTE but dropped by the provider (probe pending)",
    "order_counts": "in SNAP_QUOTE but dropped by the provider (probe pending)",
    "last_traded_qty": "in QUOTE/SNAP_QUOTE but dropped by the provider (probe pending)",
    "aggressive_buy_sell": "no trade-side field from Angel; not estimated",
    "cvd": "needs reliable trade-side classification; not available",
    "order_add_cancel": "not published by Angel",
}


def book_id(inst: str, strategy: str) -> str:
    return f"{PREFIX}{inst}-{strategy}"


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _num(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


class RegimeLab(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'M-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + _DDL:
            self.db.execute(ddl)
        cap = float(settings.regime_lab_capital)
        self.books = [Book(book_id(i, s), cap, "1 LOT") for i in INSTRUMENTS for s in C.STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._pending: dict[str, dict] = {}
        self._bars: dict[str, dict] = {}        # inst -> {key, bars, day_bars, regimes, sigs, intel}
        self._last_bar: dict[str, float] = {}
        self._reject: dict[str, str] = {}
        self._live: dict[str, dict] = {}
        self._load()
        self._exec = {r["trade_id"]: dict(r) for r in self.db.query("SELECT * FROM ml_exec")}
        self._trades: dict[str, C.Trade] = {}
        for tid, r in self._exec.items():
            if r.get("trade_state") and not r.get("exit_fill"):
                try:
                    self._trades[tid] = C.Trade.restore(json.loads(r["trade_state"]))
                except Exception:  # noqa: BLE001
                    _log.exception("regime lab: cannot restore trade %s", tid)
        for b in self.books:
            self._refresh_realized(b)

    # --------------------------------------------------------------- config
    def _enabled(self) -> bool:
        return bool(settings.regime_lab_enabled)

    def _risk_pct(self) -> float:
        return 0.0

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Exactly 1 lot, if this book's own available cash covers it; never more."""
        if entry <= 0 or lot_size <= 0 or self.available(b) < entry * lot_size:
            return 0, 0.0
        return 1, 0.0

    @staticmethod
    def _slip() -> float:
        return max(0.0, float(settings.regime_lab_slippage))

    @staticmethod
    def _fresh(q, now: float, after: float | None = None) -> bool:
        bts = getattr(q, "book_ts", None) if q is not None else None
        if bts is None:
            return str(settings.data_provider).lower() == "simulated"
        return now - float(bts) <= float(settings.regime_lab_max_quote_age) and (after is None or float(bts) >= after)

    def _save_exec(self, tid: str, **kw) -> None:
        row = self._exec.setdefault(tid, {"trade_id": tid})
        row.update(kw)
        cols = list(row)
        self.db.execute(
            f"INSERT INTO ml_exec ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT (trade_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols if c != 'trade_id')}",
            tuple(row[c] for c in cols))

    def _journal_lab(self, b: Book, inst: str, q, setup: str, action: str, reason: str, now: float,
                     regime: str, stop=None, target=None) -> None:
        sym = getattr(q, "symbol", None)
        self.db.execute(
            "INSERT INTO jr_book_signals (id, ts, ts_iso, day, book, instrument, option_symbol, setup, "
            "regime, confidence, bid, ask, stop, target1, action, reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
            (stable_id("mlsig", b.id, inst, sym, setup, action, int(now)), now, iso(now), session_date(now),
             b.id, inst, sym, setup, regime, None,
             _num(getattr(q, "bid", None)) or None, _num(getattr(q, "ask", None)) or None,
             stop, target, action, reason))
        if action != "TAKEN":
            self._reject[b.id] = f"{iso(now)[11:19]} {reason}"
        self._daily(b.id, session_date(now), now)

    def _seen(self, bid: str, sid: str) -> bool:
        return self.db.query_one("SELECT 1 AS x FROM ml_seen WHERE book = ? AND signal_id = ?", (bid, sid)) is not None

    def _mark_seen(self, bid: str, sid: str, status: str, now: float) -> None:
        self.db.execute("INSERT INTO ml_seen (book, signal_id, ts, status) VALUES (?,?,?,?) "
                        "ON CONFLICT (book, signal_id) DO NOTHING", (bid, sid, now, status))

    # --------------------------------------------------------------- market
    def _spot(self, st) -> float:
        p = st.provider
        v = _num(getattr(p, "_spot", None))
        if not v:
            try:
                v = _num(p.futures_price())
            except Exception:  # noqa: BLE001
                v = None
        return float(v or 0.0)

    def _update_bars(self, st, inst: str, now: float) -> dict | None:
        # Re-read candles every BAR_POLL_SEC (a REST candle can land well after its minute closed);
        # indicators/regimes/signals are recomputed only when the completed minutes changed.
        key = int(now) // BAR_POLL_SEC
        cur = self._bars.get(inst)
        if cur and cur["key"] == key:
            return cur
        try:
            cs = st.provider.futures_candles_live(CANDLES) or []
        except Exception:  # noqa: BLE001
            cs = []
        m1 = [(float(c.time), float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume or 0))
              for c in cs if float(c.time) + 60 <= now]
        sig_m1 = (hash(tuple(m1)), session_date(now))   # any corrected candle forces a recompute
        if cur and cur.get("sig_m1") == sig_m1:
            cur["key"] = key
            return cur
        if not m1:
            self._bars[inst] = dict(key=key, bars=[], day_bars=[], regimes=[], sigs=[], m1=[], note="no futures candles")
            return self._bars[inst]
        bars = C.enrich(C.build_bars(m1, 5, now))
        day = session_date(now)
        day_bars = [x for x in bars if x["day"] == day]
        P = C.PARAMS[inst]
        regimes = C.regimes_for_day(day_bars, P) if day_bars else []
        sigs = C.detect(day_bars, regimes, P) if day_bars else []
        self._bars[inst] = dict(key=key, bars=bars, day_bars=day_bars, regimes=regimes, sigs=sigs, m1=m1, note="",
                                sig_m1=sig_m1)
        return self._bars[inst]

    def _book_l1(self, q) -> dict:
        if q is None:
            return dict(bid=None, ask=None, spread=None, spread_pct=None, bid_size=None, ask_size=None,
                        imbalance=None, age=None)
        bid, ask = _num(q.bid) or 0, _num(q.ask) or 0
        bs, as_ = getattr(q, "bid_size", None), getattr(q, "ask_size", None)
        bts = getattr(q, "book_ts", None)
        ok = bid > 0 and ask >= bid
        return dict(symbol=q.symbol, strike=_num(q.strike), bid=bid or None, ask=ask or None,
                    spread=round(ask - bid, 2) if ok else None,
                    spread_pct=round((ask - bid) / ask * 100, 3) if ok and ask else None,
                    bid_size=bs, ask_size=as_,
                    imbalance=round((bs - as_) / (bs + as_), 3) if bs is not None and as_ is not None and bs + as_ > 0 else None,
                    volume=getattr(q, "volume", None), oi=getattr(q, "oi", None),
                    age=round(time.time() - float(bts), 2) if bts is not None else None)

    def _atm(self, quotes: dict, spot: float, typ: str, now: float):
        """ATM by put-call parity at the strike nearest the futures (removes the futures
        premium); the futures price when either side lacks a fresh two-sided book."""
        inst_step = None
        ks = sorted({float(q.strike) for q in quotes.values() if float(q.strike or 0) > 0})
        if not ks or spot <= 0:
            return None, None, "none"
        if len(ks) > 1:
            inst_step = min(b - a for a, b in zip(ks, ks[1:]) if b > a)
        k0 = min(ks, key=lambda k: (abs(k - spot), k))
        ce = next((q for q in quotes.values() if float(q.strike or 0) == k0 and q.option_type.value == "CE"), None)
        pe = next((q for q in quotes.values() if float(q.strike or 0) == k0 and q.option_type.value == "PE"), None)
        synth, src = None, "futures"
        if ce is not None and pe is not None and all(
                float(x.bid or 0) > 0 and float(x.ask or 0) >= float(x.bid or 0) and self._fresh(x, now) for x in (ce, pe)):
            synth = k0 + (float(ce.bid) + float(ce.ask)) / 2 - (float(pe.bid) + float(pe.ask)) / 2
            src = "parity"
        ref = synth if synth is not None else spot
        k = min(ks, key=lambda x: (abs(x - ref), x)) if inst_step else k0
        q = next((x for x in quotes.values() if abs(float(x.strike or 0) - k) < 1e-6 and x.option_type.value == typ), None)
        return q, synth, src

    def _fut_l1(self, st) -> dict:
        p = st.provider
        fut = getattr(p, "_future", None)
        q = (getattr(p, "_quotes", {}) or {}).get(getattr(fut, "token", None)) if fut else None
        if not q:
            return dict(available=False, note=NA)
        bid, ask, bs, as_ = q.get("bid"), q.get("ask"), q.get("bid_size"), q.get("ask_size")
        bts = q.get("book_ts")
        return dict(available=True, symbol=getattr(fut, "symbol", None), ltp=q.get("ltp"), oi=q.get("oi"),
                    volume=q.get("volume"), bid=bid, ask=ask, bid_size=bs, ask_size=as_,
                    spread=round(ask - bid, 2) if bid and ask and ask >= bid else None,
                    imbalance=round((bs - as_) / (bs + as_), 3) if bs is not None and as_ is not None and bs + as_ > 0 else None,
                    book_age=round(time.time() - float(bts), 2) if bts else None,
                    expiry=str(getattr(fut, "expiry", "") or "") or None)

    def _intel(self, st, inst: str, quotes: dict, spot: float, now: float) -> dict:
        """Current Market Intelligence for one instrument. Missing = NOT AVAILABLE, never filled."""
        bx = self._bars.get(inst) or {}
        day_bars, regimes = bx.get("day_bars") or [], bx.get("regimes") or []
        m1 = bx.get("m1") or []
        out: dict = dict(instrument=inst, ts=now, ts_iso=iso(now), spot_source="futures LTP (index not subscribed)",
                         spot=spot or None)
        last5 = day_bars[-1] if day_bars else None
        if last5:
            reg, why = regimes[-1]
            out.update(regime=reg, regime_reason=why, bar_end=_hhmm(last5["end"]))
            out["ind"] = {k: (round(last5[k], 2) if isinstance(last5.get(k), float) else last5.get(k))
                          for k in ("e9", "e20", "e50", "atr", "adx", "pdi", "mdi", "slope50", "vwap", "rvol", "v")}
            out["ind"]["vwap"] = out["ind"]["vwap"] if last5.get("vwap") is not None else NA
            out["ind"]["rvol"] = out["ind"]["rvol"] if last5.get("rvol") is not None else NA
            out["ind"]["volume_valid"] = bool(last5.get("vol_ok"))
            orh, orl = C.opening_range(day_bars)
            out["opening_range"] = dict(orh=orh, orl=orl) if orh is not None else NA
        else:
            out.update(regime=C.UNC, regime_reason=bx.get("note") or "no completed 5-minute bar today", bar_end=None)
        candles = {}
        for tf in (1, 3, 5):
            bs = C.build_bars(m1[-400:], tf, now) if m1 else []
            bs = [x for x in bs if x["day"] == session_date(now)]
            if bs:
                x = bs[-1]
                atr = last5.get("atr") if last5 else None
                candles[f"{tf}m"] = dict(end=_hhmm(x["end"]), o=x["o"], h=x["h"], l=x["l"], c=x["c"],
                                         volume=x["v"] if x["vol_ok"] else NA,
                                         **C.candle_metrics(x, atr * (tf / 5) ** 0.5 if atr else None),
                                         bull_run=None, bear_run=None)
            else:
                candles[f"{tf}m"] = NA
        if last5:
            candles["5m"]["bull_run"], candles["5m"]["bear_run"] = last5.get("bull_run"), last5.get("bear_run")
        out["candles"] = candles
        out["futures"] = self._fut_l1(st)
        ce, _, _ = self._atm(quotes, spot, "CE", now)
        pe, synth, src = self._atm(quotes, spot, "PE", now)
        out["options"] = dict(ce=self._book_l1(ce), pe=self._book_l1(pe), atm_source=src,
                              synthetic_spot=round(synth, 2) if synth else None)
        try:
            from app.analysis import intelligence as intel
            vix, _ = intel.cached_context()
            out["india_vix"] = dict(last=vix.last, change_pct=vix.change_pct, level=vix.level) if vix.available else NA
        except Exception:  # noqa: BLE001
            out["india_vix"] = NA
        out["news"] = self._news(st, now)
        try:
            from app.analysis import events
            out["events"] = [dict(ts=e.ts, ts_iso=iso(e.ts), name=e.name, category=e.category, impact=e.impact,
                                  scheduled=True) for e in events.upcoming(int(now), 3, "equity")[:5]]
        except Exception:  # noqa: BLE001
            out["events"] = NA
        try:
            h = st._feed_health()
            out["feed"] = dict(mode=h.mode, live=h.live, state=h.state, source=h.source, ws=h.ws_connected,
                               underlying_age=h.underlying_age_sec, option_age=h.option_age_sec,
                               ready=bool(st._feed_ready()))
        except Exception:  # noqa: BLE001
            out["feed"] = NA
        out["not_available"] = dict(_NOT_CAPTURED)
        return out

    @staticmethod
    def _news(st, now: float):
        """Headlines with publish and receive time. Simulated items are never shown as live news."""
        src = str(settings.news_source or "").lower()
        if src != "rss":
            return dict(status=NA, note=f"news_source={src or 'simulated'}: no live news feed configured")
        try:
            from app.analysis import rss_news
            items = rss_news.fetch() or []
        except Exception:  # noqa: BLE001
            items = []
        seen, rows = set(), []
        for n in sorted(items, key=lambda x: -int(x.time)):
            k = n.headline.strip().lower()
            if k in seen:
                continue
            seen.add(k)
            rows.append(dict(published=iso(n.time), received=iso(now), source=n.source, headline=n.headline,
                             category=n.category, sentiment=getattr(n.sentiment, "value", str(n.sentiment)),
                             impact="HIGH" if abs(n.impact) >= 0.6 else "MEDIUM" if abs(n.impact) >= 0.3 else "LOW",
                             delay_sec=round(now - n.time)))
            if len(rows) >= 8:
                break
        return dict(status="RSS", items=rows, note="news is context only and never triggers an entry")

    def _snapshot(self, st, inst: str, quotes: dict, spot: float, now: float) -> str | None:
        """Persist one intelligence snapshot per completed 5-minute bar; returns its id."""
        bx = self._bars.get(inst) or {}
        db = bx.get("day_bars") or []
        if not db:
            return None
        last = db[-1]
        sid = stable_id("mlintel", inst, last["t_end"])
        if self._last_bar.get(inst) == last["t_end"]:
            return sid
        self._last_bar[inst] = last["t_end"]
        intel = self._intel(st, inst, quotes, spot, now)
        dq = "OK" if isinstance(intel.get("feed"), dict) and intel["feed"].get("ready") else "FEED NOT READY"
        if last.get("gap_before") and last["s"] != C.O915:
            dq = "MISSING BAR"
        self.db.execute(
            "INSERT INTO ml_intel (id, ts, day, instrument, bar_end, regime, regime_reason, data_quality, data) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
            (sid, now, session_date(now), inst, _hhmm(last["end"]), intel["regime"], intel["regime_reason"], dq,
             json.dumps(intel, default=str)))
        return sid

    # ---------------------------------------------------------------- ticks
    def on_tick(self, st, decision, chain, now: float) -> None:
        inst = str(st.instrument).upper()
        if not self._enabled() or inst not in INSTRUMENTS:
            return
        with self._lock:
            self._roll(now)
            quotes = {q.symbol: q for q in chain or []}
            spot = self._spot(st)
            bx = self._update_bars(st, inst, now)
            intel_id = self._snapshot(st, inst, quotes, spot, now)
            if now - self._live.get(inst, {}).get("ts", 0) >= 5:
                self._live[inst] = self._intel(st, inst, quotes, spot, now)
            self._exits(st, inst, quotes, spot, bx, now)
            self._entries(st, inst, quotes, spot, bx, intel_id, now)

    def _exits(self, st, inst: str, quotes: dict, spot: float, bx: dict, now: float) -> None:
        m = C.minute(now)
        for b in self.books:
            for p in [x for x in b.positions.values() if x.instrument == inst]:
                ex = self._exec.get(p.trade_id) or {}
                tr = self._trades.get(p.trade_id)
                q = quotes.get(p.option) or self._held_quote(st, p.option)
                bid = (_num(getattr(q, "bid", None)) or 0.0) if q is not None else 0.0
                fresh = bid > 0 and self._fresh(q, now)
                trig = ex.get("exit_trigger")
                if not trig and tr is None:   # restored without its trade state: exit at the next fresh bid
                    trig = "RECOVERY EXIT (no trade state)"
                    self._save_exec(p.trade_id, book=b.id, instrument=inst, option_symbol=p.option,
                                    exit_trigger=trig, exit_trigger_spot=spot or None, exit_trigger_ts=now)
                if fresh:
                    p.mark = bid
                    p.peak = max(p.peak, bid)
                if not trig and tr is not None:
                    hours = not settings.hours_ignored()
                    if hours and session_date(p.entry_ts) != session_date(now):
                        trig = "SQUARE-OFF (carried)"
                    elif hours and m >= C.TIME_EXIT:
                        trig = f"TIME EXIT {_hhmm(C.TIME_EXIT)}"
                    else:
                        for x in (bx or {}).get("day_bars") or []:
                            if x["t_end"] > float(getattr(tr, "bar_seen", 0) or tr.entry_t) and x["t_end"] <= now:
                                reg = dict(zip([y["t_end"] for y in bx["day_bars"]], [r[0] for r in bx["regimes"]])).get(x["t_end"], C.UNC)
                                why = tr.on_bar(x, reg)
                                tr.bar_seen = x["t_end"]
                                self._save_exec(p.trade_id, stop_spot=round(tr.stop, 2), trail_json=json.dumps(tr.trail),
                                                trade_state=json.dumps(tr.state()))
                                if why:
                                    trig = why
                                    break
                        if not trig and spot > 0 and st._feed_ready():
                            hit = tr.on_price(spot, spot)
                            if hit:
                                trig = f"{hit[0]} ({inst} {spot:g} vs {hit[1]:.2f})"
                        if not trig and fresh:
                            trig = tr.on_premium(bid)
                    self._track(p, tr, spot, bid if fresh else None)
                    if trig:
                        self._save_exec(p.trade_id, exit_trigger=trig, exit_trigger_spot=spot or None, exit_trigger_ts=now)
                if not trig:
                    continue
                if not fresh:
                    continue   # a stale or missing bid is never an exit price; retried next tick
                bsz = getattr(q, "bid_size", None)
                if bsz is not None and int(bsz) < p.qty:
                    if now - float(self._exec.get(p.trade_id, {}).get("exit_trigger_ts") or now) < THIN_BID_WAIT:
                        continue   # top bid smaller than 1 lot: wait for a bid that carries the lot
                    trig = f"{trig} (thin bid {int(bsz)} < {p.qty})"
                ask = _num(getattr(q, "ask", None)) or 0.0
                fill = round(max(0.05, bid - self._slip()), 2)
                mid = (bid + ask) / 2 if ask >= bid > 0 else bid
                bts = getattr(q, "book_ts", None)
                ea, eb = float(ex.get("entry_ask") or 0), float(ex.get("entry_bid") or 0)
                self._close(b, p, fill, trig, now)
                r = self.db.query_one("SELECT gross_pnl, costs, net_pnl FROM jr_book_trades WHERE trade_id = ?",
                                      (p.trade_id,)) or {}
                self._save_exec(p.trade_id, exit_bid=bid, exit_ask=ask or None,
                                exit_spread_pct=round((ask - bid) / ask * 100, 3) if ask > 0 else None,
                                exit_quote_age=round(now - float(bts), 2) if bts is not None else None,
                                exit_fill=fill, exit_spot=spot or None, exit_ts_iso=iso(now),
                                gross_pnl=r.get("gross_pnl"), charges=r.get("costs"), net_pnl=r.get("net_pnl"),
                                spread_cost=round(((ea - eb) / 2 + (mid - bid)) * p.qty, 2),
                                slippage_cost=round((float(ex.get("slippage") or 0) + (bid - fill)) * p.qty, 2),
                                trade_state=json.dumps(tr.state()) if tr else ex.get("trade_state"))
                self._trades.pop(p.trade_id, None)

    @staticmethod
    def _held_quote(st, symbol: str):
        """Quote for a held strike that has left the ATM chain window, from the provider's own cache."""
        pv = getattr(st, "provider", None)
        inst = next((o for o in getattr(pv, "_options", None) or [] if getattr(o, "symbol", None) == symbol), None)
        q = (getattr(pv, "_quotes", None) or {}).get(getattr(inst, "token", None)) if inst is not None else None
        if not q:
            return None
        return SimpleNamespace(symbol=symbol, bid=q.get("bid"), ask=q.get("ask"), bid_size=q.get("bid_size"),
                               ask_size=q.get("ask_size"), book_ts=q.get("book_ts"))

    def _track(self, p: Pos, tr: C.Trade, spot: float, bid: float | None) -> None:
        ex = self._exec.get(p.trade_id) or {}
        upd = {}
        if spot > 0:
            fav = (spot - tr.entry) * tr.dirn
            if ex.get("mfe_spot") is None or fav > float(ex["mfe_spot"]):
                upd["mfe_spot"] = round(fav, 2)
            if ex.get("mae_spot") is None or fav < float(ex["mae_spot"]):
                upd["mae_spot"] = round(fav, 2)
        if bid:
            d = bid - p.entry
            if ex.get("mfe_premium") is None or d > float(ex["mfe_premium"]):
                upd["mfe_premium"] = round(d, 2)
            if ex.get("mae_premium") is None or d < float(ex["mae_premium"]):
                upd["mae_premium"] = round(d, 2)
        if upd:
            upd["trade_state"] = json.dumps(tr.state())
            self._save_exec(p.trade_id, **upd)

    # -------------------------------------------------------------- entries
    def _entries(self, st, inst: str, quotes: dict, spot: float, bx: dict, intel_id, now: float) -> None:
        if not bx or not bx.get("sigs"):
            return
        regimes = bx["regimes"]
        for sig in bx["sigs"]:
            bid_ = book_id(inst, sig["strategy"])
            b = self._by_id[bid_]
            sid = stable_id("mlsignal", bid_, sig["t"], sig["dirn"])
            item = self._pending.get(bid_)
            if item is not None and item["sid"] == sid:
                self._attempt(st, b, inst, quotes, spot, item, now)
                continue
            if self._seen(bid_, sid):
                continue
            label = C.STRATEGIES[sig["strategy"]]["label"]
            setup = (f"{label} {sig['side']} · bar {_hhmm(sig['end'] - 5)}-{_hhmm(sig['end'])} · {sig['reason']}")
            regime_reason = regimes[sig["j"]][1]
            if now > sig["t"] + RETRY_SEC:
                self._mark_seen(bid_, sid, "MISSED", now)
                self._journal_lab(b, inst, None, setup, "SKIPPED",
                                  "missed: the Lab was not running at this bar close", now, sig["regime"])
                continue
            if item is not None:          # an older pending signal is superseded by a newer one
                self._mark_seen(bid_, item["sid"], "SUPERSEDED", now)
                self._journal_lab(b, inst, None, item["setup"], "SKIPPED", "superseded by a newer signal", now,
                                  item["sig"]["regime"])
            self._pending[bid_] = item = dict(sid=sid, sig=sig, setup=setup, intel_id=intel_id,
                                              regime_reason=regime_reason)
            self._attempt(st, b, inst, quotes, spot, item, now)

    def _attempt(self, st, b: Book, inst: str, quotes: dict, spot: float, item: dict, now: float) -> None:
        sig, setup = item["sig"], item["setup"]
        stop_m, mode = C.VARIANTS[(sig["strategy"], inst)]

        def done(status: str, why: str, q=None) -> None:
            self._pending.pop(b.id, None)
            self._mark_seen(b.id, item["sid"], status, now)
            self._journal_lab(b, inst, q, setup, "SKIPPED", why, now, sig["regime"])

        if sig["regime"] == C.UNC or sig["regime"] not in C.STRATEGIES[sig["strategy"]]["regimes"]:
            return done("REJECTED", f"regime {sig['regime']} not allowed")
        if any(x.instrument == inst for x in b.positions.values()):
            return done("REJECTED", "book already holds a position (max one open)")
        last_exit = self.db.query_one("SELECT MAX(exit_ts) AS t FROM jr_book_trades WHERE book = ?", (b.id,)) or {}
        if last_exit.get("t") and float(last_exit["t"]) >= sig["t"]:
            return done("REJECTED", "signal bar closed before the last exit (no re-entry from an old bar)")
        if now > sig["t"] + RETRY_SEC:
            return done("NO_QUOTE", f"no fresh executable quote within {RETRY_SEC} s of the bar close")
        if not st._feed_ready() or spot <= 0:
            self._reject[b.id] = f"{iso(now)[11:19]} waiting: feed not ready / no futures price"
            return
        q, synth, src = self._atm(quotes, spot, sig["side"], now)
        if q is None:
            self._reject[b.id] = f"{iso(now)[11:19]} waiting: no ATM {sig['side']} in the chain"
            return
        if not self._fresh(q, now, after=sig["t"]):
            self._reject[b.id] = f"{iso(now)[11:19]} waiting: ATM {sig['side']} book stale"
            return
        bid, ask = _num(q.bid) or 0.0, _num(q.ask) or 0.0
        if bid <= 0 or ask < bid:
            return done("REJECTED", f"invalid book bid {bid:g} ask {ask:g}", q)
        spread_pct = (ask - bid) / ask * 100
        if spread_pct > float(settings.regime_lab_max_spread_pct):
            return done("REJECTED", f"spread {spread_pct:.2f}% > {settings.regime_lab_max_spread_pct:g}%", q)
        lot_size = int(getattr(q, "lot_size", None) or get_spec(inst).lot_size or 0)
        as_ = getattr(q, "ask_size", None)
        if as_ is not None and int(as_) < lot_size:
            return done("REJECTED", f"ask size {as_} < 1 lot ({lot_size})", q)
        stop = float(sig["stops"][stop_m])
        R = (sig["entry_ref"] - stop) * sig["dirn"]
        if (spot - stop) * sig["dirn"] <= 0:
            return done("REJECTED", f"{inst} {spot:g} already through the stop {stop:g}", q)
        if abs(spot - sig["entry_ref"]) > LATE_R * R:
            return done("REJECTED", f"late: {inst} {spot:g} moved {abs(spot - sig['entry_ref']):.1f} pts "
                                    f"(> {LATE_R:g}R) from the signal close {sig['entry_ref']:g}", q)
        fill = round(ask + self._slip(), 2)
        lots, _ = self.size(b, fill, 0.0, lot_size)
        if lots != 1:
            return done("REJECTED", "own capital cannot carry 1 lot", q)
        tid = stable_id("mlab", b.id, q.symbol, int(now))
        tr = C.Trade(sig, stop_m, mode, spot, fill)
        p = Pos(tid, inst, q.symbol, lot_size, 1, fill, 0.0, None, None, None, now, fill, mark=bid)

        class _D:
            entry_trigger = setup
            confidence = None

        class _S:
            _last_market_status = sig["regime"]
        tgt = round(tr.target, 2) if tr.target is not None else None
        note = (f"ask {ask:g} bid {bid:g} +slip {self._slip():g} · {inst} {spot:g} · stop {tr.stop:.2f} "
                f"({stop_m}) · {'target ' + format(tgt, 'g') if tgt else 'no fixed target'} · exit {mode} · ATM {src}")
        self._open(b, _S, _D, p, {"stop": 0.0, "t1": None, "t2": None, "t3": None}, round(tr.R * lot_size, 2), note, now)
        bts = getattr(q, "book_ts", None)
        self._trades[tid] = tr
        self._save_exec(tid, book=b.id, instrument=inst, strategy=sig["strategy"], day=session_date(now),
                        side=sig["side"], signal_id=item["sid"], intel_id=item["intel_id"], signal_ts=sig["t"],
                        signal_bar_end=_hhmm(sig["end"]), regime=sig["regime"], regime_reason=item["regime_reason"],
                        setup_reason=sig["reason"], stop_method=stop_m, exit_mode=mode,
                        signal_close=sig["entry_ref"], atr=round(sig["atr"], 3), entry_ts=now, entry_ts_iso=iso(now),
                        entry_spot=spot, initial_stop_spot=round(tr.stop, 2), stop_spot=round(tr.stop, 2),
                        target_spot=tgt, expiry=str(getattr(q, "expiry", "") or "") or None,
                        strike=_num(q.strike), option_symbol=q.symbol, lot_size=lot_size,
                        entry_bid=bid, entry_ask=ask, entry_spread_pct=round(spread_pct, 3),
                        entry_bid_size=getattr(q, "bid_size", None), entry_ask_size=as_,
                        entry_quote_age=round(now - float(bts), 2) if bts is not None else None,
                        entry_fill=fill, slippage=self._slip(), signal_to_entry_sec=round(now - sig["t"], 1),
                        trail_json="[]", trade_state=json.dumps(tr.state()))
        self._mark_seen(b.id, item["sid"], "TAKEN", now)
        self._journal_lab(b, inst, q, setup, "TAKEN", f"1 lot @ {fill:g} · {note}", now, sig["regime"],
                          round(tr.stop, 2), tgt)
        self._pending.pop(b.id, None)

    # -------------------------------------------------------------- reports
    def summary(self) -> dict:
        out = super().summary()
        for row in out["books"]:
            inst, strat = row["book"][len(PREFIX):].split("-", 1)
            cfg = C.STRATEGIES.get(strat, {})
            ex_rows = self.db.query(
                "SELECT t.net_pnl, t.exit_reason, t.costs, e.entry_spread_pct, e.exit_spread_pct, e.spread_cost, "
                "e.slippage_cost, e.entry_quote_age, e.exit_quote_age FROM jr_book_trades t "
                "LEFT JOIN ml_exec e ON e.trade_id = t.trade_id WHERE t.book = ? AND t.status = 'CLOSED'",
                (row["book"],))
            nets = [float(r["net_pnl"] or 0) for r in ex_rows]
            why = [str(r["exit_reason"] or "") for r in ex_rows]
            avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
            col = lambda c: [float(r[c]) for r in ex_rows if r[c] is not None]  # noqa: E731
            stop_m, mode = C.VARIANTS[(strat, inst)]
            row.update(
                instrument=inst, strategy=f"{cfg.get('n')}. {cfg.get('label', strat)} ({inst})",
                strategy_id=strat, side=cfg.get("side"), allowed_regimes=list(cfg.get("regimes", ())),
                regime=(self._bars.get(inst) or {}).get("regimes", [(C.UNC, "")])[-1][0]
                if (self._bars.get(inst) or {}).get("regimes") else C.UNC,
                status="OFF" if not self._enabled() else ("IN TRADE" if row.get("open") else "WAITING"),
                stop_method=stop_m, exit_mode=mode,
                rules=f"{cfg.get('label')}: regime {'/'.join(cfg.get('regimes', ()))}; stop {stop_m}; exit {mode}; "
                      f"1 lot; ATM {cfg.get('side')} at fresh ask, exit at fresh bid",
                sl_count=sum("STOP LOSS" in w for w in why), trail_count=sum("TRAIL" in w for w in why),
                target_count=sum(w.startswith("TARGET") for w in why),
                time_exit_count=sum(w.startswith(("TIME", "SQUARE")) for w in why),
                invalidation_count=sum(w.startswith(("TREND", "STRUCTURE", "RANGE")) for w in why),
                sl_pct=round(sum("STOP LOSS" in w for w in why) / len(why) * 100, 1) if why else None,
                avg_win=avg([n for n in nets if n > 0]), avg_loss=avg([n for n in nets if n <= 0]),
                avg_entry_spread_pct=avg(col("entry_spread_pct")), avg_exit_spread_pct=avg(col("exit_spread_pct")),
                spread_cost=round(sum(col("spread_cost")), 2), slippage_cost=round(sum(col("slippage_cost")), 2),
                avg_entry_quote_age=avg(col("entry_quote_age")), avg_exit_quote_age=avg(col("exit_quote_age")),
                last_reject=self._reject.get(row["book"]))
            for o in row.get("open", []):
                tid = next((p.trade_id for p in self._by_id[row["book"]].positions.values()
                            if p.option == o["option"]), None)
                ex = self._exec.get(tid or "", {})
                o.update(entry_spot=ex.get("entry_spot"), stop_spot=ex.get("stop_spot"),
                         initial_stop_spot=ex.get("initial_stop_spot"), target_spot=ex.get("target_spot"),
                         exit_trigger=ex.get("exit_trigger"), side=ex.get("side"), strike=ex.get("strike"),
                         expiry=ex.get("expiry"), entry_ts=ex.get("entry_ts_iso"), regime=ex.get("regime"),
                         trail=json.loads(ex.get("trail_json") or "[]"), exit_mode=ex.get("exit_mode"))
        out.update(instruments=list(INSTRUMENTS), slippage=self._slip(),
                   max_spread_pct=float(settings.regime_lab_max_spread_pct),
                   max_quote_age=float(settings.regime_lab_max_quote_age))
        return out

    def execution(self, book: str | None = None, limit: int = 500) -> list[dict]:
        where, args = ("WHERE book = ?", (book,)) if book else ("", ())
        return self.db.query(f"SELECT * FROM ml_exec {where} ORDER BY entry_ts DESC LIMIT ?",
                             (*args, max(1, min(limit, 5000))))

    def intel(self) -> dict:
        """Latest Market Intelligence per instrument: live (<= 60 s old) or the last stored snapshot."""
        out = {}
        for inst in INSTRUMENTS:
            live = self._live.get(inst)
            if live and time.time() - float(live.get("ts") or 0) <= 60:
                out[inst] = dict(live, stored=False)
                continue
            r = self.db.query_one("SELECT data FROM ml_intel WHERE instrument = ? ORDER BY ts DESC LIMIT 1", (inst,))
            out[inst] = dict(json.loads(r["data"]), stored=True) if r else dict(
                instrument=inst, regime=C.UNC, regime_reason=NA, status=NA, not_available=dict(_NOT_CAPTURED))
        return out

    def intel_history(self, instrument: str | None = None, limit: int = 200) -> list[dict]:
        where, args = ("WHERE instrument = ?", (instrument.upper(),)) if instrument else ("", ())
        return self.db.query(f"SELECT id, ts, day, instrument, bar_end, regime, regime_reason, data_quality "
                             f"FROM ml_intel {where} ORDER BY ts DESC LIMIT ?", (*args, max(1, min(limit, 5000))))


_books: RegimeLab | None = None
_init_lock = threading.Lock()


def books() -> RegimeLab:
    global _books
    with _init_lock:
        if _books is None:
            _books = RegimeLab()
        return _books


def holds(inst: str) -> bool:
    """Whether a Lab book holds a paper position on ``inst`` (the hub then ticks it every cycle)."""
    return _books is not None and any(p.instrument == str(inst).upper()
                                      for b in _books.books for p in b.positions.values())


def wants(inst: str) -> bool:
    """While enabled, NIFTY and SENSEX tick every hub cycle so a completed-bar signal is never left to the round-robin."""
    return bool(settings.regime_lab_enabled) and str(inst or "").upper() in INSTRUMENTS


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.regime_lab_enabled or str(getattr(st, "instrument", "")).upper() not in INSTRUMENTS:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("regime lab tick failed")


__all__ = ["books", "holds", "wants", "on_tick", "book_id", "INSTRUMENTS", "PREFIX"]
