"""Regime Lab historical replay (research only; no broker, no DB, no LIVE).

ESTIMATED: 1 year of NIFTY/SENSEX index 1-min candles, option premium from the calibrated
Black-Scholes model (model.py: IV = k x India VIX, k fitted on the real Angel window), fills at
mid +/- half the median real spread, +/- Rs 0.05 slippage, real charges. Chronological split:
TRAIN first 50% of sessions, VALIDATION next 25%, OOS last 25%. Regime thresholds and each
book's stop/exit variant are chosen on TRAIN only and then frozen.
REAL: Oct-Dec futures 1-min candles (live signal source) + recorded Angel option bid/ask: entry at
the recorded ask, exits at the recorded bid; trades without a recorded quote are counted, not priced.
Same rules code as the live books (app/analysis/regime_lab_core.py).
Run: QT_REPLAY_DATA=<dir with the data files> python research/regime_lab_replay.py  (offline, read-only)"""
import sys, os, csv, gzip, json, bisect, collections, itertools, datetime as dt, statistics as S
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('QT_REPLAY_DATA', HERE)   # model.py, hist.csv, k.json, labels_*.csv, fut_ns.csv, opt_ns.csv.gz
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, DATA)
from app.analysis import regime_lab_core as C
from app.analysis.option_costs import charges
from app.market.instruments import get_spec
from model import load_hist, Model, bs, STEP, IST
K = json.load(open(os.path.join(DATA, 'k.json')))
HALF = {i: K['spread'][i] / 2 for i in ('NIFTY', 'SENSEX')}
SLIP = 0.05
LOT = {i: int(get_spec(i).lot_size) for i in C.INSTRUMENTS}
data = load_hist(); M = Model(data, K['k'])
def dday(t): return dt.datetime.fromtimestamp(t, IST).date()

def labels(inst):
    return {r['day']: r['regime'] for r in csv.DictReader(open(os.path.join(DATA, f'labels_{inst}.csv')))}

def prep(m1):
    bars = C.enrich(C.build_bars(m1, 5))
    days = collections.OrderedDict()
    for b in bars: days.setdefault(b['day'], []).append(b)
    mins = collections.defaultdict(list)
    for c in m1: mins[C.day_of(c[0])].append(c)
    return days, mins

def split_of(day, order):
    i = order.index(day); n = len(order)
    return 'TRAIN' if i < n * 0.5 else 'VALIDATION' if i < n * 0.75 else 'OOS'

# ------------------------------------------------------------------ regime calibration
def regime_score(days, lab, P, use):
    tr_ok, tr_opp, sw_ok, chg = [], [], [], []
    for d in use:
        rg = [r[0] for b, r in zip(days[d], C.regimes_for_day(days[d], P)) if b['end'] > C.OBS_END]
        if not rg: continue
        chg.append(sum(1 for a, b in zip(rg, rg[1:]) if a != b))
        L = lab.get(d)
        if L == 'UPTREND': tr_ok.append(rg.count(C.UP) / len(rg)); tr_opp.append(rg.count(C.DOWN) / len(rg))
        elif L == 'DOWNTREND': tr_ok.append(rg.count(C.DOWN) / len(rg)); tr_opp.append(rg.count(C.UP) / len(rg))
        elif L == 'SIDEWAYS': sw_ok.append(rg.count(C.SIDE) / len(rg))
    m = lambda x: sum(x) / len(x) if x else 0
    return m(tr_ok) + m(sw_ok) - 2 * m(tr_opp) - m(chg) / 40, dict(trend_ok=m(tr_ok), trend_opp=m(tr_opp),
                                                                    side_ok=m(sw_ok), chg=m(chg))

# ------------------------------------------------------------------ pricing
class Est:
    label = 'ESTIMATED'
    def __init__(self, inst): self.inst = inst
    def open(self, sig, t, S0):
        call = sig['dirn'] > 0; d0 = dday(t); ex = M.expiry(self.inst, d0, K.get('roll_on_expiry', False))
        k = round(S0 / STEP[self.inst]) * STEP[self.inst]
        self.f = lambda S, tt: bs(S, k, M.T(self.inst, tt, ex), M.sigma(self.inst, tt, ex), call)
        self.expiry_day = ex == d0
        self.audit = dict(strike=k)
        return round(self.f(S0, t) * (1 + HALF[self.inst]) + SLIP, 2), t
    def bid(self, S, t): return max(0.05, round(self.f(S, t) * (1 - HALF[self.inst]) - SLIP, 2))

