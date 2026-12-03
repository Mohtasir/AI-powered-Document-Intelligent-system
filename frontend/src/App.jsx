import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, apiKey, setApiKey, fmtMoney, fmtMs } from "./api.js";

const CORE = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"];
const LABEL = { invoice_number: "Invoice number", invoice_date: "Invoice date", supplier_name: "Supplier", customer_name: "Customer",
  subtotal: "Subtotal", tax: "Tax", total: "Total", currency: "Currency", discount: "Discount", shipping: "Shipping" };
const EDITABLE = [...CORE, "discount", "shipping"];

function usePoll(fn, ms, deps = []) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const reload = useCallback(async () => {
    try { setData(await fn()); setError(null); } catch (e) { setError(e.message); }
  }, deps); // eslint-disable-line
  useEffect(() => {
    reload();
    if (!ms) return;
    const t = setInterval(reload, ms);
    return () => clearInterval(t);
  }, [reload, ms]);
  return [data, error, reload];
}

const Badge = ({ kind, children }) => <span className={`badge b-${kind}`}>{children}</span>;
const statusKind = { completed: "ok", failed: "err", processing: "info", queued: "muted", ok: "ok", approved: "ok", corrected: "info", needs_review: "warn" };

function Progress({ doc }) {
  const pct = Math.round((doc.progress || 0) * 100);
  return (
    <div className="progress" title={`${doc.stage || ""} ${pct}%`} role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
      <div className={`bar ${doc.status}`} style={{ width: `${doc.status === "completed" ? 100 : pct}%` }} />
      <span>{doc.status === "processing" ? `${doc.stage} ${pct}%` : doc.status}</span>
    </div>
  );
}

/* ------------------------------------------------------------------ Upload */
function Upload({ onOpenDoc }) {
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [results, setResults] = useState([]);
  const [ids, setIds] = useState([]);
  const input = useRef();
  const [docs] = usePoll(() => api.get("/documents?limit=100"), 1500, []);
  const send = async (files) => {
    if (!files.length) return;
    setBusy(true);
    const fd = new FormData();
    [...files].forEach((f) => fd.append("files", f));
    try {
      const r = await api.post("/documents", fd);
      setResults(r.results);
      setIds((p) => [...new Set([...p, ...r.results.map((x) => x.document_id).filter(Boolean)])]);
    } catch (e) {
      setResults([{ filename: "(request)", status: "rejected", error: e.message }]);
    } finally { setBusy(false); }
  };
  const mine = (docs?.items || []).filter((d) => ids.includes(d.id));
  const active = (docs?.items || []).filter((d) => d.status === "queued" || d.status === "processing").length;
  return (
    <section>
      <h2>Upload documents</h2>
      <div className={`drop ${drag ? "over" : ""}`} onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); send(e.dataTransfer.files); }} onClick={() => input.current.click()} role="button" tabIndex={0}
        onKeyDown={(e) => e.key === "Enter" && input.current.click()}>
        <input ref={input} type="file" multiple hidden accept=".pdf,.jpg,.jpeg,.png,.tif,.tiff,.xlsx,.xls,.csv" onChange={(e) => { send(e.target.files); e.target.value = ""; }} />
        <strong>{busy ? "Uploading…" : "Drop files here or click to choose"}</strong>
        <span>PDF · JPG · PNG · TIFF · XLSX · XLS · CSV — up to 50 files per batch</span>
      </div>
      {results.some((r) => r.status === "rejected" || r.status === "duplicate_file") && (
        <div className="notice">
          {results.filter((r) => r.status !== "queued").map((r, i) => (
            <div key={i}><Badge kind={r.status === "rejected" ? "err" : "warn"}>{r.status === "rejected" ? "rejected" : "already uploaded"}</Badge> {r.filename} — {r.error || r.message}</div>
          ))}
        </div>
      )}
      <p className="muted">{active ? `${active} document(s) processing in the background…` : "Queue is idle."}</p>
      {mine.length > 0 && (
        <table>
          <thead><tr><th>File</th><th>Type</th><th>Progress</th><th>Invoices</th><th>Time</th><th></th></tr></thead>
          <tbody>{mine.map((d) => (
            <tr key={d.id}>
              <td><a href="#" onClick={(e) => { e.preventDefault(); onOpenDoc(d.id); }}>{d.original_name}</a>{d.error && <div className="err-text">{d.error}</div>}</td>
              <td>{d.kind}</td><td style={{ minWidth: 180 }}><Progress doc={d} /></td><td>{d.invoice_count}</td><td>{fmtMs(d.processing_ms)}</td>
              <td>{d.status === "failed" && <button onClick={() => api.post(`/documents/${d.id}/reprocess`)}>Retry</button>}</td>
            </tr>))}</tbody>
        </table>
      )}
    </section>
  );
}

