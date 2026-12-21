"""Regime Lab pre-enable audit (research only; no broker, no DB, no LIVE; changes no parameter).

Uses the frozen regime thresholds and per-book variants from replay_report.json (chosen on TRAIN).
1. Regime classification vs the hindsight day label, by split: bar-level confusion matrix and
   false UP_TREND / DOWN_TREND / SIDEWAYS counts.
2. Real-quote window: every unpriced signal with its reason, and a selection-bias check that prices
   the SAME signals with the estimated model and compares priced vs unpriced groups.
3. Fill audit of every real-quote trade: recorded bid/ask, spread, slippage, charges, net.
Run after regime_lab_replay.py:  QT_REPLAY_DATA=<dir> python research/regime_lab_audit.py"""
import os, csv, json, collections, statistics as S, datetime as dt
import regime_lab_replay as R
C = R.C
OUT = os.path.join(R.DATA, 'audit_report.json')
MAP = {'UPTREND': C.UP, 'DOWNTREND': C.DOWN, 'SIDEWAYS': C.SIDE}


def regime_matrix(rep):
    res = {}
    for inst in C.INSTRUMENTS:
        m1 = [(t, o, h, l, c, 0) for t, o, h, l, c in R.data[inst]]
        days, _ = R.prep(m1); order = list(days); lab = R.labels(inst)
        P = dict(C.PARAMS[inst], **rep[inst]['regime_params'])
        res[inst] = {}
        for split in ('TRAIN', 'VALIDATION', 'OOS'):
            bars = collections.Counter(); dmaj = collections.Counter(); ndays = collections.Counter()
            for d in order:
                if R.split_of(d, order) != split or lab.get(d) not in MAP: continue
                rg = [r[0] for b, r in zip(days[d], C.regimes_for_day(days[d], P)) if b['end'] > C.OBS_END]
                if not rg: continue
                L = MAP[lab[d]]; ndays[L] += 1
                for g in rg: bars[(L, g)] += 1
                dec = [g for g in rg if g != C.UNC]
                dmaj[(L, collections.Counter(dec).most_common(1)[0][0] if dec else C.UNC)] += 1
            row = {}
            for L in (C.UP, C.DOWN, C.SIDE):
                tot = sum(v for (a, _), v in bars.items() if a == L) or 1
                row[L] = dict(days=ndays[L], bars={g: round(bars[(L, g)] / tot * 100, 1) for g in (C.UP, C.DOWN, C.SIDE, C.UNC)},
                              day_majority={g: dmaj[(L, g)] for g in (C.UP, C.DOWN, C.SIDE, C.UNC)})
            false = {}
            for g in (C.UP, C.DOWN, C.SIDE):
                called = sum(v for (a, b), v in bars.items() if b == g)
                wrong = sum(v for (a, b), v in bars.items() if b == g and a != g)
                false[g] = dict(bars_called=called, false_bars=wrong, false_pct=round(wrong / called * 100, 1) if called else None,
                                false_by_true_label={a: bars[(a, g)] for a in (C.UP, C.DOWN, C.SIDE) if a != g},
                                false_days=sum(v for (a, b), v in dmaj.items() if b == g and a != g))
            res[inst][split] = dict(by_true_label=row, false_calls=false)
    return res


def bucket(m):   # m = signal bar end, minutes after midnight IST
    return '09:30-10:30' if m < 630 else '10:30-12:00' if m < 720 else '12:00-13:30' if m < 810 else '13:30-15:10'


