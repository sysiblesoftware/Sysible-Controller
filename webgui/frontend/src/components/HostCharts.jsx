import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api.js";

// CPU / memory / load / disk over time, for one host, on that host's own page.
//
// Asked for as "I used to be able to see cpu, memory and other charts on each
// host in controller. Where do I see that now?" — the answer, for three months,
// was nowhere. The readings themselves never stopped arriving: the agent has
// always attached them to its metrics heartbeat, and the controller has always
// kept exactly one of them per host (host_health), overwritten on the next one.
// The posture rows beside these charts are that single reading. They can say
// "Memory usage: 64%" and can never say whether it was 20% an hour ago.
//
// FOUR CHARTS, NOT ONE WITH FOUR LINES. A percentage and a load average do not
// share a y-axis, and putting them on one with two scales is the single most
// misleading thing a chart of this kind can do — it lets any pair of series be
// made to look correlated by choosing the scales. Four small plots, one series
// each, one shared crosshair to read them against each other.
//
// No chart library: the console ships dependency-free (see the Visualizer port,
// which moved its correlation server-side for the same reason). This is plain
// SVG in a viewBox, which scales to its column without a resize observer.

// The series hue. --ramp2 is defined in BOTH themes and tuned per theme for
// contrast against each ground; it is not a status colour, which matters because
// --amber and --red below MEAN something on these charts and must not also be
// decoration. Validated against both chart surfaces (#131923 dark, #ffffff
// light): lightness band, chroma floor and >= 3:1 contrast all pass.
const LINE = "var(--ramp2)";

// The percentage thresholds the rest of the host page already grades at
// (HostDetail's pctStatus: 90 bad, 75 warn). Drawn as reference lines on the
// percentage charts so a chart and the row above it cannot disagree about when
// a number became a problem.
const WARN_AT = 75;
const BAD_AT = 90;

const SERIES = [
  // `grade` draws the 75/90 reference lines. CPU deliberately has none: the
  // console does not grade CPU percentage anywhere, and inventing a threshold
  // here would be this component asserting a policy nothing else holds.
  { key: "cpu", title: "CPU", unit: "%", pct: true, grade: false,
    blurb: "Share of all cores busy, averaged over the sample." },
  { key: "mem", title: "Memory used", unit: "%", pct: true, grade: true,
    blurb: "Of total RAM, excluding reclaimable cache (MemAvailable)." },
  { key: "load1", title: "Load (1m)", unit: "", pct: false, grade: false,
    blurb: "Runnable + uninterruptible tasks. Compare against the core count." },
  { key: "disk", title: "Disk used (worst mount)", unit: "%", pct: true, grade: true,
    blurb: "The fullest real filesystem on the host." },
];

const WINDOWS = [
  { label: "1h", s: 3600 },
  { label: "6h", s: 6 * 3600 },
  { label: "24h", s: 24 * 3600 },
  { label: "7d", s: 7 * 24 * 3600 },
];

// Plot geometry, in real pixels. The chart is drawn at the width its column
// actually has rather than in a scaled viewBox: a viewBox derives its height
// from its width, so the same markup that looked right in one column became a
// 50px letterbox when the grid gave it four, with the axis labels shrunk with
// it. Height is fixed here and width is measured, so every column reads the same
// and a 2px stroke is 2px wherever it lands.
const H = 150;
const PAD = { l: 34, r: 8, t: 10, b: 20 };
const PH = H - PAD.t - PAD.b;
const MIN_W = 180;

// The element's current width, tracked across layout changes (the window, the
// rail folding, the Values table opening under it). Falls back to a resize
// listener where ResizeObserver is missing, so an older browser gets a chart
// that is merely slower to re-fit rather than one that never draws.
function useWidth(ref) {
  const [w, setW] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const measure = () => setW(Math.round(el.getBoundingClientRect().width));
    measure();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", measure);
      return () => window.removeEventListener("resize", measure);
    }
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref]);
  return w;
}

function fmtClock(ts, spanS) {
  const d = new Date(ts * 1000);
  if (!isFinite(d.getTime())) return "";
  const hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  // Over a day, the time alone is ambiguous — "04:15" could be any of seven
  // nights, which is exactly the question a 7-day window is open to answer.
  return spanS > 36 * 3600
    ? `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${hm}`
    : hm;
}

