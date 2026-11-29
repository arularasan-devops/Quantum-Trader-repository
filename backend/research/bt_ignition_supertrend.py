"""RESEARCH ONLY - Ignition / Trending SuperTrend / Breakout SuperTrend backtest + swing-capture study.

Run inside the LIVE backend container (it reads the SMARTAPI_* env already there; nobody else sees them):
  docker compose -p quantum-trader exec -T backend python - [options] < research/bt_ignition_supertrend.py
Options: --from YYYY-MM-DD --to YYYY-MM-DD --instruments NIFTY,SENSEX,BANKNIFTY,CRUDEOIL
         --strategies IGNITION,TRENDING_SUPERTREND,BREAKOUT_SUPERTREND --refresh --verify-only --no-angel
         --max-hold-min 90 --slip-pct 0.5 --oos-frac 0.3

What it does
 1. VERIFY   logs in read-only, prints the real 1-min history range Angel serves per underlying, and what
             option contracts it can serve (only contracts still in today's scrip master).
 2. CACHE    downloads 1-min underlying candles (index for NIFTY/SENSEX/BANKNIFTY, front futures for CRUDEOIL)
             into data/backtest/bt5y/cache/ one file per month; reruns only fetch missing/current months.
 3. SIGNALS  replays the backend's own compute_indicators -> classify_market -> decide on every completed
             1-min bar (180-bar window, synthetic ATM chain exactly like app/backtest/engine_backtest.py).
             IGNITION / SUPERTREND entry are switched on IN THIS PROCESS ONLY (no file/.env/DB change).
 4. BACKTEST two separate result types, never mixed:
      UNDERLYING_POINTS - every signal over the full period, scored on the underlying with the engine's
                          regime ATR stop/targets (_atr_multiples). Points and R only. NOT option P&L.
      OPTION_RUPEES     - only signals whose EXACT contract (expiry/strike/CE-PE) has real prices:
                          a) data/history.db chain_snapshots (recorded bid/ask)  -> buy ask, sell bid
                          b) Angel 1-min candles of a still-listed exact contract -> no bid/ask exists, so
                             buy = next bar open x (1+slip), sell = level/close x (1-slip)  (labelled)
                          Levels = the live vol_levels() formula on that real premium and its own 1-min ATR.
                          Charges = app.analysis.option_costs.charges. Lot = contract lot from scrip master.
 5. Entry variants per signal: BACKEND (bar the replayed engine says BUY), TRIGGER_CLOSE (ignition candle /
    SuperTrend flip candle close), NEXT_CANDLE (one completed bar later), LIVE_LAG5 (5 bars later, emulates
    the median 5.4-min delay measured in the LIVE journal for Ignition).
    Exit variants, fixed BEFORE testing (no tuning): EXIST_T1 (all at T1 / SL / time), EXIST_LADDER (stop to
    entry at T1, to T1 at T2, out at T3), TRAIL_ATR (after T1 trail 1x entry ATR below peak), MOMENTUM_EMA5
    (after T1 exit on first closed bar below EMA5 of price), ST_REVERSAL (exit on a closed-bar SuperTrend
    flip against the trade; stop to entry after T1). All: SL first when a bar touches both, time exit at
    --max-hold-min, session square-off.
 6. Reports per instrument x strategy x entry x exit, by year, month, CE/PE, DTE bucket, in-sample vs the last
    --oos-frac of signals (out-of-sample), swing metrics, coverage. Writes trades.csv, summary.csv,
    summary.json under data/backtest/bt5y/out_<time>/ and prints the terminal report.
No order, no LIVE setting, no DB write (history.db / research DBs are opened read-only).
"""
from __future__ import annotations

import argparse, csv, datetime as dt, gzip, json, math, os, re, sqlite3, statistics as S, sys, time
from collections import defaultdict

sys.path.insert(0, os.getcwd())
import numpy as np
from app.config import settings
from app.models import Candle, MarketStatus, Signal
from app.analysis import indicators as ind, structure as stx, option_costs
from app.engine.decision import compute_indicators, classify_market, decide, vol_levels, _atr_multiples
from app.backtest.flow_backtest import _build_chain
from app.market.instruments import REGISTRY

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
INSTR = {  # root -> (underlying exchange, option exchange, underlying kind)
    "NIFTY": ("NSE", "NFO", "INDEX"), "BANKNIFTY": ("NSE", "NFO", "INDEX"),
    "SENSEX": ("BSE", "BFO", "INDEX"), "CRUDEOIL": ("MCX", "MCX", "FUT"),
}
STRATS = ["IGNITION", "TRENDING_SUPERTREND", "BREAKOUT_SUPERTREND"]
ENTRIES = ["BACKEND", "TRIGGER_CLOSE", "NEXT_CANDLE", "LIVE_LAG5"]
EXITS = ["EXIST_T1", "EXIST_LADDER", "TRAIL_ATR", "MOMENTUM_EMA5", "ST_REVERSAL"]
TAIL = 180
DEDUP_SEC = 15 * 60
SCRIP_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def ist(t): return dt.datetime.fromtimestamp(int(t), IST)
def hm(t): return ist(t).strftime("%Y-%m-%d %H:%M")


def session_end(root, t):
    d = ist(t)
    h, m = (23, 20) if INSTR[root][2] == "FUT" else (15, 20)
    return int(d.replace(hour=h, minute=m, second=0, microsecond=0).timestamp())


