"use client";

import { useEffect, useState } from "react";
import { API_BASE } from "@/lib/api";
import BooksCsvDownloads from "./BooksCsvDownloads";

// PAPER NIFTY/SENSEX Regime Lab: 12 M-* books (6 strategies x 2) + shared Market Intelligence.
// Every value comes from the backend; missing data is shown as NOT AVAILABLE, never filled.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Row = Record<string, any>;
const NA = "NOT AVAILABLE";
const inr = (v: number | null | undefined) => (v == null ? "—" : `₹${Math.round(v).toLocaleString("en-IN")}`);
const pnl = (v: number | null | undefined) => (v == null ? "text-white/50" : v >= 0 ? "text-emerald-400" : "text-rose-400");
const ts = (v: unknown) => (v ? String(v).replace("T", " ").slice(0, 19) : "—");
const val = (v: unknown, suffix = "") => (v == null || v === "" ? "—" : v === NA ? NA : `${typeof v === "number" ? Math.round(v * 100) / 100 : v}${suffix}`);
const hhmm = (t: number | null | undefined) => (t ? new Date(t * 1000).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false }) : "—");
const REG: Record<string, string> = { UP_TREND: "text-emerald-400", DOWN_TREND: "text-rose-400", SIDEWAYS: "text-sky-300", UNCERTAIN: "text-amber-300" };

function Cell({ label, value, cls = "" }: { label: string; value: string; cls?: string }) {
  return (
    <div className="rounded bg-white/5 px-2 py-1.5">
      <div className="text-[10px] text-white/50">{label}</div>
      <div className={`text-xs font-semibold ${value === NA ? "text-white/40" : cls}`}>{value}</div>
    </div>
  );
}