/* ------------------------------------------------------------------ Documents */
function Documents({ onOpenDoc, onOpenInvoice }) {
  const [status, setStatus] = useState("");
  const [q, setQ] = useState("");
  const [data, err, reload] = usePoll(() => api.get(`/documents?limit=200${status ? `&status=${status}` : ""}${q ? `&q=${encodeURIComponent(q)}` : ""}`), 2500, [status, q]);
  return (
    <section>
      <div className="row"><h2>Documents</h2>
        <select value={status} onChange={(e) => setStatus(e.target.value)} aria-label="status filter">
          <option value="">All statuses</option>{["queued", "processing", "completed", "failed"].map((s) => <option key={s}>{s}</option>)}
        </select>
        <input placeholder="Filter by file name" value={q} onChange={(e) => setQ(e.target.value)} />
        <button onClick={async () => { await api.post("/documents/reprocess-failed"); reload(); }}>Reprocess all failed</button>
      </div>
      {err && <div className="notice err">{err}</div>}
      <table>
        <thead><tr><th>#</th><th>File</th><th>Type</th><th>Status</th><th>Pages</th><th>Invoices</th><th>Time</th><th>Uploaded</th></tr></thead>
        <tbody>{(data?.items || []).map((d) => (
          <tr key={d.id} className="click" onClick={() => onOpenDoc(d.id)}>
            <td>{d.id}</td><td>{d.original_name}{d.error && <div className="err-text">{d.error}</div>}</td><td>{d.kind}</td>
            <td><Badge kind={statusKind[d.status]}>{d.status}</Badge></td><td>{d.page_count}</td><td>{d.invoice_count}</td><td>{fmtMs(d.processing_ms)}</td>
            <td>{d.created_at?.slice(0, 16).replace("T", " ")}</td>
          </tr>))}</tbody>
      </table>
      {data && !data.items.length && <p className="muted">No documents yet.</p>}
    </section>
  );
}

function DocumentDrawer({ id, onClose, onOpenInvoice }) {
  const [d, , reload] = usePoll(() => api.get(`/documents/${id}`), 2000, [id]);
  const [pages, setPages] = useState(null);
  useEffect(() => { setPages(null); }, [id]);
  if (!d) return null;
  return (
    <aside className="drawer" role="dialog" aria-label="Document detail">
      <div className="row"><h3>{d.original_name}</h3><button onClick={onClose} aria-label="Close">✕</button></div>
      <div className="kv"><span>Status</span><Badge kind={statusKind[d.status]}>{d.status}</Badge>
        <span>Type</span><b>{d.kind} · {(d.size_bytes / 1024).toFixed(0)} KB</b><span>Pages / invoices</span><b>{d.page_count} / {d.invoice_count}</b>
        <span>Attempts</span><b>{d.attempts}</b><span>Processing time</span><b>{fmtMs(d.processing_ms)}</b></div>
      {d.error && <div className="notice err">{d.error}</div>}
      {d.warnings?.map((w, i) => <div key={i} className="notice">{w}</div>)}
      <div className="row">
        <button onClick={async () => { await api.post(`/documents/${id}/reprocess`); reload(); }} disabled={d.status === "processing" || d.status === "queued"}>Reprocess</button>
        <a className="btn" href={`/api/documents/${id}/file`} target="_blank" rel="noreferrer">Open original</a>
        <button className="danger" onClick={async () => { if (confirm("Delete this document and its extracted data?")) { await api.del(`/documents/${id}`); onClose(); } }}>Delete</button>
      </div>
      <h4>Invoices</h4>
      {d.invoices.length === 0 && <p className="muted">None extracted.</p>}
      {d.invoices.map((i) => (
        <div key={i.id} className="card click" onClick={() => onOpenInvoice(i.id)}>
          <b>{i.invoice_number || "(no number)"}</b> · {i.supplier_name || "?"} · {fmtMoney(i.total, i.currency)} <Badge kind={statusKind[i.review_status]}>{i.review_status.replace("_", " ")}</Badge>
        </div>))}
      <h4>Processing history</h4>
      <ol className="events">{d.events.map((e, i) => <li key={i} className={e.level}><time>{e.created_at.slice(11, 19)}</time> <b>{e.stage}</b> {e.message}{e.duration_ms != null && ` (${fmtMs(e.duration_ms)})`}</li>)}</ol>
      <h4>Extracted text</h4>
      {!pages ? <button onClick={async () => setPages((await api.get(`/documents/${id}/pages?from=1&to=5`)).pages)}>Show first pages</button> :
        pages.map((p) => <details key={p.page_no} open={pages.length === 1}><summary>Page {p.page_no} · {p.method}{p.ocr_confidence != null && ` · OCR ${p.ocr_confidence.toFixed(0)}%`}</summary><pre>{p.text || p.error}</pre></details>)}
    </aside>
  );
}

