"""PAPER Strategy Lab (Lab id STRATEGY_LAB_X1): 26 strategies + 10 combinations on NIFTY/SENSEX CE/PE.

Books ``X-<STRATEGY>`` (ids in analysis/strategy_lab_core.STRATEGIES): one independent book per strategy or
combination with its own fixed ₹2,50,000 virtual capital (never shared), balance, ledger rows (``jr_book_trades``),
signal journal, daily rows and execution detail (``sl_exec``). A book holds at most one position per
instrument; NIFTY/SENSEX and CE/PE are reported separately. Exactly 1 lot per trade, enforced here (no
scaling, averaging or add-on lots). Runs (``sl_runs``): the dashboard shows the current run only; older
records stay in the database and in the History view.

Signals: every completed 5-minute futures bar is evaluated once (``sl_bars``); each signal is written to
``sl_signals`` at once with every confirmation result and is driven to a final status in the same tick when
the quote allows it: TAKEN, REJECTED (reason), NO_QUOTE (no fresh executable quote within the retry window),
MISSED (the bar closed while the Lab was not evaluating; never entered late) or EXPIRED (restart after the
window). Nothing is dropped silently and a signal id can only be written once (no duplicate entries).

Exits: one individual stop and one fixed target on the option premium, fixed at entry: the structural
underlying stop distance x |delta| from the fill, target = fill + RR x that risk (RR 2 or 3). Exit when the
fresh executable bid reaches the stop or target, at the bid - slippage; time exit 15:20. No T1/T2/T3, no
trailing, no partial exits, no profit lock. Daily max loss, profit give-back, cooldown after a loss and
duplicate blocking apply to this Lab only.

Ledger only: no broker, no order path, no LIVE state is read or written. Off unless QT_STRATEGY_LAB_ENABLED=true.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from types import SimpleNamespace

from app.analysis import regime_lab_core as RC
from app.analysis import strategy_lab_core as X
from app.config import settings
from app.engine.paper_books import Book, PaperBooks, Pos
from app.engine.strategy_books import _SB_DDL, StrategyBooks
from app.journal.store import iso, session_date, stable_id
from app.market.instruments import get_spec

_log = logging.getLogger(__name__)

LAB_ID = "STRATEGY_LAB_X1"
PREFIX = "X-"
INSTRUMENTS = ("NIFTY", "SENSEX")
CANDLES = 3000
BAR_POLL_SEC = 5
LATE_R = 0.5
THIN_BID_WAIT = 30      # s to wait for a top bid that carries the whole position before filling anyway (flagged)
TIME_EXIT = RC.TIME_EXIT
PREM_LOOKBACK = 180      # s: premium momentum = ATM mid now vs ~3 minutes ago, same contract
LOTS = 1                 # exactly one lot per trade, every strategy, NIFTY/SENSEX CE/PE
CAPITAL = 250000.0       # independent virtual capital per strategy book
RUN_ID = "RUN2-1LOT-250K"  # current run; records of earlier runs are kept but not shown as active
FINAL = ("TAKEN", "REJECTED", "NO_QUOTE", "MISSED", "EXPIRED")

_DDL = [
    """CREATE TABLE IF NOT EXISTS sl_signals (
        id TEXT PRIMARY KEY, lab_id TEXT, book TEXT NOT NULL, strategy TEXT, kind TEXT, instrument TEXT,
        side TEXT, dirn INTEGER, day TEXT, bar_end TEXT, bar_t_end DOUBLE PRECISION, ts DOUBLE PRECISION,
        ts_iso TEXT, underlying DOUBLE PRECISION, atr DOUBLE PRECISION, stop_spot DOUBLE PRECISION,
        risk_pts DOUBLE PRECISION, regime TEXT, reason TEXT, confirmations TEXT, status TEXT NOT NULL,
        status_reason TEXT, status_ts DOUBLE PRECISION, attempts INTEGER, last_wait TEXT, trade_id TEXT,
        option_symbol TEXT, strike DOUBLE PRECISION, expiry TEXT, bid DOUBLE PRECISION, ask DOUBLE PRECISION,
        quote_age DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS ix_sl_signals_day ON sl_signals (day, status)",
    """CREATE TABLE IF NOT EXISTS sl_exec (
        trade_id TEXT PRIMARY KEY, lab_id TEXT, book TEXT, strategy TEXT, kind TEXT, instrument TEXT,
        side TEXT, day TEXT, signal_id TEXT, signal_ts DOUBLE PRECISION, entry_ts DOUBLE PRECISION,
        entry_ts_iso TEXT, entry_spot DOUBLE PRECISION, stop_spot DOUBLE PRECISION, risk_pts DOUBLE PRECISION,
        option_symbol TEXT, strike DOUBLE PRECISION, expiry TEXT, lot_size INTEGER, lots INTEGER,
        entry_bid DOUBLE PRECISION, entry_ask DOUBLE PRECISION, entry_spread_pct DOUBLE PRECISION,
        entry_quote_age DOUBLE PRECISION, entry_fill DOUBLE PRECISION, slippage DOUBLE PRECISION,
        delta_used DOUBLE PRECISION, delta_source TEXT, stop_premium DOUBLE PRECISION,
        target_premium DOUBLE PRECISION, rr DOUBLE PRECISION, regime TEXT, setup_reason TEXT,
        confirmations TEXT, signal_to_entry_sec DOUBLE PRECISION, mfe_premium DOUBLE PRECISION,
        mae_premium DOUBLE PRECISION, exit_trigger TEXT, exit_trigger_ts DOUBLE PRECISION,
        exit_bid DOUBLE PRECISION, exit_ask DOUBLE PRECISION, exit_quote_age DOUBLE PRECISION,
        exit_fill DOUBLE PRECISION, exit_spot DOUBLE PRECISION, exit_ts DOUBLE PRECISION, exit_ts_iso TEXT,
        exit_reason TEXT, gross_pnl DOUBLE PRECISION, charges DOUBLE PRECISION, net_pnl DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS sl_runs (
        run_id TEXT PRIMARY KEY, started_ts DOUBLE PRECISION NOT NULL, started_iso TEXT, lots INTEGER,
        capital DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS sl_bars (
        instrument TEXT NOT NULL, bar_t_end DOUBLE PRECISION NOT NULL, ts DOUBLE PRECISION, signals INTEGER,
        not_available TEXT, PRIMARY KEY (instrument, bar_t_end))""",
]


