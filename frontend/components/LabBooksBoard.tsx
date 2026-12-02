"use client";

import { useEffect, useMemo, useState } from "react";
import { API_BASE } from "@/lib/api";
import BooksCsvDownloads from "./BooksCsvDownloads";

type OpenPos = { instrument: string; option: string; lots: number; entry: number; mark: number | null; stop: number; floor: number | null; unrealized: number };
type LabBook = {
  book: string; strategy_id: string; strategy: string; instrument: string; status: string; catalogue_status: string;
  has_detector: boolean; can_trade: boolean; experimental_params: string[]; reason: string; activity?: string;
  avg_win: number | null; avg_loss: number | null; max_consec_losses: number; avg_mfe_pts: number | null; avg_mae_pts: number | null;
  avg_hold_min: number | null; avg_entry_slip_rs: number | null; avg_exit_slip_rs: number | null; loss_beyond_plan_rs: number;
  ce_trades: number; ce_net: number; pe_trades: number; pe_net: number;
  capital: number; balance: number; available: number; used_margin: number; realized_pnl: number; unrealized_pnl: number;
  trades: number; wins: number; win_rate: number | null; net_pnl: number; costs: number; profit_factor: number | null;
  expectancy: number | null; max_drawdown: number; signals: number; taken: number; evidence: string; open: OpenPos[];
};
type Prov = { name: string; value: string; source: string; strategies?: string; note?: string; experimental: boolean };
type Shared = { key: string; strategy_id: string; strategy: string; instrument: string; points_to: string };
type Summary = {
  enabled: boolean; policy: Record<string, unknown>; total_capital: number; books: LabBook[]; shared: Shared[];
  catalogue_counts: Record<string, number>; catalogue_rows: number; strategies: number; min_evidence_trades: number;
  book_status_counts: Record<string, number>; tradable_books: number; rules_version: string;
  provenance: Prov[]; policy_provenance: Prov[];
};
type Group = {
  key: string[]; trades: number; wins: number; win_rate: number | null; net_pnl: number; expectancy: number | null; profit_factor: number | null;
  avg_win: number | null; avg_loss: number | null; max_consec_losses: number; max_drawdown: number; avg_mfe_pts: number | null;
  avg_mae_pts: number | null; avg_hold_min: number | null; avg_entry_slip_rs: number | null; avg_exit_slip_rs: number | null; evidence: string;
};
type Row = Record<string, string | number | null>;

const inr = (v: number | null | undefined) => (v == null ? "—" : `₹${Math.round(v).toLocaleString("en-IN")}`);
const pnl = (v: number | null | undefined) => (v == null ? "text-white/50" : v >= 0 ? "text-emerald-400" : "text-rose-400");
const ts = (v: unknown) => (v ? String(v).replace("T", " ").slice(0, 19) : "—");
const evCls = (e: string) => (e === "POSITIVE" ? "text-emerald-400" : e === "LOSS-MAKING" ? "text-rose-400" : e === "NEUTRAL" ? "text-white/70" : "text-amber-300");
const STATUSES = ["RUNNING", "READY (LAB OFF)", "WAITING FOR DATA", "DETECTOR NOT IMPLEMENTED"];
const DIMS = ["strategy", "instrument", "side", "trend", "vol_state", "vol_trend", "tod_bucket", "engine_regime"];
const num = (v: number | null | undefined) => (v == null ? "—" : String(v));