def real_audit(rep):
    Q = R.load_real()
    fut = collections.defaultdict(list)
    for r in csv.DictReader(open(os.path.join(R.DATA, 'fut_ns.csv'))):
        fut[r['instrument']].append((int(r['ts']), float(r['open']), float(r['high']), float(r['low']), float(r['close']), float(r['volume'] or 0)))
    out = {}; trades = []
    for inst in C.INSTRUMENTS:
        m1 = sorted(fut[inst]); days, mins = R.prep(m1); order = list(days)
        P = dict(C.PARAMS[inst], **rep[inst]['regime_params'])
        qts = sorted(Q[inst]); qdays = sorted({R.dday(t).isoformat() for t in qts})
        reasons = collections.Counter(); grp = collections.defaultdict(list); side = {}
        for strat in C.STRATEGIES:
            sm, em = rep[inst]['books'][strat]['variant']
            real = R.run_book(inst, strat, days, mins, lambda: R.Real(inst, Q), sm, em, order, order, P)
            # the SAME signals the real book saw, each also priced by the estimated model (selection-bias control)
            sigs = {}
            for d in order:
                rg = C.regimes_for_day(days[d], P)
                for s in C.detect(days[d], rg, P):
                    if s['strategy'] == strat: sigs[(d, s['end'])] = (s, rg)
            def est_of(r):
                s, rg = sigs[(r['day'], r['sig_end'])]
                return R.simulate(inst, s, days[r['day']], rg, mins[r['day']], sm, em, R.Est(inst)) or {}
            for r in real:
                tag = 'priced' if 'net' in r else 'unpriced'
                if tag == 'unpriced': reasons[r['skip'].split(' (next')[0]] += 1
                e = est_of(r)
                grp[tag].append(dict(strategy=strat, side=r['side'], regime=r['regime'], tod=bucket(r['sig_end']),
                                     est_net=e.get('net') if e else None, est_sl=(e or {}).get('reason') == 'STOP LOSS',
                                     day=r['day'], quote_day=r['day'] in qdays, skip=r.get('skip')))
                if 'net' in r:
                    q = R.LOT[inst]
                    trades.append(dict(inst=inst, strategy=strat, day=r['day'], side=r['side'], strike=r.get('strike'),
                                       entry_ask=r.get('entry_ask'), entry_bid=r.get('entry_bid'), entry_spread_pct=r.get('entry_spread_pct'),
                                       entry_quote_lag_s=r.get('entry_quote_lag'), entry_fill=r['entry'],
                                       exit_bid=r.get('exit_bid'), exit_ask=r.get('exit_ask'), exit_spread_pct=r.get('exit_spread_pct'),
                                       exit_quote_lag_s=r.get('exit_quote_lag'), exit_fill=r['exit'], lot=q,
                                       slippage_rs=round(2 * R.SLIP * q, 2), spread_cost_rs=round(((r['entry_ask'] - r['entry_bid']) / 2 +
                                       ((r['exit_ask'] - r['exit_bid']) / 2 if r.get('exit_ask') else 0)) * q, 2),
                                       gross=r['gross'], charges=r['costs'], net=r['net'], reason=r['reason'],
                                       check_entry=abs(r['entry'] - (r['entry_ask'] + R.SLIP)) < 1e-6,
                                       check_exit=abs(r['exit'] - (r['exit_bid'] - R.SLIP)) < 1e-6,
                                       check_net=abs(r['net'] - ((r['exit'] - r['entry']) * q - r['costs'])) < 0.02))
        def summ(rows):
            pr = [x for x in rows if x['est_net'] is not None]; n = [x['est_net'] for x in pr]
            return dict(signals=len(rows), est_priced=len(n), est_net_avg=round(S.mean(n)) if n else None,
                        est_win_pct=round(sum(1 for v in n if v > 0) / len(n) * 100, 1) if n else None,
                        est_sl_pct=round(sum(1 for x in pr if x['est_sl']) / len(pr) * 100, 1) if pr else None,
                        by_strategy=dict(collections.Counter(x['strategy'] for x in rows)),
                        by_side=dict(collections.Counter(x['side'] for x in rows)),
                        by_regime=dict(collections.Counter(x['regime'] for x in rows)),
                        by_time=dict(collections.Counter(x['tod'] for x in rows)),
                        on_days_with_any_quote=sum(1 for x in rows if x['quote_day']))
        out[inst] = dict(sessions=len(order), quote_sessions=len(qdays), unpriced_reasons=dict(reasons),
                         priced=summ(grp['priced']), unpriced=summ(grp['unpriced']),
                         unpriced_list=[{k: x[k] for k in ('day', 'strategy', 'side', 'tod', 'skip')} for x in grp['unpriced']])
    return out, trades


def main():
    rep = json.load(open(os.path.join(R.DATA, 'replay_report.json')))
    reg = regime_matrix(rep)
    real, trades = real_audit(rep)
    json.dump(dict(regime=reg, real=real), open(OUT, 'w'), indent=1, default=str)
    with open(os.path.join(R.DATA, 'real_fill_audit.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(trades[0]) if trades else ['none']); w.writeheader(); w.writerows(trades)
    print(json.dumps(dict(regime={i: {s: v['false_calls'] for s, v in reg[i].items()} for i in reg},
                          real={i: {k: v[k] for k in ('sessions', 'quote_sessions', 'unpriced_reasons')} for i, v in real.items()},
                          trades=len(trades), checks_ok=all(t['check_entry'] and t['check_exit'] and t['check_net'] for t in trades)),
                     indent=1, default=str))


if __name__ == '__main__':
    main()