function IntelCard({ x }: { x: Row }) {
  const c5 = x.candles?.["5m"], c1 = x.candles?.["1m"], c3 = x.candles?.["3m"];
  const ind = x.ind || {};
  const fut = x.futures || {}, ce = x.options?.ce || {}, pe = x.options?.pe || {};
  const feed = x.feed && x.feed !== NA ? x.feed : null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const candle = (c: any) => (!c || c === NA ? NA : `${c.end} · body ${val(c.body_pct != null ? c.body_pct * 100 : null, "%")} · close@${val(c.close_loc != null ? c.close_loc * 100 : null, "%")} · ${val(c.strength)}`);
  const book = (q: Row) => (q.bid == null ? NA : `${q.symbol ?? ""} ${q.bid}/${q.ask} · spr ${val(q.spread_pct, "%")} · ${val(q.bid_size)}×${val(q.ask_size)} · age ${val(q.age, "s")}`);
  return (
    <div className="rounded-lg border border-white/10 p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="font-bold">{x.instrument} <span className={`ml-1 text-sm ${REG[x.regime] || ""}`}>{x.regime}</span></div>
        <div className="text-[10px] text-white/50">bar {x.bar_end ?? "—"} · {x.stored ? "last stored snapshot" : "live"} · {ts(x.ts_iso)}</div>
      </div>
      <div className="mt-1 text-[11px] text-white/60">{x.regime_reason}</div>
      <div className="mt-2 grid grid-cols-2 gap-1.5 md:grid-cols-4">
        <Cell label="Spot (futures LTP)" value={val(x.spot)} />
        <Cell label="Opening range 09:15-09:30" value={x.opening_range && x.opening_range !== NA ? `${x.opening_range.orl} – ${x.opening_range.orh}` : NA} />
        <Cell label="EMA 9 / 20 / 50" value={ind.e9 == null ? NA : `${val(ind.e9)} / ${val(ind.e20)} / ${val(ind.e50)}`} />
        <Cell label="ADX · +DI / -DI" value={ind.adx == null ? NA : `${val(ind.adx)} · ${val(ind.pdi)} / ${val(ind.mdi)}`} />
        <Cell label="ATR (5m) · EMA50 slope" value={ind.atr == null ? NA : `${val(ind.atr)} · ${val(ind.slope50)} ATR`} />
        <Cell label="VWAP (futures volume)" value={val(ind.vwap ?? NA)} />
        <Cell label="Relative volume" value={val(ind.rvol ?? NA)} />
        <Cell label="India VIX" value={x.india_vix && x.india_vix !== NA ? `${val(x.india_vix.last)} (${val(x.india_vix.change_pct, "%")})` : NA} />
        <Cell label="5m candle" value={candle(c5)} />
        <Cell label="3m candle" value={candle(c3)} />
        <Cell label="1m candle" value={candle(c1)} />
        <Cell label="Bull / bear run (5m)" value={c5 && c5 !== NA ? `${val(c5.bull_run)} / ${val(c5.bear_run)}` : NA} />
        <Cell label="Futures LTP · vol · OI" value={fut.available ? `${val(fut.ltp)} · ${val(fut.volume)} · ${val(fut.oi)}` : NA} />
        <Cell label="Futures bid/ask · imbalance" value={fut.available && fut.bid ? `${fut.bid}/${fut.ask} · ${val(fut.imbalance)} (resting, not executed)` : NA} />
        <Cell label="ATM CE book" value={book(ce)} />
        <Cell label="ATM PE book" value={book(pe)} />
        <Cell label="Feed" value={feed ? `${feed.state} · ${feed.ready ? "ready" : "NOT READY"} · und ${val(feed.underlying_age, "s")} · opt ${val(feed.option_age, "s")}` : NA}
          cls={feed?.ready ? "text-emerald-400" : "text-rose-400"} />
        <Cell label="News" value={x.news?.status === "RSS" ? `${x.news.items?.length ?? 0} items (context only)` : NA} />
        <Cell label="Next scheduled events" value={Array.isArray(x.events) && x.events.length ? x.events.slice(0, 2).map((e: Row) => `${e.name} ${ts(e.ts_iso).slice(5, 16)}`).join(" · ") : NA} />
      </div>
      {x.news?.items?.length > 0 && (
        <div className="mt-2 space-y-0.5 text-[11px]">
          {x.news.items.slice(0, 4).map((n: Row) => (
            <div key={n.headline}><span className="text-white/40">{ts(n.published).slice(11, 16)} {n.source} · {n.impact}</span> {n.headline}</div>
          ))}
        </div>
      )}
      <details className="mt-2 text-[11px] text-white/50">
        <summary className="cursor-pointer">Not available from the current feed ({Object.keys(x.not_available || {}).length})</summary>
        {Object.entries(x.not_available || {}).map(([k, v]) => <div key={k}><span className="text-white/70">{k}</span>: {String(v)}</div>)}
      </details>
    </div>
  );
}