export default function LabBooksBoard() {
  const [sum, setSum] = useState<Summary | null>(null);
  const [inst, setInst] = useState("");
  const [status, setStatus] = useState("");
  const [sel, setSel] = useState("");
  const [by, setBy] = useState("strategy");
  const [groups, setGroups] = useState<Group[]>([]);
  const [trades, setTrades] = useState<Row[]>([]);
  const [sigs, setSigs] = useState<Row[]>([]);
  const [showShared, setShowShared] = useState(false);
  const [showRules, setShowRules] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const [s, a] = await Promise.all([
          fetch(`${API_BASE}/api/lab-books`).then((r) => r.json()),
          fetch(`${API_BASE}/api/lab-books/analytics?by=${by}`).then((r) => r.json()),
        ]);
        let t: Row[] = [], g: Row[] = [];
        if (sel) {
          const q = `book=${encodeURIComponent(sel)}`;
          const [tt, gg] = await Promise.all([
            fetch(`${API_BASE}/api/lab-books/trades?${q}&page_size=200`).then((r) => r.json()),
            fetch(`${API_BASE}/api/lab-books/signals?${q}&limit=200`).then((r) => r.json()),
          ]);
          t = tt.rows || []; g = gg.rows || [];
        }
        if (!alive) return;
        setSum(s); setGroups(a.groups || []); setTrades(t); setSigs(g); setErr(null);
      } catch (e) {
        if (alive) setErr(String(e));
      }
    };
    load();
    const id = setInterval(load, 10000);
    return () => { alive = false; clearInterval(id); };
  }, [sel, by]);

  const rows = useMemo(() => (sum?.books || []).filter((b) => (!inst || b.instrument === inst) && (!status || b.status === status)), [sum, inst, status]);
  const b = sum?.books.find((x) => x.book === sel);
  const input = "rounded bg-white/10 px-2 py-1 text-xs [color-scheme:dark]";
  const th = "px-2 py-1 whitespace-nowrap";

  return (
    <div className="w-full space-y-3 p-3">
      <div className="card p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="text-lg font-bold">Option Buying Lab <span className="text-[10px] text-amber-300/80">PAPER · no orders · L- books · PostgreSQL</span></div>
          {sum && (
            <div className="text-xs text-white/60">
              {sum.enabled ? <span className="text-emerald-400">ON</span> : <span className="text-amber-300">OFF (QT_LAB_BOOKS_ENABLED=false)</span>}
              {" "}· {sum.strategies} strategies · {sum.catalogue_rows} strategy/instrument rows · {sum.books.length} books, ₹2,50,000 each, never shared · {sum.tradable_books} can trade now · policy {String(sum.policy?.version)} · rules {sum.rules_version}
            </div>
          )}
        </div>
        {sum && (
          <div className="mt-2 flex flex-wrap gap-2 text-xs">
            <span className="text-white/50">Catalogue:</span>
            {Object.entries(sum.catalogue_counts).map(([k, v]) => (
              <span key={k} className="rounded bg-white/5 px-2 py-1">{k}: <b>{v}</b></span>
            ))}
            <span className="text-white/50">Books now:</span>
            {Object.entries(sum.book_status_counts || {}).map(([k, v]) => (
              <span key={`b-${k}`} className="rounded bg-white/5 px-2 py-1">{k}: <b>{v}</b></span>
            ))}
            <span className="rounded bg-white/5 px-2 py-1 text-white/60">INSUFFICIENT EVIDENCE below {sum.min_evidence_trades} closed trades</span>
          </div>
        )}
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span className="text-xs text-white/50">Download</span>
          <BooksCsvDownloads family="lab" books={(sum?.books || []).map((x) => x.book)} />
          <button onClick={() => setShowRules(!showRules)} className="ml-auto text-xs text-white/60 underline">
            {showRules ? "Hide" : "Show"} rule details and provenance (A your rule · B repo · C experimental)
          </button>
        </div>
        {showRules && sum && (
          <div className="mt-2 max-h-[40vh] overflow-auto">
            <table className="w-full text-xs">
              <thead className="sticky top-0 bg-black/80 text-white/50"><tr className="text-left">{["Item", "Value", "Source", "Used by", "Approved", "Note"].map((h) => <th key={h} className="px-2 py-1">{h}</th>)}</tr></thead>
              <tbody>{[...sum.policy_provenance.map((p) => ({ ...p, strategies: "all (policy)" })), ...sum.provenance].map((p) => (
                <tr key={p.name} className="border-t border-white/5">
                  <td className="px-2 py-1 whitespace-nowrap">{p.name}</td><td className="px-2 py-1">{p.value}</td>
                  <td className="px-2 py-1">{p.source === "A" ? "A · your rule" : p.source === "B" ? "B · repo code" : "C · Devin choice"}</td>
                  <td className="px-2 py-1">{p.strategies}</td>
                  <td className={`px-2 py-1 ${p.experimental ? "text-amber-300" : "text-emerald-400"}`}>{p.experimental ? "experimental v1 (Devin)" : p.source === "A" ? "your rule" : "repo code"}</td>
                  <td className="px-2 py-1 text-white/50">{p.note}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
        {err && <div className="mt-2 text-xs text-rose-400">{err}</div>}
      </div>

      <div className="card p-4">
        <div className="flex flex-wrap items-center gap-2">
          <div className="font-bold">Books</div>
          <select value={inst} onChange={(e) => setInst(e.target.value)} className={input}>
            <option value="">All instruments</option>
            {["NIFTY", "SENSEX", "CRUDEOIL"].map((x) => <option key={x} value={x}>{x}</option>)}
          </select>
          <select value={status} onChange={(e) => setStatus(e.target.value)} className={input}>
            <option value="">All statuses</option>
            {STATUSES.map((x) => <option key={x} value={x}>{x}</option>)}
          </select>
          <span className="text-xs text-white/50">{rows.length} shown</span>
          <button onClick={() => setShowShared(!showShared)} className="ml-auto text-xs text-white/60 underline">
            {showShared ? "Hide" : "Show"} {sum?.shared.length ?? 0} duplicate / shared rows
          </button>
        </div>
        <div className="mt-2 max-h-[50vh] overflow-auto">
          <table className="w-full text-xs tabular-nums">
            <thead className="sticky top-0 bg-black/80 text-white/50">
              <tr className="text-left">{["Book", "Strategy", "Status", "Detector", "Trades", "Win %", "Net P&L", "PF", "Expect.", "Avg win", "Avg loss", "Max DD", "Loss streak", "CE / PE net", "Signals", "Balance", "Evidence"].map((h) => <th key={h} className={th}>{h}</th>)}</tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.book} onClick={() => setSel(r.book)} className={`cursor-pointer border-t border-white/5 hover:bg-white/5 ${sel === r.book ? "bg-white/10" : ""}`}>
                  <td className="px-2 py-1 whitespace-nowrap">{r.book}</td>
                  <td className="px-2 py-1" title={r.reason}>{r.strategy}</td>
                  <td className="px-2 py-1 whitespace-nowrap" title={r.reason}>{r.status}{r.activity ? <div className="text-[10px] text-white/50">{r.activity}</div> : null}</td>
                  <td className="px-2 py-1">{r.has_detector ? "v1" : "—"}</td>
                  <td className="px-2 py-1">{r.trades}</td>
                  <td className="px-2 py-1">{r.win_rate == null ? "—" : `${r.win_rate}%`}</td>
                  <td className={`px-2 py-1 font-semibold ${pnl(r.net_pnl)}`}>{inr(r.net_pnl)}</td>
                  <td className="px-2 py-1">{r.profit_factor ?? "—"}</td>
                  <td className="px-2 py-1">{inr(r.expectancy)}</td>
                  <td className="px-2 py-1 text-emerald-300">{inr(r.avg_win)}</td>
                  <td className="px-2 py-1 text-rose-300">{inr(r.avg_loss)}</td>
                  <td className="px-2 py-1 text-rose-300">{inr(r.max_drawdown)}</td>
                  <td className="px-2 py-1">{r.max_consec_losses}</td>
                  <td className="px-2 py-1 whitespace-nowrap"><span className={pnl(r.ce_net)}>{inr(r.ce_net)}</span> / <span className={pnl(r.pe_net)}>{inr(r.pe_net)}</span></td>
                  <td className="px-2 py-1">{r.signals} / {r.taken}</td>
                  <td className={`px-2 py-1 ${pnl(r.balance - r.capital)}`}>{inr(r.balance)}</td>
                  <td className={`px-2 py-1 whitespace-nowrap ${evCls(r.evidence)}`}>{r.evidence}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {showShared && (
          <div className="mt-3 max-h-[30vh] overflow-auto">
            <table className="w-full text-xs">
              <thead className="sticky top-0 bg-black/80 text-white/50"><tr className="text-left">{["Row", "Strategy", "Points to"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody>{sum?.shared.map((r) => (
                <tr key={r.key} className="border-t border-white/5"><td className="px-2 py-1">{r.key}</td><td className="px-2 py-1">{r.strategy}</td><td className="px-2 py-1 text-white/60">{r.points_to}</td></tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card p-4">
        <div className="flex flex-wrap items-center gap-2">
          <div className="font-bold">What works where</div>
          <select value={by} onChange={(e) => setBy(e.target.value)} className={input}>
            {DIMS.map((x) => <option key={x} value={x}>by {x}</option>)}
          </select>
          <span className="text-xs text-white/50">closed L- trades, net of charges</span>
        </div>
        <div className="mt-2 max-h-[40vh] overflow-auto">
          <table className="w-full text-xs tabular-nums">
            <thead className="sticky top-0 bg-black/80 text-white/50"><tr className="text-left">{["Group", "Trades", "Win %", "Net P&L", "Expect.", "PF", "Avg win", "Avg loss", "Max DD", "Loss streak", "MFE pts", "MAE pts", "Hold min", "Entry slip ₹", "Exit slip ₹", "Evidence"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
            <tbody>
              {groups.length === 0 ? <tr><td className="px-2 py-2 text-white/40" colSpan={16}>no closed Lab trades yet</td></tr> : groups.map((g) => (
                <tr key={g.key.join("|")} className="border-t border-white/5">
                  <td className="px-2 py-1 whitespace-nowrap">{g.key.join(" · ")}</td><td className="px-2 py-1">{g.trades}</td><td className="px-2 py-1">{g.win_rate == null ? "—" : `${g.win_rate}%`}</td>
                  <td className={`px-2 py-1 font-semibold ${pnl(g.net_pnl)}`}>{inr(g.net_pnl)}</td><td className="px-2 py-1">{inr(g.expectancy)}</td>
                  <td className="px-2 py-1">{g.profit_factor ?? "—"}</td><td className="px-2 py-1">{inr(g.avg_win)}</td><td className="px-2 py-1">{inr(g.avg_loss)}</td>
                  <td className="px-2 py-1">{inr(g.max_drawdown)}</td><td className="px-2 py-1">{g.max_consec_losses}</td>
                  <td className="px-2 py-1">{num(g.avg_mfe_pts)}</td><td className="px-2 py-1">{num(g.avg_mae_pts)}</td><td className="px-2 py-1">{num(g.avg_hold_min)}</td>
                  <td className="px-2 py-1">{inr(g.avg_entry_slip_rs)}</td><td className="px-2 py-1">{inr(g.avg_exit_slip_rs)}</td>
                  <td className={`px-2 py-1 ${evCls(g.evidence)}`}>{g.evidence}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {b && (
        <div className="card p-4">
          <div className="mb-1 font-bold">{b.book} · {b.strategy}</div>
          <div className="mb-2 text-xs text-white/50">{b.status}{b.activity ? ` · ${b.activity}` : ""} · {b.reason}</div>
          <div className="grid grid-cols-2 gap-2 md:grid-cols-5">
            {[["Starting capital", inr(b.capital)], ["Balance", inr(b.balance)], ["Available", inr(b.available)], ["Used margin", inr(b.used_margin)],
              ["Realized (net)", inr(b.realized_pnl)], ["Unrealized", inr(b.unrealized_pnl)], ["Charges", inr(b.costs)], ["Trades", String(b.trades)],
              ["Profit factor", b.profit_factor == null ? "—" : String(b.profit_factor)], ["Evidence", b.evidence],
              ["Avg MFE / MAE pts", `${num(b.avg_mfe_pts)} / ${num(b.avg_mae_pts)}`], ["Avg hold (min)", num(b.avg_hold_min)],
              ["Avg entry / exit slip", `${inr(b.avg_entry_slip_rs)} / ${inr(b.avg_exit_slip_rs)}`], ["Loss beyond plan", inr(b.loss_beyond_plan_rs)],
              ["CE trades / net", `${b.ce_trades} / ${inr(b.ce_net)}`], ["PE trades / net", `${b.pe_trades} / ${inr(b.pe_net)}`]].map(([k, v]) => (
              <div key={k} className="rounded bg-white/5 px-3 py-2"><div className="text-[10px] text-white/50">{k}</div><div className="text-sm font-semibold">{v}</div></div>
            ))}
          </div>
          <div className="mt-3 text-xs font-semibold text-white/70">Open positions</div>
          {b.open.length === 0 ? <div className="text-xs text-white/40">none</div> : b.open.map((p) => (
            <div key={p.option} className="text-xs tabular-nums">{p.option} ×{p.lots} · entry {p.entry} · bid {p.mark ?? "—"} · stop {p.stop} · floor {p.floor ?? "—"} · <span className={pnl(p.unrealized)}>{inr(p.unrealized)}</span></div>
          ))}
          <div className="mt-3 text-xs font-semibold text-white/70">Buys and exits</div>
          <div className="max-h-[40vh] overflow-auto">
            <table className="w-full text-xs tabular-nums">
              <thead className="sticky top-0 bg-black/80 text-white/50"><tr className="text-left">{["Buy time", "Option", "Lots", "Buy @ask", "Stop", "T1", "Exit time", "Exit @bid", "Reason", "Charges", "Net P&L"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody>{trades.map((t) => (
                <tr key={String(t.trade_id)} className="border-t border-white/5">
                  <td className="px-2 py-1 whitespace-nowrap">{ts(t.entry_ts_iso)}</td><td className="px-2 py-1 whitespace-nowrap">{t.option_symbol}</td>
                  <td className="px-2 py-1">{t.lots}</td><td className="px-2 py-1">{t.entry_price}</td><td className="px-2 py-1">{t.initial_stop}</td>
                  <td className="px-2 py-1">{t.target1 ?? "—"}</td><td className="px-2 py-1 whitespace-nowrap">{ts(t.exit_ts_iso)}</td>
                  <td className="px-2 py-1">{t.exit_price ?? "—"}</td><td className="px-2 py-1 whitespace-nowrap">{t.exit_reason ?? "—"}</td>
                  <td className="px-2 py-1">{inr(t.costs as number | null)}</td><td className={`px-2 py-1 font-semibold ${pnl(t.net_pnl as number | null)}`}>{inr(t.net_pnl as number | null)}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
          <div className="mt-3 text-xs font-semibold text-white/70">Signal journal</div>
          <div className="max-h-[40vh] overflow-auto">
            <table className="w-full text-xs tabular-nums">
              <thead className="sticky top-0 bg-black/80 text-white/50"><tr className="text-left">{["Time", "Option", "Setup", "Bid", "Ask", "Action", "Reason"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody>{sigs.map((r) => (
                <tr key={String(r.id)} className="border-t border-white/5">
                  <td className="px-2 py-1 whitespace-nowrap">{ts(r.ts_iso)}</td><td className="px-2 py-1 whitespace-nowrap">{r.option_symbol ?? "—"}</td>
                  <td className="px-2 py-1">{r.setup}</td><td className="px-2 py-1">{r.bid ?? "—"}</td><td className="px-2 py-1">{r.ask ?? "—"}</td>
                  <td className={`px-2 py-1 ${r.action === "TAKEN" ? "text-emerald-400" : "text-amber-300"}`}>{r.action}</td><td className="px-2 py-1">{r.reason}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
