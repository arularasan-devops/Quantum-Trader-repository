"""Per-book breakdowns from replay_trades.csv + the 50-MA / strong-candle / 3-minute-entry concept audit."""
import csv, json, collections, os, sys
sys.argv = ['x']
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import regime_lab_replay as RP
from app.analysis import regime_lab_core as C
HERE = RP.DATA
rows = [r for r in csv.DictReader(open(os.path.join(HERE, 'replay_trades.csv'))) if r.get('net')]
for r in rows:
    for k in ('net', 'costs', 'gross', 'exit_ts'): r[k] = float(r[k]) if r[k] else 0.0
    r['expiry'] = r['expiry'] == 'True'
def tod(m):
    m = int(m); return '09:30-11:00' if m <= 660 else '11:00-13:00' if m <= 780 else '13:00-14:30'
out = collections.defaultdict(dict)
for r in rows:
    key = f"{r['inst']} {r['strategy']}"
    for dim, val in (('split', r['split']), ('side', r['side']), ('regime', r['regime']), ('time', tod(r['sig_end'])),
                     ('expiry', 'expiry day' if r['expiry'] else 'non-expiry'), ('exit', r['reason'])):
        if r['split'] == 'REAL_OCT_DEC' and dim != 'split': continue
        out[key].setdefault(dim, collections.defaultdict(list))[val].append(r)
res = {k: {d: {v: RP.stats(rs) for v, rs in vv.items()} for d, vv in dims.items()} for k, dims in out.items()}

# ---- concept audit: 50 MA + strong 5m candle + 3-minute confirmation beyond the signal bar
def concept(inst, strat, days, mins, P, order):
    sm, em = C.VARIANTS[(strat, inst)]
    base, conf = [], []
    for d in order:
        db = days[d]; rg = C.regimes_for_day(db, P); m1 = mins[d]
        b3 = C.build_bars([c for c in m1], 3)
        busy = busy2 = 0
        for s in C.detect(db, rg, P):
            if s['strategy'] != strat: continue
            b = db[s['j']]
            if not ((b['c'] - b['e50']) * s['dirn'] > 0 and b['body_pct'] >= 0.6): continue   # 50MA side + strong candle
            if s['t'] > busy:
                r = RP.simulate(inst, s, db, rg, m1, sm, em, RP.Est(inst))
                if r and 'net' in r: base.append(dict(r, split=RP.split_of(d, order))); busy = r['exit_ts']
            lvl = b['h'] if s['dirn'] > 0 else b['l']
            nxt = [x for x in b3 if x['t'] >= s['t']][:3]
            hit = next((x for x in nxt if (x['c'] - lvl) * s['dirn'] > 0), None)
            if hit and hit['t_end'] > busy2:
                s2 = dict(s, t=hit['t_end'], entry_ref=hit['c'])
                r = RP.simulate(inst, s2, db, rg, m1, sm, em, RP.Est(inst))
                if r and 'net' in r: conf.append(dict(r, split=RP.split_of(d, order))); busy2 = r['exit_ts']
    return base, conf
audit = {}
P_ = {i: dict(C.PARAMS[i]) for i in C.INSTRUMENTS}
for inst in C.INSTRUMENTS:
    m1 = [(t, o, h, l, c, 0) for t, o, h, l, c in RP.data[inst]]
    days, mins = RP.prep(m1); order = list(days)
    for strat in ('TP_CE', 'TP_PE', 'ORB_CE', 'ORB_PE'):
        allr = [r for r in rows if r['inst'] == inst and r['strategy'] == strat and r['split'] != 'REAL_OCT_DEC']
        base, conf = concept(inst, strat, days, mins, P_[inst], order)
        audit[f'{inst} {strat}'] = {sp: dict(approved=RP.stats([r for r in allr if r['split'] == sp]),
                                             strong_50ma=RP.stats([r for r in base if r['split'] == sp]),
                                             strong_50ma_3m_entry=RP.stats([r for r in conf if r['split'] == sp]))
                                    for sp in ('TRAIN', 'VALIDATION', 'OOS')}
json.dump(dict(breakdowns=res, concept_audit=audit), open(os.path.join(HERE, 'breakdowns.json'), 'w'), indent=1)
for k, v in audit.items():
    print(k, ' | '.join(f"{sp[:3]}: " + ' / '.join(f"{n[:6]} n={x.get('trades')} net={x.get('net')} pf={x.get('pf')}" for n, x in d.items())
                        for sp, d in v.items()))