function fmtDuration(s) {
  if (!isFinite(s) || s <= 0) return "";
  if (s < 3600) return `${Math.round(s / 60)} minutes`;
  if (s < 86400) return `${Math.round(s / 3600)} hours`;
  const d = s / 86400;
  return `${Number.isInteger(d) ? d : d.toFixed(1)} days`;
}

// A round-ish axis maximum at or above `v`, so the load chart's top tick is 2 or
// 5 or 10 rather than 7.3184.
function niceMax(v) {
  if (!isFinite(v) || v <= 0) return 1;
  const mag = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / mag;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * mag;
}

function fmtValue(v, s) {
  if (v == null || !isFinite(v)) return "—";
  if (s.pct) return `${Math.round(v)}%`;
  return v >= 10 ? v.toFixed(1) : v.toFixed(2);
}

// Split a series into drawable runs. Two things break a line, and a line that
// ignores either tells a lie about a host that was not there:
//   * a null reading  — the agent reported, that metric was not measurable
//   * a time gap      — the agent did not report at all (host down, network out)
// Without the second, three hours offline is drawn as a confident straight line
// between the readings either side of it.
function runs(samples, key, gapS) {
  const out = [];
  let cur = [];
  let prevTs = null;
  for (const s of samples) {
    const v = s[key];
    const broken = v == null || !isFinite(v) ||
      (prevTs != null && gapS > 0 && (s.ts - prevTs) > gapS);
    if (broken && cur.length) { out.push(cur); cur = []; }
    if (v != null && isFinite(v)) { cur.push(s); prevTs = s.ts; }
    else { prevTs = null; }
  }
  if (cur.length) out.push(cur);
  return out;
}