def book_id(strategy: str) -> str:
    return PREFIX + strategy


def _num(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _otype(q) -> str | None:
    t = getattr(q, "option_type", None)
    t = str(getattr(t, "value", t) or "").upper()
    if t in ("CE", "PE"):
        return t
    sym = str(getattr(q, "symbol", "") or "").upper()
    return "CE" if sym.endswith("CE") else "PE" if sym.endswith("PE") else None


def _csv(v: str) -> list[str]:
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


class StrategyLab(StrategyBooks):
    scope_sql = "substr(book, 1, 2) = 'X-'"

    def __init__(self, db=None) -> None:
        PaperBooks.__init__(self, db, specs=[])
        for ddl in _SB_DDL + _DDL:
            self.db.execute(ddl)
        for tbl in ("sl_signals", "sl_exec"):
            try:
                self.db.execute(f"ALTER TABLE {tbl} ADD COLUMN {'IF NOT EXISTS ' if self.db.is_postgres else ''}run_id TEXT")
            except Exception:  # noqa: BLE001  sqlite: column already exists
                pass
        t0 = time.time()
        self.db.execute("INSERT INTO sl_runs (run_id, started_ts, started_iso, lots, capital) VALUES (?,?,?,?,?) "
                        "ON CONFLICT (run_id) DO NOTHING", (RUN_ID, t0, iso(t0), LOTS, CAPITAL))
        self.run_start = float((self.db.query_one("SELECT started_ts FROM sl_runs WHERE run_id = ?", (RUN_ID,)) or {})
                               .get("started_ts") or t0)
        self.books = [Book(book_id(s), CAPITAL, "1 LOT") for s in X.STRATEGIES]
        self._by_id = {b.id: b for b in self.books}
        self.realized: dict[str, float] = {}
        self._bars: dict[str, dict] = {}
        self._reject: dict[str, str] = {}
        self._na: dict[str, dict] = {}
        self._prem: dict[tuple[str, str], deque] = {}
        self._mtf_prev: dict[str, dict] = {}
        self._load()
        self._exec = {r["trade_id"]: dict(r) for r in self.db.query("SELECT * FROM sl_exec")}
        self._pending: dict[str, dict] = {}
        now = time.time()
        # A restart between the ledger write and the execution/signal writes: reconcile from the ledger.
        for r in self.db.query("SELECT t.trade_id, t.status, t.exit_ts, t.exit_ts_iso, t.exit_price, t.exit_reason, "
                               "t.gross_pnl, t.costs, t.net_pnl FROM jr_book_trades t WHERE t.status = 'CLOSED' "
                               f"AND {self.scope_sql}"):
            e = self._exec.get(r["trade_id"])
            if e is not None and e.get("exit_fill") is None:
                self._save_exec(r["trade_id"], exit_fill=r["exit_price"], exit_ts=r["exit_ts"], exit_ts_iso=r["exit_ts_iso"],
                                exit_reason=r["exit_reason"], gross_pnl=r["gross_pnl"], charges=r["costs"],
                                net_pnl=r["net_pnl"])
        for r in self.db.query("SELECT * FROM sl_signals WHERE status = 'PENDING'"):
            tid = stable_id("xltrade", r["book"], r["id"])
            if self.db.query_one("SELECT 1 AS x FROM jr_book_trades WHERE trade_id = ?", (tid,)):
                self._final(r["id"], "TAKEN", "entry recorded in the ledger before a restart", now, trade_id=tid)
                continue
            if now > float(r["bar_t_end"]) + self._retry():
                self._final(r["id"], "EXPIRED", "engine restarted after the quote window; not entered late", now)
            else:
                self._pending[r["id"]] = dict(r)
        for b in self.books:
            self._refresh_realized(b)

    # --------------------------------------------------------------- config
    def _enabled(self) -> bool:
        return bool(settings.strategy_lab_enabled)

    def _risk_pct(self) -> float:
        return 0.0

    @staticmethod
    def _retry() -> float:
        return max(10.0, float(settings.strategy_lab_retry_sec))

    @staticmethod
    def _slip() -> float:
        return max(0.0, float(settings.strategy_lab_slippage))

    @staticmethod
    def rr(strategy: str) -> float:
        over = dict(x.split(":", 1) for x in _csv(settings.strategy_lab_rr_overrides) if ":" in x)
        v = _num(over.get(strategy, settings.strategy_lab_rr))
        return v if v in (2.0, 3.0) else 2.0

    @staticmethod
    def strategy_enabled(strategy: str) -> bool:
        return strategy not in _csv(settings.strategy_lab_disabled)

    def size(self, b: Book, entry: float, stop: float, lot_size: int) -> tuple[int, float]:
        """Always exactly LOTS (1) lot when this book's own capital covers it; otherwise none. Never more."""
        if entry <= 0 or lot_size <= 0 or self.available(b) < entry * lot_size * LOTS:
            return 0, 0.0
        return LOTS, 0.0

    def _refresh_realized(self, b: Book) -> None:
        r = self.db.query_one("SELECT COALESCE(SUM(net_pnl), 0) AS n FROM jr_book_trades WHERE book = ? "
                              "AND status = 'CLOSED' AND entry_ts >= ?", (b.id, self.run_start))
        self.realized[b.id] = float((r or {}).get("n") or 0.0)

    @staticmethod
    def _fresh(q, now: float, after: float | None = None) -> bool:
        bts = getattr(q, "book_ts", None) if q is not None else None
        if bts is None:
            return str(settings.data_provider).lower() == "simulated"
        return now - float(bts) <= float(settings.strategy_lab_max_quote_age) and (after is None or float(bts) >= after)

    # ---------------------------------------------------------- persistence
    def _save_exec(self, tid: str, **kw) -> None:
        row = self._exec.setdefault(tid, {"trade_id": tid})
        row.update(kw)
        cols = list(row)
        self.db.execute(
            f"INSERT INTO sl_exec ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
            f"ON CONFLICT (trade_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols if c != 'trade_id')}",
            tuple(row[c] for c in cols))

    def _upd_signal(self, sid: str, **kw) -> None:
        if not kw:
            return
        self.db.execute(f"UPDATE sl_signals SET {', '.join(f'{k} = ?' for k in kw)} WHERE id = ?", (*kw.values(), sid))
        if sid in self._pending:
            self._pending[sid].update(kw)

    def _final(self, sid: str, status: str, why: str, now: float, q=None, **kw) -> None:
        jstop, jtgt = kw.pop("_stop", None), kw.pop("_target", None)
        r = self._pending.pop(sid, None) or self.db.query_one("SELECT * FROM sl_signals WHERE id = ?", (sid,)) or {}
        extra = {}
        if q is not None:
            bts = getattr(q, "book_ts", None)
            extra = dict(option_symbol=getattr(q, "symbol", None), strike=_num(getattr(q, "strike", None)),
                         expiry=str(getattr(q, "expiry", "") or "") or None, bid=_num(getattr(q, "bid", None)),
                         ask=_num(getattr(q, "ask", None)), quote_age=round(now - float(bts), 2) if bts else None)
        self.db.execute(
            f"UPDATE sl_signals SET status = ?, status_reason = ?, status_ts = ?"
            f"{''.join(f', {k} = ?' for k in {**extra, **kw})} WHERE id = ?",
            (status, why, now, *{**extra, **kw}.values(), sid))
        b = self._by_id.get(r.get("book") or "")
        if b is not None:
            setup = f"{X.STRATEGIES.get(r.get('strategy'), {}).get('label', r.get('strategy'))} {r.get('side')} · bar {r.get('bar_end')} · {r.get('reason')}"
            self.db.execute(
                "INSERT INTO jr_book_signals (id, ts, ts_iso, day, book, instrument, option_symbol, setup, "
                "regime, confidence, bid, ask, stop, target1, action, reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING",
                (stable_id("xlsig", sid, status), now, iso(now), session_date(now), b.id, r.get("instrument"),
                 extra.get("option_symbol"), setup, r.get("regime"), None, extra.get("bid"), extra.get("ask"),
                 jstop, jtgt, "TAKEN" if status == "TAKEN" else "SKIPPED",
                 f"{status}: {why}"))
            if status != "TAKEN":
                self._reject[b.id] = f"{iso(now)[11:19]} {r.get('instrument')} {status}: {why}"
            self._daily(b.id, session_date(now), now)

    # --------------------------------------------------------------- market
    @staticmethod
    def _spot(st) -> float:
        p = st.provider
        v = _num(getattr(p, "_spot", None))
        if not v:
            try:
                v = _num(p.futures_price())
            except Exception:  # noqa: BLE001
                v = None
        return float(v or 0.0)

    def _update_bars(self, st, inst: str, now: float) -> dict:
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
        sig = (hash(tuple(m1)), session_date(now))
        if cur and cur.get("sig") == sig:
            cur["key"] = key
            return cur
        day = session_date(now)
        out = dict(key=key, sig=sig, m1=m1, day_bars=[], regimes=[], tf={}, pdh=None, pdl=None,
                   note="" if m1 else "no futures candles")
        if m1:
            bars = RC.enrich(RC.build_bars(m1, 5, now))
            out["day_bars"] = [b for b in bars if b["day"] == day]
            prev = [b for b in bars if b["day"] < day]
            if prev:
                pd = prev[-1]["day"]
                out["pdh"] = max(b["h"] for b in prev if b["day"] == pd)
                out["pdl"] = min(b["l"] for b in prev if b["day"] == pd)
            out["regimes"] = RC.regimes_for_day(out["day_bars"], RC.PARAMS[inst]) if out["day_bars"] else []
            for tf in (1, 15, 30):
                src = m1[-1500:] if tf == 1 else m1
                out["tf"][tf] = RC.enrich(RC.build_bars(src, tf, now))
        self._bars[inst] = out
        return out

    @staticmethod
    def _atm(quotes: dict, spot: float, typ: str):
        qs = [q for q in quotes.values() if _otype(q) == typ]
        qs = [q for q in qs if _num(getattr(q, "strike", None))]
        if not qs or spot <= 0:
            return None
        return min(qs, key=lambda q: abs(float(q.strike) - spot))

    @staticmethod
    def _held_quote(st, symbol: str):
        pv = getattr(st, "provider", None)
        inst = next((o for o in getattr(pv, "_options", None) or [] if getattr(o, "symbol", None) == symbol), None)
        q = (getattr(pv, "_quotes", None) or {}).get(getattr(inst, "token", None)) if inst is not None else None
        if not q:
            return None
        return SimpleNamespace(symbol=symbol, bid=q.get("bid"), ask=q.get("ask"), bid_size=q.get("bid_size"),
                               ask_size=q.get("ask_size"), book_ts=q.get("book_ts"))

    def _track_premium(self, inst: str, quotes: dict, spot: float, now: float) -> dict:
        """Premium momentum + execution check per side: ATM mid now vs ~3 min ago (same contract), fresh two-sided book."""
        out = {}
        for typ in ("CE", "PE"):
            q = self._atm(quotes, spot, typ)
            dq = self._prem.setdefault((inst, typ), deque(maxlen=600))
            if q is None:
                out[typ] = (None, f"no ATM {typ} in the chain")
                continue
            bid, ask = _num(q.bid) or 0.0, _num(q.ask) or 0.0
            if bid <= 0 or ask < bid or not self._fresh(q, now):
                out[typ] = (False, f"ATM {typ} book not executable (bid {bid:g} ask {ask:g} or stale)")
                continue
            mid = (bid + ask) / 2
            if not dq or now - dq[-1][0] >= 5:
                dq.append((now, q.symbol, mid))
            old = max((x for x in dq if x[1] == q.symbol and now - x[0] >= PREM_LOOKBACK), key=lambda x: x[0], default=None)
            spr = (ask - bid) / ask * 100
            if old is None:
                out[typ] = (None, f"ATM {typ} premium history < {PREM_LOOKBACK}s")
            else:
                ok = mid >= old[2] and spr <= float(settings.strategy_lab_max_spread_pct)
                out[typ] = (ok, f"ATM {typ} mid {old[2]:.2f} -> {mid:.2f} in {int(now - old[0])}s, spread {spr:.2f}%")
        return out

    def _ctx(self, st, inst: str, bx: dict, j: int, quotes: dict, spot: float, now: float, live: bool) -> dict:
        b = bx["day_bars"][j]
        tf = {}
        for k, bars in (bx.get("tf") or {}).items():
            done = [y for y in bars if y["t_end"] <= b["t_end"]]
            tf[k] = done[-1] if done else None
        ctx = dict(pdh=bx.get("pdh"), pdl=bx.get("pdl"), spot=spot, tf=tf,
                   mtf_prev=self._mtf_prev.get(inst, {}) if live else {})
        if live:
            ctx["chain"] = [dict(strike=float(q.strike), type=_otype(q),
                                 oi=int(getattr(q, "oi", 0) or 0), oi_change=int(getattr(q, "oi_change", 0) or 0))
                            for q in quotes.values() if _num(getattr(q, "strike", None)) and _otype(q)]
            try:
                from app.analysis import intelligence as intel
                vix, br = intel.cached_context()
                ctx["vix"] = dict(available=vix.available, last=vix.last, change_pct=vix.change_pct)
                ctx["breadth"] = dict(available=br.available, advances=br.advances, declines=br.declines, note=br.note)
            except Exception:  # noqa: BLE001
                pass
            ctx["prem"] = self._track_premium(inst, quotes, spot, now)
        return ctx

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
            self._track_premium(inst, quotes, spot, now)
            self._exits(st, inst, quotes, spot, now)
            self._scan(st, inst, bx, quotes, spot, now)
            for sid in [k for k, v in self._pending.items() if v.get("instrument") == inst]:
                self._attempt(st, inst, quotes, spot, sid, now)

    def _scan(self, st, inst: str, bx: dict, quotes: dict, spot: float, now: float) -> None:
        """Evaluate every completed bar of today exactly once; record every signal before any entry decision."""
        db = bx.get("day_bars") or []
        if not db:
            return
        done = {float(r["bar_t_end"]) for r in self.db.query(
            "SELECT bar_t_end FROM sl_bars WHERE instrument = ? AND bar_t_end >= ?", (inst, db[0]["t_end"]))}
        regs = bx.get("regimes") or []
        for j, b in enumerate(db):
            if b["t_end"] in done or b["t_end"] > now:
                continue
            live = now - b["t_end"] <= self._retry()
            ctx = self._ctx(st, inst, bx, j, quotes, spot, now, live)
            P = dict(RC.PARAMS[inst])
            sigs, na = X.evaluate(db, j, P, ctx)
            if live:
                self._mtf_prev[inst] = {d: X.confirm("MTF", d, b, ctx)[0] for d in (1, -1)}
            self._na[inst] = na
            for s in sigs:
                self._record(inst, s, regs[j][0] if j < len(regs) else RC.UNC, b, now, live)
            self.db.execute("INSERT INTO sl_bars (instrument, bar_t_end, ts, signals, not_available) VALUES (?,?,?,?,?) "
                            "ON CONFLICT (instrument, bar_t_end) DO NOTHING",
                            (inst, b["t_end"], now, len(sigs), json.dumps(na)))

    def _record(self, inst: str, s: dict, regime: str, b: dict, now: float, live: bool) -> None:
        bk = book_id(s["strategy"])
        sid = stable_id("xlab", bk, inst, s["t"], s["dirn"])
        if self.db.query_one("SELECT 1 AS x FROM sl_signals WHERE id = ?", (sid,)):
            return       # duplicate: this book already has this bar/side signal
        row = dict(id=sid, lab_id=LAB_ID, run_id=RUN_ID, book=bk, strategy=s["strategy"], kind=s["kind"], instrument=inst,
                   side=s["side"], dirn=s["dirn"], day=session_date(s["t"]), bar_end=_hhmm(s["end"]),
                   bar_t_end=s["t"], ts=now, ts_iso=iso(now), underlying=s["entry_ref"], atr=round(s["atr"], 3),
                   stop_spot=s["stop_spot"], risk_pts=s["risk_pts"], regime=regime, reason=s["reason"],
                   confirmations=json.dumps(s["confirmations"]), status="PENDING", status_reason=None,
                   status_ts=now, attempts=0, last_wait=None)
        cols = list(row)
        self.db.execute(f"INSERT INTO sl_signals ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                        f"ON CONFLICT (id) DO NOTHING", tuple(row.values()))
        self._pending[sid] = row
        if not live:
            self._final(sid, "MISSED", f"bar closed {int(now - s['t'])}s before the Lab evaluated it "
                                       f"(engine not running); never entered late", now)
        elif not self.strategy_enabled(s["strategy"]):
            self._final(sid, "REJECTED", "strategy disabled in QT_STRATEGY_LAB_DISABLED", now)

    # -------------------------------------------------------------- guards
    def _guard(self, b: Book, inst: str, now: float) -> str | None:
        day = session_date(now)
        rows = self.db.query("SELECT instrument, net_pnl, exit_ts FROM jr_book_trades WHERE book = ? AND status = 'CLOSED' "
                             "AND substr(exit_ts_iso, 1, 10) = ? AND entry_ts >= ? ORDER BY exit_ts", (b.id, day, self.run_start))
        cum = peak = 0.0
        for r in rows:
            cum += float(r["net_pnl"] or 0)
            peak = max(peak, cum)
        ml = float(settings.strategy_lab_daily_max_loss)
        if ml > 0 and cum <= -ml:
            return f"daily max loss reached (net ₹{cum:,.0f} <= -₹{ml:,.0f})"
        trig, gb = float(settings.strategy_lab_giveback_trigger), float(settings.strategy_lab_giveback_pct)
        if trig > 0 and peak >= trig and cum <= peak * (1 - gb / 100):
            return f"profit give-back: day peak ₹{peak:,.0f}, now ₹{cum:,.0f} (>= {gb:g}% given back)"
        cd = float(settings.strategy_lab_cooldown_min) * 60
        last = next((r for r in reversed(rows) if r["instrument"] == inst), None)
        if cd > 0 and last and float(last["net_pnl"] or 0) < 0 and now - float(last["exit_ts"]) < cd:
            return f"cooldown after a loss on {inst}: {int((cd - (now - float(last['exit_ts']))) / 60) + 1} min left"
        return None

    # -------------------------------------------------------------- entries
    def _attempt(self, st, inst: str, quotes: dict, spot: float, sid: str, now: float) -> None:
        r = self._pending.get(sid)
        if r is None:
            return
        b = self._by_id[r["book"]]
        t0, dirn, side = float(r["bar_t_end"]), int(r["dirn"]), r["side"]
        self._upd_signal(sid, attempts=int(r.get("attempts") or 0) + 1)

        def wait(why: str) -> None:
            self._upd_signal(sid, last_wait=why)
            self._reject[b.id] = f"{iso(now)[11:19]} {inst} waiting: {why}"

        g = self._guard(b, inst, now)
        if g:
            return self._final(sid, "REJECTED", g, now)
        if any(p.instrument == inst for p in b.positions.values()):
            return self._final(sid, "REJECTED", f"book already holds a {inst} position (one per instrument per book)", now)
        last = self.db.query_one("SELECT MAX(exit_ts) AS t FROM jr_book_trades WHERE book = ? AND instrument = ?",
                                 (b.id, inst)) or {}
        if last.get("t") and float(last["t"]) >= t0:
            return self._final(sid, "REJECTED", "signal bar closed before the last exit (re-entry needs a fresh confirmation)", now)
        if now > t0 + self._retry():
            return self._final(sid, "NO_QUOTE", f"no fresh executable quote within {self._retry():g}s of the bar close"
                                                f" (last: {r.get('last_wait') or 'n/a'})", now)
        if not st._feed_ready() or spot <= 0:
            return wait("feed not ready / no futures price")
        q = self._atm(quotes, spot, side)
        if q is None:
            return wait(f"no ATM {side} in the chain")
        if not self._fresh(q, now, after=t0):
            return wait(f"ATM {side} book stale")
        bid, ask = _num(q.bid) or 0.0, _num(q.ask) or 0.0
        if bid <= 0 or ask < bid:
            return self._final(sid, "REJECTED", f"invalid book bid {bid:g} ask {ask:g}", now, q)
        spr = (ask - bid) / ask * 100
        if spr > float(settings.strategy_lab_max_spread_pct):
            return self._final(sid, "REJECTED", f"spread {spr:.2f}% > {settings.strategy_lab_max_spread_pct:g}%", now, q)
        lot = int(getattr(q, "lot_size", None) or get_spec(inst).lot_size or 0)
        as_ = getattr(q, "ask_size", None)
        if as_ is not None and int(as_) < lot * LOTS:
            return self._final(sid, "REJECTED", f"ask size {as_} < 1 lot ({lot})", now, q)
        stop_spot, risk = float(r["stop_spot"]), float(r["risk_pts"])
        if (spot - stop_spot) * dirn <= 0:
            return self._final(sid, "REJECTED", f"{inst} {spot:g} already through the stop {stop_spot:g}", now, q)
        if abs(spot - float(r["underlying"])) > LATE_R * risk:
            return self._final(sid, "REJECTED", f"late: {inst} moved {abs(spot - float(r['underlying'])):.1f} pts "
                                                f"(> {LATE_R:g}R) from the signal close", now, q)
        fill = round(ask + self._slip(), 2)
        d_raw = abs(_num(getattr(q, "delta", None)) or 0.0)
        delta, dsrc = (d_raw, "feed") if 0.15 <= d_raw <= 0.85 else (0.5, "assumed 0.5 (feed delta missing/out of range)")
        prem_risk = round(max(delta * (abs(spot - stop_spot)), 0.03 * fill, 0.05), 2)
        if prem_risk >= 0.5 * fill:
            return self._final(sid, "REJECTED", f"stop needs {prem_risk:g} of a {fill:g} premium (>= 50%)", now, q)
        rr = self.rr(r["strategy"])
        stop_p, tgt_p = round(fill - prem_risk, 2), round(fill + rr * prem_risk, 2)
        lots, _ = self.size(b, fill, stop_p, lot)
        if lots != LOTS:
            return self._final(sid, "REJECTED", "book's own ₹2,50,000 capital cannot carry 1 lot", now, q)
        tid = stable_id("xltrade", b.id, sid)
        p = Pos(tid, inst, q.symbol, lot, lots, fill, stop_p, tgt_p, None, None, now, fill, mark=bid)
        label = X.STRATEGIES[r["strategy"]]["label"]

        class _D:
            entry_trigger = f"{label} {side} · {r['reason']}"
            confidence = None

        class _S:
            _last_market_status = r.get("regime")
        note = (f"ask {ask:g} bid {bid:g} +slip {self._slip():g} · stop {stop_p:g} / target {tgt_p:g} (1:{rr:g}) · "
                f"{inst} {spot:g} stop {stop_spot:g} · delta {delta:.2f} {dsrc}")
        self._open(b, _S, _D, p, {"stop": stop_p, "t1": tgt_p, "t2": None, "t3": None},
                   round(prem_risk * lot * lots, 2), note, now)
        bts = getattr(q, "book_ts", None)
        self._save_exec(tid, lab_id=LAB_ID, run_id=RUN_ID, book=b.id, strategy=r["strategy"], kind=r["kind"], instrument=inst,
                        side=side, day=session_date(now), signal_id=sid, signal_ts=t0, entry_ts=now,
                        entry_ts_iso=iso(now), entry_spot=spot, stop_spot=stop_spot, risk_pts=risk,
                        option_symbol=q.symbol, strike=_num(q.strike), expiry=str(getattr(q, "expiry", "") or "") or None,
                        lot_size=lot, lots=lots, entry_bid=bid, entry_ask=ask, entry_spread_pct=round(spr, 3),
                        entry_quote_age=round(now - float(bts), 2) if bts is not None else None, entry_fill=fill,
                        slippage=self._slip(), delta_used=round(delta, 3), delta_source=dsrc, stop_premium=stop_p,
                        target_premium=tgt_p, rr=rr, regime=r.get("regime"), setup_reason=r["reason"],
                        confirmations=r.get("confirmations"), signal_to_entry_sec=round(now - t0, 1))
        self._final(sid, "TAKEN", f"{lots} lot @ {fill:g} · {note}", now, q, trade_id=tid, _stop=stop_p, _target=tgt_p)

    # ---------------------------------------------------------------- exits
    def _exits(self, st, inst: str, quotes: dict, spot: float, now: float) -> None:
        m = RC.minute(now)
        for b in self.books:
            for p in [x for x in b.positions.values() if x.instrument == inst]:
                ex = self._exec.get(p.trade_id) or {}
                q = quotes.get(p.option) or self._held_quote(st, p.option)
                bid = (_num(getattr(q, "bid", None)) or 0.0) if q is not None else 0.0
                fresh = bid > 0 and self._fresh(q, now)
                stop_p = _num(ex.get("stop_premium")) or p.stop
                tgt_p = _num(ex.get("target_premium")) or p.t1
                trig = ex.get("exit_trigger")
                if fresh:
                    p.mark = bid
                    upd = {}
                    if ex.get("mfe_premium") is None or bid - p.entry > float(ex["mfe_premium"]):
                        upd["mfe_premium"] = round(bid - p.entry, 2)
                    if ex.get("mae_premium") is None or bid - p.entry < float(ex["mae_premium"]):
                        upd["mae_premium"] = round(bid - p.entry, 2)
                    if upd:
                        self._save_exec(p.trade_id, **upd)
                if not trig:
                    hours = not settings.hours_ignored()
                    if hours and session_date(p.entry_ts) != session_date(now):
                        trig = "SQUARE-OFF (carried)"
                    elif hours and m >= TIME_EXIT:
                        trig = f"TIME EXIT {_hhmm(TIME_EXIT)}"
                    elif fresh and bid <= stop_p:
                        trig = f"STOP LOSS (bid {bid:g} <= {stop_p:g})"
                    elif fresh and tgt_p is not None and bid >= tgt_p:
                        trig = f"TARGET 1:{_num(ex.get('rr')) or 2:g} (bid {bid:g} >= {tgt_p:g})"
                    if trig:
                        self._save_exec(p.trade_id, exit_trigger=trig, exit_trigger_ts=now)
                if not trig or not fresh:
                    continue      # a stale or missing bid is never an exit price; retried next tick
                bsz = getattr(q, "bid_size", None)
                if bsz is not None and int(bsz) < p.qty:
                    if now - float(self._exec.get(p.trade_id, {}).get("exit_trigger_ts") or now) < THIN_BID_WAIT:
                        continue   # top bid smaller than the position: wait for a bid that carries it
                    trig = f"{trig} (thin bid {int(bsz)} < {p.qty})"
                ask = _num(getattr(q, "ask", None)) or 0.0
                fill = round(max(0.05, bid - self._slip()), 2)
                bts = getattr(q, "book_ts", None)
                self._close(b, p, fill, trig, now)
                r = self.db.query_one("SELECT gross_pnl, costs, net_pnl FROM jr_book_trades WHERE trade_id = ?",
                                      (p.trade_id,)) or {}
                self._save_exec(p.trade_id, exit_bid=bid, exit_ask=ask or None,
                                exit_quote_age=round(now - float(bts), 2) if bts is not None else None,
                                exit_fill=fill, exit_spot=spot or None, exit_ts=now, exit_ts_iso=iso(now),
                                exit_reason=trig, gross_pnl=r.get("gross_pnl"), charges=r.get("costs"),
                                net_pnl=r.get("net_pnl"))

    # -------------------------------------------------------------- reports
    def summary(self) -> dict:
        out = super().summary()
        ex = self.db.query("SELECT e.book, e.instrument, e.side, e.exit_reason, t.net_pnl, t.costs, t.status, t.exit_ts "
                           "FROM sl_exec e JOIN jr_book_trades t ON t.trade_id = e.trade_id WHERE t.entry_ts >= ? "
                           "ORDER BY t.exit_ts", (self.run_start,))
        for row in out["books"]:
            sid = row["book"][len(PREFIX):]
            nets = [float(e["net_pnl"] or 0) for e in ex if e["book"] == row["book"] and e["status"] == "CLOSED"]
            wins, losses = [n for n in nets if n > 0], [n for n in nets if n <= 0]
            cum = peak = dd = 0.0
            for n in nets:
                cum += n
                peak = max(peak, cum)
                dd = max(dd, peak - cum)
            row.update(trades=len(nets), wins=len(wins), win_rate=round(len(wins) / len(nets) * 100, 1) if nets else None,
                       net_pnl=round(sum(nets), 2), return_pct=round(sum(nets) / CAPITAL * 100, 2), max_drawdown=round(dd, 2),
                       costs=round(sum(float(e["costs"] or 0) for e in ex if e["book"] == row["book"] and e["status"] == "CLOSED"), 2),
                       profit_factor=round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
                       best_trade=round(max(nets), 2) if nets else None, worst_trade=round(min(nets), 2) if nets else None,
                       capital=CAPITAL, lots=LOTS)
            cfg = X.STRATEGIES.get(sid, {})
            mine = [e for e in ex if e["book"] == row["book"] and e["status"] == "CLOSED"]
            split = {}
            for inst in INSTRUMENTS:
                for side in ("CE", "PE"):
                    xs = [float(e["net_pnl"] or 0) for e in mine if e["instrument"] == inst and e["side"] == side]
                    split[f"{inst} {side}"] = dict(trades=len(xs), net=round(sum(xs), 2), wins=sum(1 for v in xs if v > 0))
            why = [str(e["exit_reason"] or "") for e in mine]
            row.update(strategy_id=sid, strategy=f"{cfg.get('n')}. {cfg.get('label', sid)}", kind=cfg.get("kind"),
                       group=cfg.get("group"), rule=cfg.get("rule"), enabled=self.strategy_enabled(sid), rr=self.rr(sid),
                       target_count=sum(w.startswith("TARGET") for w in why), sl_count=sum(w.startswith("STOP") for w in why),
                       time_exit_count=sum(w.startswith(("TIME", "SQUARE")) for w in why), split=split,
                       not_available={i: (self._na.get(i) or {}).get(sid) for i in INSTRUMENTS if (self._na.get(i) or {}).get(sid)},
                       guard={i: self._guard(self._by_id[row["book"]], i, time.time()) for i in INSTRUMENTS},
                       status="OFF" if not self._enabled() or not self.strategy_enabled(sid)
                       else ("IN TRADE" if row.get("open") else "WATCHING"),
                       last_reject=self._reject.get(row["book"]))
            for o in row.get("open", []):
                tid = next((p.trade_id for p in self._by_id[row["book"]].positions.values() if p.option == o["option"]), None)
                e = self._exec.get(tid or "", {})
                o.update(side=e.get("side"), strike=e.get("strike"), expiry=e.get("expiry"), entry_ts=e.get("entry_ts_iso"),
                         stop_premium=e.get("stop_premium"), target_premium=e.get("target_premium"), rr=e.get("rr"),
                         entry_spot=e.get("entry_spot"), exit_trigger=e.get("exit_trigger"), regime=e.get("regime"))
        day = session_date(time.time())
        counts = {r["status"]: int(r["n"]) for r in self.db.query(
            "SELECT status, COUNT(*) AS n FROM sl_signals WHERE day = ? AND run_id = ? GROUP BY status", (day, RUN_ID))}
        closed = [e for e in ex if e["status"] == "CLOSED"]
        daily_run = {}
        for r in self.db.query(
                "SELECT substr(exit_ts_iso, 1, 10) AS day, COUNT(*) AS trades, "
                "SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS wins, COALESCE(SUM(gross_pnl), 0) AS gross, "
                "COALESCE(SUM(costs), 0) AS costs, COALESCE(SUM(net_pnl), 0) AS net FROM jr_book_trades "
                f"WHERE {self.scope_sql} AND status = 'CLOSED' AND entry_ts >= ? GROUP BY substr(exit_ts_iso, 1, 10)",
                (self.run_start,)):
            daily_run[r["day"]] = dict(day=r["day"], trades=int(r["trades"]), wins=int(r["wins"] or 0),
                                       losses=int(r["trades"]) - int(r["wins"] or 0), gross=round(float(r["gross"]), 2),
                                       costs=round(float(r["costs"]), 2), net=round(float(r["net"]), 2), signals=0, taken=0)
        for r in self.db.query("SELECT day, COUNT(*) AS n, SUM(CASE WHEN status = 'TAKEN' THEN 1 ELSE 0 END) AS tk "
                               "FROM sl_signals WHERE run_id = ? GROUP BY day", (RUN_ID,)):
            d = daily_run.setdefault(r["day"], dict(day=r["day"], trades=0, wins=0, losses=0, gross=0.0, costs=0.0, net=0.0))
            d.update(signals=int(r["n"]), taken=int(r["tk"] or 0))
        cum = 0.0
        for d in sorted(daily_run.values(), key=lambda x: x["day"]):
            cum += d["net"]
            d["cum"] = round(cum, 2)

        def agg(rows):
            xs = [float(e["net_pnl"] or 0) for e in rows]
            return dict(trades=len(xs), wins=sum(1 for v in xs if v > 0), net=round(sum(xs), 2),
                        win_rate=round(sum(1 for v in xs if v > 0) / len(xs) * 100, 1) if xs else None)
        out.update(
            daily_run=sorted(daily_run.values(), key=lambda x: x["day"], reverse=True),
            lab_id=LAB_ID, run_id=RUN_ID, run_start=self.run_start, run_start_iso=iso(self.run_start), prefix=PREFIX, instruments=list(INSTRUMENTS), today=day, signal_counts_today=counts,
            by_instrument={i: agg([e for e in closed if e["instrument"] == i]) for i in INSTRUMENTS},
            by_side={s: agg([e for e in closed if e["side"] == s]) for s in ("CE", "PE")},
            by_instrument_side={f"{i} {s}": agg([e for e in closed if e["instrument"] == i and e["side"] == s])
                                for i in INSTRUMENTS for s in ("CE", "PE")},
            confirmations={k: v["label"] for k, v in X.CONFIRMATIONS.items()},
            config=dict(capital=CAPITAL, lots=LOTS,
                        slippage=self._slip(), max_spread_pct=float(settings.strategy_lab_max_spread_pct),
                        max_quote_age=float(settings.strategy_lab_max_quote_age), retry_sec=self._retry(),
                        rr_default=self.rr("__default__"), rr_overrides=settings.strategy_lab_rr_overrides,
                        disabled=_csv(settings.strategy_lab_disabled),
                        daily_max_loss=float(settings.strategy_lab_daily_max_loss),
                        giveback_trigger=float(settings.strategy_lab_giveback_trigger),
                        giveback_pct=float(settings.strategy_lab_giveback_pct),
                        cooldown_min=float(settings.strategy_lab_cooldown_min)),
            not_available=self._na)
        return out

    def lab_signals(self, status: str | None = None, book: str | None = None, kind: str | None = None,
                    day: str | None = None, limit: int = 300, since: float | None = None) -> list[dict]:
        where, args = ["1 = 1"], []
        if since is not None:
            where.append("ts >= ?")
            args.append(float(since))
        for col, v in (("book", book), ("kind", kind), ("day", day)):
            if v:
                where.append(f"{col} = ?")
                args.append(v.upper() if col == "kind" else v)
        if status:
            sts = [s.strip().upper() for s in status.split(",") if s.strip()]
            where.append(f"status IN ({', '.join('?' * len(sts))})")
            args += sts
        return self.db.query(f"SELECT * FROM sl_signals WHERE {' AND '.join(where)} ORDER BY ts DESC LIMIT ?",
                             (*args, max(1, min(limit, 5000))))

    def execution(self, book: str | None = None, limit: int = 500) -> list[dict]:
        where, args = ("WHERE book = ?", (book,)) if book else ("", ())
        return self.db.query(f"SELECT * FROM sl_exec {where} ORDER BY entry_ts DESC LIMIT ?",
                             (*args, max(1, min(limit, 5000))))


_books: StrategyLab | None = None
_init_lock = threading.Lock()


def books() -> StrategyLab:
    global _books
    with _init_lock:
        if _books is None:
            _books = StrategyLab()
        return _books


def holds(inst: str) -> bool:
    return _books is not None and any(p.instrument == str(inst).upper()
                                      for b in _books.books for p in b.positions.values())


def wants(inst: str) -> bool:
    """While enabled, NIFTY/SENSEX tick every hub cycle so a completed-bar signal is never left to the round-robin."""
    return bool(settings.strategy_lab_enabled) and str(inst or "").upper() in INSTRUMENTS


def on_tick(st, decision, chain, now: float) -> None:
    if not settings.strategy_lab_enabled or str(getattr(st, "instrument", "")).upper() not in INSTRUMENTS:
        return
    try:
        books().on_tick(st, decision, chain, now)
    except Exception:  # noqa: BLE001
        _log.exception("strategy lab tick failed")


__all__ = ["CAPITAL", "INSTRUMENTS", "LAB_ID", "LOTS", "PREFIX", "RUN_ID", "book_id", "books", "holds", "on_tick", "wants"]
