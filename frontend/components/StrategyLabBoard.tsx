"use client";

import { useEffect, useMemo, useState } from "react";
import { API_BASE } from "@/lib/api";
import BooksCsvDownloads from "./BooksCsvDownloads";

// PAPER Strategy Lab (X-* books): 26 strategies + 10 combinations on NIFTY/SENSEX CE/PE.
// Every value comes from the Lab's own records (sl_signals, sl_exec, jr_book_* rows with book X-*).
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Row = Record<string, any>;
const inr = (v: number | null | undefined) => (v == null ? "—" : `₹${Math.round(v).toLocaleString("en-IN")}`);
const pnl = (v: number | null | undefined) => (v == null ? "text-white/50" : v >= 0 ? "text-emerald-400" : "text-rose-400");
const ts = (v: unknown) => (v ? String(v).replace("T", " ").slice(0, 19) : "—");
const STATUS: Record<string, string> = {
  TAKEN: "text-emerald-400", PENDING: "text-sky-300", REJECTED: "text-amber-300", NO_QUOTE: "text-rose-300",
  MISSED: "text-rose-400", EXPIRED: "text-rose-400",
};
const TABS = ["Strategies", "Signal feed", "Pending", "Entries", "Open", "Target hits", "SL hits", "Rejected",
  "Missed-entry exceptions", "Open trades", "History", "Daily"] as const;
type Tab = (typeof TABS)[number];

function Card({ label, x }: { label: string; x?: Row }) {
  return (
    <div className="rounded bg-white/5 px-3 py-2">
      <div className="text-[10px] text-white/50">{label}</div>
      <div className={`text-sm font-bold ${pnl(x?.net)}`}>{inr(x?.net)}</div>
      <div className="text-[10px] text-white/60">{x?.trades ?? 0} trades · win {x?.win_rate ?? "—"}%</div>
    </div>
  );
}

function confSummary(raw: string | null | undefined) {
  let c: Row = {};
  try { c = JSON.parse(raw || "{}"); } catch { /* not JSON */ }
  const ks = Object.keys(c);
  const ok = ks.filter((k) => c[k].ok === true).length, no = ks.filter((k) => c[k].ok === false).length;
  return { text: `${ok}✓ ${no}✗ ${ks.length - ok - no} NA`, title: ks.map((k) => `${k}: ${c[k].ok === null ? "NOT AVAILABLE" : c[k].ok ? "yes" : "no"} — ${c[k].detail}`).join("\n") };
}

