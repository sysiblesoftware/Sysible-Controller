import React, { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import CopyButton from "../components/CopyButton.jsx";

// Live Activity & Logs: attributed activity feed across the fleet, plus the
// controller's own log. Auto-refreshes while open.
function fmtTime(v) {
  if (v === null || v === undefined || v === "") return "—";
  let d;
  if (typeof v === "number" || /^\d+(\.\d+)?$/.test(String(v))) {
    let n = Number(v); if (n < 1e12) n *= 1000; d = new Date(n);
  } else d = new Date(v);
  return isNaN(d.getTime()) ? String(v) : d.toLocaleString();
}

// Collapse same-action-different-host entries (same user/description/command
// within 30s) into one group with a combined host list — mirrors the desktop.
const GROUP_WINDOW_S = 30;
function groupActivity(entries) {
  const groups = [];
  const openByKey = {};
  const sorted = [...entries].sort((a, b) => (a.id || 0) - (b.id || 0)); // oldest first
  for (const e of sorted) {
    const key = `${e.username}|${e.description}|${e.command}`;
    const ts = Number(e.timestamp || 0);
    const g = openByKey[key];
    if (g && Math.abs(ts - g._lastTs) <= GROUP_WINDOW_S) {
      if (e.host && !g.hosts.includes(e.host)) g.hosts.push(e.host);
      g._lastTs = ts; g.timestamp = Math.max(g.timestamp, ts); g.id = Math.max(g.id, e.id || 0);
    } else {
      const ng = { id: e.id || 0, timestamp: ts, _lastTs: ts, username: e.username,
        description: e.description, command: e.command, source: e.source,
        hosts: e.host ? [e.host] : [] };
      groups.push(ng); openByKey[key] = ng;
    }
  }
  return groups.sort((a, b) => b.id - a.id); // newest first
}

// Summarize a group's host list using the fleet inventory so a combined entry
// reads "all servers (all environments)" / "all dev servers" instead of a long
// hostname list. `inv` is /api/hosts ({label, environment}).
function summarizeHosts(hostnames, inv) {
  const sel = [...new Set((hostnames || []).filter(Boolean))];
  if (sel.length === 0) return "";
  if (sel.length === 1) return sel[0];
  if (!inv || inv.length === 0) return `${sel.length} hosts: ${sel.join(", ")}`;

  const envOf = {};                 // hostname -> environment
  const envAll = {};                // environment -> Set of all its hostnames
  for (const h of inv) {
    const env = h.environment || "Unassigned";
    envOf[h.label] = env;
    (envAll[env] ||= new Set()).add(h.label);
  }

  const known = sel.filter((h) => h in envOf);
  // Every host in the fleet → "all servers (all environments)".
  if (known.length === inv.length && known.length === sel.length) {
    return "all servers (all environments)";
  }

  const byEnv = {};                 // environment -> selected hostnames
  const unknown = [];
  for (const h of sel) (h in envOf ? (byEnv[envOf[h]] ||= []) : unknown).push(h);

  const parts = Object.keys(byEnv).map((env) =>
    byEnv[env].length === envAll[env].size
      ? `all ${env} servers`        // whole environment covered
      : byEnv[env].join(", "));     // partial — list the hosts
  if (unknown.length) parts.push(unknown.join(", "));
  return parts.join(", ");
}

// Heuristic: does this actor look like non-human automation — an API key, a
// service/bot identity — rather than a person? Lets operators hide machine
// noise (e.g. an integration polling the fleet on a schedule) from the feed
// VIEW without touching the underlying audit records, which stay intact. The
// explicit actor dropdown is the precise control; this just powers the default
// "Hide automation" toggle.
const AUTOMATION_RX = /(?:^|[\s_-])(?:api[\s_-]?key|apikey|token|bot|robot|svc|service[\s_-]?account|automation|integration|daemon|scheduler|system)(?:[\s_-]|$)/i;
export function isAutomationActor(name) {
  return AUTOMATION_RX.test(String(name || ""));
}

// What KIND of caller a row came from. The controller classifies this
// server-side ('user' | 'api' | 'automation' | 'schedule'), which is the only
// way to tell "api-key collected host posture" — a sweep that runs against every
// host on every dashboard load — from "api-key ran rm -rf", which is a key-only
// action you very much want to see. Rows written before that column existed all
// read 'api', so the old username heuristic stays as the fallback for them.
export function activityClass(row) {
  const src = row && row.source;
  if (src === "automation" || src === "user" || src === "schedule") return src;
  return isAutomationActor(row && row.username) ? "automation" : (src || "api");
}

export const SOURCE_LABEL = { user: "Person", api: "API", automation: "Automation",
                              schedule: "Schedule" };

// Each chip names the class the CONTROLLER filters on (`src`), so the narrowing
// happens in SQL before the limit. `src: ""` means no filter at all.
export const ACTIVITY_FILTERS = [
  { key: "people", src: "user", label: "People", help: "Actions an operator took." },
  { key: "schedule", src: "schedule", label: "Scheduled",
    help: "Unattended runs the controller's own scheduler started." },
  { key: "api", src: "api", label: "API", help: "Key-only calls with no operator identity." },
  { key: "automation", src: "automation", label: "Automation",
    help: "The controller's own read-only sweeps." },
  { key: "all", src: "", label: "All", help: "Everything, unfiltered." },
];
const FILTER_SRC = Object.fromEntries(ACTIVITY_FILTERS.map((f) => [f.key, f.src]));

// How many rows one request asks for. The feed's job is "what happened",
// and 200 rows of ONE class is a far longer stretch of history than 200 rows
// of everything, which the sweeps fill in hours.
const PAGE = 200;

// Merge a freshly fetched page into the rows already held, newest-first and
// de-duplicated by id. Auto-refresh must not throw away pages the operator
// paged back to, and paging back must not drop the newest rows.
export function mergeActivity(existing, incoming) {
  const byId = new Map();
  for (const r of existing || []) byId.set(r.id, r);
  for (const r of incoming || []) byId.set(r.id, r);   // the fresher copy wins
  return [...byId.values()].sort((a, b) => (b.id || 0) - (a.id || 0));
}

export default function LiveActivity({ role }) {
  // The read-only 'auditor' role may read the activity feed but NOT the
  // controller service log (which stays superuser-only and 403s for them).
  const isAuditor = role === "auditor";
  const [tab, setTab] = useState("activity");
  const [activity, setActivity] = useState([]);
  const [log, setLog] = useState("");
  const [err, setErr] = useState("");
  const [auto, setAuto] = useState(true);
  const [detail, setDetail] = useState(null);
  // Whether the FIRST fetch has come back. Without it an empty log and a
  // log still arriving render the same words -- "No activity recorded
  // yet" -- and the one that is about to fill reads as the one that never
  // will. The tab resets it, because switching tabs starts a new fetch.
  const [loaded, setLoaded] = useState(false);
  const [hostInv, setHostInv] = useState([]);  // fleet inventory for env-aware host labels
  const [q, setQ] = useState("");              // free-text filter (user / host / action)
  const [filterUser, setFilterUser] = useState("");   // "" = all users
  // Default to People: the feed's job is "who did what", and the sweeps outnumber
  // real actions by orders of magnitude on any real fleet.
  const [srcFilter, setSrcFilter] = useState("people");
  // Per-source counts over the WHOLE retained log, not over the page the browser
  // happens to hold. "People 0 · Automation 23" used to mean "none of the newest
  // 23 rows was a person" while the log held thousands of them.
  const [summary, setSummary] = useState(null);
  const [older, setOlder] = useState(false);   // a "load older" fetch is in flight
  const [exhausted, setExhausted] = useState(false);  // the last page came back short
  const timer = useRef(null);

  useEffect(() => { api.hosts().then((d) => setHostInv(d.hosts || [])).catch(() => {}); }, []);

  async function load() {
    try {
      if (tab === "activity") {
        // Ask the CONTROLLER for this class of caller. Narrowing here instead of
        // in the browser is the whole fix: a page of 200 is 200 of what was asked
        // for, not whatever survives filtering the newest 200 rows of everything.
        const d = await api.activity(PAGE, 0, FILTER_SRC[srcFilter] || "");
        const rows = d.activity || [];
        setActivity((prev) => mergeActivity(prev, rows));
        api.activitySummary().then(setSummary).catch(() => {});
      } else {
        const d = await api.controllerLog(500);
        setLog(typeof d === "string" ? d : (d.log || d.text || JSON.stringify(d)));
      }
    } catch (e) { setErr(e.message); }
    finally { setLoaded(true); }   // an error is also an answer: stop saying "loading"
  }

  // Page BACK through the log. Without this the console could only ever see the
  // newest page, which is what "I only see logs from today" was.
  async function loadOlder() {
    const oldest = activity.reduce((m, r) => (m === 0 ? r.id : Math.min(m, r.id)), 0);
    if (!oldest) return;
    setOlder(true);
    try {
      const d = await api.activity(PAGE, 0, FILTER_SRC[srcFilter] || "", oldest);
      const rows = d.activity || [];
      setActivity((prev) => mergeActivity(prev, rows));
      if (rows.length < PAGE) setExhausted(true);   // the log has no more of this class
    } catch (e) { setErr(e.message); }
    finally { setOlder(false); }
  }

  // Changing the class of caller is a NEW query, not a narrowing of what is
  // already held: drop the rows and the paging state. The fetch is the effect
  // below, which lists srcFilter among its dependencies — so the running
  // auto-refresh interval is torn down and rebuilt around the NEW filter. An
  // interval left in place would keep polling the class the operator just
  // navigated away from and merge those rows back in behind their back.
  useEffect(() => {
    setActivity([]);
    setExhausted(false);
  }, [srcFilter]);

  useEffect(() => {
    setLoaded(false);
    load();
    if (auto) { timer.current = setInterval(load, 4000); }
    return () => clearInterval(timer.current);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, auto, srcFilter]);

  // Group first, then apply the view filters. Filtering is purely presentational
  // — the audit records behind these rows are untouched (and remain in the
  // tamper-evident chain); this only changes what THIS operator is looking at.
  const grouped = groupActivity(activity);
  const actors = [...new Set(grouped.map((g) => g.username).filter(Boolean))].sort(
    (a, b) => a.localeCompare(b));
  const ql = q.trim().toLowerCase();
  const shown = grouped.filter((g) => {
    // The class of caller is filtered by the controller, so it is NOT re-applied
    // here: doing both would narrow twice and hide rows the server already
    // selected (a legacy row with no source column, say).
    if (filterUser && g.username !== filterUser) return false;
    if (ql) {
      const hay = `${g.username || ""} ${(g.hosts || []).join(" ")} ${g.description || ""}`.toLowerCase();
      if (!hay.includes(ql)) return false;
    }
    return true;
  });
  const countFor = (k) => {
    if (!summary) return null;              // unknown is not zero
    const c = summary.counts || {};
    return k === "all" ? (summary.total || 0) : (c[FILTER_SRC[k]] || 0);
  };

  return (
    <div>
      <div className="tabs" style={{ marginBottom: 14 }}>
        <button className={tab === "activity" ? "active" : ""} onClick={() => setTab("activity")}>Activity Feed</button>
        {!isAuditor && <button className={tab === "log" ? "active" : ""} onClick={() => setTab("log")}>Controller Log</button>}
        <div style={{ flex: 1 }} />
        <label className="checkrow" style={{ margin: 0 }}>
          <input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} />
          <span className="faint">Auto-refresh</span>
        </label>
        <button className="btn ghost sm" onClick={load}>Refresh</button>
        {tab === "activity" && <button className="btn ghost sm" onClick={() => setActivity([])}>Clear view</button>}
      </div>

      {err && <div className="error-box">{err}</div>}

      {tab === "activity" && (
        <div className="spread" style={{ gap: 10, marginBottom: 10, flexWrap: "wrap", alignItems: "center" }}>
          <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter user / host / action…"
                   style={{ minWidth: 200 }} />
            <select value={filterUser} onChange={(e) => setFilterUser(e.target.value)} title="Filter by user">
              <option value="">All users</option>
              {actors.map((u) => (
                <option key={u} value={u}>{u}{isAutomationActor(u) ? " (automation)" : ""}</option>
              ))}
            </select>
            {/* Who did it. The controller filters on this; the counts are of the
                whole retained log, not of the page on screen. */}
            <span className="seg" role="group" aria-label="Filter by caller">
              {ACTIVITY_FILTERS.map((f) => (
                <button key={f.key} type="button" title={f.help}
                        className={"btn sm" + (srcFilter === f.key ? "" : " ghost")}
                        aria-pressed={srcFilter === f.key}
                        onClick={() => setSrcFilter(f.key)}>
                  {f.label} <span className="faint">{countFor(f.key) ?? "…"}</span>
                </button>
              ))}
            </span>
          </div>
          <span className="faint" style={{ fontSize: 12 }}>
            {shown.length} of {grouped.length} loaded
            {summary && summary.oldest_ts ? ` · log holds ${summary.total} entries back to ${fmtTime(summary.oldest_ts)}` : ""}
          </span>
        </div>
      )}

      {tab === "activity" ? (
        !loaded ? <div className="empty"><span className="spin" /> Loading activity…</div> :
        activity.length === 0 ? (
          <div className="empty">
            No {srcFilter === "all" ? "" : (ACTIVITY_FILTERS.find((f) => f.key === srcFilter)?.label || "").toLowerCase() + " "}
            activity recorded yet.
            {srcFilter !== "all" && summary && (summary.total || 0) > 0 &&
              <> The log holds {summary.total} entries in total — pick <b>All</b> to see them.</>}
          </div>
        ) :
        shown.length === 0 ? <div className="empty">No activity matches this filter. Clear the search box or pick <b>All</b> to see all {grouped.length} loaded entries.</div> : (
          <>
          <div style={{ overflowX: "auto" }}>
          <table>
            <thead><tr><th>Time</th><th>User</th><th>Source</th><th>Host</th><th>Action</th></tr></thead>
            <tbody>
              {shown.map((a, i) => (
                <tr key={a.id ?? i} style={{ cursor: "pointer" }}
                    onClick={() => setDetail({ ...a, host: a.hosts.join(", ") })}
                    title="Click to see the exact command">
                  <td className="faint mono">{fmtTime(a.timestamp)}</td>
                  <td>{a.username || "(unknown)"}</td>
                  <td className="faint">{SOURCE_LABEL[activityClass(a)] || "API"}</td>
                  <td title={a.hosts.join(", ")}>{summarizeHosts(a.hosts, hostInv)}</td>
                  <td>{a.description || ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
          </div>
          <div style={{ display: "flex", justifyContent: "center", marginTop: 10 }}>
            {exhausted
              ? <span className="faint" style={{ fontSize: 12 }}>That is the whole retained log for this filter.</span>
              : <button className="btn ghost sm" onClick={loadOlder} disabled={older}>
                  {older ? <><span className="spin" /> Loading…</> : "Load older entries"}
                </button>}
          </div>
          </>
        )
      ) : (
        <>
          <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 4 }}>
            <CopyButton text={() => log || ""} label="Copy log" title="Copy the whole activity log" />
          </div>
          <pre className="card mono" style={{ whiteSpace: "pre-wrap", maxHeight: "70vh", overflowY: "auto", fontSize: 12.5 }}>
            {!loaded ? "Loading\u2026" : (log || "(empty)")}
          </pre>
        </>
      )}

      {detail && (
        <div className="modal-bg" onMouseDown={(e) => { if (e.target === e.currentTarget) setDetail(null); }}>
          <div className="modal" style={{ maxWidth: 640 }}>
            <h3 style={{ textAlign: "left" }}>{detail.description || detail.action || "Activity"}</h3>
            <div className="muted" style={{ fontSize: 13, marginBottom: 10 }}>
              {fmtTime(detail.timestamp ?? detail.time ?? detail.created_at)}
              {" · "}{detail.username || detail.admin || "(unknown)"}
              {detail.host ? ` · ${detail.host}` : ""}
            </div>
            <div className="section-title" style={{ marginTop: 0 }}>Exact command</div>
            {detail.command
              ? <pre className="cmd-preview" style={{ whiteSpace: "pre-wrap", maxHeight: "40vh", overflowY: "auto" }}>{detail.command}</pre>
              : <div className="faint">No command recorded for this entry.</div>}
            <div className="spread" style={{ marginTop: 16 }}>
              <CopyButton text={() => detail.command || ""} label="Copy command"
                          title="Copy the command this entry ran" />
              <button className="btn sm" onClick={() => setDetail(null)}>Close</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