function Chart({ s, samples, t0, t1, gapS, hover, onHover, cores }) {
  const boxRef = useRef(null);
  const svgRef = useRef(null);
  const W = Math.max(useWidth(boxRef), MIN_W);
  const PW = W - PAD.l - PAD.r;
  const span = Math.max(t1 - t0, 1);
  const vals = samples.map((r) => r[s.key]).filter((v) => v != null && isFinite(v));
  const hasData = vals.length > 0;
  // reduce, not Math.max(...vals): spreading a long window's worth of readings
  // into a call's arguments is how that idiom overflows the stack.
  const peak = vals.reduce((a, b) => (b > a ? b : a), 0);

  // A percentage is drawn against its own full range, always. Auto-fitting a
  // percentage to its own spread turns a host idling between 2% and 4% into a
  // dramatic sawtooth, and that reading of the chart is wrong. Load has no
  // ceiling to fit to, so it fits the data — floored at the core count, because
  // "is this host oversubscribed" is read off load against cores.
  const yMax = s.pct ? 100 : niceMax(Math.max(peak, cores || 1, 1));
  const x = (ts) => PAD.l + ((ts - t0) / span) * PW;
  const y = (v) => PAD.t + PH - (Math.max(0, Math.min(v, yMax)) / yMax) * PH;

  const paths = useMemo(
    () => runs(samples, s.key, gapS).map((run) => ({
      // A lone reading has no line to draw; it gets a dot so a single sample is
      // not an empty chart.
      d: run.map((r, i) => `${i ? "L" : "M"}${x(r.ts).toFixed(1)} ${y(r[s.key]).toFixed(1)}`).join(" "),
      single: run.length === 1 ? run[0] : null,
    })),
    [samples, s.key, gapS, t0, t1, yMax, W],   // eslint-disable-line react-hooks/exhaustive-deps
  );

  const ticks = s.pct ? [0, 50, 100] : [0, yMax / 2, yMax];
  const hoverPt = hover && hover.sample ? hover.sample : null;
  const hv = hoverPt ? hoverPt[s.key] : null;

  const onMove = (e) => {
    const el = svgRef.current;
    if (!el || !samples.length) return;
    const r = el.getBoundingClientRect();
    if (!r.width) return;
    // The SVG is drawn 1:1 in pixels, so the cursor's offset into it IS the plot
    // coordinate — nothing to scale, and nothing to get wrong when the column
    // resizes under the pointer.
    const ts = t0 + ((e.clientX - r.left - PAD.l) / PW) * span;
    let best = null, bestD = Infinity;
    for (const sm of samples) {
      const d = Math.abs(sm.ts - ts);
      if (d < bestD) { bestD = d; best = sm; }
    }
    if (best) onHover({ sample: best });
  };

  return (
    <div className="card" style={{ padding: "10px 12px", minWidth: 0 }}>
      <div className="spread" style={{ alignItems: "baseline", gap: 8, marginBottom: 2 }}>
        <span className="section-title" style={{ margin: 0 }} title={s.blurb}>{s.title}</span>
        {/* The hovered reading, as text. The crosshair says WHERE on every
            chart at once; this says WHAT, on each, without a tooltip that can
            only ever be over one of them. */}
        <span style={{ fontSize: 12.5, fontVariantNumeric: "tabular-nums",
                       color: hv != null ? "var(--text)" : "var(--text-faint)" }}>
          {hv != null ? fmtValue(hv, s)
                      : hasData ? `last ${fmtValue(vals[vals.length - 1], s)}` : "no readings"}
        </span>
      </div>
      {/* The measured box is INSIDE the card, so the width it reports is the
          width the plot may use — measuring the card itself would hand the SVG
          its padding too and push the right-hand edge out of view. */}
      <div ref={boxRef} style={{ minWidth: 0 }}>
      {!hasData ? (
        <div className="faint" style={{ fontSize: 12, padding: "18px 0 20px" }}>
          This host has not reported {s.title.toLowerCase()} in this window.
        </div>
      ) : (
        <svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img"
             aria-label={`${s.title} over the last ${fmtDuration(span)}`}
             style={{ display: "block", touchAction: "none" }}
             onMouseMove={onMove} onMouseLeave={() => onHover(null)}>
          {/* Grid and axis, recessive: they orient the eye and must not compete
              with the data for it. */}
          {ticks.map((t) => (
            <g key={t}>
              <line x1={PAD.l} x2={W - PAD.r} y1={y(t)} y2={y(t)}
                    stroke="var(--border)" strokeWidth="1" />
              <text x={PAD.l - 5} y={y(t) + 3.5} textAnchor="end"
                    fill="var(--text-faint)" fontSize="9.5">
                {s.pct ? t : (t >= 10 ? Math.round(t) : Number(t.toFixed(1)))}
              </text>
            </g>
          ))}
          {/* Thresholds, where the console grades this reading. Dashed so they
              read as a rule and not as a second series. */}
          {s.grade && [[WARN_AT, "var(--amber)"], [BAD_AT, "var(--red)"]].map(([t, c]) => (
            <line key={t} x1={PAD.l} x2={W - PAD.r} y1={y(t)} y2={y(t)}
                  stroke={c} strokeWidth="1" strokeDasharray="3 3" opacity="0.55" />
          ))}
          {paths.map((p, i) => (
            p.single
              ? <circle key={i} cx={x(p.single.ts)} cy={y(p.single[s.key])} r="2.5" fill={LINE} />
              : <path key={i} d={p.d} fill="none" stroke={LINE} strokeWidth="2"
                      strokeLinejoin="round" strokeLinecap="round" />
          ))}
          {hoverPt && (
            <g pointerEvents="none">
              <line x1={x(hoverPt.ts)} x2={x(hoverPt.ts)} y1={PAD.t} y2={PAD.t + PH}
                    stroke="var(--text-faint)" strokeWidth="1" />
              {hv != null && isFinite(hv) && (
                // A 2px ring in the surface colour so the marker reads as a
                // marker where it sits on top of the line.
                <circle cx={x(hoverPt.ts)} cy={y(hv)} r="3.5" fill={LINE}
                        stroke="var(--panel)" strokeWidth="2" />
              )}
            </g>
          )}
        </svg>
      )}
      </div>
    </div>
  );
}