/* ------------------------------------------------------------------ Invoices */
function Invoices({ onOpen }) {
  const [f, setF] = useState({ review_status: "", supplier: "", issue_code: "", has_issues: "" });
  const qs = Object.entries(f).filter(([, v]) => v).map(([k, v]) => `${k}=${encodeURIComponent(v)}`).join("&");
  const [data, err] = usePoll(() => api.get(`/invoices?limit=200&${qs}`), 3000, [qs]);
  const [stats] = usePoll(() => api.get("/stats"), 5000, []);
  const codes = stats?.issues_by_code?.map((x) => x.code) || [];
  return (
    <section>
      <div className="row"><h2>Extracted invoices</h2>
        <select value={f.review_status} onChange={(e) => setF({ ...f, review_status: e.target.value })} aria-label="review status">
          <option value="">All</option><option value="needs_review">Needs review</option><option value="ok">OK</option><option value="corrected">Corrected</option><option value="approved">Approved</option></select>
        <select value={f.issue_code} onChange={(e) => setF({ ...f, issue_code: e.target.value })} aria-label="issue type">
          <option value="">Any issue</option>{[...new Set(codes)].map((c) => <option key={c}>{c}</option>)}</select>
        <input placeholder="Supplier contains…" value={f.supplier} onChange={(e) => setF({ ...f, supplier: e.target.value })} />
        <a className="btn" href={`/api/export/invoices.csv?${qs}`}>Export CSV</a>
      </div>
      {err && <div className="notice err">{err}</div>}
      <InvoiceTable items={data?.items} onOpen={onOpen} total={data?.total} />
    </section>
  );
}

function InvoiceTable({ items, onOpen, total }) {
  return (<>
    <table>
      <thead><tr><th>Invoice #</th><th>Date</th><th>Supplier</th><th>Customer</th><th className="num">Total</th><th>Status</th><th>Issues</th></tr></thead>
      <tbody>{(items || []).map((i) => (
        <tr key={`${i.result_type}-${i.id}`} className="click" onClick={() => i.result_type === "document" ? null : onOpen(i.id)}>
          <td>{i.invoice_number || <em className="muted">missing</em>}{i.snippet && <div className="snip" dangerouslySetInnerHTML={{ __html: esc(i.snippet) }} />}</td>
          <td>{i.invoice_date || <em className="muted">missing</em>}</td><td>{i.supplier_name || <em className="muted">missing</em>}</td><td>{i.customer_name || <em className="muted">missing</em>}</td>
          <td className="num">{fmtMoney(i.total, i.currency)}</td>
          <td><Badge kind={statusKind[i.review_status]}>{(i.review_status || "").replace("_", " ")}</Badge>{i.cross_check && <Badge kind={i.cross_check === "matched" ? "ok" : "err"}>{i.cross_check === "matched" ? "cross-verified" : "cross-mismatch"}</Badge>}</td>
          <td>{i.issue_counts?.error > 0 && <Badge kind="err">{i.issue_counts.error} error</Badge>}{i.issue_counts?.warning > 0 && <Badge kind="warn">{i.issue_counts.warning} warn</Badge>}</td>
        </tr>))}</tbody>
    </table>
    {items && !items.length && <p className="muted">Nothing matches.</p>}
    {total != null && <p className="muted">{total} result(s)</p>}
  </>);
}
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\[\[/g, "<mark>").replace(/\]\]/g, "</mark>");

