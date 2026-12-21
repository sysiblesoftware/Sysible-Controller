import React, { useCallback, useEffect, useRef, useState } from "react";
import { api, noteRawStatus } from "../api.js";
import CopyButton from "../components/CopyButton.jsx";
import PostureMetrics from "../components/PostureMetrics.jsx";

// Sysible Controller Settings: administrators, password policy, controller
// address/port, license, and the admin audit log.
export default function Settings({ initialTab, sso }) {
  // Under SLOP single sign-on there is ONE account store, and it is SLOP's.
  // Administrators and My Account are therefore not shown here: offering them
  // would be a second set of accounts that SLOP Administration does not manage
  // and that signing out of SLOP would not end. Everything else stays, and is
  // ALSO reachable without leaving SLOP (Administration → Apps hosts it).
  const TABS = [
    ...(sso ? [] : [["admins", "Administrators"], ["me", "My Account"]]),
    // NOT behind the sso check. Administrators and My Account are hidden under
    // SLOP SSO because there is one account store and it is SLOP's. A service
    // account is not a person's login -- it is a machine credential for THIS
    // Controller's API, which SLOP does not manage and cannot revoke. Hiding it
    // under SSO would leave the one thing SSO does not cover unreachable.
    ["service", "Service Accounts"],
    ["policy", "Password Policy"], ["posture", "Posture Metrics"],
    ["controller", "Controller"],
    ["enrollacl", "Enrollment Access"], ["tls", "TLS / Certificates"],
    ["license", "License"], ["audit", "Audit Log"],
    // Where the audit trail GOES. Beside the audit log it offloads, and
    // superuser-only on both sides — the BFF route carries
    // require_superuser_session and the controller route require_superuser.
    ["offload", "Log Offload"],
  ];
  const valid = new Set(TABS.map(([k]) => k));
  const first = TABS[0][0];
  const [tab, setTab] = useState(valid.has(initialTab) ? initialTab : first);
  // A deep link to a tab this mode doesn't have (e.g. ?tab=admins under SSO)
  // must land somewhere real rather than rendering nothing.
  useEffect(() => { if (!valid.has(tab)) setTab(first); }, [sso]); // eslint-disable-line
  return (
    <div>
      <div className="tabs" style={{ marginBottom: 16 }}>
        {TABS.map(([k, l]) => (
          <button key={k} className={tab === k ? "active" : ""} onClick={() => setTab(k)}>{l}</button>
        ))}
      </div>
      {sso && (
        <div className="faint" style={{ marginBottom: 12, fontSize: 12.5 }}>
          Accounts and password resets are managed for every Sysible app at once in
          Sysible Linux Operations Platform → Administration → Accounts.
        </div>
      )}
      {tab === "admins" && <Admins />}
      {tab === "me" && <MyAccount />}
      {tab === "service" && <ServiceAccounts />}
      {tab === "policy" && <PasswordPolicy />}
      {tab === "posture" && <PostureScope />}
      {tab === "controller" && (
        <>
          <div className="settings-cols">
            <SoftwareUpdate />
            <ControllerCfg />
          </div>
          <DangerZone />
        </>
      )}
      {tab === "enrollacl" && <EnrollAllowlist />}
      {tab === "tls" && <Tls />}
      {tab === "license" && <License />}
      {tab === "audit" && <Audit />}
      {tab === "offload" && <LogOffload />}
    </div>
  );
}

function useErr() { const [err, setErr] = useState(""); return [err, setErr]; }