class Real:
    label = 'REAL'
    def __init__(self, inst, Q):
        self.inst = inst; self.Q = Q[inst]; self.ts = sorted(self.Q)
    def _at(self, t, within=180):
        i = bisect.bisect_left(self.ts, t)
        if i < len(self.ts) and self.ts[i] - t <= within: return self.ts[i]
        return None
    def open(self, sig, t, S0):
        """(ask + slip, quote time) of the ATM contract at the first recorded quote within 180 s, else a skip reason."""
        typ = 'CE' if sig['dirn'] > 0 else 'PE'
        tq = self._at(t)
        if tq is None:
            i = bisect.bisect_left(self.ts, t)
            gap = (self.ts[i] - t) if i < len(self.ts) else None
            return 'no recorded quote within 180 s' + (f' (next {int(gap)} s later)' if gap is not None else ' (none later)')
        snap = self.Q[tq]; spot = snap['_spot'] or S0
        ks = sorted({k for k in snap if k != '_spot' and k[1] == typ})
        if not ks: return f'no recorded {typ} strikes in the snapshot'
        self.key = min(ks, key=lambda k: abs(k[0] - spot))
        b, a = snap[self.key]
        if not (a and b and a >= b > 0): return f'invalid recorded book bid {b} ask {a}'
        self.expiry_day = M.expiry(self.inst, dday(t), False) == dday(t)
        self.audit = dict(strike=self.key[0], entry_bid=b, entry_ask=a, entry_spread_pct=round((a - b) / a * 100, 2),
                          entry_quote_lag=tq - t)
        return round(a + SLIP, 2), tq
    def bid(self, S, t):
        tq = self._at(t, 120)
        if tq is None:
            self.miss = 'no recorded snapshot'; return None
        v = self.Q[tq].get(self.key)
        if not v:
            self.miss = 'held strike not in the recorded strike window'; return None
        if not (v[0] and v[0] > 0):
            self.miss = 'recorded bid empty'; return None
        self.audit.update(exit_bid=v[0], exit_ask=v[1], exit_spread_pct=round((v[1] - v[0]) / v[1] * 100, 2) if v[1] else None,
                          exit_quote_lag=tq - t)
        return max(0.05, round(v[0] - SLIP, 2))
    def next_bid(self, t, t_end):
        """(bid - slip, time) at the first later snapshot with a bid for the held strike, as the paper book waits for one."""
        for tq in self.ts[bisect.bisect_left(self.ts, t):bisect.bisect_left(self.ts, t_end)]:
            v = self.Q[tq].get(self.key)
            if v and v[0] and v[0] > 0:
                self.audit.update(exit_bid=v[0], exit_ask=v[1], exit_spread_pct=round((v[1] - v[0]) / v[1] * 100, 2) if v[1] else None,
                                  exit_quote_lag=tq - t)
                return max(0.05, round(v[0] - SLIP, 2)), tq
        return None

def load_real():
    Q = {'NIFTY': {}, 'SENSEX': {}}
    for r in csv.DictReader(gzip.open(os.path.join(DATA, 'opt_ns.csv.gz'), 'rt')):
        if r['source'] != 'REAL_BROKER': continue
        snap = Q[r['instrument']].setdefault(int(r['ts']), {'_spot': None})
        snap['_spot'] = float(r['spot'] or 0) or snap['_spot']
        b, a = float(r['bid'] or 0), float(r['ask'] or 0)
        snap[(float(r['strike']), r['option_type'])] = (b, a)
    return Q