export default function HostCharts({ hostId, label, cores }) {
  const [windowS, setWindowS] = useState(6 * 3600);
  const [data, setData] = useState(null);
  // "Nothing yet" and "not asked yet" are different facts about a host and must
  // not render as the same sentence (see LiveActivity, which shipped that bug).
  // `loaded` is set in a finally, so a FAILED fetch is also an answer and the
  // panel never spins for ever on the one case the operator most needs told.
  const [loaded, setLoaded] = useState(false);
  const [err, setErr] = useState("");
  const [hover, setHover] = useState(null);
  const [table, setTable] = useState(false);

  const load = useCallback(() => {
    if (!hostId) return;
    setLoaded(false);
    setErr("");
    api.hostMetrics(hostId, windowS)
      .then((d) => setData(d || {}))
      .catch((e) => { setData(null); setErr(e.message || String(e)); })
      .finally(() => setLoaded(true));
  }, [hostId, windowS]);

  useEffect(() => { load(); }, [load]);
  // The newest sample is at most one metrics interval old, so a slow refresh is
  // enough to keep the right-hand edge honest without re-reading a week of rows
  // every few seconds.
  useEffect(() => {
    const t = setInterval(load, 60000);
    return () => clearInterval(t);
  }, [load]);

  const samples = (data && data.samples) || [];
  const now = (data && data.now) || Date.now() / 1000;
  const t0 = now - windowS;

  // Break a line where the agent stopped reporting. The expected spacing changes
  // across the window (full resolution recently, buckets further back), so it is
  // taken from the data rather than assumed: four times the typical gap, and
  // never so small that ordinary jitter shows as an outage.
  const gapS = useMemo(() => {
    const d = [];
    for (let i = 1; i < samples.length; i++) d.push(samples[i].ts - samples[i - 1].ts);
    if (!d.length) return 0;
    d.sort((a, b) => a - b);
    return Math.max(4 * d[Math.floor(d.length / 2)], 150);
  }, [samples]);

  const shell = (body) => (
    <div className="card" style={{ padding: "12px 14px", marginBottom: 12 }}>
      <div className="section-title" style={{ marginBottom: 6 }}>Performance</div>
      {body}
    </div>
  );

  if (!loaded && !data) {
    return shell(
      <div className="faint" style={{ fontSize: 12.5, display: "flex", gap: 8, alignItems: "center" }}>
        <span className="spin" /> Reading {label || "this host"}&rsquo;s recorded history&hellip;
      </div>);
  }
  if (err) {
    // Not "no history". The series could not be read, which says nothing at all
    // about what this host has been doing.
    return shell(
      <div className="faint" style={{ fontSize: 12.5 }}>
        The recorded history could not be read, so this says nothing about the host. {err}
        <div style={{ marginTop: 8 }}>
          <button className="btn ghost sm" onClick={load}>Try again</button>
        </div>
      </div>);
  }
  if (data && data.agent === false) {
    // A different problem with a different fix: there is nothing to show and
    // nothing to wait for, because nothing on this host reports.
    return shell(
      <div className="faint" style={{ fontSize: 12.5 }}>
        No charts for this host: it is reached over SSH and runs no agent, so nothing
        heartbeats readings in to record. Enrol the Sysible agent on it to get CPU,
        memory, load and disk over time; its posture readings below are gathered live
        on demand either way.
      </div>);
  }
  if (!samples.length) {
    return shell(
      <div className="faint" style={{ fontSize: 12.5 }}>
        Nothing recorded for {label || "this host"} in the last {fmtDuration(windowS)} yet.
        The agent reports these roughly once a minute, so a host enrolled moments ago
        has nothing to draw — and one that has been offline has a gap here rather than
        a flat line.
        <div style={{ marginTop: 8, display: "flex", gap: 6 }}>
          {WINDOWS.filter((w) => w.s > windowS).map((w) => (
            <button key={w.s} className="btn ghost sm" onClick={() => setWindowS(w.s)}>
              Look back {w.label}
            </button>
          ))}
          <button className="btn ghost sm" onClick={load}>Refresh</button>
        </div>
      </div>);
  }

  const retention = (data && data.retention_s) || 0;
  const fine = (data && data.fine_s) || 0;
  const bucket = (data && data.bucket_s) || 0;
  // Say so when the chart is drawing averages. Older samples are averaged into
  // buckets to keep the table bounded, which flattens a short spike — a chart
  // that quietly does that is a chart that lies about a two-minute saturation.
  const averaged = fine > 0 && bucket > 0 && windowS > fine;

  // Every Nth row, so the table is a readable alternative to the plot rather
  // than a week of minutes. Identity in these charts is never colour alone —
  // each has its own title and axis — and this is the readable-values path for
  // anyone who cannot use a hover.
  const step = Math.max(1, Math.ceil(samples.length / 60));
  const tableRows = samples.filter((_, i) => i % step === 0 || i === samples.length - 1);

  return (
    <div className="card" style={{ padding: "12px 14px", marginBottom: 12 }}>
      <div className="spread" style={{ alignItems: "center", gap: 10, marginBottom: 8, flexWrap: "wrap" }}>
        <span className="section-title" style={{ margin: 0 }}>Performance</span>
        {/* Filters in ONE row above the charts, not per chart: they change what
            all four are showing. */}
        <div className="row" style={{ gap: 6, alignItems: "center", flexWrap: "wrap" }}>
          {WINDOWS.filter((w) => !retention || w.s <= retention).map((w) => (
            <button key={w.s} className={"btn sm" + (w.s === windowS ? "" : " ghost")}
                    aria-pressed={w.s === windowS}
                    onClick={() => { setWindowS(w.s); setHover(null); }}>
              {w.label}
            </button>
          ))}
          <button className="btn ghost sm" aria-pressed={table}
                  onClick={() => setTable((v) => !v)}
                  title="The same readings as a table of values">
            {table ? "Hide values" : "Values"}
          </button>
          <button className="btn ghost sm" onClick={load} disabled={!loaded}>
            {loaded ? "Refresh" : <span className="spin" />}
          </button>
        </div>
      </div>

      <p className="faint" style={{ fontSize: 12, marginTop: 0, marginBottom: 10 }}>
        From what the agent reports on its heartbeat — no probe is sent to the host to
        draw these. Hover any chart to read all four at the same moment.
        {averaged && ` Readings older than ${fmtDuration(fine)} are averaged into
          ${fmtDuration(bucket)} buckets, so a brief spike back there reads lower than
          it was; the recent end is every reading as reported.`}
        {retention > 0 && ` History is kept for ${fmtDuration(retention)}.`}
      </p>

      {/* min() so a phone gets one full-width column instead of a 460px one it
          has to scroll sideways to see. */}
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 460px), 1fr))",
                    gap: 10, alignItems: "start" }}>
        {SERIES.map((s) => (
          <Chart key={s.key} s={s} samples={samples} t0={t0} t1={now} gapS={gapS}
                 hover={hover} onHover={setHover} cores={cores} />
        ))}
      </div>

      <div className="faint" style={{ fontSize: 11.5, marginTop: 6,
                                      display: "flex", justifyContent: "space-between", gap: 10 }}>
        <span>{fmtClock(t0, windowS)}</span>
        <span style={{ fontVariantNumeric: "tabular-nums" }}>
          {hover && hover.sample
            ? fmtClock(hover.sample.ts, windowS)
            : `${samples.length} readings`}
        </span>
        <span>{fmtClock(now, windowS)}</span>
      </div>

      {table && (
        <div style={{ marginTop: 10, maxHeight: 320, overflow: "auto" }}>
          <table className="compact">
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>Time</th>
                {SERIES.map((s) => (
                  <th key={s.key} style={{ textAlign: "right" }}>
                    {s.title}{s.unit ? ` (${s.unit})` : ""}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {tableRows.map((r) => (
                <tr key={r.ts}>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtClock(r.ts, windowS)}</td>
                  {SERIES.map((s) => (
                    <td key={s.key} style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>
                      {fmtValue(r[s.key], s)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          {step > 1 && (
            <div className="faint" style={{ fontSize: 11.5, marginTop: 4 }}>
              Every {step}
              {step === 2 ? "nd" : step === 3 ? "rd" : "th"} reading of {samples.length},
              so the table stays readable. The charts above draw all of them.
            </div>
          )}
        </div>
      )}
    </div>
  );
}
