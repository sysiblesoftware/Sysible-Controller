import React, { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";

// Which posture metrics a scope is judged on. One component for all three
// scopes -- the fleet default and per-environment overrides in Settings, and a
// single host's overrides on its own page -- because they are the same list
// asking the same question, and two copies of it would drift the way the
// catalogue nearly did.
//
// THREE STATES PER METRIC, NOT TWO, and a plain checkbox cannot express the
// third. "On here", "off here", and "whatever the wider scope says" are
// different answers: clearing a host override has to hand the decision back to
// the environment, not quietly re-enable the metric. So each row is a small
// segmented control, and the provenance of the current answer is printed
// beside it -- "off here" and "off everywhere" need different actions, and an
// operator looking at one host cannot otherwise tell them apart.

const WHERE = {
  default: "on by default",
  fleet: "from the fleet",
  env: "from the environment",
  host: "set on this host",
};

export default function PostureMetrics({ scope, target, env = "", canWrite = true,
                                         onChanged }) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");
  const [q, setQ] = useState("");

  const load = useCallback(async () => {
    setErr("");
    try {
      // The effective view is asked for from the POINT OF VIEW of this scope:
      // a host sees its environment's settings underneath it, the fleet sees
      // only its own. Asking for the host's view while editing the fleet would
      // show one box's overrides as if they were everybody's.
      const d = await api.posturePolicy(scope === "host" ? target : "",
                                        scope === "host" ? env : (scope === "env" ? target : ""));
      setData(d);
    } catch (e) { setErr(e.message); }
  }, [scope, target, env]);

  useEffect(() => { load(); }, [load]);

  async function set(key, on) {
    if (!canWrite) return;
    setBusy(key); setErr("");
    try {
      await api.setPostureMetric({ scope, target: scope === "fleet" ? "" : target, key, on });
      await load();
      if (onChanged) onChanged();
    } catch (e) { setErr(e.message); }
    finally { setBusy(""); }
  }

  if (err && !data) return <div className="error-box" role="alert">{err}</div>;
  if (!data) return <div className="empty"><span className="spin" /></div>;
  // An answer without a catalogue is an answer this component cannot draw. Say
  // so rather than throwing on `.map` -- this panel sits inside Settings, and a
  // crash here takes the whole page down with it.
  if (!Array.isArray(data.catalogue)) {
    return <div className="error-box" role="alert">
      The Controller did not return a metric list, so there is nothing to show here.
    </div>;
  }

  const stored = (scope === "fleet" ? data.stored.fleet
                                    : (data.stored[scope] || {})[target]) || {};
  const needle = q.trim().toLowerCase();
  const sections = data.catalogue
    .map((s) => ({
      ...s,
      metrics: s.metrics.filter((m) => !needle
        || m.label.toLowerCase().includes(needle)
        || m.key.toLowerCase().includes(needle)
        || s.section.toLowerCase().includes(needle)),
    }))
    .filter((s) => s.metrics.length);

  const offHere = Object.values(stored).filter((v) => v === false).length;

  return (
    <div>
      <div className="row" style={{ gap: 8, alignItems: "center", marginBottom: 10 }}>
        <input type="search" value={q} onChange={(e) => setQ(e.target.value)}
               placeholder="Filter metrics…" style={{ flex: 1, maxWidth: 320 }} />
        <span className="faint" style={{ fontSize: 12.5 }}>
          {offHere ? `${offHere} switched off here` : "nothing switched off here"}
        </span>
        {scope !== "fleet" && Object.keys(stored).length > 0 && canWrite && (
          <button className="btn ghost sm" onClick={async () => {
            setBusy("*");
            try { await api.clearPosturePolicy(scope, target); await load();
                  if (onChanged) onChanged(); }
            catch (e) { setErr(e.message); }
            finally { setBusy(""); }
          }}>Inherit everything</button>
        )}
      </div>
      {err && <div className="error-box" role="alert" style={{ marginBottom: 8 }}>{err}</div>}
      {!canWrite && (
        <div className="note" style={{ marginBottom: 8, fontSize: 12.5 }}>
          You can see what is being watched. Changing it needs an operator role.
        </div>
      )}
      {sections.map((s) => (
        <div key={s.section} style={{ marginBottom: 14 }}>
          <div className="faint" style={{ fontSize: 12, textTransform: "uppercase",
                                          letterSpacing: ".04em", marginBottom: 4 }}>
            {s.section}
          </div>
          {s.metrics.map((m) => {
            const eff = data.effective[m.key] || { on: true, from: "default" };
            const here = Object.prototype.hasOwnProperty.call(stored, m.key)
              ? (stored[m.key] ? "on" : "off") : "inherit";
            return (
              <div key={m.key} className="row"
                   style={{ gap: 8, alignItems: "center", padding: "3px 0" }}>
                <span style={{ flex: 1, opacity: eff.on ? 1 : 0.6 }}>
                  {m.label}
                  <span className="faint mono" style={{ fontSize: 11, marginLeft: 8 }}>{m.key}</span>
                </span>
                <span className="faint" style={{ fontSize: 11.5, minWidth: 130, textAlign: "right" }}>
                  {eff.on ? "watched" : "not watched"} · {WHERE[eff.from] || eff.from}
                </span>
                <span className="metric-seg"
                      style={{ opacity: busy === m.key || busy === "*" ? 0.5 : 1 }}>
                  {scope !== "fleet" && (
                    <button type="button" disabled={!canWrite}
                            className={"btn sm" + (here === "inherit" ? " on" : " ghost")}
                            aria-pressed={here === "inherit"}
                            title="Use whatever the wider scope says"
                            onClick={() => set(m.key, null)}>Inherit</button>
                  )}
                  <button type="button" disabled={!canWrite}
                          className={"btn sm" + (here === "on" ? " on" : " ghost")}
                          aria-pressed={here === "on"}
                          onClick={() => set(m.key, true)}>On</button>
                  <button type="button" disabled={!canWrite}
                          className={"btn sm" + (here === "off" ? " on" : " ghost")}
                          aria-pressed={here === "off"}
                          onClick={() => set(m.key, false)}>Off</button>
                </span>
              </div>
            );
          })}
        </div>
      ))}
      {!sections.length && <div className="empty">Nothing matches “{q}”.</div>}
    </div>
  );
}