# ------------------------------------------------------------------ simulation
def simulate(inst, sig, day_bars, regimes, m1, stop_m, mode, pricer):
    """Entry at the first minute after the signal bar close; exits checked minute by minute."""
    t0 = sig['t']
    i0 = next((i for i, c in enumerate(m1) if c[0] >= t0), None)
    if i0 is None: return None
    S0 = m1[i0][1]
    stop0 = sig['stops'][stop_m]
    R = (sig['entry_ref'] - stop0) * sig['dirn']
    if (S0 - stop0) * sig['dirn'] <= 0 or abs(S0 - sig['entry_ref']) > 0.5 * R: return dict(skip='late/through stop')
    got = pricer.open(sig, m1[i0][0], S0)
    if isinstance(got, str): return dict(skip=got)
    E, tE = got
    # the position exists only from the minute its entry quote was recorded
    i0 = next((i for i, c in enumerate(m1) if c[0] + 60 > tE), None)
    if i0 is None: return dict(skip='entry quote after the last candle')
    if tE > m1[i0][0]:
        S0 = m1[i0][4] if i0 + 1 >= len(m1) else m1[i0 + 1][1]
        i0 = min(i0 + 1, len(m1) - 1)
        if (S0 - stop0) * sig['dirn'] <= 0 or abs(S0 - sig['entry_ref']) > 0.5 * R:
            return dict(skip='late/through stop by the time the entry quote was recorded')
    tr = C.Trade(sig, stop_m, mode, S0, E)
    bar_end = {b['t_end']: (b, r[0]) for b, r in zip(day_bars, regimes)}
    X = why = tx = None; mfe = mae = 0.0
    for c in m1[i0:]:
        t, o, h, l, cl = c[:5]
        if C.minute(t) >= C.TIME_EXIT:
            X = pricer.bid(o, t); why = 'TIME EXIT'; tx = t; break
        hit = tr.on_price(h, l)
        fav = ((h if tr.dirn > 0 else l) - S0) * tr.dirn; adv = ((l if tr.dirn > 0 else h) - S0) * tr.dirn
        mfe, mae = max(mfe, fav), min(mae, adv)
        if hit:
            lvl = hit[1]
            gap = (o - lvl) * tr.dirn < 0 if hit[0] != 'TARGET' else (o - lvl) * tr.dirn > 0
            Sx = o if gap and t > m1[i0][0] else lvl
            X = pricer.bid(Sx, t + 59); why = hit[0]; tx = t + 59; break
        pb = pricer.bid(l if tr.dirn > 0 else h, t + 59)
        if pb is not None:
            w = tr.on_premium(pb)
            if w:
                X = pb; why = w; tx = t + 59; break
        if t + 60 in bar_end:
            b, reg = bar_end[t + 60]
            w = tr.on_bar(b, reg)
            if w:
                X = pricer.bid(cl, t + 60); why = w; tx = t + 60; break
    if why is None:
        last = m1[-1]; X = pricer.bid(last[4], last[0]); why = 'END'; tx = last[0]
    delayed = False
    if X is None and hasattr(pricer, 'next_bid'):
        d = dday(tx)
        got = pricer.next_bid(tx, dt.datetime(d.year, d.month, d.day, 15, 30, tzinfo=IST).timestamp())
        if got:
            X, tx = got; delayed = True
    if X is None:   # never filled: the book cannot take another trade that session
        return dict(skip=f'no recorded bid for the rest of the session after the {why} exit ({getattr(pricer, "miss", "?")})', exit_ts=m1[-1][0])
    q = LOT[inst]; ch = charges(E, X, q, inst).total
    return dict(entry=E, exit=X, gross=round((X - E) * q, 2), costs=round(ch, 2), net=round((X - E) * q - ch, 2),
                reason=why, exit_ts=tx, mfe=round(mfe, 1), mae=round(mae, 1), R=round(R, 1), expiry=pricer.expiry_day,
                trails=len(tr.trail), entry_ts=tE, delayed_exit_bid=delayed, **pricer.audit)

def run_book(inst, strat, days, mins, pricer_f, stop_m, mode, use, order, P):
    out = []
    for d in use:
        db = days[d]; rg = C.regimes_for_day(db, P)
        busy_until = 0
        for s in C.detect(db, rg, P):
            if s['strategy'] != strat: continue
            if s['t'] <= busy_until:
                continue
            r = simulate(inst, s, db, rg, mins[d], stop_m, mode, pricer_f())
            if r is None: continue
            row = dict(inst=inst, strategy=strat, side=s['side'], day=d, split=split_of(d, order), sig_end=s['end'],
                       regime=s['regime'], stop_method=stop_m, exit_mode=mode, body_pct=db[s['j']]['body_pct'],
                       rvol=db[s['j']].get('rvol'), adx=round(db[s['j']]['adx'] or 0, 1))
            row.update(r)
            out.append(row)
            if 'exit_ts' in r: busy_until = r['exit_ts']
    return out

def stats(rows):
    rows = [r for r in rows if 'net' in r]
    n = len(rows)
    if not n: return dict(trades=0)
    nets = [r['net'] for r in rows]; w = [x for x in nets if x > 0]; l = [x for x in nets if x <= 0]
    cum = pk = dd = 0
    for x in nets: cum += x; pk = max(pk, cum); dd = max(dd, pk - cum)
    sl = sum(1 for r in rows if r['reason'] == 'STOP LOSS')
    return dict(trades=n, wins=len(w), win_pct=round(len(w) / n * 100, 1), sl=sl, sl_pct=round(sl / n * 100, 1),
                net=round(sum(nets)), pf=round(sum(w) / -sum(l), 2) if l and sum(l) < 0 else None, max_dd=round(dd),
                avg_win=round(S.mean(w)) if w else None, avg_loss=round(S.mean(l)) if l else None,
                costs=round(sum(r['costs'] for r in rows)))