function InvoiceDetail({ id, onClose }) {
  const [inv, setInv] = useState(null);
  const [form, setForm] = useState({});
  const [items, setItems] = useState([]);
  const [msg, setMsg] = useState(null);
  const [saving, setSaving] = useState(false);
  const load = useCallback(async () => {
    const d = await api.get(`/invoices/${id}`);
    setInv(d);
    setForm(Object.fromEntries(EDITABLE.map((k) => [k, d[k] ?? ""])));
    setItems(d.line_items.map((x) => ({ ...x })));
  }, [id]);
  useEffect(() => { setMsg(null); load(); }, [load]);
  if (!inv) return null;
  const dirty = EDITABLE.some((k) => String(form[k] ?? "") !== String(inv[k] ?? "")) || JSON.stringify(items.map(({ description, quantity, unit_price, amount }) => ({ description, quantity, unit_price, amount }))) !==
    JSON.stringify(inv.line_items.map(({ description, quantity, unit_price, amount }) => ({ description, quantity, unit_price, amount })));
  const save = async () => {
    setSaving(true); setMsg(null);
    const fields = {};
    EDITABLE.forEach((k) => { if (String(form[k] ?? "") !== String(inv[k] ?? "")) fields[k] = form[k] === "" ? null : form[k]; });
    try {
      const d = await api.patch(`/invoices/${id}`, { fields, line_items: items.map(({ description, quantity, unit_price, amount }) => ({ description, quantity, unit_price, amount })) });
      setInv(d); setForm(Object.fromEntries(EDITABLE.map((k) => [k, d[k] ?? ""]))); setItems(d.line_items.map((x) => ({ ...x })));
      setMsg({ ok: true, text: "Saved. Validation re-run." });
    } catch (e) { setMsg({ ok: false, text: e.fields ? Object.entries(e.fields).map(([k, v]) => `${k}: ${v}`).join("; ") : e.message }); }
    setSaving(false);
  };
  const doc = inv.document;
  const unresolved = inv.issues.filter((i) => !i.resolved && i.severity !== "info");
  return (
    <aside className="drawer wide" role="dialog" aria-label="Invoice detail">
      <div className="row"><h3>Invoice {inv.invoice_number || "(number missing)"}</h3><Badge kind={statusKind[inv.review_status]}>{inv.review_status.replace("_", " ")}</Badge><span className="spacer" /><button onClick={onClose} aria-label="Close">✕</button></div>
      <p className="muted">From <b>{doc.original_name}</b>{inv.page_start ? ` · pages ${inv.page_start}–${inv.page_end}` : ""}{inv.source_ref ? ` · ${inv.source_ref}` : ""} · method <b>{inv.extraction_method}</b>{inv.ocr_confidence != null && ` · OCR ${inv.ocr_confidence.toFixed(0)}%`}</p>
      <div className="split">
        <div>
          <h4>Validation {unresolved.length ? `(${unresolved.length} to review)` : "✓"}</h4>
          {inv.issues.length === 0 && <p className="muted">No issues.</p>}
          {inv.issues.map((i) => <div key={i.id} className={`issue ${i.severity} ${i.resolved ? "resolved" : ""}`}><Badge kind={i.severity === "error" ? "err" : i.severity === "warning" ? "warn" : "muted"}>{i.code}</Badge> {i.message}</div>)}
          <h4>Fields</h4>
          <div className="fields">
            {EDITABLE.map((k) => {
              const conf = inv.confidence?.[k]; const missing = inv[k] == null; const low = conf != null && conf < 0.75;
              return (
                <label key={k} className={missing && CORE.includes(k) ? "missing" : low ? "low" : ""}>
                  <span>{LABEL[k]} {missing && CORE.includes(k) && <Badge kind="warn">missing</Badge>}{low && <Badge kind="warn">uncertain {Math.round(conf * 100)}%</Badge>}{inv.field_sources?.[k] === "manual" && <Badge kind="info">edited</Badge>}</span>
                  <input value={form[k] ?? ""} placeholder={missing ? "not found — enter value" : ""} onChange={(e) => setForm({ ...form, [k]: e.target.value })} title={inv.evidence?.[k] ? `Source: ${inv.evidence[k]}` : ""} />
                  {inv.evidence?.[k] && <small>source: “{inv.evidence[k].slice(0, 70)}”{conf != null && ` · ${Math.round(conf * 100)}%`}</small>}
                </label>);
            })}
          </div>
          <h4>Line items</h4>
          <table className="items"><thead><tr><th>Description</th><th>Qty</th><th>Unit price</th><th>Amount</th><th></th></tr></thead>
            <tbody>{items.map((it, n) => (
              <tr key={n}>{["description", "quantity", "unit_price", "amount"].map((c) => <td key={c}><input value={it[c] ?? ""} className={c === "description" ? "" : "num"} onChange={(e) => setItems(items.map((x, m) => m === n ? { ...x, [c]: e.target.value } : x))} /></td>)}
                <td><button onClick={() => setItems(items.filter((_, m) => m !== n))} aria-label="remove line">✕</button></td></tr>))}</tbody></table>
          <button onClick={() => setItems([...items, { description: "", quantity: "", unit_price: "", amount: "" }])}>+ Add line</button>
          {msg && <div className={`notice ${msg.ok ? "" : "err"}`}>{msg.text}</div>}
          <div className="row sticky">
            <button className="primary" disabled={!dirty || saving} onClick={save}>{saving ? "Saving…" : "Save corrections"}</button>
            <button disabled={saving} onClick={async () => { setInv(await api.post(`/invoices/${id}/approve`)); setMsg({ ok: true, text: "Approved." }); }}>Approve as is</button>
          </div>
          {inv.corrections?.length > 0 && <details><summary>Correction history ({inv.corrections.length})</summary>{inv.corrections.map((c, i) => <div key={i} className="muted">{c.created_at.slice(0, 19)} · {c.field}: {String(c.old_value).slice(0, 40)} → {String(c.new_value).slice(0, 40)} ({c.actor})</div>)}</details>}
        </div>
        <div className="preview">
          <h4>Original</h4>
          {doc.kind === "pdf" && <iframe title="original" src={`/api/documents/${doc.id}/file#page=${inv.page_start || 1}`} />}
          {doc.kind === "image" && <img alt="original" src={`/api/documents/${doc.id}/file`} />}
          {(doc.kind === "xlsx" || doc.kind === "xls" || doc.kind === "csv") && <a className="btn" href={`/api/documents/${doc.id}/file`}>Download spreadsheet</a>}
        </div>
      </div>
    </aside>
  );
}

