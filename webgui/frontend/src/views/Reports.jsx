import React, { useEffect, useMemo, useState } from "react";
import { api, apiUrl } from "../api.js";
import CopyButton from "../components/CopyButton.jsx";

// Reports: one reporting period — a day, a month or a year — across hosts,
// patching, scheduled events and who did what.
//
// Asked for as "there should be some kind of exportable daily monthly and
// yearly report on all hosts, patching, scheduled events etc".
//
// The scope note the controller sends with every report is rendered, not
// hidden: the activity, patching actions and scheduled runs are period-scoped,
// while the host inventory and the pending-update counts are the CURRENT state
// (the controller keeps no daily snapshot of either). A "yearly patching
// report" showing today's pending counts under last year's heading would be
// read as history and acted on as history.

const PERIODS = [
  { key: "day", label: "Day" },
  { key: "month", label: "Month" },
  { key: "year", label: "Year" },
];

// The browser's own zone, so "today" means the operator's today and not the
// container's. The controller runs UTC; without this a report opened at 20:00
// in New York would be yesterday's.
function browserTz() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; }
}

function todayParts() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return { y: d.getFullYear(), m: p(d.getMonth() + 1), d: p(d.getDate()) };
}

// The date input a period needs: a day picks a date, a month picks a month, a
// year picks a year. One field, three shapes, so there is nothing to mis-set.
function defaultAnchor(period) {
  const { y, m, d } = todayParts();
  if (period === "day") return `${y}-${m}-${d}`;
  if (period === "month") return `${y}-${m}`;
  return String(y);
}

function fmt(n) {
  return (n === null || n === undefined || n === "") ? "—" : String(n);
}

function onlineWord(v) {
  if (v === true) return "online";
  if (v === false) return "offline";
  return "unknown";   // an SSH-only host cannot be judged without an active probe
}

function Stat({ label, value, hint }) {
  return (
    <div className="card" style={{ minWidth: 0 }}>
      <div className="faint" style={{ fontSize: 12 }}>{label}</div>
      <div style={{ fontSize: 26, fontWeight: 600, lineHeight: 1.1 }}>{fmt(value)}</div>
      {hint && <div className="faint" style={{ fontSize: 11.5, marginTop: 2 }}>{hint}</div>}
    </div>
  );
}