def main():
    report = {}; all_rows = []
    for inst in C.INSTRUMENTS:
        m1 = [(t, o, h, l, c, 0) for t, o, h, l, c in data[inst]]
        days, mins = prep(m1); order = list(days); lab = labels(inst)
        train = [d for d in order if split_of(d, order) == 'TRAIN']
        # 1) regime thresholds on TRAIN only
        best = None
        for adx_on, conf, slope in itertools.product((20.0, 22.0, 25.0), (2, 3), (0.03, 0.04, 0.06)):
            P = dict(C.PARAMS[inst], adx_on=adx_on, adx_off=adx_on - 4, confirm=conf, slope_on=slope)
            sc, det = regime_score(days, lab, P, train)
            if best is None or sc > best[0]: best = (sc, P, det)
        P = best[1]
        report[inst] = dict(regime_params={k: P[k] for k in ('adx_on', 'adx_off', 'confirm', 'slope_on')},
                            regime_train=best[2])
        for split in ('VALIDATION', 'OOS'):
            report[inst][f'regime_{split.lower()}'] = regime_score(days, lab, P, [d for d in order if split_of(d, order) == split])[1]
        rc = collections.Counter()
        for d in order:
            rc.update(r[0] for b, r in zip(days[d], C.regimes_for_day(days[d], P)) if b['end'] > C.OBS_END)
        report[inst]['regime_share'] = {k: round(v / sum(rc.values()) * 100, 1) for k, v in rc.items()}
        # 2) per strategy: stop x exit variant on TRAIN only
        report[inst]['books'] = {}
        for strat in C.STRATEGIES:
            cand = []
            for sm, em in itertools.product(C.STOP_METHODS, C.EXIT_MODES):
                rows = run_book(inst, strat, days, mins, lambda: Est(inst), sm, em, train, order, P)
                st = stats(rows)
                cand.append((st.get('net', -1e9) if st['trades'] >= 10 else -1e9, sm, em, st))
            cand.sort(key=lambda x: -x[0])
            _, sm, em, st_tr = cand[0]
            rows = run_book(inst, strat, days, mins, lambda: Est(inst), sm, em, order, order, P)
            all_rows += rows
            report[inst]['books'][strat] = dict(variant=[sm, em], grid_train=[dict(stop=c[1], exit=c[2], **c[3]) for c in cand],
                                                **{sp: stats([r for r in rows if r['split'] == sp]) for sp in ('TRAIN', 'VALIDATION', 'OOS')})
    # 3) REAL quotes on futures candles (Oct-Dec)
    Q = load_real(); real_rows = []
    fut = collections.defaultdict(list)
    for r in csv.DictReader(open(os.path.join(DATA, 'fut_ns.csv'))):
        fut[r['instrument']].append((int(r['ts']), float(r['open']), float(r['high']), float(r['low']), float(r['close']), float(r['volume'] or 0)))
    for inst in C.INSTRUMENTS:
        m1 = sorted(fut[inst]); days, mins = prep(m1); order = list(days)
        P = dict(C.PARAMS[inst], **report[inst]['regime_params'])
        report[inst]['real'] = {}
        for strat in C.STRATEGIES:
            sm, em = report[inst]['books'][strat]['variant']
            rr = run_book(inst, strat, days, mins, lambda: Real(inst, Q), sm, em, order, order, P)
            re = run_book(inst, strat, days, mins, lambda: Est(inst), sm, em, order, order, P) if False else []
            for r in rr: r['split'] = 'REAL_OCT_DEC'
            real_rows += rr
            report[inst]['real'][strat] = dict(stats(rr), signals=len(rr), unpriced=sum(1 for r in rr if 'net' not in r),
                                               sessions=len(order))
    json.dump(report, open(os.path.join(DATA, 'replay_report.json'), 'w'), indent=1, default=str)
    keys = sorted({k for r in all_rows + real_rows for k in r})
    with open(os.path.join(DATA, 'replay_trades.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=keys); w.writeheader()
        for r in all_rows + real_rows: w.writerow(r)
    print(json.dumps({i: dict(regime=report[i]['regime_params'], share=report[i]['regime_share'],
                              train=report[i]['regime_train'], oos=report[i]['regime_oos'],
                              books={s: dict(v=b['variant'], **{sp: {k: b[sp].get(k) for k in ('trades', 'sl_pct', 'net', 'pf', 'max_dd')}
                                                                 for sp in ('TRAIN', 'VALIDATION', 'OOS')})
                                     for s, b in report[i]['books'].items()},
                              real={s: {k: v.get(k) for k in ('signals', 'trades', 'unpriced', 'net', 'pf', 'sl_pct')}
                                    for s, v in report[i]['real'].items()}) for i in C.INSTRUMENTS}, indent=1))

if __name__ == '__main__':
    main()
