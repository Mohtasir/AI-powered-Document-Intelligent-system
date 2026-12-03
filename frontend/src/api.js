const KEY = "docintel_api_key";
export const apiKey = () => { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } };
export const setApiKey = (v) => { try { localStorage.setItem(KEY, v); } catch { /* private mode */ } };

async function call(method, path, body) {
  const headers = {};
  const k = apiKey();
  if (k) headers["x-api-key"] = k;
  let init = { method, headers };
  if (body instanceof FormData) init.body = body;
  else if (body !== undefined) { headers["content-type"] = "application/json"; init.body = JSON.stringify(body); }
  const r = await fetch(`/api${path}`, init);
  if (r.status === 401 && window.__onUnauthorized) window.__onUnauthorized();
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { /* not json */ }
  if (!r.ok) {
    const e = new Error(data?.error?.message || `HTTP ${r.status}`);
    e.status = r.status; e.fields = data?.error?.fields;
    throw e;
  }
  return data;
}
export const api = {
  get: (p) => call("GET", p), post: (p, b) => call("POST", p, b ?? {}), patch: (p, b) => call("PATCH", p, b), del: (p) => call("DELETE", p),
};
export const fmtMs = (ms) => (ms == null ? "—" : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`);
export const fmtMoney = (v, cur) => (v == null ? "—" : `${Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${cur ? " " + cur : ""}`);