export default function RegimeLabBoard() {
  const api = "/api/regime-lab";
  const [sum, setSum] = useState<Row | null>(null);
  const [intel, setIntel] = useState<Row>({});
  const [sel, setSel] = useState("");
  const [trades, setTrades] = useState<Row[]>([]);
  const [exec, setExec] = useState<Row[]>([]);
  const [sigs, setSigs] = useState<Row[]>([]);
  const [daily, setDaily] = useState<Row[]>([]);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const [s, it] = await Promise.all([fetch(`${API_BASE}${api}`).then((r) => r.json()), fetch(`${API_BASE}${api}/intel`).then((r) => r.json())]);
        const book = sel || s.books?.[0]?.book || "";
        const q = `book=${encodeURIComponent(book)}`;
        const [t, ex, sg, dl] = await Promise.all([
          fetch(`${API_BASE}${api}/trades?${q}&page_size=200`).then((r) => r.json()),
          fetch(`${API_BASE}${api}/execution?${q}&limit=200`).then((r) => r.json()),
          fetch(`${API_BASE}${api}/signals?${q}&limit=200`).then((r) => r.json()),
          fetch(`${API_BASE}${api}/daily?${q}&days=60`).then((r) => r.json()),
        ]);
        if (!alive) return;
        if (!sel && book) setSel(book);
        setSum(s); setIntel(it || {}); setTrades(t.rows || []); setExec(ex.rows || []); setSigs(sg.rows || []); setDaily(dl.rows || []); setErr(null);
      } catch (e) {
        if (alive) setErr(String(e));
      }
    };
    load();
    const id = setInterval(load, 5000);
    return () => { alive = false; clearInterval(id); };
  }, [sel]);

  const b = sum?.books?.find((x: Row) => x.book === sel);
  const exBy: Record<string, Row> = Object.fromEntries(exec.map((e) => [e.trade_id, e]));

  return (
    <div className="w-full space-y-3 p-3">
      <div className="card p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="text-lg font-bold">NIFTY/SENSEX Regime Lab <span className="text-[10px] text-amber-300/80">PAPER · no orders · 1 lot · PostgreSQL</span></div>
          {sum && (
            <div className="text-xs text-white/60">
              {sum.enabled ? <span className="text-emerald-400">ON</span> : <span className="text-amber-300">OFF (QT_REGIME_LAB_ENABLED=false)</span>}
              {" "}· {sum.books?.length} books, {inr(sum.books?.[0]?.capital)} each, never shared · fills: ask + {sum.slippage} / bid − {sum.slippage} · max spread {sum.max_spread_pct}% · max quote age {sum.max_quote_age}s
            </div>
          )}
        </div>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span className="text-xs text-white/50">Download</span>
          <BooksCsvDownloads family="regime" books={(sum?.books || []).map((x: Row) => x.book)} />
        </div>
        {err && <div className="mt-2 text-xs text-rose-400">{err}</div>}
      </div>

      <div className="card p-4">
        <div className="mb-2 font-bold">Market Intelligence <span className="text-xs font-normal text-white/50">completed candles only · futures used as the volume/price source</span></div>
        <div className="grid gap-3 lg:grid-cols-2">
          {["NIFTY", "SENSEX"].map((i) => intel[i] ? <IntelCard key={i} x={intel[i]} /> : <div key={i} className="text-xs text-white/40">{i}: {NA}</div>)}
        </div>
      </div>

      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
        {(sum?.books || []).map((x: Row) => {
          const tot = (x.realized_pnl || 0) + (x.unrealized_pnl || 0);
          const o = x.open?.[0];
          return (
            <button key={x.book} onClick={() => setSel(x.book)}
              className={`card p-3 text-left ${sel === x.book ? "ring-1 ring-white/40" : "hover:bg-white/5"}`}>
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-sm font-bold">{x.strategy}</div>
                <div className={`text-xs ${REG[x.regime] || ""}`}>{x.regime}</div>
              </div>
              <div className="text-[10px] text-white/40">{x.book} · {x.side} · allowed {x.allowed_regimes?.join("/")} · {x.stop_method}/{x.exit_mode}</div>
              <div className="mt-1 grid grid-cols-3 gap-1 text-[11px] tabular-nums">
                <div>Bal <span className={pnl(x.balance - x.capital)}>{inr(x.balance)}</span></div>
                <div>Net <span className={pnl(tot)}>{inr(tot)}</span></div>
                <div>{x.trades} tr · SL {x.sl_count}{x.sl_pct != null ? ` (${x.sl_pct}%)` : ""}</div>
              </div>
              <div className="mt-1 text-[11px]">
                <span className={x.status === "IN TRADE" ? "text-emerald-400" : x.status === "OFF" ? "text-amber-300" : "text-white/60"}>{x.status}</span>
                {o && <span className="text-white/70"> · {o.option} @ {o.entry} · stop {o.stop_spot}</span>}
              </div>
              {x.last_reject && <div className="mt-1 truncate text-[10px] text-amber-300/80" title={x.last_reject}>last reject: {x.last_reject}</div>}
            </button>
          );
        })}
      </div>

      {b && (
        <div className="card p-4">
          <div className="mb-2 font-bold">{b.strategy} <span className="text-xs font-normal text-white/50">{b.book}</span></div>
          <div className="grid grid-cols-2 gap-1.5 md:grid-cols-6">
            <Cell label="Starting capital" value={inr(b.capital)} />
            <Cell label="Balance" value={inr(b.balance)} cls={pnl(b.balance - b.capital)} />
            <Cell label="Available" value={inr(b.available)} />
            <Cell label="Used margin" value={inr(b.used_margin)} />
            <Cell label="Realized net P&L" value={inr(b.realized_pnl)} cls={pnl(b.realized_pnl)} />
            <Cell label="Unrealized P&L" value={inr(b.unrealized_pnl)} cls={pnl(b.unrealized_pnl)} />
            <Cell label="Trades · win %" value={`${b.trades} · ${b.win_rate ?? "—"}%`} />
            <Cell label="Profit factor" value={val(b.profit_factor)} />
            <Cell label="Max drawdown" value={inr(b.max_drawdown)} cls="text-rose-300" />
            <Cell label="Stop-loss exits" value={`${b.sl_count}${b.sl_pct != null ? ` (${b.sl_pct}%)` : ""}`} cls="text-rose-300" />
            <Cell label="Target / trail / time / invalidation" value={`${b.target_count} / ${b.trail_count} / ${b.time_exit_count} / ${b.invalidation_count}`} />
            <Cell label="Avg win / loss" value={`${inr(b.avg_win)} / ${inr(b.avg_loss)}`} />
            <Cell label="Charges" value={inr(b.costs)} />
            <Cell label="Spread / slippage cost" value={`${inr(b.spread_cost)} / ${inr(b.slippage_cost)}`} />
            <Cell label="Avg spread entry / exit" value={`${b.avg_entry_spread_pct ?? "—"}% / ${b.avg_exit_spread_pct ?? "—"}%`} />
            <Cell label="Avg quote age entry / exit" value={`${b.avg_entry_quote_age ?? "—"}s / ${b.avg_exit_quote_age ?? "—"}s`} />
          </div>
          <div className="mt-2 text-[11px] text-white/50">Rules: {b.rules}</div>
          <div className="mt-3 text-xs font-semibold text-white/70">Open position</div>
          {(b.open || []).length === 0 ? <div className="text-xs text-white/40">none</div> : b.open.map((p: Row) => (
            <div key={p.option} className="text-xs tabular-nums">
              <div>{p.option} ×{p.lots} lot · {p.regime} · entry {ts(p.entry_ts)} @ {p.entry} · mark {p.mark ?? "—"} · <span className={pnl(p.unrealized)}>{inr(p.unrealized)}</span></div>
              <div className="text-white/70">{p.instrument} entry {p.entry_spot} · initial stop {p.initial_stop_spot} · stop now {p.stop_spot} · target {p.target_spot ?? "trailing"} · exit mode {p.exit_mode}{p.exit_trigger ? ` · exiting: ${p.exit_trigger}` : ""}</div>
              {p.trail?.length > 0 && <div className="text-white/50">Trail: {p.trail.map((t: Row) => `${hhmm(t.t)} ${t.old}→${t.new} (${t.why})`).join(" · ")}</div>}
            </div>
          ))}
        </div>
      )}

      <div className="card p-4">
        <div className="font-bold">Trades <span className="text-xs font-normal text-white/50">{trades.length} rows · executable fills only</span></div>
        <div className="mt-2 max-h-[60vh] overflow-auto">
          <table className="w-full text-xs tabular-nums">
            <thead className="sticky top-0 bg-black/80 text-white/50">
              <tr className="text-left">
                {["Entry time", "Option", "Regime", "Setup", "Entry @ask", "Spread", "Q age", "Stop (spot)", "Target", "Trail moves", "Exit time", "Exit @bid", "Exit reason", "MFE/MAE", "Charges", "Net P&L", "Status"].map((h) => (
                  <th key={h} className="whitespace-nowrap px-2 py-1">{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {trades.map((t) => {
                const e = exBy[String(t.trade_id)] || {};
                const tr = (() => { try { return JSON.parse(e.trail_json || "[]"); } catch { return []; } })();
                return (
                  <tr key={String(t.trade_id)} className="border-t border-white/5">
                    <td className="whitespace-nowrap px-2 py-1">{ts(t.entry_ts_iso)}</td>
                    <td className="whitespace-nowrap px-2 py-1">{t.option_symbol}</td>
                    <td className={`px-2 py-1 ${REG[e.regime] || ""}`}>{e.regime ?? "—"}</td>
                    <td className="px-2 py-1" title={e.setup_reason}>{e.stop_method}/{e.exit_mode}</td>
                    <td className="px-2 py-1">{t.entry_price}</td>
                    <td className="px-2 py-1">{val(e.entry_spread_pct, "%")}</td>
                    <td className="px-2 py-1">{val(e.entry_quote_age, "s")}</td>
                    <td className="px-2 py-1">{e.initial_stop_spot ?? "—"}{e.stop_spot !== e.initial_stop_spot && e.stop_spot != null ? ` → ${e.stop_spot}` : ""}</td>
                    <td className="px-2 py-1">{e.target_spot ?? "trail"}</td>
                    <td className="px-2 py-1" title={tr.map((x: Row) => `${x.old}→${x.new} ${x.why}`).join("\n")}>{tr.length}</td>
                    <td className="whitespace-nowrap px-2 py-1">{ts(t.exit_ts_iso)}</td>
                    <td className="px-2 py-1">{t.exit_price ?? "—"}</td>
                    <td className="whitespace-nowrap px-2 py-1">{t.exit_reason ?? "—"}</td>
                    <td className="px-2 py-1">{e.mfe_spot != null ? `${val(e.mfe_spot)}/${val(e.mae_spot)}` : "—"}</td>
                    <td className="px-2 py-1">{inr(t.costs)}</td>
                    <td className={`px-2 py-1 font-semibold ${pnl(t.net_pnl)}`}>{inr(t.net_pnl)}</td>
                    <td className="px-2 py-1">{t.status}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      <div className="card p-4">
        <div className="font-bold">Signal journal <span className="text-xs font-normal text-white/50">every signal, taken or rejected, with reason</span></div>
        <div className="mt-2 max-h-[40vh] overflow-auto">
          <table className="w-full text-xs tabular-nums">
            <thead className="sticky top-0 bg-black/80 text-white/50">
              <tr className="text-left">{["Time", "Option", "Setup", "Regime", "Bid", "Ask", "Stop", "Action", "Reason"].map((h) => <th key={h} className="px-2 py-1">{h}</th>)}</tr>
            </thead>
            <tbody>
              {sigs.map((r) => (
                <tr key={String(r.id)} className="border-t border-white/5">
                  <td className="whitespace-nowrap px-2 py-1">{ts(r.ts_iso)}</td><td className="whitespace-nowrap px-2 py-1">{r.option_symbol ?? "—"}</td>
                  <td className="px-2 py-1">{r.setup}</td><td className={`px-2 py-1 ${REG[r.regime] || ""}`}>{r.regime}</td>
                  <td className="px-2 py-1">{r.bid ?? "—"}</td><td className="px-2 py-1">{r.ask ?? "—"}</td><td className="px-2 py-1">{r.stop ?? "—"}</td>
                  <td className={`px-2 py-1 ${r.action === "TAKEN" ? "text-emerald-400" : "text-amber-300"}`}>{r.action}</td>
                  <td className="px-2 py-1">{r.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <div className="card p-4">
        <div className="font-bold">Daily report</div>
        <div className="mt-2 max-h-[40vh] overflow-auto">
          <table className="w-full text-xs tabular-nums">
            <thead className="sticky top-0 bg-black/80 text-white/50">
              <tr className="text-left">{["Day", "Signals", "Taken", "Skipped", "Trades", "Wins", "Losses", "Gross", "Charges", "Net P&L"].map((h) => <th key={h} className="px-2 py-1">{h}</th>)}</tr>
            </thead>
            <tbody>
              {daily.map((r) => (
                <tr key={String(r.day)} className="border-t border-white/5">
                  <td className="px-2 py-1">{r.day}</td><td className="px-2 py-1">{r.signals}</td><td className="px-2 py-1">{r.taken}</td>
                  <td className="px-2 py-1">{r.skipped}</td><td className="px-2 py-1">{r.trades}</td><td className="px-2 py-1">{r.wins}</td>
                  <td className="px-2 py-1">{r.losses}</td><td className="px-2 py-1">{inr(r.gross_pnl)}</td><td className="px-2 py-1">{inr(r.costs)}</td>
                  <td className={`px-2 py-1 font-semibold ${pnl(r.net_pnl)}`}>{inr(r.net_pnl)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