/* ------------------------------------------------------------------ Search */
function Search({ onOpen }) {
  const [q, setQ] = useState("");
  const [mode, setMode] = useState("hybrid");
  const [f, setF] = useState({ supplier: "", date_from: "", date_to: "", min_total: "", max_total: "", review_status: "" });
  const [res, setRes] = useState(null);
  const [busy, setBusy] = useState(false);
  const run = async (e) => {
    e?.preventDefault(); setBusy(true);
    const qs = new URLSearchParams({ q, mode, limit: 50, ...Object.fromEntries(Object.entries(f).filter(([, v]) => v)) });
    try { setRes(await api.get(`/search?${qs}`)); } catch (er) { setRes({ error: er.message }); }
    setBusy(false);
  };
  return (
    <section>
      <h2>Search</h2>
      <form onSubmit={run} className="searchbar">
        <input autoFocus placeholder="Try: consulting, cloud hosting, supplier name, invoice number…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="search query" />
        <select value={mode} onChange={(e) => setMode(e.target.value)} aria-label="search mode"><option value="hybrid">Hybrid (keyword + semantic)</option><option value="keyword">Keyword</option><option value="semantic">Semantic</option></select>
        <button className="primary" disabled={busy}>Search</button>
      </form>
      <div className="row filters">
        <input placeholder="Supplier" value={f.supplier} onChange={(e) => setF({ ...f, supplier: e.target.value })} />
        <label>From <input type="date" value={f.date_from} onChange={(e) => setF({ ...f, date_from: e.target.value })} /></label>
        <label>To <input type="date" value={f.date_to} onChange={(e) => setF({ ...f, date_to: e.target.value })} /></label>
        <input className="num" placeholder="Min total" value={f.min_total} onChange={(e) => setF({ ...f, min_total: e.target.value })} />
        <input className="num" placeholder="Max total" value={f.max_total} onChange={(e) => setF({ ...f, max_total: e.target.value })} />
        <select value={f.review_status} onChange={(e) => setF({ ...f, review_status: e.target.value })}><option value="">Any status</option><option value="needs_review">Needs review</option><option value="ok">OK</option><option value="approved">Approved</option></select>
      </div>
      {res?.error && <div className="notice err">{res.error}</div>}
      {res && !res.error && <InvoiceTable items={res.items} total={res.total} onOpen={onOpen} />}
    </section>
  );
}