function Table({ headers, keys, rows, empty }) {
  if (!rows || rows.length === 0) return <div className="empty">{empty}</div>;
  return (
    <div style={{ overflowX: "auto" }}>
      <table>
        <thead><tr>{headers.map((h) => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>{keys.map((k) => <td key={k}>{fmt(r[k])}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function Reports() {
  const [period, setPeriod] = useState("day");
  const [anchor, setAnchor] = useState(() => defaultAnchor("day"));
  const [data, setData] = useState(null);
  const [err, setErr] = useState("");
  // Separate from `data`: an empty report and a report still arriving must not
  // render the same words.
  const [loaded, setLoaded] = useState(false);
  const tz = useMemo(browserTz, []);

  function changePeriod(p) {
    setPeriod(p);
    setAnchor(defaultAnchor(p));
  }

  async function load() {
    setErr("");
    setLoaded(false);
    try {
      const d = await api.report(period, anchor, tz);
      setData(d);
    } catch (e) { setErr(e.message); setData(null); }
    finally { setLoaded(true); }
  }

  useEffect(() => { load(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ },
            [period, anchor]);

  const q = `period=${encodeURIComponent(period)}&date=${encodeURIComponent(anchor)}`
          + `&tz=${encodeURIComponent(tz)}`;
  const csvHref = apiUrl(`/api/reports.csv?${q}`);

  const meta = data?.meta || {};
  const hosts = data?.hosts || {};
  const patching = data?.patching || {};
  const sched = data?.schedules || {};
  const activity = data?.activity || {};

  return (
    <div className="report-root">
      <div className="spread" style={{ gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}>
        <div style={{ display: "flex", gap: 8, alignItems: "flex-end", flexWrap: "wrap" }}>
          <div>
            <div className="faint" style={{ fontSize: 12, marginBottom: 4 }}>Period</div>
            <span className="seg" role="group" aria-label="Reporting period">
              {PERIODS.map((p) => (
                <button key={p.key} type="button"
                        className={"btn sm" + (period === p.key ? "" : " ghost")}
                        aria-pressed={period === p.key}
                        onClick={() => changePeriod(p.key)}>{p.label}</button>
              ))}
            </span>
          </div>
          <div>
            <div className="faint" style={{ fontSize: 12, marginBottom: 4 }}>
              {period === "day" ? "Date" : period === "month" ? "Month" : "Year"}
            </div>
            {period === "day" && (
              <input type="date" value={anchor} onChange={(e) => setAnchor(e.target.value)} />
            )}
            {period === "month" && (
              <input type="month" value={anchor} onChange={(e) => setAnchor(e.target.value)} />
            )}
            {period === "year" && (
              <input type="number" min="2000" max="2999" step="1" value={anchor}
                     style={{ width: 110 }}
                     onChange={(e) => setAnchor(e.target.value)} />
            )}
          </div>
        </div>
        <div className="report-actions" style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <button className="btn ghost sm" onClick={load}>Refresh</button>
          {/* A download, not a fetch: the browser saves the file the BFF names. */}
          <a className="btn sm" href={csvHref} download>Download CSV</a>
          <button className="btn sm" disabled={!data}
                  onClick={() => {
                    const blob = new Blob([JSON.stringify(data, null, 2)],
                                          { type: "application/json" });
                    const u = URL.createObjectURL(blob);
                    const a = document.createElement("a");
                    a.href = u;
                    a.download = `sysible-${period}-report-${anchor}.json`;
                    document.body.appendChild(a); a.click(); a.remove();
                    setTimeout(() => URL.revokeObjectURL(u), 2000);
                  }}>Download JSON</button>
          {/* The print stylesheet below lays the page out for paper, so the
              browser's own "Save as PDF" produces the PDF. A hand-rolled PDF
              writer for a multi-page table would be a worse PDF. */}
          <button className="btn sm" disabled={!data} onClick={() => window.print()}>
            Print / Save as PDF
          </button>
        </div>
      </div>

      {err && <div className="error-box" style={{ marginTop: 12 }}>{err}</div>}

      {!loaded ? <div className="empty"><span className="spin" /> Building the report…</div> :
       !data ? <div className="empty">No report to show.</div> : (
        <>
          <div className="report-head" style={{ marginTop: 16 }}>
            <h2 style={{ margin: 0 }}>{meta.label}</h2>
            <div className="faint" style={{ fontSize: 12.5, marginTop: 2 }}>
              {meta.start} to {meta.end} ({meta.timezone})
              {meta.generated_at ? ` · generated ${meta.generated_at}` : ""}
              {meta.generated_by ? ` by ${meta.generated_by}` : ""}
              {meta.controller_version ? ` · controller ${meta.controller_version}` : ""}
            </div>
            {meta.scope_note && (
              <div className="faint" style={{ fontSize: 12, marginTop: 8, maxWidth: 820 }}>
                {meta.scope_note}
              </div>
            )}
          </div>

          <div className="section-title">Fleet (current)</div>
          <div className="report-stats">
            <Stat label="Hosts" value={hosts.total} hint={`as of ${hosts.as_of || "—"}`} />
            <Stat label="Online" value={hosts.online} />
            <Stat label="Offline" value={hosts.offline} />
            <Stat label="Not probed" value={hosts.unknown}
                  hint="SSH-only hosts need an active probe" />
          </div>
          <Table headers={["Host", "Environment", "Type", "Address", "State", "Last seen", "OS", "Agent"]}
                 keys={["host", "environment", "kind", "address", "state", "last_seen", "os", "agent_version"]}
                 rows={(hosts.rows || []).map((r) => ({ ...r, state: onlineWord(r.online) }))}
                 empty="No hosts are enrolled." />

          <div className="section-title">Patching</div>
          <div className="report-stats">
            <Stat label="Pending updates" value={patching.pending_updates}
                  hint={patching.pending_as_of ? `last scan ${patching.pending_as_of}`
                                               : "no patch scan has run yet"} />
            <Stat label="Security updates" value={patching.pending_security_updates} />
            <Stat label="Awaiting reboot" value={patching.hosts_awaiting_reboot} />
            <Stat label="Patch actions" value={patching.actions_in_period}
                  hint="in this period" />
          </div>
          <div className="faint" style={{ fontSize: 12, margin: "4px 0 10px" }}>
            Hosts patched in this period:{" "}
            {(patching.hosts_patched_in_period || []).length
              ? (patching.hosts_patched_in_period || []).join(", ")
              : "none recorded"}
            {" · "}reboots: {fmt(patching.reboots_in_period)}
          </div>
          <Table headers={["Host", "Updates", "Security", "Reboot needed", "Problem"]}
                 keys={["host", "updates", "security", "reboot_word", "error"]}
                 rows={(patching.pending_rows || []).map((r) => ({
                   ...r, reboot_word: r.reboot_required ? "yes" : "no" }))}
                 empty="No patch scan has run, so there are no pending-update counts to show." />
          <div className="section-title sub">Patching actions in this period</div>
          <Table headers={["When", "Who", "Source", "Host", "Action"]}
                 keys={["when", "who", "source", "host", "action"]}
                 rows={patching.action_rows}
                 empty="No patching was carried out in this period." />

          <div className="section-title">Scheduled events</div>
          <div className="report-stats">
            <Stat label="Schedules" value={sched.configured} />
            <Stat label="Runs" value={sched.runs_in_period} hint="in this period" />
          </div>
          <Table headers={["Schedule", "Action", "Cadence", "At", "On", "Targets",
                           "Runs", "OK", "Partial", "Error", "Last run", "Last outcome"]}
                 keys={["schedule", "action", "cadence", "at", "on_word", "targets",
                        "runs_in_period", "ok", "partial", "error", "last_run", "last_detail"]}
                 rows={(sched.rows || []).map((r) => ({
                   ...r, on_word: r.enabled ? "yes" : "no" }))}
                 empty="No schedules are configured." />
          {(sched.orphan_runs || []).length > 0 && (
            <>
              <div className="section-title sub">Runs whose schedule no longer exists</div>
              <Table headers={["When", "Run"]} keys={["when", "summary"]}
                     rows={sched.orphan_runs} empty="" />
            </>
          )}
          <div className="section-title sub">Scheduled work, host by host</div>
          <Table headers={["When", "Host", "Action"]} keys={["when", "host", "action"]}
                 rows={sched.dispatch_rows}
                 empty="No scheduled work ran in this period." />

          <div className="section-title">Activity</div>
          <div className="report-stats">
            <Stat label="Entries" value={activity.total} hint="in this period" />
            <Stat label="By people" value={activity.operator_actions} />
            <Stat label="Scheduled" value={(activity.by_source || {}).schedule || 0} />
            <Stat label="Automation" value={(activity.by_source || {}).automation || 0} />
          </div>
          <div className="faint" style={{ fontSize: 12, margin: "4px 0 10px" }}>
            {Object.entries(activity.by_actor || {}).length
              ? Object.entries(activity.by_actor).map(([who, n]) => `${who} (${n})`).join(" · ")
              : "nobody acted in this period"}
          </div>
          <Table headers={["When", "Who", "Source", "Host", "Action"]}
                 keys={["when", "who", "source", "host", "action"]}
                 rows={activity.rows}
                 empty="Nothing was recorded in this period." />

          <div className="report-foot faint" style={{ fontSize: 11.5, marginTop: 18 }}>
            <CopyButton text={() => JSON.stringify(data, null, 2)} label="Copy report JSON"
                        title="Copy the whole report as JSON" />
          </div>
        </>
      )}
    </div>
  );
}
