"use client";
import { useState } from "react";
import { API_BASE } from "@/lib/api";

// From/To dates (local days, To inclusive) + book filter + one CSV link per
// paper record: trades (buys/exits), signal journal, daily report.
export default function BooksCsvDownloads({ family, books, fixedFamily = true }: {
  family: "all" | "paper" | "strategy" | "syed" | "lab" | "research" | "ema" | "nifty" | "regime" | "xlab"; books?: string[]; fixedFamily?: boolean;
}) {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [fam, setFam] = useState(family);
  const [book, setBook] = useState("");
  // Session days are IST dates: bound the range at IST midnight whatever the browser's zone.
  const since = from ? Math.floor(new Date(`${from}T00:00:00+05:30`).getTime() / 1000) : null;
  const until = to ? Math.floor(new Date(`${to}T00:00:00+05:30`).getTime() / 1000) + 86400 : null;
  const url = (kind: string) => {
    const q = [`kind=${kind}`, `family=${fam}`];
    if (book) q.push(`book=${encodeURIComponent(book)}`);
    if (since !== null) q.push(`since=${since}`);
    if (until !== null) q.push(`until=${until}`);
    return `${API_BASE}/api/books/export.csv?${q.join("&")}`;
  };
  const input = "rounded bg-white/10 px-2 py-1 text-xs [color-scheme:dark]";
  const link = "text-xs font-semibold px-3 py-1.5 rounded-lg border border-white/15 hover:bg-white/5";
  return (
    <span className="inline-flex items-center gap-1.5 flex-wrap">
      {!fixedFamily && (
        <select value={fam} onChange={(e) => { setFam(e.target.value as typeof family); setBook(""); }} className={input}>
          <option value="all">All paper books</option>
          <option value="strategy">Strategy Books</option>
          <option value="syed">Syed Lab</option>
          <option value="lab">Option Lab</option>
          <option value="research">Research candidates</option>
          <option value="ema">EMA books</option>
          <option value="nifty">NIFTY Option Lab</option>
          <option value="regime">NIFTY/SENSEX Regime Lab</option>
          <option value="xlab">Strategy Lab (X-*)</option>
        </select>
      )}
      {books && books.length > 0 && (
        <select value={book} onChange={(e) => setBook(e.target.value)} className={input}>
          <option value="">All books</option>
          {books.map((b) => <option key={b} value={b}>{b}</option>)}
        </select>
      )}
      <input type="date" value={from} onChange={(e) => setFrom(e.target.value)} className={input} title="From date" />
      <span className="text-xs text-white/40">to</span>
      <input type="date" value={to} onChange={(e) => setTo(e.target.value)} className={input} title="To date (inclusive)" />
      <a href={url("trades")} target="_blank" rel="noreferrer" className={link}>Trades CSV</a>
      <a href={url("signals")} target="_blank" rel="noreferrer" className={link}>Signals CSV</a>
      <a href={url("daily")} target="_blank" rel="noreferrer" className={link}>Daily CSV</a>
      {(fam === "nifty" || fam === "regime" || fam === "xlab") && <a href={url("execution")} target="_blank" rel="noreferrer" className={link}>Execution CSV</a>}
    </span>
  );
}