/* ------------------------------------------------------------------ Dashboard */
function Dashboard() {
  const [s] = usePoll(() => api.get("/stats"), 3000, []);
  const [r] = usePoll(() => api.get("/reconciliation"), 5000, []);
  if (!s) return <section><p className="muted">Loading…</p></section>;
  const d = s.documents; const max = Math.max(1, ...s.issues_by_code.map((x) => x.c));
  return (
    <section>
      <h2>Overview</h2>
      <div className="cards">
        <div className="stat"><b>{d.total}</b><span>documents</span></div>
        <div className="stat"><b>{d.success_rate != null ? `${(d.success_rate * 100).toFixed(1)}%` : "—"}</b><span>processed successfully</span></div>
        <div className="stat"><b>{d.failed}</b><span>failed</span></div>
        <div className="stat"><b>{d.queued + d.processing}</b><span>in progress</span></div>
        <div className="stat"><b>{s.invoices.total}</b><span>invoices extracted</span></div>
        <div className="stat warn"><b>{s.invoices.needs_review}</b><span>need manual review</span></div>
        <div className="stat"><b>{fmtMs(d.avg_processing_ms)}</b><span>avg time / document</span></div>
      </div>
      <h3>Open validation issues</h3>
      {s.issues_by_code.length === 0 ? <p className="muted">None.</p> : s.issues_by_code.map((x) => (
        <div key={x.code + x.severity} className="hbar"><span>{x.code}</span><div><i className={x.severity} style={{ width: `${(x.c / max) * 100}%` }} /></div><b>{x.c}</b></div>))}
      <h3>PDF ↔ Excel reconciliation</h3>
      {r && <div className="cards">
        <div className="stat"><b>{r.matched.length}</b><span>records cross-verified</span></div>
        <div className="stat warn"><b>{r.mismatched.length}</b><span>cross-source mismatches</span></div>
        <div className="stat"><b>{r.documents_without_ledger_row.length}</b><span>documents w/o ledger row</span></div>
        <div className="stat"><b>{r.ledger_rows_without_document.length}</b><span>ledger rows w/o document</span></div></div>}
    </section>
  );
}

/* ------------------------------------------------------------------ Shell */
function App() {
  const [tab, setTab] = useState("upload");
  const [doc, setDoc] = useState(null);
  const [inv, setInv] = useState(null);
  const [needKey, setNeedKey] = useState(false);
  useEffect(() => { window.__onUnauthorized = () => setNeedKey(true); }, []);
  const tabs = [["upload", "Upload"], ["documents", "Documents"], ["invoices", "Invoices & Review"], ["search", "Search"], ["dashboard", "Dashboard"]];
  const openInvoice = (id) => { setDoc(null); setInv(id); };
  return (
    <div className="app">
      <header><h1>DocIntel <small>document intelligence</small></h1>
        <nav>{tabs.map(([k, t]) => <button key={k} className={tab === k ? "active" : ""} onClick={() => setTab(k)}>{t}</button>)}</nav></header>
      {needKey && <div className="notice err">The API requires a key. <input type="password" placeholder="API key" defaultValue={apiKey()} onKeyDown={(e) => { if (e.key === "Enter") { setApiKey(e.target.value); location.reload(); } }} /> (press Enter)</div>}
      <main>
        {tab === "upload" && <Upload onOpenDoc={setDoc} />}
        {tab === "documents" && <Documents onOpenDoc={setDoc} />}
        {tab === "invoices" && <Invoices onOpen={openInvoice} />}
        {tab === "search" && <Search onOpen={openInvoice} />}
        {tab === "dashboard" && <Dashboard />}
      </main>
      {doc && <DocumentDrawer id={doc} onClose={() => setDoc(null)} onOpenInvoice={openInvoice} />}
      {inv && <InvoiceDetail id={inv} onClose={() => setInv(null)} />}
    </div>
  );
}
createRoot(document.getElementById("root")).render(<App />);