# ------------------------------------------------------------------ broker (read-only)
class Broker:
    def __init__(self, enabled: bool):
        self.smart = None
        self.err = None
        self._master = None
        self.last = 0.0
        if not enabled:
            self.err = "--no-angel"
            return
        try:  # same login the app uses, REST only (no WebSocket); an extra key (_2.._5) is preferred if present
            from app.market.angelone import _credential_sets, _login_with
            sets = _credential_sets()
            if not sets:
                self.err = "no SMARTAPI_* credentials in this container"
                return
            self.key_index = len(sets)
            self.smart = _login_with(sets[-1])
        except Exception as e:  # never print credentials; only the type
            self.err = f"login failed: {type(e).__name__}"

    def master(self):
        if self._master is None:
            try:
                import httpx
                self._master = httpx.get(SCRIP_URL, timeout=180.0).json()
            except Exception as e:
                print(f"  scrip master unavailable: {type(e).__name__}")
                self._master = []
        return self._master

    def candles(self, token, exch, d0: dt.date, d1: dt.date, chunk=25):
        """1-min candles [d0, d1] via the project's rate-limit-aware _fetch_chunk."""
        if self.smart is None:
            return []
        from app.backtest.angel_history import _fetch_chunk
        out, cur = {}, d0
        while cur <= d1:
            ce = min(cur + dt.timedelta(days=chunk), d1)
            wait = 3.0 - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            try:
                rows = _fetch_chunk(self.smart, {"exchange": exch, "symboltoken": str(token), "interval": "ONE_MINUTE",
                                                 "fromdate": cur.strftime("%Y-%m-%d 09:00"),
                                                 "todate": ce.strftime("%Y-%m-%d 23:59")})
            except Exception as e:
                print(f"    fetch error {type(e).__name__} {cur}..{ce}")
                rows = []
            self.last = time.time()
            for r in rows:
                ts = int(dt.datetime.fromisoformat(r[0]).timestamp())
                out[ts] = Candle(time=ts, open=float(r[1]), high=float(r[2]), low=float(r[3]),
                                 close=float(r[4]), volume=float(r[5] or 0))
            cur = ce + dt.timedelta(days=1)
        return [out[k] for k in sorted(out)]


def _exp(s):
    for f in ("%d%b%Y", "%d%b%y"):
        try:
            return dt.datetime.strptime(str(s).upper(), f).date()
        except ValueError:
            pass
    return None


def master_rows(br, root, kind):
    """kind: OPT -> option rows; FUT -> futures; IDX -> index rows."""
    ex_u, ex_o, _ = INSTR[root]
    out = []
    for r in br.master():
        it = (r.get("instrumenttype") or "").upper()
        seg = (r.get("exch_seg") or "").upper()
        if kind == "IDX":
            if seg == ex_u and it in ("", "AMXIDX", "INDEX") and not (r.get("expiry") or "").strip() \
                    and root in (r.get("name") or "").upper().replace(" ", ""):
                out.append(r)
            continue
        if (r.get("name") or "").upper() != root or seg != (ex_o if kind == "OPT" else ex_u):
            continue
        if kind == "OPT" and it.startswith("OPT"):
            out.append(r)
        if kind == "FUT" and it.startswith("FUT"):
            out.append(r)
    return out


KNOWN_INDEX_TOKENS = {"NIFTY": "99926000", "BANKNIFTY": "99926009", "SENSEX": "99919000"}


def index_token(br, root):
    rows = master_rows(br, root, "IDX")
    known = [r for r in rows if str(r.get("token")) == KNOWN_INDEX_TOKENS.get(root)]
    if known:
        return known[0]["token"], known[0]["symbol"]
    pref = {"NIFTY": "NIFTY", "BANKNIFTY": "BANKNIFTY", "SENSEX": "SENSEX"}[root]
    rows.sort(key=lambda r: (0 if (r.get("name") or "").upper().replace(" ", "") == pref else 1, len(r.get("symbol") or "")))
    return (rows[0]["token"], rows[0]["symbol"]) if rows else (None, None)


# ------------------------------------------------------------------ cache
class Cache:
    def __init__(self, root_dir):
        self.dir = os.path.join(root_dir, "cache")
        os.makedirs(self.dir, exist_ok=True)

    def path(self, key, ym):
        return os.path.join(self.dir, f"{key}_{ym}.csv.gz")

    def load(self, key, ym):
        p = self.path(key, ym)
        if not os.path.exists(p):
            return None
        try:
            with gzip.open(p, "rt") as f:
                return [Candle(time=int(a), open=float(b), high=float(c), low=float(d), close=float(e),
                               volume=float(g)) for a, b, c, d, e, g in csv.reader(f)]
        except (OSError, EOFError, ValueError, csv.Error):
            return None   # damaged cache month: download it again

    def save(self, key, ym, cs):
        p = self.path(key, ym)
        tmp = f"{p}.{os.getpid()}.tmp"
        with gzip.open(tmp, "wt", newline="") as f:
            w = csv.writer(f)
            for c in cs:
                w.writerow([c.time, c.open, c.high, c.low, c.close, c.volume])
        os.replace(tmp, p)


def months(d0, d1):
    y, m = d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def underlying(br, cache, root, d0, d1, refresh, cov):
    """1-min underlying. INDEX via its token; CRUDEOIL via listed futures (front month each day) plus the
    repo's CRUDEOIL_ONE_MINUTE.jsonl.gz continuous file for older months (labelled)."""
    kind = INSTR[root][2]
    tok = None
    futs = []
    if br.smart:
        if kind == "INDEX":
            tok, _ = index_token(br, root)
        else:
            futs = sorted((_exp(r.get("expiry")), r["token"], r["symbol"]) for r in master_rows(br, root, "FUT"))
            futs = [f for f in futs if f[0]]
    out, src_count, gaps = [], defaultdict(int), []
    today = dt.date.today()
    for y, m in months(d0, d1):
        ym = f"{y}{m:02d}"
        key = f"{root}_UL"
        cur_month = (y, m) == (today.year, today.month)
        cs = None if (refresh or cur_month) else cache.load(key, ym)
        damaged = cs is None and not (refresh or cur_month) and os.path.exists(cache.path(key, ym))
        if cs is None:
            a = max(d0, dt.date(y, m, 1))
            b = min(d1, (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)))
            cs = []
            if kind == "INDEX" and tok:
                cs = br.candles(tok, INSTR[root][0], a, b)
            elif kind == "FUT" and futs:
                prev = a
                for exp, t, s in futs:
                    if exp < a:
                        continue
                    lo, hi = max(prev, a), min(exp, b)
                    if lo <= hi:
                        cs += br.candles(t, "MCX", lo, hi)
                    prev = exp + dt.timedelta(days=1)
                    if exp >= b:
                        break
            if not cs and kind == "FUT":
                cs = crude_file(a, b)
                if cs:
                    src_count["repo CRUDEOIL_ONE_MINUTE.jsonl.gz"] += len(cs)
            if cs and not cur_month:
                cache.save(key, ym, cs)
            if not cs:
                gaps.append(ym + (" (damaged cache)" if damaged else ""))
        else:
            src_count["cache"] += len(cs)
        out += cs
    out = sorted({c.time: c for c in out}.values(), key=lambda c: c.time)
    cov["underlying"][root] = {"bars": len(out), "first": hm(out[0].time) if out else None,
                               "last": hm(out[-1].time) if out else None, "sources": dict(src_count),
                               "months_without_data": gaps}
    return out