function Signals({ rows }: { rows: Row[] }) {
  if (!rows.length) return <div className="text-xs text-white/40">none</div>;
  return (
    <table className="w-full text-xs tabular-nums">
      <thead className="sticky top-0 bg-black/80 text-white/50">
        <tr className="text-left">{["Recorded", "Bar", "Strategy", "Inst", "Side", "Underlying", "Stop (spot)", "Regime", "Setup", "Confirmations", "Status", "Reason", "Option", "Bid/Ask"].map((h) => <th key={h} className="whitespace-nowrap px-2 py-1">{h}</th>)}</tr>
      </thead>
      <tbody>
        {rows.map((r) => {
          const c = confSummary(r.confirmations);
          return (
            <tr key={r.id} className="border-t border-white/5 align-top">
              <td className="whitespace-nowrap px-2 py-1">{ts(r.ts_iso)}</td>
              <td className="px-2 py-1">{r.bar_end}</td>
              <td className="whitespace-nowrap px-2 py-1">{r.book}</td>
              <td className="px-2 py-1">{r.instrument}</td>
              <td className={`px-2 py-1 ${r.side === "CE" ? "text-emerald-300" : "text-rose-300"}`}>{r.side}</td>
              <td className="px-2 py-1">{r.underlying}</td>
              <td className="px-2 py-1">{r.stop_spot}</td>
              <td className="px-2 py-1">{r.regime}</td>
              <td className="max-w-[22rem] px-2 py-1">{r.reason}</td>
              <td className="whitespace-nowrap px-2 py-1" title={c.title}>{c.text}</td>
              <td className={`px-2 py-1 font-semibold ${STATUS[r.status] || ""}`}>{r.status}</td>
              <td className="max-w-[24rem] px-2 py-1">{r.status_reason ?? r.last_wait ?? "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{r.option_symbol ?? "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{r.bid != null ? `${r.bid}/${r.ask}` : "—"}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Trades({ rows, exBy }: { rows: Row[]; exBy: Record<string, Row> }) {
  if (!rows.length) return <div className="text-xs text-white/40">none</div>;
  return (
    <table className="w-full text-xs tabular-nums">
      <thead className="sticky top-0 bg-black/80 text-white/50">
        <tr className="text-left">{["Signal", "Entry", "Strategy", "Inst", "Side", "Option · strike · expiry", "Underlying", "Bid/Ask", "Fill", "SL", "Target", "R:R", "Exit", "Exit fill", "Exit reason", "Gross", "Charges", "Net", "Regime", "Status"].map((h) => <th key={h} className="whitespace-nowrap px-2 py-1">{h}</th>)}</tr>
      </thead>
      <tbody>
        {rows.map((t) => {
          const e = exBy[String(t.trade_id)] || {};
          const c = confSummary(e.confirmations);
          return (
            <tr key={String(t.trade_id)} className="border-t border-white/5">
              <td className="whitespace-nowrap px-2 py-1">{e.signal_ts ? new Date(e.signal_ts * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false }) : "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{ts(t.entry_ts_iso)}</td>
              <td className="whitespace-nowrap px-2 py-1" title={`${e.setup_reason ?? ""}\n${c.title}`}>{t.book}</td>
              <td className="px-2 py-1">{t.instrument}</td>
              <td className={`px-2 py-1 ${e.side === "CE" ? "text-emerald-300" : "text-rose-300"}`}>{e.side ?? "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{t.option_symbol} · {e.strike ?? "—"} · {e.expiry ?? "—"}</td>
              <td className="px-2 py-1">{e.entry_spot ?? "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{e.entry_bid ?? "—"}/{e.entry_ask ?? "—"}</td>
              <td className="px-2 py-1">{t.entry_price}</td>
              <td className="px-2 py-1">{e.stop_premium ?? t.initial_stop}</td>
              <td className="px-2 py-1">{e.target_premium ?? t.target1}</td>
              <td className="px-2 py-1">{e.rr ? `1:${e.rr}` : "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{ts(t.exit_ts_iso)}</td>
              <td className="px-2 py-1">{t.exit_price ?? "—"}</td>
              <td className="whitespace-nowrap px-2 py-1">{t.exit_reason ?? "—"}</td>
              <td className={`px-2 py-1 ${pnl(t.gross_pnl)}`}>{inr(t.gross_pnl)}</td>
              <td className="px-2 py-1">{inr(t.costs)}</td>
              <td className={`px-2 py-1 font-semibold ${pnl(t.net_pnl)}`}>{inr(t.net_pnl)}</td>
              <td className="px-2 py-1">{e.regime ?? "—"}</td>
              <td className="px-2 py-1">{t.status}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

export default function StrategyLabBoard() {
  const api = "/api/strategy-lab";
  const [sum, setSum] = useState<Row | null>(null);
  const [sigs, setSigs] = useState<Row[]>([]);
  const [trades, setTrades] = useState<Row[]>([]);
  const [hist, setHist] = useState<Row[]>([]);
  const [exec, setExec] = useState<Row[]>([]);
  const [tab, setTab] = useState<Tab>("Strategies");
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const j = (p: string) => fetch(`${API_BASE}${api}${p}`).then((r) => r.json());
        const s = await j("");
        const since = s.run_start ?? 0;
        // Active views are the current run only: open trades, this run's signals; closed trades go to History.
        const [sg, t, h, ex] = await Promise.all([j(`/signals?limit=5000&since=${since}`), j("/trades?status=OPEN&page_size=1000"),
          j("/trades?status=CLOSED&page_size=1000"), j("/execution?limit=2000")]);
        if (!alive) return;
        setSum(s); setSigs(sg.rows || []); setTrades(t.rows || []); setHist(h.rows || []); setExec(ex.rows || []);
        setErr(null);
      } catch (e) {
        if (alive) setErr(String(e));
      }
    };
    load();
    const id = setInterval(load, 5000);
    return () => { alive = false; clearInterval(id); };
  }, []);

  const exBy: Record<string, Row> = useMemo(() => Object.fromEntries(exec.map((e) => [e.trade_id, e])), [exec]);
  const today = sum?.today;
  const closed = useMemo(() => hist.filter((t) => (t.entry_ts ?? 0) >= (sum?.run_start ?? 0)), [hist, sum?.run_start]);
  const byDay = useMemo(() => {
    // Current run only, from its own trades and signals (jr_book_daily rows would mix runs on the same date).
    const m: Record<string, Row> = {};
    const row = (d: string) => (m[d] ||= { day: d, trades: 0, wins: 0, losses: 0, gross: 0, costs: 0, net: 0, signals: 0, taken: 0 });
    for (const t of closed) {
      const d = row(String(t.exit_ts_iso || "").slice(0, 10));
      d.trades += 1; d.wins += (t.net_pnl || 0) > 0 ? 1 : 0; d.losses += (t.net_pnl || 0) > 0 ? 0 : 1;
      d.gross += t.gross_pnl || 0; d.costs += t.costs || 0; d.net += t.net_pnl || 0;
    }
    for (const r of sigs) {
      const d = row(String(r.day));
      d.signals += 1; d.taken += r.status === "TAKEN" ? 1 : 0;
    }
    const rows = Object.values(m).sort((x, y) => String(x.day).localeCompare(String(y.day)));
    let cum = 0;
    for (const r of rows) { cum += r.net; r.cum = cum; }
    return rows.reverse();
  }, [closed, sigs]);
  const open = (sum?.books || []).flatMap((b: Row) => (b.open || []).map((o: Row) => ({ ...o, book: b.book })));
  const counts: Row = sum?.signal_counts_today || {};
  const isStatus = (r: Row, ...s: string[]) => s.includes(r.status);
  const tabRows: Record<string, number> = {
    "Signal feed": sigs.length, Pending: sigs.filter((r) => isStatus(r, "PENDING")).length,
    Entries: sigs.filter((r) => isStatus(r, "TAKEN")).length, Open: open.length,
    "Target hits": closed.filter((t) => String(t.exit_reason || "").startsWith("TARGET")).length,
    "SL hits": closed.filter((t) => String(t.exit_reason || "").startsWith("STOP")).length,
    Rejected: sigs.filter((r) => isStatus(r, "REJECTED")).length,
    "Missed-entry exceptions": sigs.filter((r) => isStatus(r, "MISSED", "NO_QUOTE", "EXPIRED")).length,
    "Open trades": trades.length, History: hist.length,
  };
  const cfg = sum?.config || {};

  return (
    <div className="w-full space-y-3 p-3">
      <div className="card p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="text-lg font-bold">Strategy Lab <span className="text-xs font-normal text-white/50">{sum?.lab_id ?? "STRATEGY_LAB_X1"} · X-* books</span> <span className="text-[10px] text-amber-300/80">PAPER · no orders · NIFTY/SENSEX CE/PE · database-backed</span> <span className="text-[10px] text-white/50">{sum?.run_id} since {ts(sum?.run_start_iso)}</span></div>
          {sum && (
            <div className="text-xs text-white/60">
              {sum.enabled ? <span className="text-emerald-400">RUNNING</span> : <span className="text-amber-300">STOPPED (QT_STRATEGY_LAB_ENABLED=false)</span>}
              {" "}· {sum.books?.length} books × {inr(cfg.capital)} (own, never shared) · exactly {cfg.lots} lot per trade · SL + fixed target 1:{cfg.rr_default}{cfg.rr_overrides ? ` (overrides ${cfg.rr_overrides})` : ""} · ask + {cfg.slippage} / bid − {cfg.slippage} · max spread {cfg.max_spread_pct}% · quote age ≤ {cfg.max_quote_age}s
            </div>
          )}
        </div>
        {sum && (
          <div className="mt-1 text-[11px] text-white/50">
            Guards per book: daily max loss {inr(cfg.daily_max_loss)} · give-back {cfg.giveback_pct}% after {inr(cfg.giveback_trigger)} peak · cooldown {cfg.cooldown_min} min after a loss · duplicate signals blocked
            {cfg.disabled?.length ? ` · disabled: ${cfg.disabled.join(", ")}` : ""}
          </div>
        )}
        <div className="mt-2 flex flex-wrap gap-2 text-[11px]">
          <span className="text-white/50">Signals today ({today ?? "—"}):</span>
          {["TAKEN", "PENDING", "REJECTED", "NO_QUOTE", "MISSED", "EXPIRED"].map((s) => <span key={s} className={STATUS[s]}>{s} {counts[s] ?? 0}</span>)}
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span className="text-xs text-white/50">Download</span>
          <BooksCsvDownloads family="xlab" books={(sum?.books || []).map((x: Row) => x.book)} />
        </div>
        {err && <div className="mt-2 text-xs text-rose-400">{err}</div>}
      </div>

      <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-8">
        {["NIFTY CE", "NIFTY PE", "SENSEX CE", "SENSEX PE"].map((k) => <Card key={k} label={k} x={sum?.by_instrument_side?.[k]} />)}
        <Card label="NIFTY" x={sum?.by_instrument?.NIFTY} />
        <Card label="SENSEX" x={sum?.by_instrument?.SENSEX} />
        <Card label="All CE" x={sum?.by_side?.CE} />
        <Card label="All PE" x={sum?.by_side?.PE} />
      </div>

      <div className="card p-4">
        <div className="flex flex-wrap gap-1">
          {TABS.map((t) => (
            <button key={t} onClick={() => setTab(t)} className={`rounded px-2 py-1 text-xs ${tab === t ? "bg-white/20 font-semibold" : "bg-white/5 hover:bg-white/10"}`}>
              {t}{tabRows[t] != null ? ` (${tabRows[t]})` : ""}
            </button>
          ))}
        </div>
        <div className="mt-3 max-h-[65vh] overflow-auto">
          {tab === "Strategies" && (
            <table className="w-full text-xs tabular-nums">
              <thead className="sticky top-0 bg-black/80 text-white/50">
                <tr className="text-left">{["Strategy", "Book", "Group", "Status", "R:R", "Trades", "Win %", "Net P&L", "NIFTY CE", "NIFTY PE", "SENSEX CE", "SENSEX PE", "Target / SL / time", "Max DD", "Last reject / guard / data"].map((h) => <th key={h} className="whitespace-nowrap px-2 py-1">{h}</th>)}</tr>
              </thead>
              <tbody>
                {(sum?.books || []).map((b: Row) => {
                  const guard = Object.entries(b.guard || {}).filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`).join(" · ");
                  const na = Object.entries(b.not_available || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
                  return (
                    <tr key={b.book} className="border-t border-white/5 align-top">
                      <td className="px-2 py-1 font-semibold" title={b.rule || ""}>{b.strategy}</td>
                      <td className="whitespace-nowrap px-2 py-1 text-white/60">{b.book}</td>
                      <td className="px-2 py-1 text-white/60">{b.group}</td>
                      <td className={`px-2 py-1 ${b.status === "IN TRADE" ? "text-emerald-400" : b.status === "OFF" ? "text-amber-300" : "text-white/70"}`}>{b.status}</td>
                      <td className="px-2 py-1">1:{b.rr}</td>
                      <td className="px-2 py-1">{b.trades}</td>
                      <td className="px-2 py-1">{b.win_rate ?? "—"}</td>
                      <td className={`px-2 py-1 font-semibold ${pnl(b.net_pnl)}`}>{inr(b.net_pnl)}</td>
                      {["NIFTY CE", "NIFTY PE", "SENSEX CE", "SENSEX PE"].map((k) => (
                        <td key={k} className={`whitespace-nowrap px-2 py-1 ${pnl(b.split?.[k]?.net)}`}>{b.split?.[k]?.trades ? `${inr(b.split[k].net)} (${b.split[k].trades})` : "—"}</td>
                      ))}
                      <td className="px-2 py-1">{b.target_count} / {b.sl_count} / {b.time_exit_count}</td>
                      <td className="px-2 py-1 text-rose-300">{inr(b.max_drawdown)}</td>
                      <td className="max-w-[28rem] px-2 py-1 text-[11px] text-amber-300/80">{[b.last_reject, guard, na].filter(Boolean).join(" · ") || "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          {tab === "Signal feed" && <Signals rows={sigs} />}
          {tab === "Pending" && <Signals rows={sigs.filter((r) => isStatus(r, "PENDING"))} />}
          {tab === "Entries" && <Signals rows={sigs.filter((r) => isStatus(r, "TAKEN"))} />}
          {tab === "Rejected" && <Signals rows={sigs.filter((r) => isStatus(r, "REJECTED"))} />}
          {tab === "Missed-entry exceptions" && <Signals rows={sigs.filter((r) => isStatus(r, "MISSED", "NO_QUOTE", "EXPIRED"))} />}
          {tab === "Open" && (open.length === 0 ? <div className="text-xs text-white/40">none</div> : (
            <table className="w-full text-xs tabular-nums">
              <thead className="sticky top-0 bg-black/80 text-white/50">
                <tr className="text-left">{["Book", "Option", "Side", "Entry", "Fill", "Mark (bid)", "SL", "Target", "R:R", "Unrealized", "Regime", "Exiting"].map((h) => <th key={h} className="px-2 py-1">{h}</th>)}</tr>
              </thead>
              <tbody>
                {open.map((o: Row) => (
                  <tr key={`${o.book}${o.option}`} className="border-t border-white/5">
                    <td className="px-2 py-1">{o.book}</td><td className="px-2 py-1">{o.option}</td><td className="px-2 py-1">{o.side}</td>
                    <td className="whitespace-nowrap px-2 py-1">{ts(o.entry_ts)}</td><td className="px-2 py-1">{o.entry}</td><td className="px-2 py-1">{o.mark ?? "—"}</td>
                    <td className="px-2 py-1">{o.stop_premium}</td><td className="px-2 py-1">{o.target_premium}</td><td className="px-2 py-1">1:{o.rr}</td>
                    <td className={`px-2 py-1 ${pnl(o.unrealized)}`}>{inr(o.unrealized)}</td><td className="px-2 py-1">{o.regime ?? "—"}</td>
                    <td className="px-2 py-1">{o.exit_trigger ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
          {tab === "Target hits" && <Trades rows={closed.filter((t) => String(t.exit_reason || "").startsWith("TARGET"))} exBy={exBy} />}
          {tab === "SL hits" && <Trades rows={closed.filter((t) => String(t.exit_reason || "").startsWith("STOP"))} exBy={exBy} />}
          {tab === "Open trades" && <Trades rows={trades} exBy={exBy} />}
          {tab === "History" && <Trades rows={hist} exBy={exBy} />}
          {tab === "Daily" && (
            <table className="w-full text-xs tabular-nums">
              <thead className="sticky top-0 bg-black/80 text-white/50">
                <tr className="text-left">{["Day", "Signals", "Taken", "Trades", "Wins", "Losses", "Gross", "Charges", "Net", "Cumulative"].map((h) => <th key={h} className="px-2 py-1">{h}</th>)}</tr>
              </thead>
              <tbody>
                {byDay.map((r) => (
                  <tr key={r.day} className="border-t border-white/5">
                    <td className="px-2 py-1">{r.day}</td><td className="px-2 py-1">{r.signals}</td><td className="px-2 py-1">{r.taken}</td>
                    <td className="px-2 py-1">{r.trades}</td><td className="px-2 py-1">{r.wins}</td><td className="px-2 py-1">{r.losses}</td>
                    <td className={`px-2 py-1 ${pnl(r.gross)}`}>{inr(r.gross)}</td><td className="px-2 py-1">{inr(r.costs)}</td>
                    <td className={`px-2 py-1 font-semibold ${pnl(r.net)}`}>{inr(r.net)}</td>
                    <td className={`px-2 py-1 ${pnl(r.cum)}`}>{inr(r.cum)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>
  );
}