// Which posture metrics the fleet is judged on, and the per-environment
// exceptions. The per-HOST exceptions live on the host's own page, because
// that is where somebody is standing when they decide one box is different --
// the same list component serves all three.
function PostureScope() {
  const [scope, setScope] = useState("fleet");
  const [envs, setEnvs] = useState([]);
  const [env, setEnv] = useState("");
  const [rows, setRows] = useState([]);
  const reload = useCallback(() => {
    api.posturePolicy().then((d) => setRows(d.summary || [])).catch(() => {});
  }, []);
  useEffect(() => {
    api.environments().then((e) => setEnvs(e || [])).catch(() => {});
    reload();
  }, [reload]);
  useEffect(() => { if (scope === "env" && !env && envs.length) setEnv(envs[0]); },
            [scope, env, envs]);

  return (
    <div className="card" style={{ maxWidth: 860 }}>
      <p className="faint" style={{ marginTop: 0 }}>
        A metric switched off is not shown on a host&rsquo;s posture page and cannot
        make that host critical. This is not the same as suppressing a finding,
        which keeps watching the metric and only accepts the result &mdash; use
        Suppress on the row for that. The fleet setting applies everywhere;
        an environment or a single host can override it.
      </p>
      <div className="row" style={{ gap: 8, alignItems: "center", marginBottom: 12 }}>
        <span className="metric-seg">
          <button type="button" className={"btn sm" + (scope === "fleet" ? "" : " ghost")}
                  aria-pressed={scope === "fleet"}
                  onClick={() => setScope("fleet")}>Whole fleet</button>
          <button type="button" className={"btn sm" + (scope === "env" ? "" : " ghost")}
                  aria-pressed={scope === "env"}
                  onClick={() => setScope("env")} disabled={!envs.length}>
            One environment
          </button>
        </span>
        {scope === "env" && (
          <select value={env} onChange={(e) => setEnv(e.target.value)}>
            {envs.map((e) => <option key={e} value={e}>{e}</option>)}
          </select>
        )}
      </div>
      {scope === "env" && !envs.length ? (
        <div className="empty">No environments yet.</div>
      ) : (
        <PostureMetrics scope={scope} target={scope === "fleet" ? "" : env}
                        onChanged={reload} />
      )}
      {rows.length > 0 && (
        <div style={{ marginTop: 16 }}>
          <div className="section-title" style={{ marginBottom: 4 }}>Where overrides exist</div>
          {rows.map((r) => (
            <div key={r.scope + ":" + r.target} className="faint" style={{ fontSize: 12.5 }}>
              {r.scope === "fleet" ? "Whole fleet" : `${r.scope === "env" ? "Environment" : "Host"} ${r.target}`}
              {" \u2014 "}{r.off.length} off
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// Small labeled read-out row, so panels can show structured fields instead of a
// raw JSON.stringify blob. Defensive: renders whatever value it's handed.
function InfoRow({ label, value }) {
  return (
    <div className="row" style={{ justifyContent: "space-between", gap: 12, padding: "3px 0",
                                  borderTop: "1px solid var(--border)" }}>
      <span className="faint">{label}</span>
      <span className="mono" style={{ textAlign: "right", wordBreak: "break-word", minWidth: 0 }}>{value}</span>
    </div>
  );
}
function fmtDate(v) {
  if (v === null || v === undefined || v === "") return "—";
  // A BARE NUMBER FROM THIS API IS EPOCH SECONDS. The controller stores times as
  // time.time(), and new Date(n) reads a number as MILLISECONDS -- so every such
  // timestamp rendered as a date in January 1970. The Audit Log tab has been
  // showing 1/21/1970 for its whole life because of this; it was found while
  // rendering the service-account list, which shares this helper.
  //
  // 1e11 is the cut: as milliseconds that is 1973, and no real timestamp in
  // milliseconds is below it, so anything smaller is seconds. ISO strings are
  // left alone and go straight to Date, which is what the TLS fields pass.
  const n = typeof v === "number" ? v
    : (typeof v === "string" && /^\d+(\.\d+)?$/.test(v) ? Number(v) : null);
  const d = new Date(n !== null && n < 1e11 ? n * 1000 : v);
  return isNaN(d.getTime()) ? String(v) : d.toLocaleString();
}
// Pull CN=… out of an RFC4514 subject/issuer string for a friendlier field.
function cnOf(dn) {
  const m = /CN=([^,]+)/.exec(dn || "");
  return m ? m[1].trim() : (dn || "—");
}

// Strong random password: crypto RNG over an unambiguous charset (no 0/O/1/l/I).
// Generate a password that ALWAYS satisfies the admin policy: one guaranteed
// char from each required class, padded to at least the policy's minlen, then
// shuffled — mirroring backend/policy.py so the value never fails the policy
// check the Add/Reset request runs. Without a policy it guarantees all four
// classes (the default admin policy), which is always safe.
function generatePassword(policy) {
  const p = policy || {};
  const lower = "abcdefghijkmnpqrstuvwxyz";   // no ambiguous l
  const upper = "ABCDEFGHJKLMNPQRSTUVWXYZ";   // no ambiguous I, O
  const digits = "23456789";                   // no ambiguous 0, 1
  const symbols = "!@#$%^&*-_=+";
  const pool = lower + upper + digits + symbols;
  const rnd = (n) => crypto.getRandomValues(new Uint32Array(1))[0] % n;
  const pick = (set) => set[rnd(set.length)];

  const required = [];
  if ((p.lcredit ?? -1) < 0) required.push(lower);
  if ((p.ucredit ?? -1) < 0) required.push(upper);
  if ((p.dcredit ?? -1) < 0) required.push(digits);
  if ((p.ocredit ?? -1) < 0) required.push(symbols);

  const length = Math.max(16, p.minlen || 12);
  const chars = required.map(pick);
  while (chars.length < length) chars.push(pick(pool));
  for (let i = chars.length - 1; i > 0; i--) {   // Fisher–Yates shuffle
    const j = rnd(i + 1);
    [chars[i], chars[j]] = [chars[j], chars[i]];
  }
  return chars.join("");
}

function Admins() {
  const [list, setList] = useState([]);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState("");
  const [modal, setModal] = useState(null);   // { mode: "add"|"reset", username }

  const load = () => api.admins().then((d) => setList(d.administrators || [])).catch((e) => setErr(e.message));
  useEffect(() => { load(); }, []);

  async function remove(name) {
    if (!window.confirm(`Remove administrator ${name}? This cannot be undone.`)) return;
    setErr(""); setMsg("");
    try { await api.removeAdmin(name); setMsg(`Removed ${name}.`); load(); } catch (e) { setErr(e.message); }
  }

  async function toggleSudo(a) {
    setErr(""); setMsg("");
    const next = !a.sudo_connect;
    try {
      await api.setAdminSudoConnect(a.username, next);
      setMsg(`Sudo on Connect ${next ? "enabled" : "disabled"} for ${a.username}.`
        + (next ? " They must re-log in for it to apply." : ""));
      load();
    } catch (e) { setErr(e.message); }
  }

  async function setRole(a, role) {
    if (role === a.role) return;
    setErr(""); setMsg("");
    try {
      await api.setAdminRole(a.username, role);
      setMsg(`${a.username} is now ${role}. They must re-log in for the new role to fully apply.`);
      load();
    } catch (e) { setErr(e.message); load(); }
  }

  function onDone(text) { setModal(null); setMsg(text); setErr(""); load(); }

  return (
    <div>
      <div className="spread" style={{ marginBottom: 12 }}>
        <strong>Administrators</strong>
        <button className="btn sm" onClick={() => { setMsg(""); setErr(""); setModal({ mode: "add" }); }}>+ Add Administrator</button>
      </div>

      <div className="card" style={{ padding: 0, overflowX: "auto" }}>
        <table>
          <thead><tr><th>Username</th><th>Role</th><th>Sudo on Connect</th><th style={{ textAlign: "right" }}>Actions</th></tr></thead>
          <tbody>
            {list.length === 0 && <tr><td colSpan={4} className="faint" style={{ padding: 16 }}>No administrators.</td></tr>}
            {list.map((a) => (
              <tr key={a.username}>
                <td style={{ fontWeight: 600 }}>{a.username}</td>
                <td>
                  <select value={a.role} onChange={(e) => setRole(a, e.target.value)}
                          title="Promote or demote this administrator (they re-log in for it to fully apply)">
                    <option value="superuser">superuser</option>
                    <option value="sysadmin">sysadmin</option>
                    <option value="auditor">auditor</option>
                  </select>
                </td>
                <td>{a.sudo_connect
                  ? <span className="ok-text">Yes</span>
                  : <span className="faint">No</span>}</td>
                <td style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                  <button className="btn ghost sm" style={{ marginRight: 6 }}
                          onClick={() => toggleSudo(a)}
                          title="Grant or revoke this account's Sysible Connect 'Send sudo password' button">
                    {a.sudo_connect ? "Revoke sudo" : "Grant sudo"}</button>
                  <button className="btn ghost sm" style={{ marginRight: 6 }}
                          onClick={() => { setMsg(""); setErr(""); setModal({ mode: "reset", username: a.username }); }}>
                    Reset password…</button>
                  <button className="btn ghost sm danger" onClick={() => remove(a.username)}>Remove</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {msg && <div className="ok-text" style={{ marginTop: 10 }}>{msg}</div>}
      {err && <div className="error-box">{err}</div>}

      {modal && <AdminModal mode={modal.mode} username={modal.username}
                            onClose={() => setModal(null)} onDone={onDone} />}
    </div>
  );
}

// Shared dialog for creating an administrator and resetting one's password.
// Both flows offer a one-click strong-password generator with show/copy, so an
// "initial password" is always easy to produce and hand off.
// NAMED, REVOCABLE API IDENTITIES.
//
// Before this the Controller had one API credential: the machine key generated
// into /opt/sysible/api_key.txt on first run. It authenticates everything, and it
// has no name, no owner and no individual revocation -- so the activity log could
// only ever say "an API key", and taking one integration's access away meant
// rotating the credential for every integration at once.
//
// The key is shown ONCE, here, and never again: only its hash is stored and no
// endpoint can read it back. That is deliberate and it has to be said on screen,
// because the alternative -- a key someone can go and look up later -- is a
// credential that every admin session can hand over.
function ServiceAccounts() {
  const [list, setList] = useState([]);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState("");
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState(""); const [desc, setDesc] = useState("");
  const [fresh, setFresh] = useState(null);   // { name, key } — shown once

  const load = () => api.serviceAccounts().then((d) => setList(d.accounts || [])).catch((e) => setErr(e.message));
  useEffect(() => { load(); }, []);

  async function create() {
    setErr(""); setMsg("");
    try {
      const d = await api.createServiceAccount(name.trim(), desc.trim());
      setFresh({ name: d.account.name, key: d.key });
      setAdding(false); setName(""); setDesc(""); load();
    } catch (e) { setErr(e.message); }
  }

  async function toggle(a) {
    setErr(""); setMsg("");
    try {
      await api.setServiceAccountDisabled(a.id, !a.disabled);
      setMsg(`${a.name} ${a.disabled ? "enabled" : "disabled"}.`
        + (a.disabled ? "" : " It stops working on its next request."));
      load();
    } catch (e) { setErr(e.message); }
  }

  async function remove(a) {
    if (!window.confirm(`Delete service account "${a.name}"? Anything using its key `
      + `stops working immediately. This cannot be undone.`)) return;
    setErr(""); setMsg("");
    try { await api.deleteServiceAccount(a.id); setMsg(`Deleted ${a.name}.`); load(); }
    catch (e) { setErr(e.message); }
  }

  return (
    <div>
      <div className="spread" style={{ marginBottom: 12 }}>
        <strong>Service Accounts</strong>
        <button className="btn sm" onClick={() => { setMsg(""); setErr(""); setFresh(null); setAdding(true); }}>
          + Add Service Account
        </button>
      </div>
      <div className="faint" style={{ marginBottom: 12, fontSize: 12.5 }}>
        Named API credentials for automation — CI, scripts, another system calling
        this Controller. Each one is revocable on its own and appears under its own
        name in Activity, instead of every automated action reading as
        &ldquo;an API key&rdquo;. They carry API access, not the superuser role.
      </div>

      {fresh && (
        <div className="card" style={{ marginBottom: 12, borderColor: "var(--ok)" }}>
          <strong>{fresh.name} created</strong>
          <div className="faint" style={{ fontSize: 12.5, margin: "6px 0 8px" }}>
            This is the only time this key is shown. It is stored hashed and cannot be
            retrieved — copy it now, or delete the account and make another.
          </div>
          <div className="row" style={{ gap: 8, alignItems: "center" }}>
            <code style={{ fontSize: 12.5, wordBreak: "break-all" }}>{fresh.key}</code>
            <CopyButton text={fresh.key} />
          </div>
          <div style={{ marginTop: 10 }}>
            <button className="btn sm" onClick={() => setFresh(null)}>I have copied it</button>
          </div>
        </div>
      )}

      {adding && (
        <div className="card" style={{ marginBottom: 12, maxWidth: 460 }}>
          <h3 style={{ marginTop: 0 }}>New service account</h3>
          <label>Name
            <input value={name} onChange={(e) => setName(e.target.value)}
                   placeholder="ci-runner" autoFocus />
          </label>
          <label>What uses it (optional)
            <input value={desc} onChange={(e) => setDesc(e.target.value)}
                   placeholder="GitHub Actions — nightly patch workflow" />
          </label>
          <div className="row" style={{ gap: 8, marginTop: 10 }}>
            <button className="btn primary sm" disabled={!name.trim()} onClick={create}>Create</button>
            <button className="btn sm" onClick={() => setAdding(false)}>Cancel</button>
          </div>
        </div>
      )}

      <div className="card" style={{ padding: 0, overflowX: "auto" }}>
        <table>
          <thead><tr>
            <th>Name</th><th>Key</th><th>Last used</th><th>Created</th>
            <th style={{ textAlign: "right" }}>Actions</th>
          </tr></thead>
          <tbody>
            {list.length === 0 && (
              <tr><td colSpan={5} className="faint">
                No service accounts. Automation is using the machine API key, which
                cannot be revoked on its own.
              </td></tr>
            )}
            {list.map((a) => (
              <tr key={a.id} style={{ opacity: a.disabled ? 0.55 : 1 }}>
                <td>
                  <div>{a.name}{a.disabled && <span className="faint"> — disabled</span>}</div>
                  {a.description && <div className="faint" style={{ fontSize: 12 }}>{a.description}</div>}
                </td>
                {/* The prefix is not secret and cannot authenticate; it is how a key
                    found in someone's CI config is matched to the account to revoke. */}
                <td><code style={{ fontSize: 12 }}>{a.key_prefix}…</code></td>
                <td className="faint">{a.last_used ? fmtDate(a.last_used) : "never"}</td>
                <td className="faint">{fmtDate(a.created)}</td>
                <td style={{ textAlign: "right" }}>
                  <button className="btn sm" onClick={() => toggle(a)}>{a.disabled ? "Enable" : "Disable"}</button>
                  {" "}
                  <button className="btn sm danger" onClick={() => remove(a)}>Delete</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {err && <div className="err" style={{ marginTop: 10 }}>{err}</div>}
      {msg && <div className="ok" style={{ marginTop: 10 }}>{msg}</div>}
    </div>
  );
}


function AdminModal({ mode, username: fixedUser, onClose, onDone }) {
  const isAdd = mode === "add";
  const [username, setUsername] = useState(fixedUser || "");
  const [role, setRole] = useState("sysadmin");
  const [pw, setPw] = useState("");
  const [confirm, setConfirm] = useState("");
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  async function gen() {
    let policy = null;
    try { policy = await api.passwordPolicy(); } catch { /* fall back to all-classes default */ }
    const p = generatePassword(policy);
    setPw(p); setConfirm(p); setShow(true); setErr("");
  }

  async function submit() {
    if (isAdd && !username.trim()) { setErr("Username is required."); return; }
    if (!pw) { setErr("Enter or generate a password."); return; }
    if (pw !== confirm) { setErr("Passwords don't match."); return; }
    setBusy(true); setErr("");
    try {
      if (isAdd) { await api.addAdmin(username.trim(), pw, role); onDone(`Added ${username.trim()}.`); }
      else { await api.resetAdminPassword(fixedUser, pw); onDone(`Password reset for ${fixedUser}. They must change it at next login.`); }
    } catch (e) { setErr(e.message); setBusy(false); }
  }

  return (
    <div className="modal-bg" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="modal" style={{ maxWidth: 440 }}>
        <h3>{isAdd ? "Add Administrator" : `Reset password — ${fixedUser}`}</h3>

        {isAdd && (
          <>
            <label className="field"><span>Username</span>
              <input autoFocus value={username} onChange={(e) => setUsername(e.target.value)} placeholder="e.g. alice" /></label>
            <label className="field"><span>Role</span>
              <select value={role} onChange={(e) => setRole(e.target.value)}>
                <option value="sysadmin">Sysadmin — manages the fleet</option>
                <option value="superuser">Superuser — also manages administrators</option>
                <option value="auditor">Auditor — read-only (dashboard, patch status, activity)</option>
              </select></label>
          </>
        )}

        <label className="field"><span>{isAdd ? "Initial password" : "New password"}</span>
          <div className="row" style={{ gap: 8 }}>
            <input style={{ flex: 1 }} type={show ? "text" : "password"} value={pw}
                   onChange={(e) => setPw(e.target.value)} placeholder="Type or generate" />
            <button type="button" className="btn ghost sm" onClick={() => setShow((s) => !s)} title={show ? "Hide" : "Show"}>{show ? "Hide" : "Show"}</button>
            <CopyButton text={() => pw} title="Copy this password" />
          </div>
        </label>
        <label className="field"><span>Confirm password</span>
          <input type={show ? "text" : "password"} value={confirm}
                 onChange={(e) => setConfirm(e.target.value)}
                 onKeyDown={(e) => { if (e.key === "Enter") submit(); }} placeholder="Re-enter" /></label>

        <button type="button" className="btn ghost sm" style={{ marginTop: 8 }} onClick={gen}>⚄ Generate strong password</button>

        <p className="faint" style={{ marginTop: 12, marginBottom: 0 }}>
          {isAdd
            ? "The new administrator must change this password at first login. Copy it now — it isn't shown again."
            : "The administrator must change this password at next login. Copy it now to hand it off."}
        </p>

        {err && <div className="error-box">{err}</div>}
        <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 16 }}>
          <button className="btn ghost" onClick={onClose}>Cancel</button>
          <button className="btn" disabled={busy} onClick={submit}>
            {busy ? <span className="spin" /> : (isAdd ? "Create Administrator" : "Reset Password")}</button>
        </div>
      </div>
    </div>
  );
}

function PasswordPolicy() {
  const [pol, setPol] = useState(null);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState(""); const [busy, setBusy] = useState(false);
  useEffect(() => { api.passwordPolicy().then(setPol).catch((e) => setErr(e.message)); }, []);
  if (!pol) return <div className="empty"><span className="spin" /></div>;
  // The backend policy is pam_pwquality-shaped: { minlen, dcredit, ucredit,
  // lcredit, ocredit }. A NEGATIVE credit means "require at least one of that
  // class"; 0 means no requirement. (The old form bound to min_length/require_*,
  // keys the backend model doesn't have — so it loaded defaults and silently
  // dropped every save. This mirrors generatePassword() and backend/policy.py.)
  const CREDS = [["ucredit", "Require uppercase"], ["lcredit", "Require lowercase"],
                 ["dcredit", "Require digit"], ["ocredit", "Require symbol"]];
  async function save() { setErr(""); setMsg(""); setBusy(true); try { await api.setPasswordPolicy(pol); setMsg("Saved."); } catch (e) { setErr(e.message); } finally { setBusy(false); } }
  return (
    <div className="card" style={{ maxWidth: 460 }}>
      <label className="field"><span>Minimum length</span>
        <input type="number" value={pol.minlen ?? 12}
               onChange={(e) => setPol({ ...pol, minlen: Number(e.target.value) })} /></label>
      {CREDS.map(([k, label]) => (
        <div className="checkrow" key={k}>
          <input id={k} type="checkbox" checked={(pol[k] ?? 0) < 0}
                 onChange={(e) => setPol({ ...pol, [k]: e.target.checked ? -1 : 0 })} />
          <label htmlFor={k}>{label}</label>
        </div>
      ))}
      <button className="btn" style={{ marginTop: 14 }} disabled={busy} onClick={save}>{busy ? <span className="spin" /> : "Save policy"}</button>
      {msg && <div className="ok-text" style={{ marginTop: 8 }}>{msg}</div>}
      {err && <div className="error-box" role="alert">{err}</div>}
    </div>
  );
}

// WHAT THE ADDRESS WATCH LAST DID. The controller does not ask the box what its
// address is — it watches which address the fleet actually reaches it at, and
// moves itself when the advertised one has gone silent (backend/self_address.py).
// That is the right behaviour for a box whose DHCP lease changed while nobody
// was looking, and it was completely invisible: the move was recorded on this
// very endpoint and printed to the service log, and nothing rendered it. The
// only evidence an operator had was that the controller was suddenly at a
// different address, which is how it gets reported — as a mystery.
//
// It stays on screen until the controller restarts. A fleet-wide address change
// is not a toast.
function AddressRepair({ repair }) {
  // `stranded` carries no `new`: there is no replacement address, which is the
  // whole point of it. Requiring one here is what kept this panel blank in the
  // one situation it exists for.
  if (!repair || (!repair.new && !repair.stranded)) return null;
  const when = repair.at ? new Date(repair.at * 1000).toLocaleString() : null;
  const moved = !!repair.healed;
  const stranded = !moved && !!repair.stranded;
  // Three different situations, and only one of them is routine. `blocked` is
  // the controller having TRIED to move and failed -- it is now advertising an
  // address the fleet is not reaching it at, and nothing will fix that on its
  // own. Rendering that in the same quiet grey as "self-repair is off" is how
  // the operator finds out from a stranded fleet instead of from this panel.
  const blocked = !moved && !stranded && !!repair.blocked;
  return (
    <div className={moved || blocked || stranded ? "error-box" : "note"} role="alert"
         style={{ marginBottom: 12, fontSize: 12.5 }}>
      <div style={{ fontWeight: 600, marginBottom: 4 }}>
        {moved
          ? <>This controller moved itself to <code>{repair.new}</code></>
          : blocked
          ? <>This controller could not move itself to <code>{repair.new}</code></>
          : stranded
          ? <>Nothing is reaching this controller at <code>{repair.old}</code></>
          : <>This controller is being reached at <code>{repair.new}</code>, not its
             configured address</>}
      </div>
      {stranded && (
        // The hard part of this state is that it cannot fix itself and cannot
        // be fixed from here: a re-point is a task, and a task is collected by
        // an agent that polls. These agents cannot poll. Saying so is the
        // difference between this notice and an hour spent on the Migrate page.
        <div style={{ marginBottom: 4 }}>
          {repair.enrolled
            ? <>{repair.enrolled} enrolled {repair.enrolled === 1 ? "agent is" : "agents are"} pointed
               at <code>{repair.old}</code> and </>
            : <>Enrolled agents are pointed at <code>{repair.old}</code> and </>}
          cannot reach it, so they cannot be sent a re-point either — <b>Migrate</b> queues a
          task each agent has to collect by polling. Give this host <code>{repair.old}</code> back
          (a static address or a DHCP reservation) and the fleet returns on its own, or run
          <code>migrate_agent.sh</code> on each host over SSH.
        </div>
      )}
      {blocked && (
        <div style={{ marginBottom: 4 }}>
          It is still advertising <code>{repair.old}</code>, which the fleet is not
          reaching it at. Newly enrolled agents will be given that address and will
          not come back. Fix the certificate, or set the address below by hand.
        </div>
      )}
      {repair.old && !stranded && (
        <div style={{ marginBottom: 4 }}>
          Was <code>{repair.old}</code>{when ? <> · {when}</> : null}
        </div>
      )}
      {repair.reason && <div className="faint" style={{ marginBottom: 4 }}>{repair.reason}</div>}
      {repair.note && <div style={{ marginBottom: 4 }}>{repair.note}</div>}
      {moved && (
        // The half that is NOT automatic, and the half that strands a fleet.
        <div>
          Agents enrolled before this still dial <code>{repair.old}</code> — the move
          changes what this controller advertises, not what is already installed.
          Repoint them with <code>migrate_agent.sh</code> from the enrollment bundle
          (they keep their identity and re-attach), or give this host a static
          address and set it above.
        </div>
      )}
    </div>
  );
}

// Which addresses the fleet is actually reaching this controller at. Useful on
// its own when nothing has moved: it answers "which IP should I put here?" with
// evidence instead of a guess.
function ObservedAddresses({ seen, current }) {
  const rows = (seen || []).filter((r) => r && r.address);
  if (rows.length < 2) return null;   // one address, and it is the one in the box
  return (
    <div className="faint" style={{ fontSize: 12, marginBottom: 10 }}>
      <div style={{ marginBottom: 2 }}>Reached at:</div>
      {rows.map((r) => (
        <div key={r.address} className="mono">
          {r.address}{r.address === current ? " (configured)" : ""}
          {" · "}{r.count} request{r.count === 1 ? "" : "s"} from {r.sources} peer{r.sources === 1 ? "" : "s"}
        </div>
      ))}
    </div>
  );
}

function ControllerCfg() {
  const [cfg, setCfg] = useState(null);
  const [ver, setVer] = useState(null);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState(""); const [busy, setBusy] = useState(false);
  const [armRegen, setArmRegen] = useState(false)
  const [repairOpen, setRepairOpen] = useState(false)
  const [repairUser, setRepairUser] = useState("root")
  const [repairPw, setRepairPw] = useState("");
  useEffect(() => { api.controllerConfig().then(setCfg).catch((e) => setErr(e.message)); }, []);
  useEffect(() => { api.controllerVersion().then(setVer).catch(() => {}); }, []);
  if (!cfg) return <div className="empty"><span className="spin" /></div>;
  const set = (k) => (e) => setCfg({ ...cfg, [k]: e.target.value });
  async function save() {
    setErr(""); setMsg(""); setBusy(true);
    try {
      const res = await api.setControllerConfig({ hostname: "", ip: cfg.ip || "",
        address_mode: cfg.address_mode === "all" ? "all" : "ip", port: Number(cfg.port) || 9000 });
      let m = "Saved. Existing agents keep their current address until updated.";
      // The controller regenerates the self-signed cert when the address changes;
      // surface that so the admin knows to restart + redistribute trust.
      if (res && (res.cert_regenerated || res.cert_note)) m += " " + (res.cert_note || "");
      if (res && res.cert_warning) setErr(res.cert_warning);
      setMsg(m);
    } catch (e) { setErr(e.message); }
    finally { setBusy(false); }
  }
  return (
    <div className="card" style={{ maxWidth: 460 }}>
      {ver && (
        <div style={{ marginBottom: 12, fontSize: 12 }}>
          {ver.version && (
            <div className="faint mono" style={{ marginBottom: 2 }}>
              Current build: v{ver.version}
              {ver.commit_short ? ` · ${ver.commit_short}` : ""}
              {ver.branch ? ` (${ver.branch})` : ""}
            </div>
          )}
          <div className="faint">
            Running from <code>{ver.running_dir}</code>
            {ver.commit_short ? <> @ <code>{ver.commit_short}</code></> : null}
            {ver.branch ? ` (${ver.branch})` : ""}{ver.dirty ? " · uncommitted changes" : ""}
          </div>
          {ver.restart_needed && (
            <div className="error-box" role="alert" style={{ marginTop: 6 }}>
              Code in this directory was updated but the controller hasn’t been restarted —
              restart <code>sysible-backend</code> to load it.
            </div>
          )}
        </div>
      )}
      <AddressRepair repair={cfg.address_repair} />
      <p className="faint" style={{ marginTop: 0, marginBottom: 10 }}>
        The controller is addressed by <b>IP</b> so agents never depend on DNS being configured
        on each host. Choose a single IP, or ship every detected NIC address.
      </p>
      <ObservedAddresses seen={cfg.observed_addresses} current={cfg.ip} />
      <label className="field"><span>Address mode</span>
        <select value={cfg.address_mode === "all" ? "all" : "ip"} onChange={set("address_mode")}>
          <option value="ip">Single IP</option>
          <option value="all">All detected IPs</option>
        </select></label>
      {cfg.address_mode !== "all" && (
        <label className="field"><span>IP address</span>
          <div className="row"><input style={{ flex: 1 }} value={cfg.ip || ""} placeholder="192.168.8.5"
            onChange={set("ip")} />
            <button className="btn ghost sm" type="button" onClick={async () => {
              setErr(""); setMsg("");
              try { const d = await api.localIps(); const ip = (d.ips || [])[0];
                if (ip) setCfg((c) => ({ ...c, ip }));
                if (d.note) setMsg(d.note);
                else if (!ip) setErr("No local IP addresses detected."); }
              catch (e) { setErr(e.message); } }}>Detect Local IPs</button></div>
        </label>
      )}
      <label className="field"><span>Port</span><input type="number" value={cfg.port || 9000} onChange={set("port")} /></label>
      <div className="row" style={{ marginTop: 14, gap: 8 }}>
        <button className="btn" disabled={busy} onClick={save}>{busy ? <span className="spin" /> : "Save"}</button>
        <button className={`btn ${armRegen ? "" : "ghost"}`} disabled={busy}
          title="Rebuild the self-signed TLS certificate so its SAN matches the current IP, then restart the backend to serve it. Use after changing the address."
          onClick={async () => {
            // Two-click inline confirm — deliberately NOT window.confirm(): once a
            // browser suppresses dialogs ('prevent this page from creating more
            // dialogs'), confirm() silently returns false and the button appears
            // to do NOTHING. An inline arm/confirm always gives visible feedback.
            if (!armRegen) {
              setErr("");
              setMsg("Click “Confirm regenerate” to reissue the self-signed cert for the current address and restart the backend. Agents must then trust the new cert (re-download the agent bundle / redistribute trust.crt).");
              setArmRegen(true);
              return;
            }
            setArmRegen(false); setErr(""); setMsg(""); setBusy(true);
            try {
              const r = await api.regenerateSelfSignedCert();
              // Confirm concretely: echo the NEW fingerprint + the addresses the
              // cert now covers, so it's obvious the regen actually happened (and
              // to what) — not just a generic "done".
              const fp = r && r.sha256_fingerprint
                ? String(r.sha256_fingerprint).replace(/:/g, "").slice(0, 16).toUpperCase()
                : "";
              const addrs = r && Array.isArray(r.addresses) && r.addresses.length
                ? ` Now covers ${r.addresses.join(", ")}.` : "";
              setMsg(`✓ Self-signed certificate regenerated.${addrs}`
                + (fp ? ` New fingerprint ${fp}….` : "")
                + " The backend is restarting to serve it — then re-download the agent"
                + " bundle / redistribute trust.crt so hosts trust and reach it.");
            } catch (e) { setErr(e.message || "Regeneration failed."); }
            finally { setBusy(false); }
          }}>{busy ? <span className="spin" /> : (armRegen ? "Confirm regenerate" : "Regenerate self-signed cert")}</button>
        {/* THE STEP THAT USED TO BE MANUAL, AND THEREFORE DIDN'T HAPPEN.
            Regenerating invalidates every pinned copy in the fleet, and the old
            instruction was to re-download the bundle or copy trust.crt onto each
            host by hand. Asked for as "1 button click with creds to get
            everything back online".
            Credentials are typed here and passed straight through -- the console
            never stores them, and the controller refuses the whole operation if
            its own certificate cannot be verified at the address agents dial,
            which is the one case where pushing an anchor fleet-wide fixes
            nothing. */}
        <button className="btn ghost" disabled={busy}
          title="Push the current trust anchor to every enrolled agent over SSH, restart them, and verify each one can now verify this controller."
          onClick={() => { setErr(""); setMsg(""); setRepairOpen((v) => !v) }}>
          {repairOpen ? "Cancel re-trust" : "Re-trust all agents\u2026"}
        </button>
        {repairOpen && (
          <div className="row" style={{ gap: 8, alignItems: "flex-end", flexWrap: "wrap", width: "100%" }}>
            <label>SSH user<input value={repairUser} autoComplete="off"
              onChange={(e) => setRepairUser(e.target.value)} /></label>
            <label>SSH password<input type="password" value={repairPw} autoComplete="new-password"
              onChange={(e) => setRepairPw(e.target.value)} /></label>
            <button className="btn" disabled={busy || !repairPw}
              onClick={async () => {
                setErr(""); setMsg(""); setBusy(true);
                try {
                  const r = await api.repairAgentTrust({ username: repairUser, password: repairPw });
                  // Per host, because "12 of 14" with no names is not actionable.
                  const bad = (r.results || []).filter((x) => !x.ok)
                    .map((x) => `${x.hostname || x.host}: ${x.detail}`);
                  setMsg(`\u2713 Re-trusted ${r.repaired} of ${r.attempted} agents`
                    + ` against ${r.controller}.`
                    + (bad.length ? ` Still failing \u2014 ${bad.join("; ")}` : "")
                    + " Each success was verified on the host, not just written.");
                  setRepairPw("");
                } catch (e) { setErr(e.message || "Re-trust failed."); }
                finally { setBusy(false); }
              }}>{busy ? <span className="spin" /> : "Re-trust now"}</button>
          </div>
        )}
        <button className="btn ghost" disabled={busy}
          title="Re-mint a fresh agent bundle for the CURRENT controller address/port with a new single-use enrollment token, and download it. Use after changing the controller IP or regenerating the cert."
          onClick={async () => {
            setErr(""); setMsg(""); setBusy(true);
            try {
              const res = await fetch(api.agentBundleUrl(), { method: "POST", credentials: "include" });
              noteRawStatus(res.status);  // bypasses req(); bounce to login on 401
              if (!res.ok) {
                let d = ""; try { d = (await res.json()).detail || ""; } catch { /* not JSON */ }
                throw new Error(d || `Bundle regeneration failed (HTTP ${res.status}).`);
              }
              const blob = await res.blob();
              const cd = res.headers.get("Content-Disposition") || "";
              const m = /filename="?([^"]+)"?/.exec(cd);
              const name = (m && m[1]) || "sysible-agent-bundle.zip";
              const url = URL.createObjectURL(blob);
              const a = document.createElement("a");
              a.href = url; a.download = name; document.body.appendChild(a); a.click();
              a.remove(); URL.revokeObjectURL(url);
              setMsg("Agent bundle regenerated for the current controller address (a fresh single-use enrollment token was issued). Re-run it on your hosts to enroll or re-point them.");
            } catch (e) { setErr(e.message); }
            finally { setBusy(false); }
          }}>
          {busy ? <span className="spin" /> : "Regenerate agent bundle"}
        </button>
      </div>
      <p className="faint" style={{ marginTop: 6 }}>
        After changing the controller IP: Save, then <b>Regenerate self-signed cert</b> (reissues for the
        new address and restarts), then <b>Regenerate agent bundle</b> and re-run it on your hosts so they trust and reach the new address.
        (Every bundle is freshly built for the current address with a new single-use enrollment token.)
      </p>
      {msg && <div className="ok-text" style={{ marginTop: 8 }}>{msg}</div>}
      {err && <div className="error-box" role="alert">{err}</div>}
    </div>
  );
}

// A thin progress bar. `value`/`max` give a determinate fill; `indeterminate`
// shows a moving sweep when there's no measurable percentage.
function ProgressBar({ value = 0, max = 1, indeterminate = false, color }) {
  const pct = Math.max(0, Math.min(100, max ? (value / max) * 100 : 0));
  return (
    <div style={{ height: 8, borderRadius: 4, background: "var(--border)", overflow: "hidden", marginTop: 8 }}>
      <div className={indeterminate ? "prog-indef" : ""}
           style={{ width: indeterminate ? "40%" : pct + "%", height: "100%",
                    background: color || "var(--accent)",
                    transition: indeterminate ? "none" : "width .4s ease" }} />
    </div>
  );
}

// Danger zone — decommission this controller when it's done. Neutralizes it (wipes
// the whole fleet inventory, enrollment tokens and address config) and returns the
// exact teardown command. The whole Settings page is superuser-only; the route is
// superuser-gated too. Requires typing the confirmation phrase.
function DangerZone() {
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [err, setErr] = useState("");
  async function decom() {
    setErr(""); setResult(null); setBusy(true);
    try {
      setResult(await api.decommissionController(confirm.trim()));
    } catch (e) { setErr(e.message); }
    finally { setBusy(false); }
  }
  return (
    <div className="tool-group-box" style={{ borderColor: "var(--red, #e05656)", marginTop: 16 }}>
      <h3 style={{ marginTop: 0, color: "var(--red, #e05656)" }}>Danger zone — Decommission controller</h3>
      <p className="faint" style={{ marginTop: 0 }}>
        Use this when you're finished with this controller (e.g. after migrating every host
        off it). It wipes the entire fleet inventory, all enrollment tokens and the address
        config so it manages no hosts and issues no more bundles — then shows the command to
        tear the deployment down. You stay signed in. <b>This cannot be undone.</b>
      </p>
      {!result ? (
        <div className="row" style={{ gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <span className="faint">Type <code>DECOMMISSION</code> to confirm:</span>
          <input value={confirm} onChange={(e) => setConfirm(e.target.value)}
                 placeholder="DECOMMISSION" style={{ minWidth: 180 }} />
          <button className="btn danger" disabled={busy || confirm.trim() !== "DECOMMISSION"} onClick={decom}>
            {busy ? <span className="spin" /> : "Decommission controller"}
          </button>
        </div>
      ) : (
        <div className="ok-text" style={{ whiteSpace: "pre-wrap" }}>
          {result.message}
          {result.teardown && <div className="cmd-preview" style={{ marginTop: 8 }}>{result.teardown}</div>}
        </div>
      )}
      {err && <div className="error-box" style={{ marginTop: 8 }} role="alert">{err}</div>}
    </div>
  );
}

// Software updates (Settings → Controller): update the controller in place, then
// push the agent to every managed host over its existing check-in. Superuser-only
// (the whole Settings page is). Each button confirms, then shows live progress:
// the controller as a reconnect indicator (it restarts the console mid-update),
// the agents as an "N of M on the new version" bar fed by agent_version reports.
function SoftwareUpdate() {
  const [confirm, setConfirm] = useState(null); // null | "controller" | "agents"
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState("");
  // ctrl: null | "restarting" | "success" | "failed" | "unconfirmed"
  const [ctrl, setCtrl] = useState(null);
  const [ctrlMsg, setCtrlMsg] = useState("");
  const [restart, setRestart] = useState(null);  // null | "restarting" | "back" | "failed"
  const [agents, setAgents] = useState(null);   // null | {total, updated, ver, done, timedOut}
  const [ctrlLog, setCtrlLog] = useState("");   // live self-update output
  const [agentRows, setAgentRows] = useState(null); // per-host update status list
  const [skipped, setSkipped] = useState(() => new Set()); // hosts excluded from this rollout
  const skippedRef = useRef(new Set());            // mirror so the poll tick reads the live set
  const [avail, setAvail] = useState(null);     // null | {controller, agents} from /update-status
  const [checking, setChecking] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildMsg, setRebuildMsg] = useState("");
  const pollRef = useRef(null);
  const agentPollRef = useRef(null);
  const logRef = useRef(null);
  // Coordinate "Update controller + agents": the controller update confirms
  // success while agents are still applying on their own poll. agentsDoneRef
  // flips true when the agent rollout finishes (or times out); ctrlWaitingRef
  // marks that the controller finished and is HOLDING the sign-out until then.
  const agentsDoneRef = useRef(false);
  const ctrlWaitingRef = useRef(false);
  useEffect(() => () => { [pollRef, agentPollRef].forEach((r) => r.current && clearInterval(r.current)); }, []);
  // Keep the console pinned to the newest output.
  useEffect(() => { if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight; }, [ctrlLog]);

  const logoutReload = useCallback(async () => {
    try { await api.logout(); } catch { /* ignore */ }
    setTimeout(() => window.location.reload(), 900);
  }, []);

  // Rebuild just the web console front end (npm build) without a full controller
  // update — for when new code was deployed (e.g. a manual git pull) but the compiled
  // bundle wasn't refreshed. On success, hard-reload so the new UI loads.
  async function rebuildUi() {
    setRebuilding(true); setErr(""); setMsg(""); setRebuildMsg("");
    try {
      const r = await api.rebuildWebgui();
      if (r && r.ok) {
        setRebuildMsg("Rebuilt. Reloading the new console…");
        setTimeout(() => window.location.reload(true), 1200);
      } else {
        const bad = (r?.steps || []).find((s) => !s.ok);
        setErr("Rebuild failed" + (bad ? ` at “${bad.name}”: ${bad.output}` : "."));
      }
    } catch (e) { setErr(e.message); }
    finally { setRebuilding(false); }
  }

  // Check whether the controller (git-behind) or any agent (build-hash mismatch)
  // has an update available. Does a live git fetch on the controller, so it's an
  // on-demand check (auto once on mount, then via the Re-check button).
  const checkUpdates = useCallback(async () => {
    setChecking(true);
    try { setAvail(await api.updateStatus()); } catch { /* leave last */ }
    finally { setChecking(false); }
  }, []);
  useEffect(() => { checkUpdates(); }, [checkUpdates]);

  async function startController({ keepAgents = false } = {}) {
    setBusy(true); setErr(""); setMsg(""); setConfirm(null); setCtrlMsg(""); setCtrlLog("");
    ctrlWaitingRef.current = false;
    if (!keepAgents) { setAgents(null); setAgentRows(null); agentsDoneRef.current = true; }
    // Baseline: only a status record written at/after we kicked this off counts
    // as THIS run's outcome (the updater writes run/last_update.json). Small
    // margin for clock skew between browser and server.
    const startTs = Math.floor(Date.now() / 1000) - 5;
    try {
      const r = await api.controllerUpdate();
      setMsg(r?.message || "Controller update started.");
      setCtrl("restarting");
      const t0 = Date.now();
      const finish = async (state, detail) => {
        clearInterval(pollRef.current);
        setCtrl(state); setCtrlMsg(detail || "");
        if (state === "success") {
          // Real success: the update ran and the code changed. A controller
          // update ends your session. In "controller + agents" mode, HOLD the
          // sign-out until the agent rollout finishes (or times out), so the
          // operator can watch it complete instead of being kicked to the login
          // screen mid-rollout. Otherwise sign out now.
          if (keepAgents && !agentsDoneRef.current) {
            ctrlWaitingRef.current = true;
            setCtrlMsg((detail ? detail + " " : "") + "Waiting for the agent rollout to finish before signing you out…");
            return;
          }
          await logoutReload();
        }
        // On failure/unconfirmed we deliberately DO NOT sign out — keep the
        // session so the operator can read the reason and retry.
      };
      if (pollRef.current) clearInterval(pollRef.current);
      pollRef.current = setInterval(async () => {
        // Stream the update's command output (git pull → rsync → rebuild →
        // restart). Unreachable during the brief restart window — keep the last
        // content and resume when it's back.
        try { const lg = await api.controllerUpdateLog(); if (lg && typeof lg.log === "string") setCtrlLog(lg.log); } catch { /* keep last */ }
        // The updater records the true outcome. Read it whenever the backend is
        // reachable (on a failed update the console never restarts, so this is
        // reachable the whole time; on success it's briefly down then returns
        // "success"). This replaces guessing from the restart.
        let rec = null;
        try { rec = await api.controllerUpdateStatus(); } catch { rec = null; }
        if (rec && typeof rec.ts === "number" && rec.ts >= startTs) {
          if (rec.status === "failed") {
            return finish("failed", rec.message || "The update failed on the controller host.");
          }
          if (rec.status === "success") {
            return finish("success", rec.version ? `Updated to ${rec.version}.` : (rec.message || ""));
          }
          // status "running" → keep waiting.
        }
        // Fallback: if we could never confirm (e.g. updating FROM a build that
        // predates this status file), stop guessing after 3 min and say so.
        if (Date.now() - t0 > 180000) {
          return finish("unconfirmed",
            "Couldn't confirm the update from the console. Check the server's update log " +
            "(journalctl -u sysible-self-update). If the version changed, it succeeded.");
        }
      }, 2500);
    } catch (e) { setErr(e.message); setCtrl(null); }
    finally { setBusy(false); }
  }

  // Kick the agent update + N-of-M polling on its OWN interval (so it can run
  // alongside the controller update). Doesn't reset controller state.
  // Exclude a hung/offline agent from THIS rollout so it stops holding the bar at
  // "applying on next check-in…". Skipping only affects the console's completion
  // accounting — the update task stays queued, so a skipped host still applies
  // whenever it next reconnects; it just no longer blocks the operator here.
  function reevaluate(rows, s, total) {
    const updated = (rows || []).filter((a) => a.updated).length;
    const skippedActive = (rows || []).filter((a) => !a.updated && s.has(a.host)).length;
    return { updated, skippedActive, done: (updated + skippedActive) >= total };
  }
  function skipAgents(hosts) {
    const s = new Set(skippedRef.current);
    hosts.forEach((h) => s.add(h));
    skippedRef.current = s; setSkipped(s);
    setAgents((a) => {
      if (!a) return a;
      const { skippedActive, done } = reevaluate(agentRows, s, a.total);
      if (done && agentPollRef.current) {
        clearInterval(agentPollRef.current);
        agentsDoneRef.current = true;
        if (ctrlWaitingRef.current) { ctrlWaitingRef.current = false; logoutReload(); }
      }
      return { ...a, done, skipped: skippedActive };
    });
  }

  async function kickAgents() {
    agentsDoneRef.current = false;
    skippedRef.current = new Set(); setSkipped(new Set());
    const r = await api.updateAgents();
    const ver = r?.version, total = r?.queued || 0;
    setMsg(r?.message || `Agent update queued for ${total} host(s).`);
    if (!ver || !total) {
      // Nothing to roll out — don't make a pending controller sign-out wait.
      agentsDoneRef.current = true;
      if (ctrlWaitingRef.current) { ctrlWaitingRef.current = false; logoutReload(); }
      return;
    }
    setAgents({ total, updated: 0, ver, done: false, timedOut: false });
    const t0 = Date.now();
    if (agentPollRef.current) clearInterval(agentPollRef.current);
    const tick = async () => {
      try {
        const d = await api.agents();
        const list = (d.agents || []).map((a) => ({
          host: a.hostname || a.host_id, env: a.environment || "",
          updated: a.agent_version === ver,
        })).sort((x, y) => (x.updated - y.updated) || x.host.localeCompare(y.host));
        setAgentRows(list);
        const { updated, skippedActive, done } = reevaluate(list, skippedRef.current, total);
        const timedOut = !done && Date.now() - t0 > 240000;
        setAgents({ total, updated, ver, done, timedOut, skipped: skippedActive });
        if (done || timedOut) {
          clearInterval(agentPollRef.current);
          agentsDoneRef.current = true;
          // If the controller update already finished and is holding the
          // sign-out for us, release it now.
          if (ctrlWaitingRef.current) { ctrlWaitingRef.current = false; logoutReload(); }
        }
      } catch { /* transient — keep polling */ }
    };
    agentPollRef.current = setInterval(tick, 4000);
    tick();
  }

  async function startAgents() {
    setBusy(true); setErr(""); setMsg(""); setConfirm(null); setCtrl(null); setCtrlLog(""); setAgentRows(null); setAgents(null);
    try { await kickAgents(); } catch (e) { setErr(e.message); }
    finally { setBusy(false); }
  }

  // Combined: kick the agents first (their progress bar starts), then the
  // controller update runs alongside it. The controller restart signs you out;
  // agents keep applying in the background and finish on their own.
  async function startBoth() {
    setBusy(true); setErr(""); setMsg(""); setConfirm(null); setCtrl(null); setCtrlLog(""); setAgents(null); setAgentRows(null);
    try {
      await kickAgents();
      await startController({ keepAgents: true });
    } catch (e) { setErr(e.message); }
    finally { setBusy(false); }
  }

  // Restart the controller backend only (no update). The backend bounces while
  // this web console stays up, so the session survives — we just poll a
  // backend-backed endpoint until it answers again, then report "back".
  async function restartController() {
    setConfirm(null); setErr(""); setMsg(""); setRestart("restarting");
    try {
      await api.controllerRestart();
    } catch {
      // The restart tears down the in-flight request path, so a network error
      // here is expected, not a failure — fall through to polling.
    }
    const deadline = Date.now() + 60000;
    const poll = async () => {
      try {
        await api.controllerUpdateStatus();   // proxied to the backend: resolves once it's up
        setRestart("back");
        setTimeout(() => setRestart((r) => (r === "back" ? null : r)), 6000);
      } catch {
        if (Date.now() < deadline) setTimeout(poll, 2000);
        else setRestart("failed");
      }
    };
    setTimeout(poll, 3000);   // give systemd a moment to bounce it before polling
  }

  async function downloadLog() {
    try {
      const d = await api.controllerUpdateLog(0);   // 0 = full log
      const text = (d && d.log) || "";
      if (!text.trim()) { setErr("No update log yet — run a controller update first."); return; }
      const blob = new Blob([text], { type: "text/plain" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `sysible-update-${new Date().toISOString().replace(/[:.]/g, "-")}.log`;
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    } catch (e) { setErr(e.message); }
  }

  const Button = ({ which, label, start }) => (
    confirm === which ? (
      <>
        <button className="btn" onClick={start} disabled={busy}>
          {busy ? <span className="spin" /> : `Yes, ${label.toLowerCase()}`}
        </button>
        <button className="btn ghost" onClick={() => setConfirm(null)} disabled={busy}>Cancel</button>
      </>
    ) : (
      <button className="btn" onClick={() => { setErr(""); setMsg(""); setConfirm(which); }}>{label}</button>
    )
  );

  const showConsole = ctrl || ctrlLog;
  return (
    <div className="card" style={{ maxWidth: 680 }}>
      <strong>Software updates</strong>
      <p className="faint" style={{ marginTop: 8 }}>
        Update the controller in place (git pull → redeploy → restart) and push the current
        agent to every managed host. "Update controller + agents" does both — the agents'
        progress shows below while the controller updates. A controller update signs you out
        briefly; agents keep applying in the background.
      </p>

      <UpdatesAvailable avail={avail} checking={checking} onRecheck={checkUpdates} />

      <div className="row" style={{ gap: 8, marginTop: 6, flexWrap: "wrap" }}>
        <Button which="both" label="Update controller + agents" start={startBoth} />
        <Button which="controller" label="Update controller only" start={startController} />
        <Button which="agents" label="Update agents only" start={startAgents} />
      </div>

      <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
        <div className="faint" style={{ fontSize: 12, marginBottom: 6 }}>
          Console UI not reflecting new code (e.g. after a manual <code>git pull</code>)? Rebuild just the
          web console front end — no full update, no agent changes.
        </div>
        <button className="btn ghost sm" disabled={rebuilding || busy} onClick={rebuildUi}>
          {rebuilding ? <span className="spin" /> : "Rebuild web console"}</button>
        {rebuilding && <span className="faint" style={{ marginLeft: 8, fontSize: 12 }}>Building (can take a minute)…</span>}
        {rebuildMsg && <div className="ok-text" style={{ marginTop: 6, fontSize: 13 }}>{rebuildMsg}</div>}
      </div>
      {ctrl === "restarting" && (
        <div style={{ marginTop: 8 }}>
          <div className="faint" style={{ fontSize: 12 }}>Updating the controller… confirming the result (this can take 30–90 s).</div>
          <ProgressBar indeterminate />
        </div>
      )}
      {ctrl === "success" && (
        <div style={{ marginTop: 8 }}>
          <div className="ok-text" style={{ fontSize: 13 }}>✓ Controller updated{ctrlMsg ? ` — ${ctrlMsg}` : ""}
            {!ctrlWaitingRef.current && " Signing you out…"}</div>
        </div>
      )}
      {ctrl === "failed" && (
        <div style={{ marginTop: 8 }}>
          <div className="error-box" style={{ fontSize: 13 }}>✗ Update failed — {ctrlMsg}</div>
          <div className="faint" style={{ fontSize: 12, marginTop: 4 }}>
            Nothing was changed and you're still signed in. Fix the cause on the controller host, then try again.
          </div>
        </div>
      )}
      {ctrl === "unconfirmed" && (
        <div style={{ marginTop: 8 }}>
          <div className="faint" style={{ fontSize: 13 }}>⚠ {ctrlMsg}</div>
          <button className="btn sm" style={{ marginTop: 6 }}
                  onClick={async () => { try { await api.logout(); } catch { /* ignore */ } window.location.reload(); }}>
            Sign in again
          </button>
        </div>
      )}
      {showConsole && (
        <div style={{ marginTop: 8 }}>
          <div className="spread" style={{ marginBottom: 4 }}>
            <span className="faint" style={{ fontSize: 11 }}>Update output (run/last_update.log)</span>
            <span style={{ display: "flex", gap: 6 }}>
              <CopyButton text={() => ctrlLog || ""} label="Copy log" title="Copy the update output" />
              <button className="btn ghost sm" onClick={downloadLog}>Download log</button>
            </span>
          </div>
          <pre ref={logRef} style={{ margin: 0, maxHeight: 240, overflow: "auto", background: "#0d1117",
                 color: "#c9d1d9", border: "1px solid var(--border)", borderRadius: 8, padding: "8px 10px",
                 fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace", fontSize: 12, lineHeight: 1.5,
                 whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
            {ctrlLog || "Waiting for the controller to start the update…"}
          </pre>
        </div>
      )}

      {agents && (
        <div style={{ marginTop: 12 }}>
          <div className="spread" style={{ fontSize: 12 }}>
            <span className="faint">
              {agents.done ? (agents.skipped ? `✓ done — ${agents.skipped} skipped` : "✓ all agents updated")
                : agents.timedOut ? "still updating — offline hosts apply on reconnect"
                : "Updating agents…"}
            </span>
            <span className="faint">
              {agents.updated}{agents.skipped ? ` +${agents.skipped}` : ""} / {agents.total}
            </span>
          </div>
          <ProgressBar value={agents.updated + (agents.skipped || 0)} max={agents.total}
                       color={agents.done ? "#4ec07a" : undefined} />
        </div>
      )}
      {agentRows && agentRows.length > 0 && (() => {
        const pending = agentRows.filter((a) => !a.updated && !skipped.has(a.host));
        return (
        <div style={{ marginTop: 8 }}>
          {pending.length > 0 && (
            <div className="spread" style={{ fontSize: 11, marginBottom: 4 }}>
              <span className="faint">{pending.length} still applying</span>
              <button className="btn ghost sm" onClick={() => skipAgents(pending.map((a) => a.host))}>
                Skip {pending.length} pending
              </button>
            </div>
          )}
          <div style={{ maxHeight: 220, overflow: "auto", border: "1px solid var(--border)",
                        borderRadius: 8, padding: "6px 8px" }}>
          {agentRows.map((a) => {
            const isSkipped = !a.updated && skipped.has(a.host);
            return (
            <div key={a.host} className="spread" style={{ fontSize: 12, padding: "3px 0",
                 opacity: isSkipped ? 0.55 : 1 }}>
              <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <span className="dot" style={{ background: a.updated ? "#4ec07a"
                       : isSkipped ? "#6b7280" : "#e0a83a" }} />
                {a.host}{a.env ? <span className="faint" style={{ fontSize: 11 }}>{a.env}</span> : null}
              </span>
              <span style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <span className="faint">{a.updated ? "updated ✓"
                  : isSkipped ? "skipped" : "applying on next check-in…"}</span>
                {!a.updated && !isSkipped && (
                  <button className="btn ghost sm" style={{ padding: "1px 8px" }}
                          onClick={() => skipAgents([a.host])}>Skip</button>
                )}
              </span>
            </div>
            );
          })}
          </div>
        </div>
        );
      })()}

      <div className="row" style={{ marginTop: 12, gap: 8, alignItems: "center" }}>
        <button className="btn ghost sm" onClick={downloadLog}>Download last update log</button>
        <span className="faint" style={{ fontSize: 11 }}>the most recent controller update's full output</span>
      </div>
      <p className="faint" style={{ marginTop: 10, marginBottom: 0 }}>
        Tip: update the controller first, then update agents so hosts report the latest metrics.
      </p>

      <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid var(--border)" }}>
        <div className="spread" style={{ alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <div style={{ minWidth: 0 }}>
            <strong style={{ fontSize: 13 }}>Restart controller</strong>
            <div className="faint" style={{ fontSize: 12 }}>
              Bounce the backend service without updating — no shell needed. The console stays up;
              actions blip for a few seconds while it comes back.
            </div>
          </div>
          {restart !== "restarting" && (
            <div className="row" style={{ gap: 8 }}>
              <Button which="restart" label="Restart controller" start={restartController} />
            </div>
          )}
        </div>
        {restart === "restarting" && (
          <div style={{ marginTop: 8 }}>
            <div className="faint" style={{ fontSize: 12 }}>Restarting the controller… reconnecting.</div>
            <ProgressBar indeterminate />
          </div>
        )}
        {restart === "back" && <div className="ok-text" style={{ marginTop: 8, fontSize: 13 }}>✓ Controller is back.</div>}
        {restart === "failed" && (
          <div className="error-box" style={{ marginTop: 8, fontSize: 13 }}>
            The controller didn't answer within 60&nbsp;s. Check it on the host:
            <span className="mono"> systemctl status sysible-backend</span>.
          </div>
        )}
      </div>

      {msg && <div className="ok-text" style={{ marginTop: 10 }}>{msg}</div>}
      {err && <div className="error-box" style={{ marginTop: 10 }}>{err}</div>}
    </div>
  );
}

// "Updates available" banner at the top of Software updates: a compact read-out
// of whether the controller is behind its git remote and how many agents are on
// an older build than the controller ships. Purely informational — the action
// buttons below actually apply the updates.
function UpdatesAvailable({ avail, checking, onRecheck }) {
  const c = avail?.controller || {};
  const a = avail?.agents || {};
  // restart_needed: the checkout was updated on disk but the running backend
  // never reloaded it, so the box serves stale code and on-demand actions run
  // the OLD path (the "regenerate cert / mint bundle does nothing" trap). Treat
  // it as an actionable update so the card never shows a bare "up to date".
  const ctrlRestart = !!c.restart_needed;
  const ctrlBehind = (c.checked && c.available) || ctrlRestart;
  const agentsBehind = (a.outdated_count || 0) > 0;
  const anything = ctrlBehind || agentsBehind;
  // Colour the strip: green when confirmed all-current, amber when something's
  // behind, neutral while we couldn't fully check.
  const known = avail && (c.checked || a.current_version);
  const bg = anything ? "rgba(224,168,58,0.10)" : known ? "rgba(78,192,122,0.10)" : "var(--panel-2, rgba(255,255,255,0.02))";
  const border = anything ? "#e0a83a" : known ? "#4ec07a" : "var(--border)";

  return (
    <div style={{ marginTop: 12, marginBottom: 4, background: bg, border: `1px solid ${border}`,
                  borderRadius: 8, padding: "8px 12px" }}>
      <div className="spread" style={{ alignItems: "center" }}>
        <strong style={{ fontSize: 13 }}>
          {avail == null ? "Checking for updates…"
            : anything ? "Updates available"
            : known ? "✓ Up to date" : "Update status"}
        </strong>
        <button className="btn ghost sm" onClick={onRecheck} disabled={checking}>
          {checking ? <span className="spin" /> : "Re-check"}
        </button>
      </div>
      {avail != null && (
        <div style={{ fontSize: 12, marginTop: 6, display: "grid", gap: 3 }}>
          {/* Controller */}
          {ctrlRestart ? (
            <span><span className="dot" style={{ background: "#e0a83a", marginRight: 6 }} />
              A controller update was pulled but isn’t live yet — <strong>restart the backend to apply it</strong>
              {c.running_commit ? <span className="faint"> (running {c.running_commit})</span> : null}</span>
          ) : c.checked ? (
            c.available
              ? <span><span className="dot" style={{ background: "#e0a83a", marginRight: 6 }} />
                  A controller update is available{c.branch ? ` on ${c.branch}` : ""}
                  {c.current && c.latest ? <span className="faint"> ({c.current} → {c.latest})</span> : null}</span>
              : <span><span className="dot" style={{ background: "#4ec07a", marginRight: 6 }} />
                  Controller is current{c.current ? <span className="faint"> ({c.current})</span> : null}</span>
          ) : (
            <span className="faint"><span className="dot" style={{ background: "var(--text-faint)", marginRight: 6 }} />
              Controller: couldn't check{c.reason ? ` — ${c.reason}` : ""}
              {c.current ? ` (at ${c.current})` : ""}</span>
          )}
          {/* Agents. With auto-update on, an older build means "hasn't checked in
              and applied it YET" — not "waiting for you to press a button", so
              say that instead of nagging. */}
          {agentsBehind
            ? <span><span className="dot" style={{ background: "#e0a83a", marginRight: 6 }} />
                <strong>{a.outdated_count}</strong> of {a.total} agent{a.total === 1 ? "" : "s"} on an older build
                {a.auto_update ? <span className="faint"> — updating automatically on check-in</span> : null}</span>
            : <span><span className="dot" style={{ background: "#4ec07a", marginRight: 6 }} />
                {a.total ? `All ${a.total} agent${a.total === 1 ? "" : "s"} on the current build` : "No agents enrolled"}</span>}
          {a.unknown_count ? (
            <span className="faint" style={{ marginLeft: 18 }}>
              {a.unknown_count} host{a.unknown_count === 1 ? " hasn't" : "s haven't"} reported a version yet</span>
          ) : null}
        </div>
      )}
    </div>
  );
}

function MyAccount() {
  const [cur, setCur] = useState(""); const [nu, setNu] = useState("");
  const [np, setNp] = useState(""); const [np2, setNp2] = useState("");
  const [err, setErr] = useErr(); const [msg, setMsg] = useState("");
  async function save() {
    setErr(""); setMsg("");
    if (np && np !== np2) { setErr("New passwords don't match."); return; }
    if (!cur) { setErr("Enter your current password to confirm."); return; }
    try { await api.changeMyCredentials(cur, nu.trim(), np); setMsg("Credentials updated."); setCur(""); setNp(""); setNp2(""); }
    catch (e) { setErr(e.message); }
  }
  return (
    <div className="card" style={{ maxWidth: 460 }}>
      <strong>Change My Own Credentials</strong>
      <label className="field"><span>Current password</span><input type="password" value={cur} onChange={(e) => setCur(e.target.value)} /></label>
      <label className="field"><span>New username (optional)</span><input value={nu} onChange={(e) => setNu(e.target.value)} /></label>
      <label className="field"><span>New password (optional)</span><input type="password" value={np} onChange={(e) => setNp(e.target.value)} /></label>
      <label className="field"><span>Confirm new password</span><input type="password" value={np2} onChange={(e) => setNp2(e.target.value)} /></label>
      <button className="btn" style={{ marginTop: 14 }} onClick={save}>Save My Credentials</button>
      {msg && <div className="ok-text" style={{ marginTop: 8 }}>{msg}</div>}
      {err && <div className="error-box">{err}</div>}
    </div>
  );
}

// What a trust-certificate push actually did, per host. Rendered where the
// button is, not as a toast: the run is slow, the answer is long, and the only
// part that matters is which hosts did NOT take it.
function TrustPushReport({ r, onClose }) {
  const rows = r.results || [];
  const bad = rows.filter((x) => !x.ok);
  return (
    <div className="card" style={{ marginTop: 10, borderLeft: `3px solid var(--${bad.length ? "red" : "accent"})` }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
        <strong>Pushed to {r.pushed} of {r.total}</strong>
        {bad.length > 0 && <span className="error-text">{bad.length} did not take it</span>}
        <button className="btn sm ghost" style={{ marginLeft: "auto" }} onClick={onClose}>Dismiss</button>
      </div>
      {r.fingerprint &&
        <div className="faint mono" style={{ fontSize: 11, marginTop: 6, wordBreak: "break-all" }}>
          {r.fingerprint}
        </div>}
      {bad.length > 0 &&
        <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 8 }}>
          {bad.map((x) => {
            const lines = String(x.detail || "").split("\n").filter((l) => l.trim());
            const why = lines.length ? lines[lines.length - 1] : "no output";
            return (
              <div key={x.host_id}>
                <span className="mono">{x.host}</span>
                <div className="faint" style={{ fontSize: 12, lineHeight: 1.5 }}>{why}</div>
                {lines.length > 1 &&
                  <details style={{ marginTop: 4 }}>
                    <summary className="faint" style={{ fontSize: 12, cursor: "pointer" }}>What the host said</summary>
                    <pre className="log" style={{ marginTop: 6, maxHeight: 220, overflow: "auto" }}>{x.detail}</pre>
                  </details>}
              </div>
            );
          })}
        </div>}
      {bad.length === 0 &&
        <div className="faint" style={{ fontSize: 12, marginTop: 6 }}>
          Every host now trusts this certificate and its agent has been restarted.
        </div>}
    </div>
  );
}

function Tls() {
  const [info, setInfo] = useState(null);
  const [cert, setCert] = useState(null); const [key, setKey] = useState(null); const [chain, setChain] = useState(null);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState(""); const [busy, setBusy] = useState(false);
  // The last push's per-host answer. "14 of 16" cannot say which two still
  // trust the old certificate, and those two are the whole point.
  const [push, setPush] = useState(null); const [pushing, setPushing] = useState(false);
  function load() { api.tlsInfo().then(setInfo).catch((e) => setErr(e.message)); }
  useEffect(() => { load(); }, []);

  async function pushTrust() {
    // Replacing what a host trusts about this controller is also the channel
    // you would use to put it right, so it is asked for rather than assumed.
    if (!window.confirm(
      "Push this controller's trust certificate to every enrolled host?\n\n" +
      "Each host gets the certificate written to /etc/sysible/controller.crt " +
      "using the sudo password stored for your account, and its agent is " +
      "restarted so it picks the new anchor up.\n\n" +
      "A host whose certificate cannot be written keeps the one it has.")) return;
    setPushing(true); setErr(""); setMsg(""); setPush(null);
    try {
      const r = await api.distributeTrustCert([]);
      setPush(r);
    } catch (e) { setErr(e.message); }
    finally { setPushing(false); }
  }
  async function install(e) {
    e.preventDefault();
    // Enrolled agents PIN the controller's current certificate. Replacing it and
    // restarting will break TLS verification for every already-enrolled agent
    // until the new trust bundle is redistributed to them out-of-band. Make the
    // operator acknowledge that before proceeding — this is otherwise a silent
    // fleet-wide outage.
    if (!window.confirm(
      "Replacing the controller certificate will break the connection for ALL " +
      "already-enrolled agents until you redistribute the new trust bundle to them.\n\n" +
      "After installing, download the Trust Certificate and push it to every host " +
      "(e.g. re-run the agent bundle, or copy it to the pinned cert path), then restart " +
      "the controller.\n\nContinue?")) return;
    setBusy(true); setErr(""); setMsg("");
    try { await api.installCertificate(cert, key, chain); setMsg("Certificate installed. Use \u201cPush to all hosts\u201d above to give every host the new anchor, then restart the controller for it to take effect."); load(); }
    catch (e2) { setErr(e2.message); }
    finally { setBusy(false); }
  }
  return (
    <div style={{ maxWidth: 560 }}>
      <div className="card" style={{ marginBottom: 16 }}>
        <div className="spread"><strong>Current TLS certificate</strong><button className="btn ghost sm" onClick={load}>Refresh</button></div>
        <div style={{ fontSize: 12.5, marginTop: 8 }}>
          {!info ? <span className="muted">Loading…</span>
            : info.installed === false ? <span className="muted">No certificate installed.</span>
            : (
              <>
                <InfoRow label="Common name" value={cnOf(info.subject)} />
                <InfoRow label="Subject" value={info.subject || "—"} />
                <InfoRow label="Issuer" value={info.issuer || "—"} />
                <InfoRow label="Expires" value={fmtDate(info.not_valid_after)} />
                {info.days_remaining !== undefined && info.days_remaining !== null &&
                  <InfoRow label="Days remaining" value={String(info.days_remaining)} />}
                {info.is_self_signed !== undefined &&
                  <InfoRow label="Self-signed" value={info.is_self_signed ? "Yes" : "No"} />}
                {info.sha256_fingerprint &&
                  <InfoRow label="SHA-256 fingerprint" value={info.sha256_fingerprint} />}
                {info.sha256_fingerprint && info.is_self_signed &&
                  <div className="faint" style={{ fontSize: 12, marginTop: 6 }}>
                    Read this fingerprint out-of-band to confirm agents and browsers pinned the
                    genuine self-signed certificate. It changes when the certificate is
                    regenerated or replaced — redistribute the trust bundle afterwards.
                  </div>}
              </>
            )}
        </div>
        <div style={{ display: "flex", gap: 8, marginTop: 10, flexWrap: "wrap" }}>
          <a className="btn sm ghost" href={api.trustCertUrl()}>Download Trust Certificate</a>
          {/* The thing the warning below used to tell the operator to do by
              hand, at the exact moment the fleet has stopped talking to the
              controller. One request, one dispatch per host, in parallel. */}
          <button className="btn sm" onClick={pushTrust} disabled={pushing}>
            {pushing ? <span className="spin" /> : "Push to all hosts"}
          </button>
        </div>
        {push && <TrustPushReport r={push} onClose={() => setPush(null)} />}
      </div>
      <form className="card" onSubmit={install}>
        <strong>Install Custom Certificate</strong>
        <p className="faint" style={{ marginTop: 4 }}>Upload a certificate + private key (and optional chain) to replace the self-signed cert.</p>
        <div className="error-box" style={{ marginTop: 8 }} role="note">
          ⚠ Enrolled agents pin the current certificate. After replacing it, use
          <b> Push to all hosts</b> above to give every host the new anchor, then restart the
          controller — otherwise agents will fail to connect until they have it.
        </div>
        <label className="field"><span>Certificate (.crt/.pem) *</span><input type="file" onChange={(e) => setCert(e.target.files[0] || null)} /></label>
        <label className="field"><span>Private key (.key) *</span><input type="file" onChange={(e) => setKey(e.target.files[0] || null)} /></label>
        <label className="field"><span>Chain (optional)</span><input type="file" onChange={(e) => setChain(e.target.files[0] || null)} /></label>
        <button className="btn" style={{ marginTop: 14 }} disabled={busy || !cert || !key}>{busy ? <span className="spin" /> : "Install Certificate"}</button>
        {msg && <div className="ok-text" style={{ marginTop: 8 }}>{msg}</div>}
        {err && <div className="error-box">{err}</div>}
      </form>
    </div>
  );
}

function EnrollAllowlist() {
  const [entries, setEntries] = useState(null);
  const [cidr, setCidr] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useErr(); const [msg, setMsg] = useState("");

  const load = () => api.enrollAllowlist()
    .then((d) => setEntries(d.entries || []))
    .catch((e) => setErr(e.message));
  useEffect(() => { load(); }, []);

  async function add(e) {
    e.preventDefault();
    const c = cidr.trim();
    if (!c) return;
    setErr(""); setMsg(""); setBusy(true);
    try {
      const d = await api.addEnrollAllowlist(c, note.trim());
      setEntries(d.entries || []);
      setMsg(`Added ${c}.`); setCidr(""); setNote("");
    } catch (e2) { setErr(e2.message); } finally { setBusy(false); }
  }

  async function remove(entry) {
    if (!window.confirm(`Remove ${entry.cidr} from the enrollment allowlist?`
      + ((entries && entries.length === 1)
        ? "\n\nThis is the last entry — removing it re-opens enrollment to ALL source networks (a valid token is still required)."
        : ""))) return;
    setErr(""); setMsg("");
    try {
      const d = await api.removeEnrollAllowlist(entry.id);
      setEntries(d.entries || []);
      setMsg(`Removed ${entry.cidr}.`);
    } catch (e) { setErr(e.message); }
  }

  const open = entries && entries.length === 0;

  return (
    <div className="card" style={{ maxWidth: 640 }}>
      <strong>Enrollment Access — source IP allowlist</strong>
      <div className="faint" style={{ marginTop: 6 }}>
        Restrict which source networks may enroll a NEW host on <code>/agents/enroll</code>.
        A one-time enrollment token is still required on top of this — the allowlist just
        narrows <em>where</em> a token may be presented from, so a leaked bundle can't enroll
        from an off-subnet source. Already-enrolled agents (heartbeat/tasks) are unaffected.
        The controller (loopback) is always allowed.
      </div>

      {entries === null ? (
        <div className="muted" style={{ marginTop: 10 }}>Loading…</div>
      ) : (
        <>
          <div style={{ marginTop: 12, padding: "8px 12px", borderRadius: 6,
            border: "1px solid " + (open ? "#e0a83a" : "#3a8f5a"),
            background: open ? "rgba(224,168,58,0.12)" : "rgba(58,143,90,0.12)" }}>
            {open
              ? "⚠ Allowlist is EMPTY — any source with a valid token can enroll. Add a CIDR to restrict it."
              : `🔒 Restricted — only the ${entries.length} network(s) below (plus loopback) may enroll.`}
          </div>

          {entries.length > 0 && (
            <table className="tbl" style={{ marginTop: 12, width: "100%" }}>
              <thead><tr><th>CIDR / IP</th><th>Note</th><th></th></tr></thead>
              <tbody>
                {entries.map((en) => (
                  <tr key={en.id}>
                    <td><code>{en.cidr}</code></td>
                    <td className="muted">{en.note || "—"}</td>
                    <td style={{ textAlign: "right" }}>
                      <button className="btn sm danger" onClick={() => remove(en)}>Remove</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          <form onSubmit={add} style={{ marginTop: 14, display: "flex", gap: 8, flexWrap: "wrap", alignItems: "flex-end" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: 4 }}>
              <span className="faint">CIDR or IP</span>
              <input value={cidr} onChange={(e) => setCidr(e.target.value)}
                placeholder="192.168.8.0/24" style={{ width: 200 }} />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: 4, flex: 1, minWidth: 160 }}>
              <span className="faint">Note (optional)</span>
              <input value={note} onChange={(e) => setNote(e.target.value)}
                placeholder="e.g. lab subnet" />
            </label>
            <button className="btn" type="submit" disabled={busy || !cidr.trim()}>
              {busy ? <span className="spin" /> : "Add"}
            </button>
          </form>
          <div className="faint" style={{ marginTop: 8 }}>
            Accepts IPv4/IPv6 CIDRs or a bare IP (stored as a /32 or /128). For behind-a-bastion
            hosts, allow the <em>relay's</em> address — the controller sees the tunnel peer, not the agent.
          </div>
        </>
      )}

      {msg && <div className="ok-box" style={{ marginTop: 10 }}>{msg}</div>}
      {err && <div className="error-box" style={{ marginTop: 10 }}>{err}</div>}
    </div>
  );
}

function License() {
  const [cfg, setCfg] = useState(null);
  const [err, setErr] = useErr();
  useEffect(() => { api.license().then(setCfg).catch((e) => setErr(e.message)); }, []);
  return (
    <div className="card" style={{ maxWidth: 460 }}>
      <strong>License</strong>
      {!cfg ? <div className="muted" style={{ marginTop: 8 }}>Loading…</div> : (
        <div style={{ marginTop: 8 }}>
          <InfoRow label="Edition" value={cfg.edition || "Community"} />
          {cfg.plan && <InfoRow label="Plan" value={cfg.plan} />}
          {(cfg.expiry || cfg.expires_at || cfg.valid_until) &&
            <InfoRow label="Expires" value={fmtDate(cfg.expiry || cfg.expires_at || cfg.valid_until)} />}
          <InfoRow label="License key" value={cfg.license_key ? "Entered" : "Not entered"} />
        </div>
      )}
      <div className="faint" style={{ marginTop: 8 }}>This is the Community edition. License entry applies to paid editions.</div>
      {err && <div className="error-box">{err}</div>}
    </div>
  );
}

function Audit() {
  const [rows, setRows] = useState([]);
  const [err, setErr] = useErr();
  useEffect(() => { api.auditLog(200).then((d) => setRows(d.audit || [])).catch((e) => setErr(e.message)); }, []);
  if (err) return <div className="error-box">{err}</div>;
  if (rows.length === 0) return <div className="empty">No audit entries.</div>;
  return (
    <div style={{ overflowX: "auto" }}>
    <table>
      <thead><tr><th>Time</th><th>Actor</th><th>Action</th><th>Target</th></tr></thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={r.id ?? i}>
            <td className="faint mono">{fmtDate(r.timestamp || r.time)}</td>
            <td>{r.actor || r.admin || ""}</td>
            <td>{r.action || r.event || ""}</td>
            <td>{r.target || r.detail || r.username || ""}</td>
          </tr>
        ))}
      </tbody>
    </table>
    </div>
  );
}

// Offload the activity log to a syslog server.
//
// Asked for as "I should also be able to offload those logs to a syslog server
// or something". Nothing here sends inline with an operator's action: the
// controller runs a forwarder that reads committed rows by id and keeps a
// cursor, so a collector that is down delays the offload and never the work,
// and never loses a row.
//
// Two things on this screen are deliberately blunt. A UDP send cannot fail, so
// a successful test over UDP proves only that the kernel took the datagram —
// the controller says so in its own words and they are shown verbatim rather
// than replaced with a green tick. And switching the offload ON asks WHERE to
// start, because the alternative is silently choosing between losing the
// retained history and flooding a SIEM with months of it.
const OFFLOAD_SOURCES = [
  ["user", "People", "Actions an operator took."],
  ["schedule", "Scheduled", "Unattended runs the scheduler started."],
  ["api", "API", "Key-only calls with no operator identity."],
  ["automation", "Automation", "The controller's own read-only sweeps."],
];

// MAKE THE COLLECTOR, instead of assuming somebody else already has.
//
// Asked for as "Make something where I can 'prepare' a logging server". The
// panel beside this one could already send the activity log to a syslog
// collector -- a Host field, a Transport, a Test button -- and nothing in the
// product could make one, in a console whose entire job is preparing Linux
// hosts. So the shipped feature quietly assumed a SIEM.
//
// IT FILLS THE HOST FIELD AND STOPS. One button that installs a daemon on a
// host AND redirects the audit trail to it is two decisions wearing one
// label; the operator still presses Save.
function PrepareLogServer({ protocol, port, onPrepared }) {
  const [hosts, setHosts] = useState([]);
  const [host, setHost] = useState("");
  const [busy, setBusy] = useState(false);
  const [report, setReport] = useState(null);
  const [err, setErr] = useErr();

  useEffect(() => {
    api.hosts().then((d) => setHosts(d.hosts || [])).catch((e) => setErr(e.message));
  }, [setErr]);

  // Honest about what it will not do, rather than failing at the far end.
  const tls = protocol === "tls";

  async function prepare() {
    setErr(""); setReport(null); setBusy(true);
    try {
      const r = await api.prepareLogServer({ host, protocol, port });
      setReport(r);
      if (r && r.ok && r.address) onPrepared(r.address);
    } catch (e) { setErr(e.message); }
    finally { setBusy(false); }
  }

  return (
    <div className="panel">
      <div className="section-title" style={{ marginTop: 0 }}>Prepare a log server</div>
      <div className="faint" style={{ fontSize: 12, marginBottom: 10 }}>
        Turns one of your own hosts into the collector: installs rsyslog, sets it
        to receive on the transport and port above, files what arrives under
        <span className="mono"> /var/log/sysible/remote/&lt;host&gt;/</span>, rotates
        it weekly, and opens the port if ufw or firewalld is running. It uses the
        sudo password stored for that host.
      </div>
      <label>
        <span className="faint">Host</span>
        <select value={host} onChange={(e) => setHost(e.target.value)}>
          <option value="">Choose a host…</option>
          {hosts.map((h) => (
            <option key={h.id} value={h.id}>
              {h.label || h.id}{h.address ? ` — ${h.address}` : ""}
            </option>
          ))}
        </select>
      </label>
      {tls && (
        <div className="warn-box" style={{ marginTop: 10, fontSize: 12 }}>
          Transport is set to TLS. Preparing a TLS collector would mean putting a
          server certificate and private key on that host, which is not a
          decision for one button — prepare it for TCP and add TLS to its rsyslog
          by hand.
        </div>
      )}
      {err && <div className="error-box" style={{ marginTop: 10 }}>{err}</div>}
      <button className="btn" style={{ marginTop: 12 }}
              onClick={prepare} disabled={busy || !host || tls}>
        {busy ? "Preparing…" : "Prepare this host"}
      </button>
      {report && (
        <div className={report.ok ? "ok-box" : "error-box"} style={{ marginTop: 12 }}>
          <div>
            <b>{report.host}</b>{" "}
            {report.ok
              ? `is receiving ${report.protocol} on ${report.port}.`
              : "was not prepared."}
          </div>
          {/* THE HOST'S OWN WORDS, not a summary of them. Which firewall it
              found, whether a socket is actually listening, and -- when it
              failed -- what the package manager or rsyslog said. */}
          {report.detail && (
            <pre className="mono" style={{
              fontSize: 12, whiteSpace: "pre-wrap", marginTop: 8, marginBottom: 0,
            }}>{report.detail}</pre>
          )}
          {report.ok && report.address && (
            <div className="faint" style={{ fontSize: 12, marginTop: 8 }}>
              Host filled in as {report.address} — press Save to start forwarding
              there.
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function LogOffload() {
  const [cfg, setCfg] = useState(null);
  const [state, setState] = useState(null);
  const [err, setErr] = useErr();
  const [msg, setMsg] = useState("");
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [startAt, setStartAt] = useState("now");
  // Separate from `cfg`: an empty setting and a setting still arriving must not
  // render the same way.
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(() => {
    api.logForwarding()
      .then((d) => { setCfg(d.config || {}); setState(d); })
      .catch((e) => setErr(e.message))
      .finally(() => setLoaded(true));
  }, [setErr]);
  useEffect(load, [load]);

  if (!loaded) return <div className="empty"><span className="spin" /> Loading…</div>;
  if (err && !cfg) return <div className="error-box">{err}</div>;
  if (!cfg) return <div className="empty">Log offload is not available on this controller.</div>;

  const set = (k, v) => setCfg({ ...cfg, [k]: v });
  const toggleSource = (k) => {
    const have = new Set(cfg.sources || []);
    if (have.has(k)) have.delete(k); else have.add(k);
    set("sources", [...have]);
  };
  const body = () => ({ ...cfg, start_at: startAt });

  async function save() {
    setErr(""); setMsg(""); setSaving(true);
    try {
      await api.setLogForwarding(body());
      setMsg("Saved.");
      load();
    } catch (e) { setErr(e.message); }
    finally { setSaving(false); }
  }

  async function test() {
    setErr(""); setMsg(""); setTesting(true);
    try {
      const r = await api.testLogForwarding({ ...cfg, start_at: "" });
      // The controller's own words about what the send proves. NOT replaced
      // with "Test succeeded": over UDP that would be a lie about delivery.
      if (r && r.ok) setMsg(r.detail || "Sent.");
      else setErr((r && r.error) || "The test did not send.");
    } catch (e) { setErr(e.message); }
    finally { setTesting(false); }
  }

  const tcpish = cfg.protocol === "tcp" || cfg.protocol === "tls";
  return (
    <div className="settings-cols">
      <div className="panel">
        <div className="section-title" style={{ marginTop: 0 }}>Syslog server</div>
        <label className="checkrow">
          <input type="checkbox" checked={!!cfg.enabled}
                 onChange={(e) => set("enabled", e.target.checked)} />
          <span>Forward the activity log to a syslog server</span>
        </label>
        <div className="form-row">
          <label>
            <span className="faint">Host</span>
            <input value={cfg.host || ""} placeholder="siem.example.com"
                   onChange={(e) => set("host", e.target.value)} />
          </label>
          <label style={{ maxWidth: 120 }}>
            <span className="faint">Port</span>
            <input type="number" min="1" max="65535" value={cfg.port ?? 514}
                   onChange={(e) => set("port", Number(e.target.value))} />
          </label>
        </div>
        <div className="form-row">
          <label>
            <span className="faint">Transport</span>
            <select value={cfg.protocol || "udp"} onChange={(e) => set("protocol", e.target.value)}>
              <option value="udp">UDP (514) — fire and forget</option>
              <option value="tcp">TCP — delivery is acknowledged</option>
              <option value="tls">TLS — acknowledged and encrypted</option>
            </select>
          </label>
          <label>
            <span className="faint">Format</span>
            <select value={cfg.format || "rfc5424"} onChange={(e) => set("format", e.target.value)}>
              <option value="rfc5424">RFC 5424 (structured — carries the row id)</option>
              <option value="rfc3164">RFC 3164 (BSD — plain text only)</option>
            </select>
          </label>
        </div>
        {tcpish && (
          <label>
            <span className="faint">Framing</span>
            <select value={cfg.framing || "octet-counted"}
                    onChange={(e) => set("framing", e.target.value)}>
              <option value="octet-counted">Octet counted (RFC 6587) — unambiguous</option>
              <option value="newline">Newline delimited — what plain-text collectors expect</option>
            </select>
          </label>
        )}
        {cfg.protocol === "tls" && (
          <>
            <label className="checkrow">
              <input type="checkbox" checked={cfg.verify_tls !== false}
                     onChange={(e) => set("verify_tls", e.target.checked)} />
              <span>Verify the collector's certificate</span>
            </label>
            {cfg.verify_tls === false && (
              <div className="faint" style={{ fontSize: 12 }}>
                The audit trail will be sent to whatever answers at that address,
                unverified. Use a CA file instead where you can.
              </div>
            )}
            <label>
              <span className="faint">CA file on the controller (optional)</span>
              <input value={cfg.ca_file || ""} placeholder="/etc/ssl/certs/siem-ca.pem"
                     onChange={(e) => set("ca_file", e.target.value)} />
            </label>
          </>
        )}
        <div className="form-row">
          <label>
            <span className="faint">Application name</span>
            <input value={cfg.app_name || ""} maxLength={48}
                   onChange={(e) => set("app_name", e.target.value)} />
          </label>
          <label style={{ maxWidth: 140 }}>
            <span className="faint">Facility</span>
            <input type="number" min="0" max="23" value={cfg.facility ?? 13}
                   onChange={(e) => set("facility", Number(e.target.value))} />
          </label>
        </div>

        <div className="section-title">What to forward</div>
        <div className="faint" style={{ fontSize: 12, marginBottom: 6 }}>
          Nothing ticked means every class of caller. The controller's own
          read-only sweeps run against every host on every dashboard load, so
          most deployments want them left out.
        </div>
        {OFFLOAD_SOURCES.map(([k, label, help]) => (
          <label className="checkrow" key={k} title={help}>
            <input type="checkbox" checked={(cfg.sources || []).includes(k)}
                   onChange={() => toggleSource(k)} />
            <span>{label} <span className="faint">— {help}</span></span>
          </label>
        ))}

        <div className="section-title">Start from</div>
        <label>
          <select value={startAt} onChange={(e) => setStartAt(e.target.value)}>
            <option value="now">The next entry (leave the retained history behind)</option>
            <option value="all">Everything still retained (may be a lot)</option>
            <option value="">Where it left off (don't move the cursor)</option>
          </select>
        </label>

        {err && <div className="error-box" style={{ marginTop: 10 }}>{err}</div>}
        {msg && <div className="ok-box" style={{ marginTop: 10 }}>{msg}</div>}
        <div className="spread" style={{ marginTop: 14 }}>
          <button className="btn" onClick={save} disabled={saving}>
            {saving ? "Saving…" : "Save"}
          </button>
          <button className="btn ghost" onClick={test} disabled={testing || !cfg.host}>
            {testing ? "Sending…" : "Send a test message"}
          </button>
        </div>
      </div>

      <div className="panel">
        <div className="section-title" style={{ marginTop: 0 }}>Is anything leaving?</div>
        {/* The numbers that answer it. "Sent 40000" alone says nothing; the
            backlog is what tells an operator the offload is keeping up. */}
        <div className="kv"><span className="faint">Forwarded so far</span>
          <span>{state?.sent ?? 0}</span></div>
        <div className="kv"><span className="faint">Waiting to be sent</span>
          <span>{state?.behind ?? 0}</span></div>
        <div className="kv"><span className="faint">Last sent</span>
          <span>{state?.last_sent_at ? fmtDate(state.last_sent_at) : "never"}</span></div>
        <div className="kv"><span className="faint">Cursor</span>
          <span className="mono">{state?.cursor_id ?? 0} of {state?.newest_id ?? 0}</span></div>
        {state?.last_error
          ? <div className="error-box" style={{ marginTop: 10 }}>
              <div><b>Last error</b> {state.last_error_at ? `· ${fmtDate(state.last_error_at)}` : ""}</div>
              <div className="mono" style={{ fontSize: 12 }}>{state.last_error}</div>
              <div className="faint" style={{ fontSize: 12, marginTop: 6 }}>
                The entries it could not send are still queued — the cursor does
                not move past a failure.
              </div>
            </div>
          : <div className="faint" style={{ fontSize: 12, marginTop: 10 }}>
              No send has failed.
            </div>}
        <button className="btn ghost sm" style={{ marginTop: 12 }} onClick={load}>Refresh</button>
        <div className="faint" style={{ fontSize: 12, marginTop: 14 }}>
          Retention here is by row count (SYSIBLE_ACTIVITY_LOG_MAX_ROWS, 500000 by
          default). Once a collector owns the long-term copy you can set it to 0
          and let the controller keep only what the console needs.
        </div>
      </div>

      <PrepareLogServer protocol={cfg.protocol || "udp"} port={cfg.port ?? 514}
                        onPrepared={(address) => set("host", address)} />
    </div>
  );
}