_CRUDE = None


def crude_file(a, b):
    global _CRUDE
    if _CRUDE is None:
        _CRUDE = []
        for p in ("CRUDEOIL_ONE_MINUTE.jsonl.gz", os.path.join(settings.data_dir, "CRUDEOIL_ONE_MINUTE.jsonl.gz")):
            if os.path.exists(p):
                with gzip.open(p, "rt") as f:
                    _CRUDE = [Candle(**json.loads(l)) for l in f if l.strip()]
                break
    t0 = int(dt.datetime.combine(a, dt.time(0), IST).timestamp())
    t1 = int(dt.datetime.combine(b, dt.time(23, 59), IST).timestamp())
    return [c for c in _CRUDE if t0 <= c.time <= t1]


# ------------------------------------------------------------------ 1. verify
def verify(br, roots, cov):
    print("=" * 100)
    print("1. BROKER / DATA VERIFICATION (read-only)")
    if br.smart is None:
        print(f"   Angel: NOT CONNECTED ({br.err}). Only cached data, history.db and repo files can be used.")
        return
    print(f"   Angel login: OK with API key set #{getattr(br, 'key_index', 1)} (historical endpoint + scrip master only)")
    today = dt.date.today()
    for root in roots:
        kind = INSTR[root][2]
        if kind == "INDEX":
            tok, sym = index_token(br, root)
            exch = INSTR[root][0]
        else:
            fs = sorted((_exp(r.get("expiry")), r["token"], r["symbol"]) for r in master_rows(br, root, "FUT"))
            fs = [f for f in fs if f[0]]
            tok, sym = (fs[0][1], fs[0][2]) if fs else (None, None)
            exch = "MCX"
        probe = {}
        for label, days in (("5y", 1825), ("4y", 1460), ("3y", 1095), ("2y", 730), ("1y", 365), ("6m", 182), ("1m", 30)):
            d = today - dt.timedelta(days=days)
            probe[label] = len(br.candles(tok, exch, d, d + dt.timedelta(days=4), chunk=4)) if tok else 0
        opts = master_rows(br, root, "OPT")
        exps = sorted({e for e in (_exp(r.get("expiry")) for r in opts) if e})
        oprobe = None
        if opts and exps:
            near = [r for r in opts if _exp(r.get("expiry")) == exps[0]]
            near.sort(key=lambda r: float(r.get("strike") or 0))
            r = near[len(near) // 2]
            cs = br.candles(r["token"], INSTR[root][1], today - dt.timedelta(days=120), today)
            oprobe = {"symbol": r["symbol"], "bars": len(cs), "first": hm(cs[0].time) if cs else None}
        cov["verify"][root] = {"underlying_token": tok, "underlying_symbol": sym, "probe_bars_by_age": probe,
                               "option_contracts_listed": len(opts),
                               "listed_expiries": [str(exps[0]), str(exps[-1])] if exps else None,
                               "option_probe": oprobe}
        avail = [k for k, v in probe.items() if v > 0]
        print(f"   {root:<9} underlying {sym} ({kind}): 1-min bars found at ages {avail or 'NONE'}")
        print(f"   {'':<9} options listed now: {len(opts)} contracts, expiries {exps[0] if exps else '-'} .. "
              f"{exps[-1] if exps else '-'}; probe {oprobe}")
    print("   LIMIT: Angel serves option candles only for contracts still in today's scrip master (no expired")
    print("   contracts, no bid/ask). Real option P&L is therefore limited to the windows reported in section 2.")


# ------------------------------------------------------------------ 2. signals (backend replay)
def classify(dec, status):
    trig = set(dec.entry_triggers or ([dec.entry_trigger] if dec.entry_trigger else []))
    out = []
    if "IGNITION" in trig:
        out.append("IGNITION")
    if "SUPERTREND" in trig:
        out.append({MarketStatus.TRENDING: "TRENDING_SUPERTREND",
                    MarketStatus.BREAKOUT: "BREAKOUT_SUPERTREND"}.get(status, "SUPERTREND_OTHER_REGIME"))
    return out


def trigger_index(cs, i, strat, up):
    """Index of the trigger candle (<= i) using only bars <= i: the ignition candle, or the SuperTrend flip."""
    if strat == "IGNITION":
        for j in range(i, max(TAIL, i - 15), -1):
            w = cs[j - TAIL + 1:j + 1]
            a = [np.array([getattr(c, k) for c in w], float) for k in ("open", "high", "low", "close", "volume")]
            if stx.ignition(*a, body_factor=settings.ignition_body_factor,
                            volume_factor=settings.ignition_volume_factor) == ("IGNITION_UP" if up else "IGNITION_DOWN"):
                return j
        return i
    w = cs[i - TAIL + 1:i + 1]
    h, l, c = (np.array([getattr(x, k) for x in w], float) for k in ("high", "low", "close"))
    d, _ = ind.supertrend_series(h, l, c, settings.supertrend_period, settings.supertrend_multiplier)
    want = 1 if up else -1
    for back in range(0, 15):
        k = len(d) - 1 - back
        if k <= 0:
            break
        if d[k] == want and d[k - 1] != want:
            return i - back
    return i


def gen_signals(root, cs, strategies, d0_ts):
    settings.ignition_entry_enabled = True   # in-process replay switch only; nothing is saved
    settings.supertrend_entry_enabled = True
    spec = REGISTRY[root]
    step = spec.strike_step
    sigs, last = [], {}
    t0 = time.time()
    n = len(cs)
    for i in range(TAIL, n):
        if cs[i].time < d0_ts:
            continue
        w = cs[i - TAIL + 1:i + 1]
        spot = w[-1].close
        if w[-1].time >= session_end(root, w[-1].time):
            continue
        chain = _build_chain(root, spot, step, None)
        try:
            snap = compute_indicators(w, chain, 0.0)
            status = classify_market(snap, False)
            dec, _ = decide(w, chain, snap, 0.0, False, status, False, None, 1.0, spot,
                            exchange=spec.exchange, lot_size=spec.lot_size)
        except Exception as e:
            print(f"   decide error at {hm(w[-1].time)}: {type(e).__name__}: {e}")
            continue
        if dec.signal != Signal.BUY or dec.option_type is None:
            continue
        up = dec.option_type.value == "CE"
        for strat in classify(dec, status):
            if strat not in strategies and not strat.startswith("SUPERTREND_OTHER"):
                continue
            k = (strat, up)
            if k in last and cs[i].time - last[k] < DEDUP_SEC:
                continue
            last[k] = cs[i].time
            j = trigger_index(cs, i, strat, up)
            stop_mult, tm = _atr_multiples(status)
            atr = float(dec.atr_points or snap.atr or 0.004 * spot)
            sigs.append({"root": root, "strat": strat, "side": "CE" if up else "PE", "i": i, "trig_i": j,
                         "ts": cs[i].time, "trig_ts": cs[j].time, "spot": spot, "strike": dec.strike or round(spot / step) * step,
                         "regime": status.value, "conf": round(float(dec.confidence or 0), 1), "atr_u": atr,
                         "stop_mult": stop_mult, "tgt_mults": tm})
        if (i - TAIL) % 20000 == 0:
            print(f"   {root}: {hm(cs[i].time)}  bars {i}/{n}  signals {len(sigs)}  {time.time() - t0:.0f}s", flush=True)
    return sigs


# ------------------------------------------------------------------ 3. price paths
class OptionData:
    """Exact-contract option prices: history.db chain_snapshots (bid/ask) or Angel candles of listed contracts."""

    def __init__(self, br, cache, slip):
        self.br, self.cache, self.slip = br, cache, slip
        p = os.path.join(settings.data_dir, "history.db")
        self.hdb = sqlite3.connect(f"file:{p}?mode=ro", uri=True) if os.path.exists(p) else None
        self.listed = {}

    def snapshot_path(self, root, side, strike, t0, t1):
        """[(ts, bid, ask)] of the strike the live chain held at t0 (its nearest expiry then), exact symbol kept."""
        if self.hdb is None:
            return None, None
        try:
            rows = self.hdb.execute("SELECT ts, payload FROM chain_snapshots WHERE instrument=? AND ts>=? AND ts<=? "
                                    "ORDER BY ts", (root, int(t0) - 45 * 60, int(t1))).fetchall()
        except sqlite3.Error:
            return None, None
        parsed = []
        for ts, payload in rows:
            try:
                parsed.append((int(ts), json.loads(payload)))
            except ValueError:
                continue
        sym, out = None, []
        sel = [p for p in parsed if p[0] <= t0][-1:] + [p for p in parsed if p[0] > t0]  # chain at t0, else next
        for _ts, q in sel:
            c = [x for x in q if x.get("option_type") == side and abs(float(x.get("strike") or 0) - strike) < 1e-6]
            if c:
                sym = c[0]["symbol"]
                break
        if sym is None:
            return None, None
        for ts, q in parsed:
            x = next((x for x in q if x.get("symbol") == sym), None)
            if x and x.get("bid") and x.get("ask") and x["bid"] > 0 and x["ask"] > 0:
                out.append((int(ts), float(x["bid"]), float(x["ask"])))
        if len(out) < 5:
            return None, None
        return sym, out

    def listed_contract(self, root, side, strike, day):
        """Exact listed contract for this signal day: the nearest listed expiry >= day, accepted only when no
        earlier expiry can exist between day and it (i.e. day is after the last expiry before it)."""
        if root not in self.listed:
            rows = master_rows(self.br, root, "OPT") if self.br.smart else []
            self.listed[root] = rows
        rows = self.listed[root]
        exps = sorted({e for e in (_exp(r.get("expiry")) for r in rows) if e})
        if not exps:
            return None, "no listed contracts"
        near = next((e for e in exps if e >= day), None)
        if near is None:
            return None, "no listed expiry"
        gap = {"NIFTY": 7, "SENSEX": 7, "BANKNIFTY": 35, "CRUDEOIL": 35}[root]
        if near != exps[0] or (near - day).days >= gap:
            return None, "true nearest expiry has expired (not served by Angel)"
        r = next((r for r in rows if _exp(r.get("expiry")) == near and r["symbol"].endswith(side)
                  and abs(float(r.get("strike") or 0) / 100.0 - strike) < 1e-6), None)
        return (r, "listed") if r else (None, "strike not listed")

    def candle_path(self, root, r, t0, t1):
        key = f"OPT_{r['token']}"
        day = ist(t0).date()
        ym = day.strftime("%Y%m%d")
        cs = self.cache.load(key, ym)
        if cs is None:
            cs = self.br.candles(r["token"], INSTR[root][1], day - dt.timedelta(days=3), day + dt.timedelta(days=1))
            if cs and day < dt.date.today():
                self.cache.save(key, ym, cs)
        return [c for c in cs if t0 - 3600 <= c.time <= t1]


def to_points(path_kind, raw, slip):
    """Normalise to bars: (ts, buy_price, low_sell, high_sell, close_sell, open_sell). Bid/ask: buy=ask, sell=bid."""
    if path_kind == "BIDASK":
        return [(ts, a, b, b, b, b) for ts, b, a in raw]
    return [(c.time, c.open * (1 + slip), c.low * (1 - slip), c.high * (1 - slip), c.close * (1 - slip),
             c.open * (1 - slip)) for c in raw]


def atr_of(bars, end_ts, n=None):
    """Live-style 1-min ATR of the option price from data up to end_ts (quotes are grouped into minutes)."""
    n = n or max(2, int(settings.vol_atr_period or 14))
    mins = {}
    for b in bars:
        if b[0] > end_ts:
            break
        m = b[0] // 60
        if m in mins:
            o = mins[m]
            mins[m] = (o[0], o[1], min(o[2], b[2]), max(o[3], b[3]), b[4])
        else:
            mins[m] = b
    xs = [mins[k] for k in sorted(mins)]
    if len(xs) < n + 1:
        return None
    tr = [max(xs[k][3] - xs[k][2], abs(xs[k][3] - xs[k - 1][4]), abs(xs[k][2] - xs[k - 1][4]))
          for k in range(len(xs) - n, len(xs))]
    v = sum(tr) / n
    return v if v > 0 else None


def ema(vals, n=5):
    k, e, out = 2 / (n + 1), None, []
    for v in vals:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


# ------------------------------------------------------------------ 4. simulation
def simulate(bars, t_entry_after, entry_px, stop, t1, t2, t3, atr0, t_end, exit_rule, ul_rev_ts=None,
             inclusive=False, floor=None):
    """bars: (ts, buy, low, high, close) after entry. SL first if a bar touches both. Returns a dict."""
    stp, peak, hits, res = stop, entry_px, {}, None
    closes = []
    def live(ts):  # inclusive: the fill was at this bar's open, so the rest of the bar still counts
        return ts >= t_entry_after if inclusive else ts > t_entry_after
    for ts, _b, lo, hi, cl, op in bars:
        if not live(ts):
            continue
        if ts > t_end:
            break
        closes.append(cl)
        mins = round((ts - t_entry_after) / 60.0, 1)
        if lo <= stp:  # conservative: stop before any target on the same bar
            hits.setdefault("SL" if stp < entry_px else "STOP_PROTECT", mins)
            px = min(stp, op)  # at the stop, or at the open when the bar gapped through it
            res = (max(px, floor) if floor is not None else px, "SL" if stp == stop else "PROTECT", ts)
            break
        for name, lvl in (("T1", t1), ("T2", t2), ("T3", t3)):
            if hi >= lvl and name not in hits:
                hits[name] = mins
        peak = max(peak, hi)
        if exit_rule == "EXIST_T1" and "T1" in hits:
            res = (t1, "T1", ts); break
        if exit_rule == "EXIST_LADDER":
            if "T3" in hits:
                res = (t3, "T3", ts); break
            if "T2" in hits:
                stp = max(stp, t1)
            elif "T1" in hits:
                stp = max(stp, entry_px)
        if exit_rule == "TRAIL_ATR" and "T1" in hits:
            stp = max(stp, entry_px, peak - (atr0 or (t1 - entry_px)))
        if exit_rule == "MOMENTUM_EMA5" and "T1" in hits:
            stp = max(stp, entry_px)
            if len(closes) >= 5 and cl < ema(closes)[-1]:
                res = (cl, "MOMENTUM", ts); break
        if exit_rule == "ST_REVERSAL":
            if "T1" in hits:
                stp = max(stp, entry_px)
            if ul_rev_ts is not None and ts >= ul_rev_ts:
                res = (cl, "REVERSAL", ts); break
    if res is None:
        last = [b for b in bars if live(b[0]) and b[0] <= t_end]
        if not last:
            return None
        res = (last[-1][4], "TIME", last[-1][0])
    window = [b for b in bars if live(b[0]) and b[0] <= t_end]
    hi_all = max((b[3] for b in window), default=entry_px)
    lo_all = min((b[2] for b in window), default=entry_px)
    peak_before = max([entry_px] + [b[3] for b in window if b[0] <= res[2]])
    return {"exit_px": res[0], "exit_why": res[1], "exit_ts": res[2], "hits": hits,
            "mfe": hi_all - entry_px, "mae": entry_px - lo_all, "win_hi": hi_all, "win_lo": lo_all,
            "peak_before_exit": peak_before}


_ST_MEMO: dict = {}


def _st_flip_at(cs, k):
    """Backend SuperTrend on the 180-bar window ending at bar k: +1/-1 if it flipped on bar k, else 0."""
    key = (id(cs), k)
    if key not in _ST_MEMO:
        w = cs[k - TAIL + 1:k + 1]
        h, l, c = (np.array([getattr(x, a) for x in w], float) for a in ("high", "low", "close"))
        d, _ = ind.supertrend_series(h, l, c, settings.supertrend_period, settings.supertrend_multiplier)
        _ST_MEMO[key] = int(d[-1]) if d[-2] != d[-1] else 0
    return _ST_MEMO[key]


def ul_reversal_ts(cs, i_entry, up, t_end):
    """First closed underlying bar after entry where the backend SuperTrend flips against the trade."""
    for k in range(i_entry + 1, len(cs)):
        if cs[k].time > t_end:
            return None
        if _st_flip_at(cs, k) == (-1 if up else 1):
            return cs[k].time
    return None


def entry_index(sig, variant):
    return {"BACKEND": sig["i"], "TRIGGER_CLOSE": sig["trig_i"], "NEXT_CANDLE": sig["trig_i"] + 1,
            "LIVE_LAG5": sig["i"] + 5}[variant]


def run_trades(root, cs, sigs, od, args, cov):
    trades = []
    miss = defaultdict(int)
    hold = args.max_hold_min * 60
    for s in sigs:
        up = s["side"] == "CE"
        # ---- UNDERLYING_POINTS (full period)
        for ev in ENTRIES:
            ie = entry_index(s, ev)
            if ie >= len(cs) - 1 or ie < TAIL:
                continue
            te = cs[ie].time
            t_end = min(te + hold, session_end(root, te))
            sgn = 1 if up else -1
            bars = [(c.time, c.close * sgn, c.low if up else -c.high, c.high if up else -c.low, c.close * sgn, c.open * sgn)
                    for c in cs[ie + 1:ie + 1 + args.max_hold_min + 2]]
            e = cs[ie].close * sgn
            a = s["atr_u"]
            stop, t1, t2, t3 = (e - s["stop_mult"] * a, e + s["tgt_mults"][0] * a,
                                e + s["tgt_mults"][1] * a, e + s["tgt_mults"][2] * a)
            rev = ul_reversal_ts(cs, ie, up, t_end)
            for ex in EXITS:
                r = simulate(bars, te, e, stop, t1, t2, t3, a, t_end, ex, rev)
                if r:
                    trades.append(row(s, "UNDERLYING_POINTS", ev, ex, te, e, stop, t1, r, 1, 0.0, None, None, risk=e - stop))
        # ---- OPTION_RUPEES (verified exact contracts only)
        t_first = cs[min(s["trig_i"], s["i"])].time
        t_last = cs[min(len(cs) - 1, s["i"] + 5)].time + hold
        sym, raw = od.snapshot_path(root, s["side"], s["strike"], t_first, t_last)
        kind, lot, expiry = "BIDASK", REGISTRY[root].lot_size, None
        if raw is None:
            r, why = od.listed_contract(root, s["side"], s["strike"], ist(s["ts"]).date()) if od.br.smart else (None, "no Angel")
            if r is None:
                miss[why] += 1
                continue
            raw = od.candle_path(root, r, t_first, t_last)
            if len(raw) < 20:
                miss["listed contract has no candles"] += 1
                continue
            sym, kind, lot, expiry = r["symbol"], "CANDLE_CLOSE+SLIP", int(float(r.get("lotsize") or lot)), _exp(r.get("expiry"))
        else:
            m = re.search(r"(\d{2}[A-Z]{3}\d{2})", sym or "")
            expiry = _exp(m.group(1)) if m else None
        miss["priced:" + kind] += 1
        bars = to_points(kind, raw, args.slip_pct / 100.0)
        for ev in ENTRIES:
            ie = entry_index(s, ev)
            if ie >= len(cs):
                continue
            te = cs[ie].time + 60   # candle close (bars are stamped at their start)
            first = next((b for b in bars if te <= b[0] <= te + 120), None)
            if first is None:
                continue
            entry = first[1]
            atr0 = atr_of(bars, first[0] - 1)   # only data completed before the fill
            lv = vol_levels(entry, atr0, INSTR[root][1], lot) if atr0 else None
            if not lv:
                continue
            stop, t1, t2, t3 = entry - lv[0], entry + lv[1], entry + lv[2], entry + lv[3]
            t_end = min(first[0] + hold, session_end(root, te))
            if first[0] >= t_end:   # fill would land at/after square-off: no trade
                continue
            rev = ul_reversal_ts(cs, ie, up, t_end)
            for ex in EXITS:
                r = simulate(bars, first[0], entry, stop, t1, t2, t3, atr0, t_end, ex, rev,
                             inclusive=kind != "BIDASK", floor=0.05)
                if r:
                    ch = option_costs.charges(entry, r["exit_px"], lot, root).total
                    trades.append(row(s, "OPTION_RUPEES", ev, ex, first[0], entry, stop, t1, r, lot, ch, sym, expiry,
                                      risk=entry - stop, price_kind=kind))
    cov["option"][root] = dict(miss)
    return trades


def row(s, mode, ev, ex, te, entry, stop, t1, r, lot, charges, sym, expiry, risk, price_kind="UNDERLYING"):
    gross_pts = r["exit_px"] - entry
    gross = gross_pts * lot
    mfe, mae = r["mfe"], r["mae"]
    dte = (expiry - ist(te).date()).days if expiry else None
    return {"mode": mode, "instrument": s["root"], "strategy": s["strat"], "entry_variant": ev, "exit_variant": ex,
            "side": s["side"], "signal_ts": hm(s["ts"]), "trigger_ts": hm(s["trig_ts"]), "entry_ts": hm(te),
            "exit_ts": hm(r["exit_ts"]), "_ts": te, "symbol": sym, "expiry": str(expiry) if expiry else None, "dte": dte,
            "price_kind": price_kind, "regime": s["regime"], "conf": s["conf"],
            "entry": round(entry, 2), "stop": round(stop, 2), "t1": round(t1, 2), "exit": round(r["exit_px"], 2),
            "exit_why": r["exit_why"], "first_hit": min(r["hits"], key=r["hits"].get) if r["hits"] else None,
            "sl_hit": "SL" in r["hits"], "t1_hit": "T1" in r["hits"], "t2_hit": "T2" in r["hits"], "t3_hit": "T3" in r["hits"],
            "hold_min": round((r["exit_ts"] - te) / 60.0, 1), "lot": lot,
            "R": round(gross_pts / risk, 3) if risk > 0 else None,
            "mfe_pts": round(mfe, 2), "mae_pts": round(mae, 2),
            "entry_from_low_pct": round((entry - r["win_lo"]) / abs(entry) * 100, 3) if entry else None,
            "exit_from_high_pct": round((r["win_hi"] - r["exit_px"]) / abs(r["win_hi"]) * 100, 3) if r["win_hi"] else None,
            "capture_pct": round(gross_pts / mfe * 100, 1) if mfe > 0 else None,
            "giveback": round((r["peak_before_exit"] - r["exit_px"]) * lot, 2),
            "gross": round(gross, 2), "charges": round(charges, 2), "net": round(gross - charges, 2)}


# ------------------------------------------------------------------ 5. summary
def stats(ts, val="net"):
    v = [t[val] for t in ts if t[val] is not None]
    if not v:
        return None
    w, l = [x for x in v if x > 0], [x for x in v if x <= 0]
    eq = dd = pk = 0.0
    for x in v:
        eq += x; pk = max(pk, eq); dd = max(dd, pk - eq)
    hold = [t["hold_min"] for t in ts]
    cap = [t["capture_pct"] for t in ts if t["capture_pct"] is not None]
    f = lambda xs: round(S.mean(xs), 2) if xs else None
    return {"n": len(v), "win_pct": round(100 * len(w) / len(v), 1), "gross_profit": round(sum(w), 2),
            "gross_loss": round(sum(l), 2), "net": round(sum(v), 2),
            "pf": round(sum(w) / -sum(l), 2) if sum(l) < 0 else None, "avg_win": f(w), "avg_loss": f(l),
            "max_dd": round(dd, 2), "sl": sum(t["sl_hit"] for t in ts), "t1": sum(t["t1_hit"] for t in ts),
            "t2": sum(t["t2_hit"] for t in ts), "t3": sum(t["t3_hit"] for t in ts),
            "avg_hold": f(hold), "med_hold": round(S.median(hold), 1) if hold else None,
            "avg_R": f([t["R"] for t in ts if t["R"] is not None]),
            "entry_from_low_pct": f([t["entry_from_low_pct"] for t in ts if t["entry_from_low_pct"] is not None]),
            "exit_from_high_pct": f([t["exit_from_high_pct"] for t in ts if t["exit_from_high_pct"] is not None]),
            "mfe": f([t["mfe_pts"] for t in ts]), "mae": f([t["mae_pts"] for t in ts]),
            "capture_pct": round(S.median(cap), 1) if cap else None, "giveback": f([t["giveback"] for t in ts])}


def summarise(trades, oos_frac):
    out = []
    groups = defaultdict(list)
    for t in trades:
        groups[(t["mode"], t["instrument"], t["strategy"], t["entry_variant"], t["exit_variant"])].append(t)
    for k, ts in sorted(groups.items()):
        ts.sort(key=lambda t: t["_ts"])
        val = "net" if k[0] == "OPTION_RUPEES" else "R"
        cut = int(len(ts) * (1 - oos_frac))
        base = dict(zip(("mode", "instrument", "strategy", "entry_variant", "exit_variant"), k))
        for slice_name, part in (("ALL", ts), ("IN_SAMPLE", ts[:cut]), ("OUT_OF_SAMPLE", ts[cut:])):
            st = stats(part, val)
            if st:
                out.append({**base, "slice": slice_name, "metric": "₹ net" if val == "net" else "R", **st})
        for dim, fn in (("year", lambda t: t["entry_ts"][:4]), ("month", lambda t: t["entry_ts"][:7]),
                        ("side", lambda t: t["side"]),
                        ("dte", lambda t: "n/a" if t["dte"] is None else ("0" if t["dte"] <= 0 else "1" if t["dte"] == 1
                                          else "2-3" if t["dte"] <= 3 else "4-7" if t["dte"] <= 7 else "8+"))):
            sub = defaultdict(list)
            for t in ts:
                sub[fn(t)].append(t)
            for g, part in sorted(sub.items()):
                st = stats(part, val)
                if st:
                    out.append({**base, "slice": f"{dim}={g}", "metric": "₹ net" if val == "net" else "R", **st})
    return out


def report(summary, cov, args):
    print("=" * 100)
    print("2. DATA COVERAGE")
    for root, c in cov["underlying"].items():
        print(f"   {root:<9} underlying 1-min: {c['bars']} bars {c['first']} .. {c['last']}  sources {c['sources']}")
        if c.get("months_without_data"):
            print(f"             MISSING months (no bars, excluded): {', '.join(c['months_without_data'])}")
    for root, c in cov["option"].items():
        print(f"   {root:<9} option pricing per signal: {c}")
    for mode, unit in (("UNDERLYING_POINTS", "R (underlying, NOT option P&L)"), ("OPTION_RUPEES", "₹ after charges, 1 contract lot")):
        print("=" * 100)
        print(f"3. {mode}  -  unit: {unit}")
        print(f"   {'inst':<9} {'strategy':<22} {'entry':<13} {'exit':<13} {'slice':<13} {'n':>5} {'win%':>5} "
              f"{'net':>11} {'PF':>5} {'maxDD':>9} {'SL':>4} {'T1':>4} {'T3':>4} {'lowΔ%':>6} {'highΔ%':>6} {'cap%':>5}")
        for s in summary:
            if s["mode"] != mode or s["slice"] not in ("IN_SAMPLE", "OUT_OF_SAMPLE", "ALL"):
                continue
            if s["slice"] == "ALL" and s["exit_variant"] != "EXIST_T1":
                continue
            print(f"   {s['instrument']:<9} {s['strategy']:<22} {s['entry_variant']:<13} {s['exit_variant']:<13} "
                  f"{s['slice']:<13} {s['n']:>5} {s['win_pct']:>5} {s['net']:>11} {str(s['pf']):>5} {s['max_dd']:>9} "
                  f"{s['sl']:>4} {s['t1']:>4} {s['t3']:>4} {str(s['entry_from_low_pct']):>6} "
                  f"{str(s['exit_from_high_pct']):>6} {str(s['capture_pct']):>5}")
    print("=" * 100)
    print("4. CONSISTENCY - does a variant beat BACKEND+EXIST_T1 on its own instrument in BOTH halves?")
    idx = {(s["mode"], s["instrument"], s["strategy"], s["entry_variant"], s["exit_variant"], s["slice"]): s for s in summary}
    for mode in ("OPTION_RUPEES", "UNDERLYING_POINTS"):
        for strat in STRATS:
            for ev in ENTRIES:
                for ex in EXITS:
                    if (ev, ex) == ("BACKEND", "EXIST_T1"):
                        continue
                    wins, tot = [], 0
                    for root in args.instruments:
                        ok = []
                        for sl in ("IN_SAMPLE", "OUT_OF_SAMPLE"):
                            a = idx.get((mode, root, strat, ev, ex, sl)); b = idx.get((mode, root, strat, "BACKEND", "EXIST_T1", sl))
                            if a and b and b["n"] >= 10:
                                ok.append(a["net"] > b["net"])
                        if len(ok) == 2:
                            tot += 1
                            if all(ok):
                                wins.append(root)
                    if tot and len(wins) == tot:
                        print(f"   {mode:<17} {strat:<22} {ev:<13} {ex:<13} better in both halves on {wins}")
    print("   (only rows that improved on EVERY instrument with >=10 trades per half are listed; none = no consistent edge)")
    print("Notes: exits and entry variants were fixed before running; nothing was tuned on these results.")
    print("On completed 1-min bars the replayed engine fires ON the trigger candle, so BACKEND usually equals")
    print("TRIGGER_CLOSE here; the LIVE tick-level delay (median 5.4 min for Ignition) is what LIVE_LAG5 emulates.")
    print("UNDERLYING_POINTS rows are signal quality on the underlying only and are never option P&L.")


def main():
    ap = argparse.ArgumentParser()
    today = dt.date.today()
    ap.add_argument("--from", dest="d0", default=str(today - dt.timedelta(days=5 * 365)))
    ap.add_argument("--to", dest="d1", default=str(today))
    ap.add_argument("--instruments", default="NIFTY,SENSEX,BANKNIFTY,CRUDEOIL")
    ap.add_argument("--strategies", default=",".join(STRATS))
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--no-angel", action="store_true")
    ap.add_argument("--max-hold-min", type=int, default=90)
    ap.add_argument("--slip-pct", type=float, default=0.5)
    ap.add_argument("--oos-frac", type=float, default=0.3)
    ap.add_argument("--out", default=os.path.join(settings.data_dir, "backtest", "bt5y"))
    args = ap.parse_args([a for a in sys.argv[1:] if a != "-"])
    args.instruments = [x.strip().upper() for x in args.instruments.split(",") if x.strip().upper() in INSTR]
    strategies = [x.strip().upper() for x in args.strategies.split(",") if x.strip().upper() in STRATS]
    d0, d1 = dt.date.fromisoformat(args.d0), dt.date.fromisoformat(args.d1)
    os.makedirs(args.out, exist_ok=True)
    import fcntl
    lock = open(os.path.join(args.out, ".run.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another backtest run is already in progress (lock held) - not starting a second one.")
    cov = {"verify": {}, "underlying": {}, "option": {}}
    print(f"RESEARCH ONLY - no orders, no LIVE setting changes. Range {d0} .. {d1}; instruments {args.instruments}; "
          f"strategies {strategies}")
    br = Broker(not args.no_angel)
    verify(br, args.instruments, cov)
    if args.verify_only:
        print(json.dumps(cov["verify"], indent=1, default=str))
        return
    cache = Cache(args.out)
    od = OptionData(br, cache, args.slip_pct / 100.0)
    trades, all_sigs = [], []
    spans = []
    y = d0
    while y <= d1:  # one calendar year at a time keeps memory low next to the LIVE app
        e = min(d1, dt.date(y.year, 12, 31))
        spans.append((y, e))
        y = e + dt.timedelta(days=1)
    for root, (a, b) in [(r, sp) for r in args.instruments for sp in spans]:
        print(f"-- {root} {a}..{b}: loading underlying")
        cov_ul = {"underlying": {}}
        cs = underlying(br, cache, root, a - dt.timedelta(days=4), b, args.refresh, cov_ul)
        u = cov_ul["underlying"].get(root, {})
        c0 = cov["underlying"].setdefault(root, {"bars": 0, "first": None, "last": None, "sources": {}})
        c0["bars"] += u.get("bars", 0)
        c0["first"] = c0["first"] or u.get("first")
        c0["last"] = u.get("last") or c0["last"]
        for k, v in (u.get("sources") or {}).items():
            c0["sources"][k] = c0["sources"].get(k, 0) + v
        gl = c0.setdefault("months_without_data", [])
        gl += [g for g in u.get("months_without_data", [])   # warm-up days before the span don't count
               if g not in gl and g[:6] >= f"{a.year}{a.month:02d}"]
        if len(cs) <= TAIL:
            print(f"   {root}: no underlying data - skipped")
            continue
        d0_ts = int(dt.datetime.combine(a, dt.time(0), IST).timestamp())
        d1_ts = int(dt.datetime.combine(b, dt.time(23, 59), IST).timestamp())
        fp = f"{root}_{a}_{b}_{len(cs)}_{cs[-1].time}_{settings.supertrend_period}_{settings.supertrend_multiplier}_" \
             f"{settings.ignition_body_factor}_{settings.ignition_volume_factor}"
        sp = os.path.join(cache.dir, f"signals_{fp}.json")
        if os.path.exists(sp) and not args.refresh:
            sigs = json.load(open(sp))
            print(f"   {root}: signals from cache {sp}")
        else:
            sigs = gen_signals(root, cs, strategies, d0_ts)
            json.dump(sigs, open(sp, "w"))
        print(f"   {root}: {len(sigs)} signals " + str({k: sum(1 for s in sigs if s['strat'] == k) for k in {s['strat'] for s in sigs}}))
        sigs = [s for s in sigs if s["ts"] <= d1_ts]
        all_sigs += sigs
        opt_before = dict(cov["option"].get(root, {}))
        trades += run_trades(root, cs, [s for s in sigs if s["strat"] in strategies], od, args, cov)
        for k, v in opt_before.items():
            cov["option"][root][k] = cov["option"][root].get(k, 0) + v
        _ST_MEMO.clear()
        del cs
    stamp = dt.datetime.now(IST).strftime("%Y%m%d_%H%M")
    od_dir = os.path.join(args.out, f"out_{stamp}")
    os.makedirs(od_dir, exist_ok=True)
    if trades:
        keys = [k for k in trades[0] if k != "_ts"]
        with open(os.path.join(od_dir, "trades.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, keys, extrasaction="ignore"); w.writeheader(); w.writerows(trades)
    summary = summarise(trades, args.oos_frac)
    if summary:
        with open(os.path.join(od_dir, "summary.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, list(summary[0].keys())); w.writeheader(); w.writerows(summary)
    with open(os.path.join(od_dir, "summary.json"), "w") as f:
        json.dump({"coverage": cov, "signals": len(all_sigs), "summary": summary}, f, indent=1, default=str)
    report(summary, cov, args)
    print(f"Saved: {od_dir}/trades.csv, summary.csv, summary.json")


if __name__ == "__main__":
    main()
