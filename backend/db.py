import contextlib
import hashlib
import secrets
import hmac
import ipaddress
import json
import os
import sqlite3
import threading
import time
from pathlib import Path


def _token_at_rest(token):
    """Key session/bearer tokens by their SHA-256 at rest so the DB never holds a
    directly-replayable credential. The raw token is returned to the client once
    (admin: Fernet-encrypted in the cookie; portal: the session cookie) and only its
    hash is stored/looked-up here. A leaked DB snapshot (backup, file disclosure, a SQL
    read primitive) then yields no usable live sessions. Upgrade note: tokens minted
    before this change no longer resolve, so existing sessions must re-login once."""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()

# =========================================================
# DATABASE LOCATION
# =========================================================
BASE_DIR = Path(__file__).resolve().parent
# SYSIBLE_DB_PATH relocates the SQLite database off the code tree — needed for
# containers (mount it on a persistent volume, e.g. /data/sysible.db) so the DB
# survives image rebuilds. Defaults to the in-repo path for a native install.
DB_PATH = Path(os.getenv("SYSIBLE_DB_PATH", str(BASE_DIR / "sysible.db")))

# How many activity-log rows to retain (0 = never trim; let a SIEM own
# retention). Default ~months of history rather than the old 5000-row cap that
# silently dropped recent activity on a busy fleet.
try:
    _ACTIVITY_LOG_MAX_ROWS = int(os.getenv("SYSIBLE_ACTIVITY_LOG_MAX_ROWS", "500000"))
except ValueError:
    _ACTIVITY_LOG_MAX_ROWS = 500000


# ---------------------------------------------------------------------------
# metric_samples retention (see the table definition in init_db)
#
# This table is ROLLING HISTORY, not a record: it exists so the host page can
# draw CPU/memory/load/disk over time, and every row in it is throwaway. The
# three knobs below are what keep it from growing without bound, and they are
# read on every compaction rather than at import so a deployment can change them
# with an environment variable and a restart.
#
#   WINDOW  how far back the charts go. Anything older is deleted outright.
#   FINE    how much of that window keeps every sample exactly as reported.
#   BUCKET  the bucket width everything older than FINE is averaged into.
#
# At the defaults (7d / 6h / 15m) and the agent's 60s metrics interval, one host
# costs ~360 full-resolution rows plus ~650 bucket rows — a bit over 1000, flat,
# however long the host stays enrolled. The alternative, keeping 7 days at full
# resolution, is 10,080 rows per host and ten times that on disk for history
# nobody reads at that zoom.
# ---------------------------------------------------------------------------
def _env_seconds(name, default):
    try:
        v = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    # A zero or negative window would mean "delete everything on every write".
    # Treat it as "use the default" rather than as an instruction to keep no
    # history at all; switching the charts off is not an env-var's job.
    return float(default) if v <= 0 else v


def metrics_window_seconds():
    """How much history the charts may show (and the table may hold)."""
    return _env_seconds("SYSIBLE_METRICS_WINDOW", 7 * 24 * 3600)


def metrics_fine_seconds():
    """How much of the newest history stays at full (per-heartbeat) resolution."""
    return _env_seconds("SYSIBLE_METRICS_FINE_WINDOW", 6 * 3600)


def metrics_bucket_seconds():
    """Bucket width that older samples are averaged down into."""
    return _env_seconds("SYSIBLE_METRICS_BUCKET", 900)


# The scalar series the charts draw, in the order the table stores them. Kept as
# one list so the schema, the insert, the read and the downsampler cannot
# disagree about which columns exist — they all derive from this.
METRIC_FIELDS = ("cpu", "mem", "swap", "disk", "load1",
                 "net_rx", "net_tx", "io_r", "io_w", "procs")
# Fields that are whole numbers (percentages and counts). Averaging a bucket
# produces a float, and these are rounded back so a downsampled disk reading is
# 41, not 40.99999999999999.
_METRIC_INT_FIELDS = frozenset(("mem", "swap", "disk", "procs"))


def _connect():
    """Single choke point for every DB connection in this file (was
    `sqlite3.connect(DB_PATH)` repeated ~25 times with no timeout/journal
    settings at all).

    Default SQLite uses a rollback journal: any write holds an exclusive
    lock on the *whole* database file for its transaction, blocking
    every other reader and writer - even ones touching unrelated
    tables. That's a poor fit here, since heartbeats land every ~1.5s
    per enrolled agent (host_agent/agent.py's POLL_INTERVAL) racing
    against task queueing/results and whatever the GUI is doing, all
    against this one file. Under real concurrency that surfaces as
    "database is locked": on the agent side, a heartbeat that hits the
    backend mid-write gets back a 500, which heartbeat() in agent.py
    catches and logs as "[agent] heartbeat failed: ...". That's almost
    certainly what was being reported as "the heartbeat keeps failing" -
    and it would only get worse after speeding up the agent's poll
    interval (more frequent heartbeats = more contention), so fixing
    this here too matters.

    WAL mode (set per-connection below; a no-op once the DB file is
    already in WAL mode, which persists across connections/restarts)
    fixes the bulk of it: readers no longer block writers or vice versa,
    so only writer-vs-writer contention is still serialized - and each
    write here is a single short statement, so that window is brief.
    timeout=30 (and the equivalent busy_timeout pragma) is the remaining
    belt-and-suspenders: if a writer does still have to wait on another
    writer, wait up to 30s before raising "database is locked" instead
    of sqlite3's 5s default.
    """
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    # The DB holds administrator password hashes, agent bearer secrets, and live
    # admin tokens. SQLite creates the file under the process umask (0644 under
    # systemd's default), leaving it world-readable so any local account could
    # copy it and impersonate agents/admins. Force owner-only on the DB and its
    # WAL/SHM sidecars. Once per process (not on the per-connection hot path that
    # heartbeats hammer): the mode persists on disk, so a single pass suffices.
    global _db_perms_done
    if not _db_perms_done:
        _restrict_db_permissions()
        _db_perms_done = True
    return conn


_db_perms_done = False


def _restrict_db_permissions():
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(DB_PATH) + suffix)
        try:
            if p.exists():
                os.chmod(p, 0o600)
        except OSError:
            pass


# =========================================================
# DATABASE INIT
# =========================================================
def init_db():
    conn = _connect()
    cur = conn.cursor()

    # -----------------------------------------------------
    # Agents
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS agents (
        host_id TEXT PRIMARY KEY,
        hostname TEXT,
        platform TEXT,
        kernel TEXT,
        status TEXT,
        last_seen REAL,
        agent_secret TEXT,
        ip TEXT,
        requires_sudo_password INTEGER DEFAULT 0
    )
    """)

    # WHO WE LET GO, as opposed to who we have never heard of.
    #
    # An agent that is told "Unknown host_id" cannot tell a deliberate
    # disenrollment from a controller whose database was reset or restored
    # from a backup, and those need opposite responses: one means take
    # yourself off this host, the other means sit still and wait for someone.
    # Acting on the ambiguous answer would mean a restored backup uninstalling
    # the agent from every host in the fleet.
    #
    # So a deliberate removal leaves a row here, and only a host_id with a row
    # is ever told to uninstall itself. A fresh or restored database has no
    # rows, so every agent gets the cautious answer.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS disenrolled_agents (
        host_id TEXT PRIMARY KEY,
        hostname TEXT,
        at REAL
    )
    """)

    # Migration for databases created before agent_secret existed.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN agent_secret TEXT")
    except sqlite3.OperationalError:
        pass

    # Migration for databases created before environment tagging existed.
    # Deliberately NOT touched by create_or_update_agent's upsert (see
    # below) - this is an admin-assigned label, not something the agent
    # itself reports, so a re-enroll/heartbeat must never reset it.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN environment TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    # Migration for databases created before the agent's local IP was
    # reported - used to populate the Address column in Remote
    # Administration for agent-kind hosts (previously just showed the
    # opaque host_id). Reported by the agent itself on enroll/heartbeat
    # (see host_agent/agent.py's _local_ip()), since the controller has
    # no other reliable way to learn a NATed/multi-homed agent's LAN IP.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN ip TEXT")
    except sqlite3.OperationalError:
        pass

    # Migration: when this agent last asked the controller for config-backup work.
    #
    # This is a DIAGNOSTIC, and it earns its column. Config backup is the one
    # feature whose failure is invisible: the console says "requested — the host
    # captures on its next check-in", and if the agent's build predates config
    # backup it simply never asks, so nothing happens and there is nothing to
    # look at. An agent that has NEVER polled here is proof of exactly that, and
    # it is the difference between "wait a minute" and "update this host's agent".
    # Written by /agents/{id}/config-restores; never by the heartbeat.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN last_config_poll REAL")
    except sqlite3.OperationalError:
        pass

    # Migration: per-host sudo mode. 0 = NOPASSWD (agent uses `sudo -n`,
    # default); 1 = the host forbids passwordless sudo, so the GUI supplies
    # the operator's sudo password for dispatched commands and the agent
    # elevates with `sudo -S`. Admin-set, like environment - never reset by a
    # re-enroll/heartbeat.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN requires_sudo_password INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # agent_version: a short hash of the agent's own agent.py, reported on every
    # heartbeat (newer agents). Lets the web console show which hosts are running
    # the current agent and drive the "Update agents" progress bar. Nullable;
    # older agents simply don't report it.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN agent_version TEXT")
    except sqlite3.OperationalError:
        pass

    # Migration: agent secret revocation. 0 = active; 1 = revoked, so every
    # authenticated agent request (heartbeat/poll/result) is rejected until an
    # admin re-enrolls the host (which mints a fresh secret and clears this).
    # The hard "lock this host out" control — see revoke_agent / verify_agent.
    try:
        cur.execute("ALTER TABLE agents ADD COLUMN revoked INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # -----------------------------------------------------
    # Environments (dev/stage/prod, etc.)
    # An editable, admin-managed list rather than a fixed enum - used
    # both to group hosts in the GUI and to populate the "assign an
    # environment" dropdowns. Agent hosts (agents.environment) and SSH
    # hosts (hosts.json's per-host "environment" key) both just store
    # a plain string name; this table is the registry of known names,
    # not a foreign key, so deleting one here doesn't touch hosts
    # already tagged with it.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS environments (
        name TEXT PRIMARY KEY,
        created REAL,
        requires_sudo_password INTEGER DEFAULT 0
    )
    """)

    # Migration: per-environment sudo default that hosts inherit when
    # assigned to the environment (see set_agent_environment).
    try:
        cur.execute("ALTER TABLE environments ADD COLUMN requires_sudo_password INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    cur.execute("SELECT COUNT(*) FROM environments")
    if cur.fetchone()[0] == 0:
        now = time.time()
        cur.executemany(
            "INSERT INTO environments (name, created) VALUES (?, ?)",
            [("Dev", now), ("Stage", now), ("Prod", now)]
        )

    # -----------------------------------------------------
    # Migration: the per-host snapshot drill-down (`host_snapshot`: one blob of
    # top processes, per-core CPU, per-mount detail) went with the Fleet
    # Performance view and has not come back. Nothing writes or reads it, so
    # drop it on upgraded databases to reclaim the space. Idempotent
    # (IF EXISTS), so fresh installs and repeated starts are unaffected.
    #
    # `metric_samples` was dropped here too and is NOT any more: the host page
    # draws CPU/memory/load/disk over time again (see the table below). A
    # database upgraded from before the removal may still carry the old table,
    # in the old shape; that case is handled where the table is created, by
    # shape rather than by a blanket DROP, because a DROP on every start would
    # wipe the charts' history on every restart.
    # -----------------------------------------------------
    cur.execute("DROP TABLE IF EXISTS host_snapshot")

    # -----------------------------------------------------
    # Rolling per-host performance history, one row per metrics heartbeat.
    #
    # This is what the host page's CPU / memory / load / disk charts read. The
    # agent has always sent these scalars (host_agent/agent.py::_collect_metrics)
    # and the heartbeat has always thrown all but the newest away into
    # host_health, which is a single overwritten row and so can only ever answer
    # "right now" — never "what happened overnight", which is the question an
    # operator looking at a slow memory leak or last night's load spike is
    # actually asking.
    #
    # BOUNDED BY DESIGN. Every row here is disposable: see the WINDOW / FINE /
    # BUCKET knobs at the top of this file and compact_metric_samples() below,
    # which deletes past the window and averages the rest down into buckets. The
    # table must never be treated as a record of anything — it is not backed up
    # as one, nothing audits from it, and it is sized to stay flat per host
    # rather than to grow with uptime.
    #
    # (host_id, ts) is the primary key, which in SQLite also gives the index the
    # charts' `WHERE host_id = ? AND ts >= ?` range scan needs, so there is no
    # second index to keep. Two samples for one host at the identical float
    # timestamp replace rather than duplicate.
    #
    # A database upgraded from before the removal may carry the OLD table under
    # this name, in a shape this code does not know (it was dropped three months
    # ago and its definition went with it). Rather than ALTER towards it and hope
    # — a missing NOT NULL column or absent primary key would fail the insert, or
    # silently duplicate every sample — the table is checked by shape and rebuilt
    # if it does not match. Nothing is lost: every row in it is rolling history,
    # and after the removal there is at most a stale day of it. The check is what
    # makes this safe to run on every start; a plain DROP + CREATE here would
    # throw away the charts' history on every restart of the controller.
    # -----------------------------------------------------
    _ms = cur.execute("PRAGMA table_info(metric_samples)").fetchall()
    if _ms:
        _cols = {r[1] for r in _ms}
        _pk = {r[1] for r in _ms if r[5]}
        if not set(METRIC_FIELDS) <= _cols or _pk != {"host_id", "ts"}:
            cur.execute("DROP TABLE metric_samples")
    cur.execute("""
    CREATE TABLE IF NOT EXISTS metric_samples (
        host_id TEXT NOT NULL,
        ts REAL NOT NULL,
        cpu REAL, mem REAL, swap REAL, disk REAL, load1 REAL,
        net_rx REAL, net_tx REAL, io_r REAL, io_w REAL, procs REAL,
        PRIMARY KEY (host_id, ts)
    )
    """)

    # -----------------------------------------------------
    # Latest fleet-HEALTH reading per host (one row, overwritten each metrics
    # heartbeat). Lets the dashboard's fleet-health donut render straight from
    # what the agent already reports — disk/mem/load + failed-units/systemd/OOM —
    # instead of dispatching a live probe to every host on each load. `sysd` is
    # NULL for agents that predate this (or non-systemd hosts); the controller
    # then falls back to a live probe for that host, so health is never degraded.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS host_health (
        host_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        disk INTEGER, mem INTEGER, load1 REAL, cores INTEGER,
        failed INTEGER, oom INTEGER, uptime INTEGER,
        sysd TEXT, mount TEXT, units TEXT
    )
    """)
    # Hypervisor role (kvm/proxmox/xen-dom0/…) + running-guest count, added later
    # so the console can warn before rebooting/powering off a VM host. Nullable so
    # older agents (which omit them) and existing rows keep working.
    for _col, _type in (("hyp", "TEXT"), ("vms", "INTEGER"), ("vm_names", "TEXT")):
        try:
            cur.execute(f"ALTER TABLE host_health ADD COLUMN {_col} {_type}")
        except sqlite3.OperationalError:
            pass

    # -----------------------------------------------------
    # Enrollment Tokens
    #
    # bound_host_id/last_used (migrated in below) let an already-used
    # token be reused by the SAME host for a grace window after its
    # last use (see ENROLL_TOKEN_REUSE_WINDOW) - covers a host that
    # was disenrolled and is now re-running the same agent bundle:
    # without this, its local agent_state.json is gone, it mints a
    # fresh random host_id, finds its old token already burned, and
    # silently fails to ever reappear in the enrolled hosts list.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS enroll_tokens (
        token TEXT PRIMARY KEY,
        created REAL,
        expires REAL,
        used INTEGER DEFAULT 0
    )
    """)

    # Migration for databases created before bound_host_id/last_used existed.
    try:
        cur.execute("ALTER TABLE enroll_tokens ADD COLUMN bound_host_id TEXT")
    except sqlite3.OperationalError:
        pass

    try:
        cur.execute("ALTER TABLE enroll_tokens ADD COLUMN last_used REAL")
    except sqlite3.OperationalError:
        pass

    # A reissue token is an admin-authorized credential to RE-BIND an already-enrolled
    # host_id (bound at generation). Ordinary enroll tokens can only ever create a NEW
    # host; re-binding an existing record additionally requires proof of possession
    # (the current agent_secret) or one of these reissue tokens. See the enroll handler.
    try:
        cur.execute("ALTER TABLE enroll_tokens ADD COLUMN reissue INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # The environment a bundle's host should land in. A caller minting a bundle for a
    # specific environment (e.g. SLEP building VMs "into" a Controller environment)
    # stamps it here; the enroll handler applies it to the host the moment it enrolls,
    # so agent-enrolled VMs arrive already grouped instead of "Unassigned". Empty for
    # the normal console-minted bundle (host stays unassigned until an admin sets it).
    try:
        cur.execute("ALTER TABLE enroll_tokens ADD COLUMN environment TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    # -----------------------------------------------------
    # Enrollment control (single row, id=1) — a kill-switch for /agents/enroll.
    # When paused, the controller refuses all new enrollments. This is the
    # operator's emergency brake on a RUNAWAY: a broken agent (or a re-provision
    # loop) that keeps enrolling fresh host_ids faster than they can be deleted.
    # Pause, clear the flood (it stays gone because nothing new is accepted), fix
    # the source host, then resume.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS enrollment_control (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        paused INTEGER DEFAULT 0,
        updated REAL,
        actor TEXT
    )
    """)

    # -----------------------------------------------------
    # Enrollment IP allowlist (source-CIDR gate for /agents/enroll)
    # A NON-EMPTY list restricts which source networks may enroll a new
    # host — the token is still required on top, this just narrows WHERE
    # a valid token may be presented from (a leaked bundle can't enroll
    # from an off-subnet source). EMPTY == allow all (backward compatible),
    # and loopback is always allowed (self-enroll / the console BFF).
    # Managed from Settings → Enrollment Access. Steady-state agent traffic
    # (heartbeat/tasks/results) is deliberately NOT gated by this — only the
    # open, token-gated enroll path is.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS enroll_allowlist (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cidr TEXT UNIQUE,
        note TEXT,
        created REAL,
        actor TEXT
    )
    """)

    # -----------------------------------------------------
    # Controller Configuration (single row, id=1)
    # The address/port the controller is reachable at - used to bake
    # a working SYSIBLE_CONTROLLER value into agent bundles generated
    # for the Webserver Portal, so a downloaded agent doesn't need
    # SYSIBLE_CONTROLLER set by hand. Not used by anything else.
    #
    # hostname and ip are independent, both-optional fields rather
    # than one combined "hostname/IP" field - address_mode says which
    # one is actually used when building a bundle, so an admin can
    # keep both on record without it being ambiguous which wins.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS controller_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        hostname TEXT,
        ip TEXT,
        address_mode TEXT DEFAULT 'hostname',
        port INTEGER,
        configured INTEGER DEFAULT 0
    )
    """)

    # Migration for databases created before ip/address_mode/configured
    # existed. "configured" distinguishes a row an admin actually saved
    # (via set_controller_config) from the auto-seeded default row
    # get_controller_config() inserts on first read - without it, every
    # install silently looks "configured" via this machine's own
    # socket.gethostname(), which is rarely an address other hosts on
    # the network can actually reach.
    for ddl in (
        "ALTER TABLE controller_config ADD COLUMN ip TEXT",
        "ALTER TABLE controller_config ADD COLUMN address_mode TEXT DEFAULT 'hostname'",
        "ALTER TABLE controller_config ADD COLUMN configured INTEGER DEFAULT 0",
    ):
        try:
            cur.execute(ddl)
        except sqlite3.OperationalError:
            pass

    # -----------------------------------------------------
    # Relay / bastion configuration (single row, id=1)
    # -----------------------------------------------------
    # Which jump box the controller reaches segmented hosts THROUGH, and how.
    # Single-row like controller_config because there is one relay. Every column
    # is nullable and an empty value falls back to the matching SYSIBLE_RELAY_*
    # environment variable (see backend/relay.py), so a compose deployment can
    # bake the relay in and the console can still change it without a recreate.
    #
    # No secrets here: the relay authenticates with a KEY, and only the key's
    # PATH is stored. The key itself lives on disk at 0600 (backend/relay_keys).
    cur.execute("""
    CREATE TABLE IF NOT EXISTS relay_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        relay_host TEXT,
        relay_user TEXT,
        relay_port TEXT,
        relay_identity TEXT,
        route_allowlist TEXT,
        relay_os TEXT,
        updated_at REAL,
        updated_by TEXT
    )
    """)

    # -----------------------------------------------------
    # License Configuration (single row, id=1)
    # Just a license key an admin has entered, surfaced alongside the
    # installed VERSION (see version.py) in the Sysible Controller
    # Settings page's License & Version section. No licensing model is
    # enforced against this yet - it's stored so an admin has somewhere
    # to put a license key now, ahead of that being built out.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS license_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        license_key TEXT
    )
    """)

    # -----------------------------------------------------
    # Portal Configuration (single row, id=1)
    # Which port the Webserver Portal listens on - configurable from
    # the GUI rather than fixed at process start via env var.
    # portal_manager tracks the *running* process's actual bound port
    # separately (a change here only takes effect on the next Start).
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS portal_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        port INTEGER
    )
    """)

    # -----------------------------------------------------
    # Portal Credentials (single row, id=1)
    # A simple username/password login for the Webserver Portal -
    # deliberately separate from the admin API key (backend/auth.py)
    # and the enrollment-token system (enroll_tokens above): this is
    # what a remote host *operator* types into a browser, not
    # something the admin GUI or an agent ever uses. Password is
    # never stored in plaintext - see backend/portal_auth.py.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS portal_credentials (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        username TEXT,
        password_hash TEXT,
        password_salt TEXT
    )
    """)

    # Migration for databases created before last_changed existed.
    try:
        cur.execute("ALTER TABLE portal_credentials ADD COLUMN last_changed REAL")
    except sqlite3.OperationalError:
        pass

    # -----------------------------------------------------
    # Portal Login History (login successes/failures against the
    # shared portal account, plus credential-change events) and Portal
    # Sessions (one row per active post-login cookie) - together these
    # are what give the admin GUI visibility/control over the portal
    # login that backend/portal_auth.py's old purely-in-memory session
    # dict couldn't: history survives a portal restart, and sessions
    # live here (not just in portal_app.py's process memory) so the
    # admin GUI - a *different* process, talking only to backend/app.py -
    # can actually see and revoke them.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS portal_login_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL,
        event TEXT,
        username TEXT,
        ip TEXT,
        detail TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS portal_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT UNIQUE,
        created REAL,
        expires REAL,
        ip TEXT
    )
    """)

    # -----------------------------------------------------
    # Admin Credentials (single row, id=1) - SUPERSEDED by the
    # multi-row `administrators` table below. Left here, still
    # created (but never written to again), purely so the one-time
    # migration just below has something to read on an existing
    # install that predates multi-admin support.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_credentials (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        username TEXT,
        password_hash TEXT,
        password_salt TEXT
    )
    """)

    # -----------------------------------------------------
    # Administrators (multiple rows - replaces admin_credentials)
    # Gates the web console itself - separate from portal_credentials
    # above (that's for a remote host operator in a browser) and from
    # the admin API key in backend/auth.py (that's the console *process*
    # proving it's a trusted installation, not a human typing a
    # password).
    #
    # must_change_password forces the forced-password-change flow
    # on next login - set for the auto-seeded default
    # admin/admin account, and for any admin a fellow admin re-adds
    # with a temporary password, but NOT for an account that already
    # picked its own password.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS administrators (
        username TEXT PRIMARY KEY,
        password_hash TEXT,
        password_salt TEXT,
        must_change_password INTEGER DEFAULT 0,
        created REAL,
        created_by TEXT,
        last_login REAL,
        role TEXT DEFAULT 'superuser',
        sudo_connect INTEGER DEFAULT 0
    )
    """)

    # Migration: add the role column to databases created before RBAC.
    # Default 'superuser' so an existing single admin keeps full access
    # rather than being silently downgraded and locked out of management.
    cur.execute("PRAGMA table_info(administrators)")
    _admin_cols = {c[1] for c in cur.fetchall()}
    if "role" not in _admin_cols:
        cur.execute("ALTER TABLE administrators ADD COLUMN role TEXT DEFAULT 'superuser'")
    # Migration: per-admin opt-in for the Sysible Connect terminal's "Send sudo
    # password" button. Default 0 (off) - it's an opt-in a superuser grants,
    # so existing admins start without it until explicitly enabled.
    if "sudo_connect" not in _admin_cols:
        cur.execute("ALTER TABLE administrators ADD COLUMN sudo_connect INTEGER DEFAULT 0")

    # One-time migration + default-seed, run only while `administrators`
    # is still empty so this never re-fires (e.g. after an admin is
    # later removed, leaving the table momentarily smaller).
    cur.execute("SELECT COUNT(*) FROM administrators")
    if cur.fetchone()[0] == 0:
        cur.execute("SELECT username, password_hash, password_salt FROM admin_credentials WHERE id=1")
        legacy = cur.fetchone()

        if legacy and legacy[0]:
            # Pre-existing custom credentials from before multi-admin
            # support - carry them over as-is. Not forced to change
            # again, since this isn't a default the operator never chose.
            cur.execute("""
            INSERT INTO administrators (username, password_hash, password_salt, must_change_password, created, created_by)
            VALUES (?, ?, ?, 0, ?, 'migration')
            """, (legacy[0], legacy[1], legacy[2], time.time()))
        # Otherwise leave the table EMPTY on a fresh install - there is no
        # built-in default account. The first launch detects the empty
        # table (GET /admin/setup-required) and makes the operator create
        # their own administrator with their own password before the GUI
        # is usable (POST /admin/setup), so there's never a known default
        # password or a redundant default-then-rename step.

    # -----------------------------------------------------
    # Admin Audit Log
    # Login successes/failures and administrator account changes only
    # (added/removed, password changed, forced-change completed) - NOT
    # a general infra-command audit trail, that's covered separately
    # by agent_tasks/agent_results.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL,
        event TEXT,
        username TEXT,
        detail TEXT
    )
    """)

    # -----------------------------------------------------
    # Environmental Policy (single row, id=1)
    # Controller-wide defaults for target-host Linux accounts:
    # password/lockout quality, sudo behavior, default umask. Used
    # both as the baseline the GUI itself enforces when generating or
    # validating a password (client/api.py check_password_strength /
    # generate_strong_password), and as the starting values on the
    # System Administration > Environmental Policies page, which can
    # also push them out live to target hosts. Stored as one JSON
    # blob since the whole shape is only ever read/written together.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS environmental_policy (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        policy_json TEXT
    )
    """)

    # -----------------------------------------------------
    # Administrator Password Policy (single row, id=1)
    # Separate from environmental_policy above - governs the Sysible
    # Controller's own admin (GUI login) accounts, not target hosts'
    # Linux accounts. Enforced in app.py's add_administrator_route /
    # change_admin_credentials / force_admin_password_change.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_password_policy (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        policy_json TEXT
    )
    """)

    # -----------------------------------------------------
    # Agent Tasks (commands queued for an agent to run)
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS agent_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        host_id TEXT,
        command TEXT,
        kind TEXT DEFAULT 'command',
        status TEXT DEFAULT 'pending',
        created REAL,
        dispatched REAL,
        run_as TEXT
    )
    """)

    # Migration for databases created before kind existed.
    try:
        cur.execute("ALTER TABLE agent_tasks ADD COLUMN kind TEXT DEFAULT 'command'")
    except sqlite3.OperationalError:
        pass

    # Migration: run_as carries the RBAC local-user a task runs as on the
    # host (None == run as the agent itself, i.e. root / internal tasks).
    try:
        cur.execute("ALTER TABLE agent_tasks ADD COLUMN run_as TEXT")
    except sqlite3.OperationalError:
        pass

    # -----------------------------------------------------
    # Agent Results (output reported back by agents)
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS agent_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER,
        host_id TEXT,
        result TEXT,
        completed REAL
    )
    """)

    # Indexes for the agent task-queue hot paths. fetch_pending_tasks (every agent
    # poll) filters host_id+status; reclaim_stale_tasks scans status+dispatched; the
    # prune and per-host result lookups filter status/host_id. Without these the most
    # frequent query in the system is a full-table scan that grows with every command
    # ever queued.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_host_status "
        "ON agent_tasks(host_id, status)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status_dispatched "
        "ON agent_tasks(status, dispatched)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_results_host "
        "ON agent_results(host_id)")

    # -----------------------------------------------------
    # Admin login tokens (RBAC). Issued at /admin/login, bound to a
    # username + role, used to attribute API actions to a specific admin
    # so dispatch can tag tasks with an UNFORGEABLE initiating username
    # (a sysadmin can only hold a token for the identity they logged in
    # as). Short-lived; resolve_admin_token() drops expired ones.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_tokens (
        token TEXT PRIMARY KEY,
        username TEXT,
        role TEXT,
        expiry REAL
    )
    """)

    # -----------------------------------------------------
    # Login throttle (durable brute-force lockout). Persisted so a process
    # restart / crash-loop does NOT wipe accumulated failures or an active
    # lockout (the previous in-memory dict reset on every restart). `key` is
    # the throttle bucket (per-username for admin login); `fails` is a JSON
    # array of recent failure timestamps; `until` is the lockout expiry.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS login_throttle (
        key TEXT PRIMARY KEY,
        fails TEXT,
        until REAL
    )
    """)

    # -----------------------------------------------------
    # Activity log: a human-readable, attributed feed of actions the
    # controller carried out - "<admin> <description> on <host>" - for the
    # Live Activity & Logs view. username is the UNFORGEABLE initiating
    # admin (from their token, set server-side at dispatch); description is
    # the tool's human label (or a command fallback); command is kept for
    # detail. Distinct from admin_audit_log (admin-account events only).
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS activity_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL,
        username TEXT,
        host TEXT,
        description TEXT,
        command TEXT
    )
    """)

    # -----------------------------------------------------
    # Tamper-evident audit chain. Both audit tables get three chain columns
    # (prev_hash, entry_hash, hash_algo); a high-water-mark table records each
    # chain's tail so a truncation of the END of the log is detectable (the
    # prev_hash walk alone can't see a tail cut). Idempotent: the ALTERs are
    # guarded by table_info, so a re-run on an already-migrated DB is a no-op.
    # -----------------------------------------------------
    for _tbl in ("admin_audit_log", "activity_log"):
        cur.execute("PRAGMA table_info(%s)" % _tbl)
        _cols = {c[1] for c in cur.fetchall()}
        if "prev_hash" not in _cols:
            cur.execute("ALTER TABLE %s ADD COLUMN prev_hash TEXT" % _tbl)
        if "entry_hash" not in _cols:
            cur.execute("ALTER TABLE %s ADD COLUMN entry_hash TEXT" % _tbl)
        if "hash_algo" not in _cols:
            cur.execute("ALTER TABLE %s ADD COLUMN hash_algo TEXT DEFAULT 'sha256'" % _tbl)
    # Where an activity row came from: 'user' (an operator identity was
    # attributed), 'api' (an API-key-only call with no operator), or 'automation'
    # (one of the controller's own read-only sweeps — posture, health, update
    # checks — which otherwise bury real operator actions in the feed).
    #
    # Deliberately NOT part of the tamper-evident digest: adding a field to
    # _activity_digest would invalidate every already-chained row. It is a display
    # classification, derived server-side and re-derivable from `description` and
    # `command`, which ARE chained — so nothing security-relevant rests on it.
    cur.execute("PRAGMA table_info(activity_log)")
    if "source" not in {c[1] for c in cur.fetchall()}:
        cur.execute("ALTER TABLE activity_log ADD COLUMN source TEXT")
    # Reports ask for "everything in March" — a date RANGE over a table capped at
    # half a million rows. Without an index on timestamp that is a full scan per
    # report; with one it is a range seek. Also index source, because the feed's
    # default view asks for one class of caller and the sweeps outnumber operator
    # actions by orders of magnitude, so the filter has to happen in SQLite rather
    # than in the browser.
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_log (timestamp)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_source_id ON activity_log (source, id)")
    # -----------------------------------------------------
    # Syslog offload. One row, like the other single-setting tables. The CURSOR
    # lives here beside the config and not in a file, so it is in the same
    # transaction domain as the log it tracks and survives whatever survives the
    # database. `sent` and `last_error` are state an operator needs to answer
    # "is anything actually leaving?" — a forwarder whose only evidence is at the
    # far end cannot be debugged from here.
    # -----------------------------------------------------
    cur.execute("""
    CREATE TABLE IF NOT EXISTS log_forwarding (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        config_json TEXT,
        cursor_id INTEGER DEFAULT 0,
        sent INTEGER DEFAULT 0,
        last_sent_at REAL,
        last_error TEXT,
        last_error_at REAL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS audit_chain_head (
        chain TEXT PRIMARY KEY,
        last_id INTEGER,
        last_entry_hash TEXT,
        updated_at REAL
    )
    """)

    # -----------------------------------------------------
    # Service accounts — named, revocable API identities
    # -----------------------------------------------------
    # Until now the Controller had exactly ONE API credential: the machine key in
    # /opt/sysible/api_key.txt, generated on first run. It works, but it is a
    # single shared secret with no name, no owner, no individual revocation and
    # no way to tell two callers apart in the audit log -- so every automated
    # action was attributed to "an API key", and taking one integration's access
    # away meant rotating the key for all of them.
    #
    # A service account is that credential with an identity attached. The key is
    # stored hashed (the same _token_at_rest the admin sessions use), so a leaked
    # database snapshot yields nothing usable, and it is shown to the operator
    # exactly once at creation -- there is no endpoint that can read it back.
    #
    # key_prefix is the first 10 characters, kept in CLEAR on purpose: it is how a
    # row is identified in a list and how a key found in someone's CI config is
    # matched to the account to revoke. It is not secret and cannot authenticate.
    cur.execute("""
    CREATE TABLE IF NOT EXISTS service_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT DEFAULT '',
        key_hash TEXT NOT NULL,
        key_prefix TEXT NOT NULL DEFAULT '',
        created REAL,
        created_by TEXT,
        last_used REAL,
        disabled INTEGER NOT NULL DEFAULT 0
    )
    """)
    # Looking a key up happens on EVERY authenticated API request, so it must not
    # be a table scan.
    cur.execute("CREATE INDEX IF NOT EXISTS idx_service_accounts_hash"
                " ON service_accounts(key_hash)")

    conn.commit()
    # One-time backfill of the chain over any rows that predate this upgrade, in
    # insertion (id) order, so the WHOLE retained history verifies — not just rows
    # written afterwards. Only runs while a table has rows but none are hashed yet.
    _backfill_audit_chains(conn)
    conn.close()


# =========================================================
# AGENTS
# =========================================================
def create_or_update_agent(
    host_id,
    hostname,
    platform,
    kernel,
    status,
    last_seen,
    agent_secret=None,
    ip=None
):
  with contextlib.closing(_connect()) as conn:  # close even if the write raises
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO agents (
        host_id,
        hostname,
        platform,
        kernel,
        status,
        last_seen,
        agent_secret,
        ip
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(host_id) DO UPDATE SET
        hostname=excluded.hostname,
        platform=excluded.platform,
        kernel=excluded.kernel,
        status=excluded.status,
        last_seen=excluded.last_seen,
        agent_secret=excluded.agent_secret,
        ip=excluded.ip,
        -- A genuine re-enroll (valid single-use token, admin-authorized) clears
        -- a prior revocation: the host is being deliberately let back in.
        revoked=0
    """,
    (
        host_id,
        hostname,
        platform,
        kernel,
        status,
        last_seen,
        # Store only the SHA-256 of the agent secret at rest — the same hash-at-rest
        # treatment every other bearer credential gets (admin/enroll/portal tokens,
        # API keys). A leaked DB snapshot then yields no directly-replayable agent
        # credential. Hash only when a secret is actually supplied (enroll); a None
        # here would otherwise be hashed to a fixed value instead of staying NULL.
        _token_at_rest(agent_secret) if agent_secret else agent_secret,
        ip
    ))

    conn.commit()


def _upgrade_agent_secret_hash(host_id, hashed):
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE agents SET agent_secret=? WHERE host_id=?", (hashed, host_id))
        conn.commit()


def _is_hash_at_rest(value):
    """True if `value` looks like a _token_at_rest() output — a 64-char lowercase
    SHA-256 hex digest — rather than a legacy raw agent secret (secrets.token_hex(24)
    = 48 hex chars). Used so the legacy plaintext-acceptance path can never treat a
    stored HASH as a usable secret (pass-the-hash)."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def agent_secret_matches(host_id, presented):
    """Constant-time check of a presented agent secret against the hash stored at
    rest. Transparently upgrades a legacy row that still holds the plaintext secret
    (accept once, then re-store the hash) so no already-enrolled agent is locked out
    by the move to hash-at-rest. Returns True on match."""
    if not presented:
        return False
    stored = get_agent_secret(host_id)
    if not stored:
        return False
    if hmac.compare_digest(_token_at_rest(presented), stored):
        return True
    # Legacy plaintext row (created before hash-at-rest): `stored` held the raw
    # token_hex(24) secret. Accept the presented value verbatim ONLY for such a
    # row, then upgrade it in place. If `stored` is already a SHA-256 hash we must
    # NOT accept presented == stored — that would make the at-rest hash itself a
    # replayable bearer credential (pass-the-hash from a leaked DB snapshot).
    if not _is_hash_at_rest(stored) and hmac.compare_digest(presented, stored):
        try:
            _upgrade_agent_secret_hash(host_id, _token_at_rest(presented))
        except Exception:
            pass
        return True
    return False


def update_agent_heartbeat(host_id, ip=None, hostname=None, agent_version=None):
  # closing(): guarantee the connection is released even if the UPDATE raises
  # (e.g. OperationalError "database is locked"). A leaked connection holds its
  # WAL read/write reservation until GC, which blocks checkpoint truncation and
  # the single writer — compounding the very lock contention on the once-per-
  # heartbeat hot path. Applied to the highest-frequency DB calls.
  with contextlib.closing(_connect()) as conn:
    cur = conn.cursor()

    # ip/hostname are optional on heartbeat (older agent builds won't send
    # them) - COALESCE keeps whatever was last reported instead of blanking
    # it when an old agent's heartbeat omits the field. A newer agent re-sends
    # both every heartbeat, so a changed hostname (Set Hostname) or a
    # DHCP-reassigned IP updates the inventory without a re-enroll.
    #
    # NOTE (rename caveats - REJOIN required for these): this only updates
    # the AGENT inventory row. Two things do NOT follow a hostname change and
    # must be re-done after a rename:
    #   * SSH enrollment - the SSH/merged host record is keyed by the old
    #     hostname (see backend/remote_routes.py), so re-enroll the host over
    #     SSH to pick up the new name.
    #   * AD/realm membership - the host's AD computer account is the old
    #     name; rejoin the domain (realm leave + Join again, ideally set the
    #     hostname BEFORE joining).
    # Automating these on rename is a future improvement.
    cur.execute("""
    UPDATE agents
    SET
        status=?,
        last_seen=?,
        ip=COALESCE(?, ip),
        hostname=COALESCE(?, hostname),
        agent_version=COALESCE(?, agent_version)
    WHERE host_id=?
    """,
    (
        "online",
        time.time(),
        ip,
        hostname,
        agent_version,
        host_id
    ))

    conn.commit()


def list_agents():
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT host_id, hostname, platform, kernel, status, last_seen, environment, ip,
           requires_sudo_password, agent_version, revoked
    FROM agents
    ORDER BY hostname
    """)

    rows = cur.fetchall()

    conn.close()

    return [dict(row) for row in rows]


def set_agent_sudo_password_required(host_id, required):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE agents SET requires_sudo_password=? WHERE host_id=?",
                (1 if required else 0, host_id))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def record_disenrollment(host_id, hostname=None):
    """Remember that THIS controller deliberately let this host go."""
    with contextlib.closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO disenrolled_agents (host_id, hostname, at) VALUES (?,?,?) "
            "ON CONFLICT(host_id) DO UPDATE SET hostname=excluded.hostname, "
            "at=excluded.at",
            (host_id, hostname, time.time()))
        conn.commit()


def disenrollment_record(host_id):
    """{"host_id","hostname","at"} if we let this host go, else None."""
    with contextlib.closing(_connect()) as conn:
        row = conn.execute(
            "SELECT host_id, hostname, at FROM disenrolled_agents WHERE host_id=?",
            (host_id,)).fetchone()
    if not row:
        return None
    return {"host_id": row[0], "hostname": row[1], "at": row[2]}


def clear_disenrollment(host_id):
    """Forget it, because the host is enrolled again.

    Without this a host that re-enrolls onto the same machine-derived id would
    be handed its own tombstone on the first heartbeat and uninstall itself,
    seconds after an operator had deliberately put it back."""
    with contextlib.closing(_connect()) as conn:
        conn.execute("DELETE FROM disenrolled_agents WHERE host_id=?", (host_id,))
        conn.commit()


def delete_agent(host_id):
    # closing(): four writes under the single WAL writer during the busy
    # enroll/disenroll path — release the connection even if one raises "database
    # is locked", so a leaked writer can't stall every later write (see the
    # set_agent_environment/heartbeat fixes).
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()

        # The tombstone goes down in the same transaction as the delete. A
        # disenroll that removed the row and failed to record it would leave
        # the agent in the ambiguous case forever -- running, unwanted, and
        # told only that nobody knows it.
        cur.execute(
            "INSERT INTO disenrolled_agents (host_id, hostname, at) "
            "SELECT host_id, hostname, ? FROM agents WHERE host_id=? "
            "ON CONFLICT(host_id) DO UPDATE SET at=excluded.at",
            (time.time(), host_id)
        )
        cur.execute(
            "INSERT OR IGNORE INTO disenrolled_agents (host_id, hostname, at) "
            "VALUES (?, NULL, ?)",
            (host_id, time.time())
        )
        cur.execute(
            "DELETE FROM agents WHERE host_id=?",
            (host_id,)
        )
        cur.execute(
            "DELETE FROM agent_tasks WHERE host_id=?",
            (host_id,)
        )
        cur.execute(
            "DELETE FROM agent_results WHERE host_id=?",
            (host_id,)
        )
        # The host's chart history goes with the host, in the same transaction:
        # a disenrolled id has no page to draw it on, and leaving the rows would
        # accumulate against ids nothing can display. Also stops a re-enrolled
        # host that happens to reuse an id from inheriting a stranger's graph.
        cur.execute(
            "DELETE FROM metric_samples WHERE host_id=?",
            (host_id,)
        )

        conn.commit()


def decommission_wipe():
    """Neutralize this controller: drop the entire fleet inventory, all enrollment
    tokens, the advertised-address config and any per-host state, so it manages no
    hosts and mints no more bundles. Administrators are deliberately KEPT (the
    operator stays signed in to finish teardown). Returns the number of hosts that
    were removed. Each table is cleared independently so a schema that lacks one
    doesn't abort the wipe."""
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()
        try:
            n = cur.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        except Exception:
            n = 0
        for tbl in ("agents", "agent_tasks", "agent_results",
                    "enroll_tokens", "agent_integrity", "agent_ssh_state",
                    "pending_become", "controller_config",
                    # Per-host chart history. A decommissioned controller that
                    # manages no hosts must not still be holding a week of their
                    # CPU and memory readings.
                    "metric_samples"):
            try:
                cur.execute(f"DELETE FROM {tbl}")
            except Exception:
                pass
        conn.commit()
    return n


# =========================================================
# HOST HEALTH (latest fleet-health reading per host)
# =========================================================

def upsert_host_health(host_id, ts, disk, mem, load1, cores, failed, oom,
                       uptime, sysd, mount, units, hyp=None, vms=None, vm_names=None):
    """Store the LATEST fleet-health reading for one host (one row, overwritten).
    `units` is a list of failed-unit names, stored as JSON. `hyp`/`vms` carry the
    hypervisor role + running-guest count (None when the host isn't a VM host, or
    for older agents that don't report them). Called from the heartbeat handler
    when the agent attaches health signals; lets the dashboard read health without
    a live probe. Best-effort at the call site."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO host_health "
        "(host_id, ts, disk, mem, load1, cores, failed, oom, uptime, sysd, mount, units, hyp, vms, vm_names) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (host_id, float(ts), disk, mem, load1, cores, failed, oom, uptime,
         sysd, mount, json.dumps(units or []), hyp, vms, json.dumps(vm_names or [])),
    )
    conn.commit()
    conn.close()


def get_all_host_health():
    """Latest fleet-health reading for EVERY host, keyed by host_id, in one query
    (so the dashboard sweep can serve health without fanning out to the fleet):
        {host_id: {ts, disk, mem, load1, cores, failed, oom, uptime, sysd, mount, units[]}}
    `units` is decoded back to a list. Rows whose agent didn't report health
    (sysd NULL) are still returned; the caller decides to live-probe those."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT host_id, ts, disk, mem, load1, cores, failed, oom, uptime, "
                "sysd, mount, units, hyp, vms, vm_names FROM host_health")
    rows = cur.fetchall()
    conn.close()
    out = {}
    for r in rows:
        try:
            units = json.loads(r["units"]) if r["units"] else []
        except (ValueError, TypeError):
            units = []
        try:
            vm_names = json.loads(r["vm_names"]) if r["vm_names"] else []
        except (ValueError, TypeError):
            vm_names = []
        out[r["host_id"]] = {
            "ts": r["ts"], "disk": r["disk"], "mem": r["mem"], "load1": r["load1"],
            "cores": r["cores"], "failed": r["failed"], "oom": r["oom"],
            "uptime": r["uptime"], "sysd": r["sysd"], "mount": r["mount"], "units": units,
            "hyp": r["hyp"], "vms": r["vms"], "vm_names": vm_names,
        }
    return out


# =========================================================
# METRIC SAMPLES (rolling per-host performance history)
# =========================================================

def insert_metric_sample(host_id, ts, metrics):
    """Append ONE performance sample for a host from what its heartbeat carried.

    `metrics` is the agent's raw metrics dict; only the scalars in METRIC_FIELDS
    are taken and anything absent is stored as NULL, so an older agent that sends
    four of them writes four and the charts simply have no line for the rest.
    Values that are not numbers are discarded rather than stored as text — the
    charts do arithmetic on these, and one string in the column would poison a
    bucket average.

    Called on the heartbeat path beside upsert_host_health. Best-effort at the
    call site, like that one: a missed sample is a gap in a chart, where a raised
    exception would fail the heartbeat itself."""
    row = {}
    for f in METRIC_FIELDS:
        v = (metrics or {}).get(f)
        if v is None or isinstance(v, bool):
            # bool is an int subclass; `True` in a CPU column would chart as 1%.
            row[f] = None
            continue
        try:
            row[f] = float(v)
        except (TypeError, ValueError):
            row[f] = None
    cols = ", ".join(("host_id", "ts") + METRIC_FIELDS)
    marks = ", ".join("?" * (2 + len(METRIC_FIELDS)))
    conn = _connect()
    try:
        conn.execute(f"INSERT OR REPLACE INTO metric_samples ({cols}) VALUES ({marks})",
                     [host_id, float(ts)] + [row[f] for f in METRIC_FIELDS])
        conn.commit()
    finally:
        conn.close()


def get_metric_series(host_id, since=None, now=None):
    """One host's performance history, oldest first:
        [{"ts": float, "cpu": .., "mem": .., ...}, ...]

    `since` is an absolute epoch cut-off; it is clamped to the retention window,
    because a caller asking for a month cannot be given one and should get the
    week that exists rather than silently fewer rows than it believes. Values are
    returned as stored, NULLs included, so the charts can draw a gap where a host
    was offline instead of a straight line across it."""
    now = time.time() if now is None else float(now)
    floor = now - metrics_window_seconds()
    since = floor if since is None else max(float(since), floor)
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT ts, " + ", ".join(METRIC_FIELDS) + " FROM metric_samples "
            "WHERE host_id = ? AND ts >= ? ORDER BY ts ASC",
            (host_id, since),
        ).fetchall()
    finally:
        conn.close()
    return [{"ts": r["ts"], **{f: r[f] for f in METRIC_FIELDS}} for r in rows]


def compact_metric_samples(now=None):
    """Hold metric_samples to its bounded size. Returns (deleted, bucketed).

    Two passes, both idempotent, in one transaction:

      1. Everything older than the retention window is DELETED. This is the only
         thing stopping the table from growing for as long as a host stays
         enrolled.
      2. Everything older than the fine window is AVERAGED DOWN into fixed
         buckets — many per-minute rows become one row per bucket, stamped at the
         bucket's start. Running it again is a no-op, and literally so: a bucket
         already holding exactly one row at its own start is not re-aggregated
         and not rewritten. Without that test every pass re-wrote every bucket
         row in the table — tens of thousands of identical writes a minute on a
         real fleet, for nothing.

    What this trades away, deliberately: a minute-long spike older than the fine
    window is averaged into its bucket and stops being visible at its true
    height. Peaks are preserved where an operator goes looking for them — the
    recent, full-resolution end — and the alternative (a max column per field)
    doubles the table to sharpen history nobody reads at that zoom. The charts
    label which resolution they are drawing so the flattening is never silent.

    Takes `now` so tests can place a sample anywhere in the window without
    waiting for one."""
    now = time.time() if now is None else float(now)
    horizon = now - metrics_window_seconds()
    fine_cutoff = now - metrics_fine_seconds()
    bucket = metrics_bucket_seconds()
    # A bucket wider than the coarse part of the window would collapse all of
    # history into one or two points; a bucket of zero would divide by zero.
    # Neither is worth failing a heartbeat over, so clamp instead.
    bucket = min(max(bucket, 1.0), max(metrics_window_seconds() / 4.0, 1.0))

    conn = _connect()
    try:
        cur = conn.cursor()
        deleted = cur.execute("DELETE FROM metric_samples WHERE ts < ?",
                              (horizon,)).rowcount or 0
        # Read the aggregates BEFORE deleting the rows they come from. Doing it
        # as one INSERT ... SELECT would have the insert read a table the same
        # statement is rewriting; this way each step is plain and the whole thing
        # is one transaction either way.
        #
        # HAVING skips buckets that are already collapsed — one row, sitting on
        # the bucket's own start — so a steady state costs only the one or two
        # buckets that have just aged out of the fine window.
        #
        # The bucket_ts floor is below every row in its bucket, so the oldest
        # bucket of all can start before the retention horizon. Those are left
        # out rather than written: a row stamped outside the window would be
        # deleted by the next pass anyway, which is what made this function
        # delete two rows it had itself just created.
        aggs = cur.execute(
            "SELECT host_id, CAST(ts / ? AS INTEGER) * ? AS bucket_ts, "
            + ", ".join(f"AVG({f})" for f in METRIC_FIELDS) +
            " FROM metric_samples WHERE ts < ? GROUP BY host_id, bucket_ts "
            "HAVING bucket_ts >= ? AND (COUNT(*) > 1 OR MIN(ts) <> bucket_ts)",
            (bucket, bucket, fine_cutoff, horizon),
        ).fetchall()
        bucketed = 0
        if aggs:
            # Only the rows that are NOT already a bucket start. The canonical
            # row of each bucket is left in place to be overwritten by the
            # aggregate below; deleting everything older than the cut-off would
            # also take the already-collapsed buckets that HAVING just excluded,
            # and nothing would put them back.
            cur.execute(
                "DELETE FROM metric_samples "
                "WHERE ts < ? AND ts <> CAST(ts / ? AS INTEGER) * ?",
                (fine_cutoff, bucket, bucket))
            rows = []
            for a in aggs:
                vals = []
                for f, v in zip(METRIC_FIELDS, a[2:]):
                    # AVG over a bucket where every row was NULL is NULL, which
                    # is the right answer: that metric was never reported.
                    if v is None:
                        vals.append(None)
                    elif f in _METRIC_INT_FIELDS:
                        vals.append(float(round(v)))
                    else:
                        vals.append(round(v, 3))
                rows.append([a[0], float(a[1])] + vals)
            cols = ", ".join(("host_id", "ts") + METRIC_FIELDS)
            marks = ", ".join("?" * (2 + len(METRIC_FIELDS)))
            cur.executemany(
                f"INSERT OR REPLACE INTO metric_samples ({cols}) VALUES ({marks})", rows)
            bucketed = len(rows)
        conn.commit()
    finally:
        conn.close()
    return deleted, bucketed


def mark_config_poll(host_id, ts=None):
    """Record that this agent just asked for config-backup work. Best-effort: a
    diagnostic must never be able to fail the poll it is describing."""
    try:
        conn = _connect()
        cur = conn.cursor()
        cur.execute("UPDATE agents SET last_config_poll=? WHERE host_id=?",
                    (ts if ts is not None else time.time(), host_id))
        conn.commit()
        conn.close()
    except Exception:
        pass


def get_config_poll_times():
    """{host_id: last_config_poll or None} for every agent. None means the agent
    has never asked for config-backup work — i.e. its build predates it."""
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute("SELECT host_id, last_config_poll FROM agents")
        return {r[0]: r[1] for r in cur.fetchall()}
    except Exception:
        return {}
    finally:
        conn.close()


def get_agent_secret(host_id):
    conn = _connect()
    cur = conn.cursor()

    cur.execute(
        "SELECT agent_secret FROM agents WHERE host_id=?",
        (host_id,)
    )

    row = cur.fetchone()
    conn.close()

    return row[0] if row else None


def revoke_agent(host_id):
    """Revoke a host's agent secret — the hard lock-out. Every authenticated
    request (verify_agent) then fails until the host is re-enrolled with a fresh
    single-use token. Returns True if a row was affected."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE agents SET revoked=1 WHERE host_id=?", (host_id,))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def unrevoke_agent(host_id):
    """Undo a revocation, KEEPING the existing agent secret so a still-installed
    agent resumes talking to the controller immediately (no re-enroll needed). The
    deliberate inverse of revoke_agent, for a superuser who revoked a host in error
    or has cleared whatever prompted the lock-out. Returns True if a row changed."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE agents SET revoked=0 WHERE host_id=?", (host_id,))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def is_agent_revoked(host_id):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT revoked FROM agents WHERE host_id=?", (host_id,))
    row = cur.fetchone()
    conn.close()
    return bool(row and row[0])


def agent_exists(host_id):
    conn = _connect()
    cur = conn.cursor()

    cur.execute(
        "SELECT 1 FROM agents WHERE host_id=?",
        (host_id,)
    )

    row = cur.fetchone()
    conn.close()

    return row is not None


def set_agent_environment(host_id, environment):
    # closing(): release the connection (and its single WAL writer reservation)
    # even if a write raises "database is locked". A bare _connect()/close()
    # here leaks the writer on any exception, which then blocks EVERY later write
    # on the single-process controller — surfacing to the operator as the console
    # giving up at its 15s read timeout when they Set Environment. See the same
    # fix on update_agent_heartbeat.
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()

        cur.execute(
            "UPDATE agents SET environment=? WHERE host_id=?",
            (environment, host_id)
        )

        updated = cur.rowcount > 0

        # Inherit the environment's sudo default: assigning a host to an
        # environment applies that environment's requires_sudo_password so new
        # hosts dropped into a password-sudo environment pick it up automatically.
        # (Per-host can still be overridden afterward.)
        if environment:
            cur.execute("SELECT requires_sudo_password FROM environments WHERE name=?", (environment,))
            row = cur.fetchone()
            if row is not None:
                cur.execute("UPDATE agents SET requires_sudo_password=? WHERE host_id=?",
                            (1 if row[0] else 0, host_id))

        conn.commit()

    return updated


# =========================================================
# ENVIRONMENTS (dev/stage/prod, etc. - editable registry)
# =========================================================
def list_environments():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT name FROM environments ORDER BY created")

    names = [row[0] for row in cur.fetchall()]

    conn.close()

    return names


def list_environment_sudo_defaults():
    """{environment name: bool} - the per-environment 'requires password
    sudo' default that hosts inherit on assignment."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT name, requires_sudo_password FROM environments")
    out = {name: bool(flag) for name, flag in cur.fetchall()}
    conn.close()
    return out


def set_environment_sudo_default(name, required):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE environments SET requires_sudo_password=? WHERE name=?",
                (1 if required else 0, name))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def create_environment(name):
    conn = _connect()
    cur = conn.cursor()

    cur.execute(
        "INSERT OR IGNORE INTO environments (name, created) VALUES (?, ?)",
        (name, time.time())
    )

    conn.commit()
    conn.close()


def delete_environment(name):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM environments WHERE name=?", (name,))

    conn.commit()
    conn.close()


# =========================================================
# ENROLLMENT TOKENS
#
# A token is single-use FOREVER as far as a *different* host is
# concerned, but the one host that actually claimed it (bound_host_id)
# may reuse it for ENROLL_TOKEN_REUSE_WINDOW after its last use - this
# is what lets a disenrolled-then-reenrolled host come back without a
# fresh token, even though its local agent_state.json (and therefore
# its host_id) was wiped by the disenroll teardown and a brand new
# random host_id gets minted on the next registration attempt. See
# resolve_enroll_token_host() below for how that new random id gets
# corrected back to the original one on a within-window reuse.
# =========================================================

# Grace window during which the SAME host may re-present its already-bound token
# (e.g. a disenroll immediately followed by re-running the same bundle) and land
# back on its original inventory row instead of spawning a duplicate. Shortened
# from 7 days to 24h by default and made tunable: a bound token scraped from a
# log/bundle is a bearer credential, so the shorter this window, the less time a
# captured token stays replayable. Re-binding still requires authorization (a
# reissue token or the current agent_secret) — see the enroll handler.
try:
    ENROLL_TOKEN_REUSE_WINDOW = int(
        os.getenv("SYSIBLE_ENROLL_TOKEN_REUSE_HOURS", "24")) * 60 * 60
except ValueError:
    ENROLL_TOKEN_REUSE_WINDOW = 24 * 60 * 60
try:
    ENROLL_TOKEN_VALID_DAYS = int(os.getenv("SYSIBLE_ENROLL_TOKEN_VALID_DAYS", "30"))
except ValueError:
    ENROLL_TOKEN_VALID_DAYS = 30


def get_enrollment_paused():
    """True if new agent enrollment is currently paused (the runaway kill-switch)."""
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute("SELECT paused FROM enrollment_control WHERE id=1")
        row = cur.fetchone()
    except sqlite3.Error:
        row = None
    conn.close()
    return bool(row and row[0])


def get_enrollment_control():
    """Full pause state for status display: {paused, updated, actor}."""
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute("SELECT paused, updated, actor FROM enrollment_control WHERE id=1")
        row = cur.fetchone()
    except sqlite3.Error:
        row = None
    conn.close()
    if not row:
        return {"paused": False, "updated": None, "actor": None}
    return {"paused": bool(row[0]), "updated": row[1], "actor": row[2]}


def set_enrollment_paused(paused, actor=None):
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO enrollment_control (id, paused, updated, actor) VALUES (1, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET paused=excluded.paused, updated=excluded.updated, "
        "actor=excluded.actor",
        (1 if paused else 0, time.time(), actor))
    conn.commit()
    conn.close()
    return bool(paused)


def _normalize_cidr(value):
    """Validate and canonicalize a CIDR or bare IP (v4 or v6). A bare address
    becomes a host route (/32 or /128). Raises ValueError on anything unparseable
    so the caller can return a 400 rather than storing junk that never matches."""
    v = (value or "").strip()
    if not v:
        raise ValueError("empty CIDR")
    return str(ipaddress.ip_network(v, strict=False))


def list_enroll_allowlist():
    """All enrollment-allowlist entries: [{id, cidr, note, created, actor}]."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, cidr, note, created, actor FROM enroll_allowlist ORDER BY id")
        rows = [dict(r) for r in cur.fetchall()]
    except sqlite3.Error:
        rows = []
    conn.close()
    return rows


def add_enroll_allowlist_cidr(cidr, note=None, actor=None):
    """Add (or update the note on) an allowed source CIDR. Returns the normalized
    CIDR string. Raises ValueError for an invalid CIDR/IP."""
    norm = _normalize_cidr(cidr)
    note = (note or "").strip() or None
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO enroll_allowlist (cidr, note, created, actor) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(cidr) DO UPDATE SET note=excluded.note",
        (norm, note, time.time(), actor))
    conn.commit()
    conn.close()
    return norm


def remove_enroll_allowlist_cidr(entry_id, actor=None):
    """Delete an allowlist entry by row id. Returns True if a row was removed."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM enroll_allowlist WHERE id=?", (entry_id,))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def enroll_ip_allowed(ip):
    """Whether `ip` is permitted to enroll a new host. EMPTY allowlist => allow all
    (backward compatible). Loopback is always allowed (self-enroll / the BFF). A
    NON-empty allowlist with an unparseable source IP fails CLOSED (deny)."""
    rows = list_enroll_allowlist()
    if not rows:
        return True
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    for r in rows:
        try:
            if addr in ipaddress.ip_network(r["cidr"], strict=False):
                return True
        except ValueError:
            continue
    return False


def create_enroll_token(token, environment=""):
    conn = _connect()
    cur = conn.cursor()

    created = time.time()

    # Validity ceiling for an UNUSED bundle token (once claimed, the bound-host
    # reuse window in ENROLL_TOKEN_REUSE_WINDOW governs). Shortened from a year
    # to 30 days by default: a leaked-but-unused agent bundle shouldn't be able
    # to enroll a rogue host for that long. Tune with SYSIBLE_ENROLL_TOKEN_VALID_DAYS.
    expires = created + (ENROLL_TOKEN_VALID_DAYS * 24 * 60 * 60)

    cur.execute("""
    INSERT INTO enroll_tokens (
        token,
        created,
        expires,
        used,
        environment
    )
    VALUES (?, ?, ?, 0, ?)
    """,
    (
        _token_at_rest(token),
        created,
        expires,
        environment or ""
    ))

    conn.commit()
    conn.close()


def enroll_token_environment(token):
    """The environment stamped on `token` when its bundle was minted, or "" if none
    (or the token is unknown). Read AFTER consume so the enroll handler can drop a
    freshly-enrolled host straight into that environment. The row persists post-claim
    (used=1), so this still resolves once the token has been consumed."""
    if not token:
        return ""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT environment FROM enroll_tokens WHERE token=?", (_token_at_rest(token),))
    row = cur.fetchone()
    conn.close()
    return (row[0] or "") if row else ""


def create_reissue_token(token, host_id):
    """Mint an admin-authorized REISSUE token, pre-bound to an existing host_id.

    Ordinary enroll tokens can only create a brand-new host; re-binding an
    already-enrolled host_id (e.g. after a reinstall that wiped the agent's
    saved secret) requires either the current agent_secret or one of these
    tokens. Stored hashed and single-use like any enroll token, but marked
    reissue=1 and bound to host_id at generation so the enroll handler can
    authorize the re-bind of exactly that host and no other."""
    conn = _connect()
    cur = conn.cursor()
    created = time.time()
    expires = created + (ENROLL_TOKEN_VALID_DAYS * 24 * 60 * 60)
    cur.execute("""
    INSERT INTO enroll_tokens (token, created, expires, used, bound_host_id, reissue)
    VALUES (?, ?, ?, 0, ?, 1)
    """, (_token_at_rest(token), created, expires, host_id))
    conn.commit()
    conn.close()


def enroll_token_authorizes_rebind(token, host_id):
    """True if `token` is a valid, unexpired admin REISSUE token bound to `host_id`
    — i.e. an administrator explicitly authorized re-binding this specific existing
    host. Used, unknown, expired, non-reissue, or differently-bound tokens return
    False. This is the authorization gate that lets a reinstalled host reclaim its
    inventory row without letting a bearer-token holder hijack an arbitrary host."""
    if not token or not host_id:
        return False
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "SELECT expires, used, bound_host_id, reissue FROM enroll_tokens WHERE token=?",
        (_token_at_rest(token),))
    row = cur.fetchone()
    conn.close()
    if row is None:
        return False
    expires, used, bound_host_id, reissue = row
    if not reissue or used:
        return False
    if time.time() > (expires or 0):
        return False
    return bound_host_id == host_id


def validate_enroll_token(token):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    SELECT expires, used, bound_host_id, last_used
    FROM enroll_tokens
    WHERE token=?
    """,
    (_token_at_rest(token),))

    row = cur.fetchone()

    conn.close()

    if row is None:
        return False

    expires, used, bound_host_id, last_used = row

    # The 1-year ceiling is unconditional, even for a same-host reuse.
    if time.time() > expires:
        return False

    if not used:
        return True

    # Already claimed - only the originally-bound host gets a grace
    # window to reuse it (e.g. disenroll immediately followed by
    # re-running the same bundle). Any other claimant is rejected.
    if bound_host_id is None or last_used is None:
        return False

    return (time.time() - last_used) <= ENROLL_TOKEN_REUSE_WINDOW


def resolve_enroll_token_host(token, requested_host_id):
    """On a fresh (first-ever) claim, the host's own reported host_id
    is used as-is. On a within-window reuse, the agent has no memory
    of its old host_id (its agent_state.json was wiped), so it always
    reports a brand-new random one - this returns the ORIGINAL
    bound_host_id instead, so the reenrolling host lands on its old
    inventory entry rather than creating a duplicate."""
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT bound_host_id FROM enroll_tokens WHERE token=?", (_token_at_rest(token),))
    row = cur.fetchone()

    conn.close()

    if row and row[0]:
        return row[0]

    return requested_host_id


def invalidate_enroll_tokens_for_host(host_id):
    """Delete every enrollment token bound to this host_id so it can't be reused to
    re-enroll (within the reuse window). Called on a FORCE removal, which is the
    "make this host gone for good" action: without this, a still-running zombie
    agent whose token is baked into sysible_agent.env just re-enrolls onto the same
    host_id and the record you deleted reappears. Returns the number removed."""
    if not host_id:
        return 0
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM enroll_tokens WHERE bound_host_id=?", (host_id,))
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def purge_unconsumed_enroll_tokens():
    """Delete every enrollment token that has NOT yet been claimed (used=0).

    A minted-but-undelivered token is a 30-day (default) bearer that lets any host
    inside the IP allowlist enroll. If a token leaks — pasted into a shared log, a
    CI artifact, a chat — this lets an operator invalidate every outstanding one in
    a single action without waiting for expiry. Already-claimed tokens are left
    intact so a legitimate host's within-window re-enroll (disenroll → re-run bundle)
    still works. Returns the number removed."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM enroll_tokens WHERE used=0")
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def consume_enroll_token(token, host_id):
    """Atomically claim an enroll token for host_id. Returns True exactly once for a
    valid, still-claimable token; False if it was already consumed by a concurrent
    request (a different host_id). Single-use is enforced by the DB with a conditional
    UPDATE — NOT merely by a process-local lock — so two replicas racing the same
    token can't both enroll (mirrors consume_relay_token)."""
    # closing(): release the writer even if the UPDATE raises, so a locked-DB
    # error on the enroll path can't leak the single WAL writer.
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()

        # used=0 → a fresh first claim; bound_host_id=host_id → the same host
        # re-presenting its own token within the reuse window (idempotent re-bind).
        # Any other case (used=1 bound to a DIFFERENT host) claims 0 rows → False.
        cur.execute("""
        UPDATE enroll_tokens
        SET used=1, bound_host_id=?, last_used=?
        WHERE token=? AND (used=0 OR bound_host_id=?)
        """,
        (host_id, time.time(), _token_at_rest(token), host_id))

        claimed = cur.rowcount == 1
        conn.commit()
        return claimed


# =========================================================
# CONTROLLER CONFIGURATION (single row - hostname/IP/port for agent
# bundle generation; see Controller Configuration in the GUI)
# =========================================================
_RELAY_CONFIG_COLS = ("relay_host", "relay_user", "relay_port", "relay_identity",
                      "route_allowlist", "relay_os")


def get_relay_config():
    """The stored relay row as a dict, or {} when nothing has been saved.

    Returns {} rather than a row of empty strings on a fresh install, so
    backend.relay can tell "not set here" from "explicitly cleared" and fall
    through to the environment for each field independently."""
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute("SELECT " + ", ".join(_RELAY_CONFIG_COLS)
                    + " FROM relay_config WHERE id = 1")
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return {}
    return {col: (row[i] or "") for i, col in enumerate(_RELAY_CONFIG_COLS)}


def set_relay_config(values, actor="system"):
    """Upsert the relay row. Only the known columns are written; a field given as
    an empty string is stored empty, which means "fall back to the environment"
    rather than "route through an empty host" (backend.relay treats a blank relay
    host as the relay being off)."""
    vals = [str((values or {}).get(col) or "").strip() for col in _RELAY_CONFIG_COLS]
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO relay_config (id, " + ", ".join(_RELAY_CONFIG_COLS)
            + ", updated_at, updated_by) VALUES (1, "
            + ", ".join("?" for _ in _RELAY_CONFIG_COLS) + ", ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            + ", ".join(f"{col}=excluded.{col}" for col in _RELAY_CONFIG_COLS)
            + ", updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (*vals, time.time(), actor or ""))
        conn.commit()
    finally:
        conn.close()
    return True


def get_controller_config():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT hostname, ip, address_mode, port, configured FROM controller_config WHERE id=1")
    row = cur.fetchone()

    if row is None:
        # First read - seed a sane IP-based default rather than leaving the admin
        # staring at blank fields. IP-only by design: a bundle must never bake in a
        # hostname (that assumes DNS is set up on every managed host). Seed the
        # first detected NIC IP in "ip" mode, or "all" if none is detectable yet.
        # Left unconfigured (configured=0) since the admin hasn't saved anything.
        hostname = ""
        ip = ""
        try:
            from backend.agent_bundle import detect_local_ips
            _detected = detect_local_ips()
        except Exception:
            _detected = []
        if _detected:
            ip = _detected[0]
            address_mode = "ip"
        else:
            address_mode = "all"
        port = 9000
        configured = 0

        cur.execute(
            "INSERT INTO controller_config (id, hostname, ip, address_mode, port, configured) VALUES (1, ?, ?, ?, ?, ?)",
            (hostname, ip, address_mode, port, configured)
        )
        conn.commit()
    else:
        hostname, ip, address_mode, port, configured = row
        # Legacy "hostname" mode is migrated to IP on read — never surface a
        # hostname as the baked-in bundle address.
        address_mode = address_mode or ("ip" if ip else "all")

    conn.close()

    # Current live NIC addresses — used to auto-heal a stale saved IP and to
    # surface the box's real addresses to the UI.
    try:
        from backend.agent_bundle import detect_local_ips
        detected_ips = detect_local_ips()
    except Exception:
        detected_ips = []

    # Flag (do NOT rewrite) a stale DHCP-style address: if the saved IP is a
    # PRIVATE (RFC1918) address that is no longer one of this controller's live NIC
    # IPs — the classic "the box's DHCP lease changed" case — mark it stale so the
    # enrollment UI can warn and offer a one-click update. We never silently
    # override the saved IP: a controller is often reached at an address that isn't
    # a local NIC (NAT/port-forward, bridge, VPN), and clobbering that would strand
    # every agent. The admin stays in control; we just make the drift obvious.
    ip_stale = False
    if address_mode == "ip" and ip and detected_ips and ip not in detected_ips:
        try:
            import ipaddress
            ip_stale = bool(ipaddress.ip_address(ip).is_private)
        except ValueError:
            ip_stale = False

    # The single value agent bundles actually get baked in with -
    # whichever of hostname/ip address_mode points at. "all" mode has
    # no single stored address - the real list is computed live from
    # this controller's current NICs (see backend/agent_bundle.py's
    # resolve_controller_addresses), so there's nothing meaningful to
    # put here.
    # Never surface a hostname as the bundle address — IP-only by design. A legacy
    # "hostname" config falls back to the stored IP (blank until re-saved).
    if address_mode == "all":
        address = ""
    else:
        address = ip

    return {
        "hostname": hostname or "",
        "ip": ip or "",
        "address_mode": address_mode,
        "port": port,
        "address": address or "",
        # Current live NIC IPs, so the UI can show them and warn on a stale save.
        "detected_ips": detected_ips,
        # True when the saved private IP is no longer one of the box's NIC IPs
        # (stale DHCP lease) — the UI shows a warning + one-click update. The saved
        # IP itself is left untouched.
        "ip_stale": ip_stale,
        # True only once an admin has actually saved this page (see
        # set_controller_config) - false for the auto-seeded default
        # above, even though "address" is non-empty in that case.
        "configured": bool(configured),
    }


def get_license_config():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT license_key FROM license_config WHERE id=1")
    row = cur.fetchone()
    conn.close()

    return {"license_key": (row[0] if row and row[0] else "")}


def set_license_config(license_key):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO license_config (id, license_key)
    VALUES (1, ?)
    ON CONFLICT(id) DO UPDATE SET license_key=excluded.license_key
    """, (license_key,))

    conn.commit()
    conn.close()

    return get_license_config()


def set_controller_config(hostname, ip, address_mode, port):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO controller_config (id, hostname, ip, address_mode, port, configured)
    VALUES (1, ?, ?, ?, ?, 1)
    ON CONFLICT(id) DO UPDATE SET
        hostname=excluded.hostname,
        ip=excluded.ip,
        address_mode=excluded.address_mode,
        port=excluded.port,
        configured=1
    """,
    (hostname, ip, address_mode, port))

    conn.commit()
    conn.close()


# =========================================================
# PORTAL CONFIGURATION (single row - which port the Webserver
# Portal listens on; see Webserver Portal Configuration in the GUI)
# =========================================================
def get_portal_config():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT port FROM portal_config WHERE id=1")
    row = cur.fetchone()

    if row is None:
        port = int(os.getenv("SYSIBLE_PORTAL_PORT", "8090"))
        cur.execute("INSERT INTO portal_config (id, port) VALUES (1, ?)", (port,))
        conn.commit()
    else:
        port = row[0]

    conn.close()

    return {"port": port}


def set_portal_port(port):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO portal_config (id, port)
    VALUES (1, ?)
    ON CONFLICT(id) DO UPDATE SET port=excluded.port
    """, (port,))

    conn.commit()
    conn.close()


# =========================================================
# ENVIRONMENTAL POLICY (single row - target-host password/lockout/
# sudo/umask defaults; see Environmental Policies in the GUI)
# =========================================================
DEFAULT_ENVIRONMENTAL_POLICY = {
    "password": {"minlen": 12, "retry": 3, "dcredit": -1, "ucredit": -1, "lcredit": -1, "ocredit": -1},
    "lockout": {"deny": 5, "unlock_time": 900},
    "sudo": {"timestamp_timeout": 15, "require_password": True},
    "umask": "027",
}


def get_environmental_policy():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT policy_json FROM environmental_policy WHERE id=1")
    row = cur.fetchone()

    if row is None or not row[0]:
        policy = dict(DEFAULT_ENVIRONMENTAL_POLICY)
        cur.execute("""
        INSERT INTO environmental_policy (id, policy_json) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET policy_json=excluded.policy_json
        """, (json.dumps(policy),))
        conn.commit()
    else:
        try:
            policy = json.loads(row[0])
        except (TypeError, ValueError):
            policy = dict(DEFAULT_ENVIRONMENTAL_POLICY)

    conn.close()
    return policy


def set_environmental_policy(policy: dict):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO environmental_policy (id, policy_json) VALUES (1, ?)
    ON CONFLICT(id) DO UPDATE SET policy_json=excluded.policy_json
    """, (json.dumps(policy),))

    conn.commit()
    conn.close()


# =========================================================
# ADMINISTRATOR PASSWORD POLICY (single row - governs Sysible
# Controller admin/GUI-login accounts, not target-host Linux accounts)
# =========================================================
DEFAULT_ADMIN_PASSWORD_POLICY = {
    "minlen": 12, "dcredit": -1, "ucredit": -1, "lcredit": -1, "ocredit": -1,
}


def get_admin_password_policy():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("SELECT policy_json FROM admin_password_policy WHERE id=1")
    row = cur.fetchone()

    if row is None or not row[0]:
        policy = dict(DEFAULT_ADMIN_PASSWORD_POLICY)
        cur.execute("""
        INSERT INTO admin_password_policy (id, policy_json) VALUES (1, ?)
        ON CONFLICT(id) DO UPDATE SET policy_json=excluded.policy_json
        """, (json.dumps(policy),))
        conn.commit()
    else:
        try:
            policy = json.loads(row[0])
        except (TypeError, ValueError):
            policy = dict(DEFAULT_ADMIN_PASSWORD_POLICY)

    conn.close()
    return policy


def set_admin_password_policy(policy: dict):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO admin_password_policy (id, policy_json) VALUES (1, ?)
    ON CONFLICT(id) DO UPDATE SET policy_json=excluded.policy_json
    """, (json.dumps(policy),))

    conn.commit()
    conn.close()


# =========================================================
# PORTAL CREDENTIALS (single row - Webserver Portal login)
# =========================================================
def get_portal_credentials():
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute(
        "SELECT username, password_hash, password_salt, last_changed FROM portal_credentials WHERE id=1"
    )
    row = cur.fetchone()

    conn.close()

    return dict(row) if row else None


def set_portal_credentials(username, password_hash, password_salt):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO portal_credentials (id, username, password_hash, password_salt, last_changed)
    VALUES (1, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
        username=excluded.username,
        password_hash=excluded.password_hash,
        password_salt=excluded.password_salt,
        last_changed=excluded.last_changed
    """,
    (username, password_hash, password_salt, time.time()))

    conn.commit()
    conn.close()


def delete_portal_credentials():
    """Wipes the portal login outright - used by "Remove Login Access"
    in the GUI when an admin wants nobody able to log into the portal
    at all until new credentials are set, as opposed to just revoking
    today's sessions (delete_all_portal_sessions) while leaving the
    account itself intact."""
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM portal_credentials WHERE id=1")

    conn.commit()
    conn.close()


# =========================================================
# PORTAL LOGIN HISTORY (login successes/failures + credential
# changes against the shared portal account)
# =========================================================
def log_portal_event(event, username, ip="", detail=""):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO portal_login_history (timestamp, event, username, ip, detail)
    VALUES (?, ?, ?, ?, ?)
    """, (time.time(), event, username, ip, detail))

    conn.commit()
    conn.close()


def get_portal_login_history(limit=200):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT timestamp, event, username, ip, detail
    FROM portal_login_history
    ORDER BY timestamp DESC
    LIMIT ?
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    return rows


def get_last_portal_login():
    """Most recent successful login, or None if there's never been
    one - used by the Webserver Portal Configuration page to show
    "last successful login" without the GUI having to page through
    the whole history itself."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT timestamp, username, ip
    FROM portal_login_history
    WHERE event = 'login_success'
    ORDER BY timestamp DESC
    LIMIT 1
    """)
    row = cur.fetchone()
    conn.close()

    return dict(row) if row else None


# =========================================================
# PORTAL SESSIONS (one row per active post-login cookie - lets the
# admin GUI, a separate process from the portal subprocess that
# actually issues these, list and revoke them)
# =========================================================
def create_portal_session(token, expires, ip=""):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    INSERT INTO portal_sessions (token, created, expires, ip)
    VALUES (?, ?, ?, ?)
    """, (_token_at_rest(token), time.time(), expires, ip))

    conn.commit()
    conn.close()


def get_portal_session(token):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("SELECT * FROM portal_sessions WHERE token=?", (_token_at_rest(token),))
    row = cur.fetchone()
    conn.close()

    return dict(row) if row else None


def delete_portal_session_by_token(token):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM portal_sessions WHERE token=?", (_token_at_rest(token),))
    conn.commit()
    conn.close()


def delete_portal_session(session_id):
    """Same delete as above, but by the auto-increment id shown to the
    admin GUI - list_portal_sessions() below deliberately never sends
    the actual token (a bearer credential, equivalent to a password)
    over the admin API, so revocation has to key off this instead."""
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM portal_sessions WHERE id=?", (session_id,))
    conn.commit()
    conn.close()


def purge_expired_portal_sessions():
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM portal_sessions WHERE expires <= ?", (time.time(),))
    conn.commit()
    conn.close()


def delete_all_portal_sessions():
    """Used when credentials are reset - every existing session was
    issued under the old password, so they're invalidated rather than
    left to linger until their TTL naturally expires."""
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM portal_sessions")
    conn.commit()
    conn.close()


def list_portal_sessions():
    purge_expired_portal_sessions()

    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT id, created, expires, ip
    FROM portal_sessions
    ORDER BY created DESC
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    return rows


# =========================================================
# ADMINISTRATORS (multiple rows - gates the web console itself)
# Replaces the old single-row admin_credentials table; see the
# migration in init_db() above.
# =========================================================
def list_administrators():
    """Account list for the Administrators UI - never includes the
    password hash/salt."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT username, must_change_password, created, created_by, last_login, role, sudo_connect
    FROM administrators
    ORDER BY created ASC
    """)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    return rows


def count_administrators():
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM administrators")
    count = cur.fetchone()[0]
    conn.close()
    return count


def count_administrators_by_role(role):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM administrators WHERE role=?", (role,))
    count = cur.fetchone()[0]
    conn.close()
    return count


def set_administrator_role(username, role):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE administrators SET role=? WHERE username=?", (role, username))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def adopt_administrator_for_sso(username, role, password_hash, password_salt):
    """Hand an existing LOCAL administrator row over to SLOP single sign-on.

    WHY THIS EXISTS. SSO provisioning used to REFUSE a username already held by a
    locally-created admin, and the refusal was terminal: the console would not mint
    a session, so the operator got the console's own login screen — which, in SSO
    mode, answers every credential with "this console has no separate login". A
    Controller set up standalone and later put behind SLOP (the ordinary upgrade
    path, and both default to the name `admin`) was simply unreachable.

    Adoption cannot escalate anything: the role written here is the one SLOP
    asserts, and only a SLOP superuser can mint a username in the first place — and
    they can already reach any role on this controller by creating a fresh name. It
    does move ownership, so it is deliberately lossy in the safe direction:

      * the local password is replaced with an unusable random one, so the adopted
        account cannot still be signed into at the controller's own /admin/login;
      * sudo_connect is cleared — a grant made to the LOCAL admin must not ride
        along to whoever now holds that name in SLOP;
      * must_change_password is cleared, since there is no local password to rotate.
    """
    conn = _connect()
    cur = conn.cursor()
    cur.execute("""
    UPDATE administrators
    SET created_by='sso', role=?, password_hash=?, password_salt=?,
        must_change_password=0, sudo_connect=0
    WHERE username=?
    """, (role, password_hash, password_salt, username))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


def set_administrator_sudo_connect(username, allowed):
    """Grant/revoke this admin's access to the Sysible Connect terminal's
    "Send sudo password" button. Superuser-gated at the route layer."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE administrators SET sudo_connect=? WHERE username=?",
                (1 if allowed else 0, username))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed > 0


# --- Admin login tokens (RBAC identity) ---
def create_admin_token(token, username, role, expiry):
    conn = _connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO admin_tokens (token, username, role, expiry) VALUES (?, ?, ?, ?)",
        (_token_at_rest(token), username, role, expiry),
    )
    conn.commit()
    conn.close()


def resolve_admin_token(token):
    """Return {'username','role'} for a valid, unexpired token, else None.
    Invalid/expired/stale tokens are deleted as a side effect.

    Beyond the 12h expiry, the token is cross-checked against the LIVE account:
    it's rejected (and deleted) if the administrator no longer exists or no
    longer holds the role the token was minted with. Without this a removed
    admin keeps full API access, and a demoted superuser keeps superuser
    powers, until their token happens to expire — a revocation control silently
    deferred up to 12h. (Password resets can't be caught this way since the
    username/role are unchanged, so those call delete_admin_tokens_for_user.)"""
    if not token:
        return None
    tk = _token_at_rest(token)
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT username, role, expiry FROM admin_tokens WHERE token=?", (tk,))
    row = cur.fetchone()
    result = None
    if row:
        stale = (row["expiry"] or 0) < time.time()
        if not stale:
            cur.execute("SELECT role FROM administrators WHERE username=?", (row["username"],))
            acct = cur.fetchone()
            # Account gone, or role changed since the token was minted → stale.
            if acct is None or (acct["role"] or "superuser") != (row["role"] or "superuser"):
                stale = True
        if stale:
            cur.execute("DELETE FROM admin_tokens WHERE token=?", (tk,))
            conn.commit()
        else:
            result = {"username": row["username"], "role": row["role"]}
    conn.close()
    return result


def delete_admin_token(token):
    if not token:
        return
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM admin_tokens WHERE token=?", (_token_at_rest(token),))
    conn.commit()
    conn.close()


def delete_admin_tokens_for_user(username):
    """Revoke ALL live login tokens for one administrator — used when their
    account is removed, their role changes, or their password is reset, so an
    existing session can't outlive the change (up to the 12h token TTL)."""
    if not username:
        return
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM admin_tokens WHERE username=?", (username,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Durable login throttle — persisted brute-force lockout that survives a
# controller restart / crash-loop (the previous in-memory dict did not).
# ---------------------------------------------------------------------------
def login_throttle_locked_for(key):
    """Seconds remaining on `key`'s lockout, or 0 if not locked."""
    if not key:
        return 0
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT until FROM login_throttle WHERE key=?", (key,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return 0
    remaining = (row[0] or 0) - time.time()
    return int(remaining) if remaining > 0 else 0


def login_throttle_record_failure(key, window_s, max_failures, lockout_s):
    """Record one failed attempt for `key`; if it reaches `max_failures` within
    `window_s`, set a `lockout_s` lockout. Returns the lockout seconds now in
    effect (0 if not yet locked). Atomic under the connection."""
    if not key:
        return 0
    now = time.time()
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT fails, until FROM login_throttle WHERE key=?", (key,))
    row = cur.fetchone()
    try:
        fails = json.loads(row[0]) if row and row[0] else []
    except (ValueError, TypeError):
        fails = []
    until = (row[1] if row else 0) or 0
    fails = [t for t in fails if isinstance(t, (int, float)) and now - t < window_s]
    fails.append(now)
    locked = 0
    if len(fails) >= max_failures:
        until = now + lockout_s
        fails = []
        locked = lockout_s
    elif until > now:
        locked = int(until - now)
    cur.execute(
        "INSERT INTO login_throttle (key, fails, until) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET fails=excluded.fails, until=excluded.until",
        (key, json.dumps(fails), until))
    conn.commit()
    conn.close()
    return locked


def login_throttle_clear(key):
    """Clear a key's throttle state — called on a successful login."""
    if not key:
        return
    conn = _connect()
    cur = conn.cursor()
    cur.execute("DELETE FROM login_throttle WHERE key=?", (key,))
    conn.commit()
    conn.close()


# Redact secret-bearing arguments before a command string is persisted to the
# audit log. The agent deliberately refuses to log command text because it can
# carry passwords/tokens/keys passed as args; the controller stores it for
# accountability, so scrub the well-known secret-carrying forms (value replaced
# with ***) rather than keeping them in cleartext at rest. Conservative on
# purpose — it targets known flags/patterns and leaves the rest of the command
# readable so the audit trail stays useful.
import re as _re

# One shell word as a builder emits it. `(\S+)` alone stopped at the first
# space, leaving the tail of a quoted secret in the clear — and shlex.quote
# quotes anything with a space. It also has to survive quoting's awkward form:
# a value containing a single quote comes out as 'ab'"'"'cd', three adjacent
# chunks with no space between them, so the word is a RUN of quoted chunks and
# bare characters rather than one chunk. The bare branch stops at a shell
# separator so a redaction can never swallow the next command.
_TOK = r'''(?:'[^']*'|"[^"]*"|[^\s'";|&<>()])+'''

_SECRET_PATTERNS = [
    # --password=xxx / --token xxx  (long or short opts, = or space)
    _re.compile(
        r'(?i)(--?(?:password|passwd|pass|passphrase|token|secret|api[-_]?key|apikey|'
        r'auth[-_]?token|access[-_]?key|private[-_]?key|client[-_]?secret|'
        r'activation[-_]?key|reg[-_]?code|license[-_]?key)[=\s]+)' + _TOK),
    # KEY=value env-style assignments for the same sensitive names
    _re.compile(
        r'(?i)\b((?:password|passwd|token|secret|api[-_]?key|apikey|access[-_]?key|'
        r'client[-_]?secret|activation[-_]?key|reg[-_]?code)\s*=\s*)' + _TOK),
    # Authorization: Bearer xxx  /  Authorization: Basic xxx
    _re.compile(r'(?i)(authorization:\s*(?:bearer|basic)\s+)' + _TOK),

    # ---- POSITIONAL secrets -------------------------------------------------
    # The patterns above all key on a NAME next to the value. Several
    # subscription and credential tools take the secret as a bare positional
    # argument instead, so there is no name to key on and every one of them was
    # stored in cleartext — readable in the activity feed by the read-only
    # auditor role, which exists to review exactly that feed.
    #
    # Each is anchored on the command that consumes it, not on the value, so
    # they cannot fire on unrelated text. tests/test_the_activity_log_keeps_no
    # _secrets.py drives a sentinel through EVERY password-typed parameter of
    # every registered action and fails if one survives, so a new builder that
    # puts a secret on a command line is caught here rather than in a log.
    #
    # SUSEConnect -r <registration code> -e <email>
    _re.compile(r'(\bSUSEConnect\b[^\n]*?\s-r\s+)' + _TOK),
    # "$PRO" attach <token>  /  pro attach <token>  /  ua attach <token>
    _re.compile(r'((?:"\$PRO"|\bpro\b|\bua\b)\s+attach\s+)' + _TOK),
    # printf '%s' <secret> > "$cred"   — realm join's AD password, kinit's
    # password. Right-anchored on the redirect, so the whole operand goes
    # whatever quoting it arrived in.
    _re.compile(r"(printf\s+'%s'\s+)(.*?)(\s*>\s*\"\$cred\")"),
    # printf 'username=%s\npassword=%s\n' <user> <secret> > "$cred" — CIFS.
    # The username is kept; it is not a secret and it is already in the mount
    # options next to it.
    _re.compile(r"(printf\s+'username=%s\\npassword=%s\\n'\s+" + _TOK +
                r"\s+)(.*?)(\s*>\s*\"\$cred\")"),
]


def _redact_secrets(command):
    """Replace secret-bearing arguments with *** before the command is stored.

    A pattern may capture a trailing anchor as its LAST group (e.g. the
    `> "$cred"` a printf redirects into); everything between the first group and
    that anchor is what gets replaced. Without it, a positional secret has no
    name beside it to key on.

    Still a denylist, and still conservative on purpose — the rest of the
    command stays readable, because an audit trail whose command column says
    nothing is not an audit trail. What stops it drifting is the test, which
    drives a sentinel through every password-typed parameter of every action.
    """
    if not command:
        return command

    def _sub(m):
        groups = m.groups()
        if len(groups) >= 3:        # leading context, secret, trailing anchor
            return m.group(1) + "***" + m.group(len(groups))
        return m.group(1) + "***"

    out = command
    for pat in _SECRET_PATTERNS:
        out = pat.sub(_sub, out)
    return out


# ---------------------------------------------------------------------------
# Tamper-evident audit chain (activity_log + admin_audit_log)
#
# Each appended row's hash covers the PREVIOUS row's hash plus this row's own
# content, so editing, reordering or deleting a retained row breaks the chain
# and verify_*_chain() reports the first break. When a controller secret-vault
# master key is resolvable the digest is a keyed HMAC-SHA256 — unforgeable
# without the key, so even an attacker with DB write access can't recompute a
# valid chain; without a key it degrades to plain SHA-256 (tamper-EVIDENT, but
# forgeable). The writes are serialized under a lock so concurrent writers can't
# fork the chain (two rows sharing one prev_hash). Activity is per-admin-action,
# not a hot path, so the lock is cheap.
# ---------------------------------------------------------------------------
_ACTIVITY_LOCK = threading.Lock()
_ACTIVITY_GENESIS = "sysible-activity-genesis-v1"
_ADMIN_AUDIT_LOCK = threading.Lock()
_ADMIN_AUDIT_GENESIS = "sysible-admin-audit-genesis-v1"


def _digest_payload(fields):
    """INJECTIVE encoding of the row fields: each is length-prefixed (4-byte
    big-endian) so no field value can be confused with a field boundary (a plain
    separator join would let a field containing the separator re-split across
    columns to the same digest)."""
    import struct as _struct
    out = bytearray()
    for f in fields:
        b = (f or "").encode("utf-8")
        out += _struct.pack(">I", len(b))
        out += b
    return bytes(out)


def _audit_key():
    """The HMAC key for the audit chain (bytes) or None if no master key is
    resolvable. Isolated so tests can monkeypatch it."""
    try:
        from backend import secret_vault
        return secret_vault.audit_hmac_key()
    except Exception:
        return None


class AuditKeyUnavailable(RuntimeError):
    """Raised in strict-audit mode when an auditable action can't be HMAC-keyed —
    so the action fails CLOSED rather than writing a forgeable unkeyed row."""


def _audit_required():
    """The audit chain must NOT silently degrade to unkeyed (forgeable) SHA-256
    when the HMAC key is unavailable. STRICT BY DEFAULT (mirrors
    SYSIBLE_SECRET_REQUIRED): a master key is normally always resolvable (a 0600
    local key auto-creates), so this only bites a genuinely broken host (no crypto
    lib / unwritable key dir) or an offline copy attack — where failing closed is
    the correct posture. A deliberate degraded/dev environment can opt OUT with
    SYSIBLE_AUDIT_REQUIRED=0, which restores the old unkeyed-fallback behaviour."""
    import os
    return (os.getenv("SYSIBLE_AUDIT_REQUIRED", "1") or "").strip().lower() not in (
        "0", "false", "no", "off")


_AUDIT_UNKEYED_WARNED = False


def _warn_audit_unkeyed_once():
    """Warn once when the chain is being written UNKEYED (plain SHA-256), which is
    forgeable by anyone with DB write access — so an operator running the keyed
    posture notices a key outage rather than discovering it only via verify."""
    global _AUDIT_UNKEYED_WARNED
    if _AUDIT_UNKEYED_WARNED:
        return
    _AUDIT_UNKEYED_WARNED = True
    import sys
    print("[audit] WARNING: no master key available — the activity/audit log is being "
          "written UNKEYED (plain SHA-256) and is forgeable by anyone with DB write "
          "access. Set SYSIBLE_SECRET_KEY / SYSIBLE_SECRET_KEY_CMD to key the chain.",
          file=sys.stderr)


def _activity_digest(prev_hash, timestamp, username, host, description, command,
                     algo="sha256", key=None):
    """Digest over the previous entry's hash plus this row's canonical content. The
    algo is bound into the payload so a row can't be silently downgraded to the
    weaker (unkeyed) scheme without changing its hash."""
    payload = _digest_payload([
        algo, prev_hash or "", "%.6f" % float(timestamp or 0.0),
        username or "", host or "", description or "", command or "",
    ])
    if algo == "hmac-sha256" and key:
        return hmac.new(key, payload, hashlib.sha256).hexdigest()
    return hashlib.sha256(payload).hexdigest()


def _admin_audit_digest(prev_hash, timestamp, event, username, detail,
                        algo="sha256", key=None):
    """Admin-audit counterpart of _activity_digest (event/username/detail)."""
    payload = _digest_payload([
        algo, prev_hash or "", "%.6f" % float(timestamp or 0.0),
        event or "", username or "", detail or "",
    ])
    if algo == "hmac-sha256" and key:
        return hmac.new(key, payload, hashlib.sha256).hexdigest()
    return hashlib.sha256(payload).hexdigest()


def _bump_chain_head(chain, last_id, last_entry_hash):
    """Best-effort advance of a chain's high-water mark, in its OWN short
    transaction AFTER the append committed. NEVER raises — a failure here must not
    fail/roll back the audit write it follows. The mark only ADVANCES (WHERE
    last_id <= ?), and retention trims the OLDEST rows, so a stale mark can only
    under-report, never raise a false truncation alarm."""
    if last_id is None:
        return
    try:
        with contextlib.closing(_connect()) as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE audit_chain_head SET last_id = ?, last_entry_hash = ?, updated_at = ? "
                "WHERE chain = ? AND last_id <= ?",
                (last_id, last_entry_hash, time.time(), chain, last_id))
            if cur.rowcount == 0:
                try:
                    cur.execute(
                        "INSERT INTO audit_chain_head (chain, last_id, last_entry_hash, updated_at) "
                        "VALUES (?, ?, ?, ?)", (chain, last_id, last_entry_hash, time.time()))
                except Exception:
                    pass
            conn.commit()
    except Exception:
        pass


def _chain_head_last_id(chain):
    """The recorded high-water-mark id for `chain`, or None. Never raises."""
    try:
        with contextlib.closing(_connect()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT last_id FROM audit_chain_head WHERE chain = ?", (chain,))
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else None
    except Exception:
        return None


def _seed_chain_head(conn, chain, last_id, last_entry_hash):
    """Set a chain's high-water mark during the one-time backfill (uses the passed
    connection so it participates in init_db's setup). Never raises."""
    if last_id is None:
        return
    try:
        conn.execute(
            "INSERT INTO audit_chain_head (chain, last_id, last_entry_hash, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(chain) DO UPDATE SET "
            "last_id=excluded.last_id, last_entry_hash=excluded.last_entry_hash, "
            "updated_at=excluded.updated_at",
            (chain, last_id, last_entry_hash, time.time()))
        conn.commit()
    except Exception:
        pass


def _backfill_audit_chains(conn):
    """One-time: hash-chain any pre-existing audit rows (in id order) so the whole
    retained history is tamper-evident, then seed the chain high-water marks. Runs
    only while a table has rows but NONE are hashed yet (the first upgrade); a
    live, already-chained table is left untouched so a re-run can't rewrite it."""
    key = _audit_key()
    algo = "hmac-sha256" if key else "sha256"
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM activity_log")
    total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM activity_log WHERE entry_hash IS NOT NULL")
    hashed = cur.fetchone()[0]
    if total and not hashed:
        prev = _ACTIVITY_GENESIS
        last_id = None
        for r in cur.execute(
                "SELECT id, timestamp, username, host, description, command "
                "FROM activity_log ORDER BY id ASC").fetchall():
            entry = _activity_digest(prev, r[1], r[2], r[3], r[4], r[5], algo=algo, key=key)
            conn.execute("UPDATE activity_log SET prev_hash=?, entry_hash=?, hash_algo=? WHERE id=?",
                         (prev, entry, algo, r[0]))
            prev, last_id = entry, r[0]
        conn.commit()
        _seed_chain_head(conn, "activity", last_id, prev)

    cur.execute("SELECT COUNT(*) FROM admin_audit_log")
    total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM admin_audit_log WHERE entry_hash IS NOT NULL")
    hashed = cur.fetchone()[0]
    if total and not hashed:
        prev = _ADMIN_AUDIT_GENESIS
        last_id = None
        for r in cur.execute(
                "SELECT id, timestamp, event, username, detail "
                "FROM admin_audit_log ORDER BY id ASC").fetchall():
            entry = _admin_audit_digest(prev, r[1], r[2], r[3], r[4], algo=algo, key=key)
            conn.execute("UPDATE admin_audit_log SET prev_hash=?, entry_hash=?, hash_algo=? WHERE id=?",
                         (prev, entry, algo, r[0]))
            prev, last_id = entry, r[0]
        conn.commit()
        _seed_chain_head(conn, "admin_audit", last_id, prev)


# --- Activity log (Live Activity & Logs feed) ---
def log_activity(username, host, description, command="", source=None):
  ts = time.time()
  uname = username or "(unknown)"
  h = host or ""
  desc = description or ""
  cmd = _redact_secrets(command or "")
  entry = None
  _new_id = None
  key = _audit_key()
  algo = "hmac-sha256" if key else "sha256"
  if not key:
    # Fail CLOSED by default: an action that can't be tamper-evidently keyed must
    # not be written as a forgeable unkeyed row. Opt out with SYSIBLE_AUDIT_REQUIRED=0.
    if _audit_required():
      raise AuditKeyUnavailable(
          "audit HMAC key unavailable (SYSIBLE_AUDIT_REQUIRED=1) — refusing to "
          "write an unkeyed, forgeable activity row")
    _warn_audit_unkeyed_once()
  with _ACTIVITY_LOCK:
    with contextlib.closing(_connect()) as conn:  # close even if the write raises
      cur = conn.cursor()
      # Chain this row to the most recent one's hash (genesis for the first).
      cur.execute("SELECT entry_hash FROM activity_log ORDER BY id DESC LIMIT 1")
      _row = cur.fetchone()
      prev = (_row[0] if _row and _row[0] else _ACTIVITY_GENESIS)
      entry = _activity_digest(prev, ts, uname, h, desc, cmd, algo=algo, key=key)
      cur.execute(
          "INSERT INTO activity_log (timestamp, username, host, description, command, source, prev_hash, entry_hash, hash_algo) "
          "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
          (ts, uname, h, desc, cmd, source or "api", prev, entry, algo),
      )
      _new_id = cur.lastrowid
      conn.commit()
      # Cap the table so it can't grow unbounded, but keep enough history to be
      # useful as an audit record. SYSIBLE_ACTIVITY_LOG_MAX_ROWS (default 500000,
      # ~months of history) tunes it; set 0 to disable trimming when an external
      # SIEM/export owns retention. Trim by id window off the just-inserted rowid
      # (indexed range delete of the rows that fell out of the window). Trimming
      # the OLDEST rows is authorized retention, not tampering — the chain still
      # verifies forward from the oldest RETAINED row.
      if _ACTIVITY_LOG_MAX_ROWS > 0:
          cutoff = cur.lastrowid - _ACTIVITY_LOG_MAX_ROWS
          if cutoff > 0:
              cur.execute("DELETE FROM activity_log WHERE id <= ?", (cutoff,))
              conn.commit()
  # Advance the chain high-water mark AFTER the append committed — isolated and
  # best-effort, so it can never fail or roll back the audit write above.
  _bump_chain_head("activity", _new_id, entry)


def verify_activity_chain():
    """Recompute the hash chain over the retained activity_log and report the
    first break. Returns {ok, checked, broken_at, keyed}. Trimmed-away history is
    not a break (verified from the oldest retained hashed row). `keyed` is True
    only when every checked row is HMAC-keyed — i.e. unforgeable without the
    master key rather than merely SHA-256 tamper-evident."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        "SELECT id, timestamp, username, host, description, command, prev_hash, entry_hash, hash_algo "
        "FROM activity_log WHERE entry_hash IS NOT NULL ORDER BY id ASC"
    )
    rows = cur.fetchall()
    conn.close()
    key = _audit_key()
    checked = 0
    expected_prev = None
    seen_keyed = False
    all_keyed = True
    for r in rows:
        if expected_prev is not None and (r["prev_hash"] or "") != expected_prev:
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        algo = (r["hash_algo"] or "sha256") if "hash_algo" in r.keys() else "sha256"
        if algo == "hmac-sha256" and not key:
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        # Downgrade defence: once the chain is keyed it must stay keyed — a later
        # unkeyed row is an attacker rewriting a keyed entry under plain SHA-256.
        if algo != "hmac-sha256":
            all_keyed = False
            if seen_keyed:
                return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        else:
            seen_keyed = True
        recomputed = _activity_digest(r["prev_hash"], r["timestamp"], r["username"],
                                      r["host"], r["description"], r["command"],
                                      algo=algo, key=key)
        if recomputed != (r["entry_hash"] or ""):
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        expected_prev = r["entry_hash"]
        checked += 1
    result = {"ok": True, "checked": checked, "broken_at": None,
              "keyed": bool(checked and all_keyed)}
    # Tail-truncation: a recorded high-water mark ABOVE the actual tail id means
    # rows were deleted from the END of the chain (the prev_hash walk can't see a
    # tail cut). Best-effort; a missing/behind mark never raises a false alarm.
    _actual_max = rows[-1]["id"] if rows else 0
    _head_id = _chain_head_last_id("activity")
    if _head_id is not None and _head_id > _actual_max:
        result.update({"ok": False, "truncated": True, "broken_at": _actual_max,
                       "recorded_head_id": _head_id})
    return result


def get_agent_hostname(host_id):
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT hostname FROM agents WHERE host_id=?", (host_id,))
    row = cur.fetchone()
    conn.close()
    return (row[0] if row else None) or host_id


ACTIVITY_SOURCES = ("user", "api", "automation", "schedule")


def _activity_where(source):
    """(sql-fragment, args) selecting one class of caller, or ("", []) for all.

    `source` may name one class or several, comma-separated — the feed's chips
    ask for one, a report asks for "everything a person or a schedule did".
    An unknown name selects nothing rather than quietly widening to everything:
    a filter that cannot be honoured must not answer with the unfiltered set."""
    if not source:
        return "", []
    names = [s.strip() for s in str(source).split(",") if s.strip()]
    if not names:
        return "", []
    if any(n not in ACTIVITY_SOURCES for n in names):
        return "0", []          # no such class — match nothing, not everything
    marks = ", ".join("?" for _ in names)
    return f"COALESCE(source, 'api') IN ({marks})", list(names)


def get_activity_log(limit=200, since_id=0, source=None, before_id=0):
    """Newest-first activity rows. `source` filters to one class of caller —
    'user', 'api', 'automation' or 'schedule' — so an operator can read what
    PEOPLE did without the controller's own read-only sweeps burying it. Rows
    written before the column existed have source NULL and are treated as 'api',
    which is what they were (the pre-existing feed was overwhelmingly key-only
    dispatch).

    The filter is applied HERE, in SQL, before the LIMIT. Filtering after the
    limit — fetch the newest 200 of everything, then narrow in the browser —
    is what made the feed look like it only held today: on a fleet of any size
    the sweeps fill those 200 rows within hours, so the handful of operator
    actions that survived the narrowing were all that was left to show.

    `before_id` pages BACKWARDS: rows older than that id, newest-first. That is
    how the console reaches last week without asking for every row since.
    `since_id` is the forward/incremental poll and takes precedence."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cols = "id, timestamp, username, host, description, command, COALESCE(source, 'api') AS source"
    src_sql, src_args = _activity_where(source)

    def _where(*extra):
        parts = [p for p in ([src_sql] + list(extra)) if p]
        return ("WHERE " + " AND ".join(parts)) if parts else ""

    if since_id and since_id > 0:
        # Incremental poll: select the CONTIGUOUS oldest-unseen window above since_id
        # (ORDER BY id ASC), not the newest `limit`. A plain `id > since_id ORDER BY id
        # DESC LIMIT n` returns only the newest n rows and silently drops the rows in
        # (since_id, max-n] — a poller advancing its cursor to the max it saw never
        # gets them again (audit-feed data loss during a fleet-wide burst). We keep the
        # newest-first RESPONSE shape by reversing, so callers are unaffected.
        cur.execute(
            f"SELECT {cols} FROM activity_log {_where('id > ?')} ORDER BY id ASC LIMIT ?",
            (*src_args, since_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
    elif before_id and before_id > 0:
        # Page back: the newest `limit` rows OLDER than before_id.
        cur.execute(
            f"SELECT {cols} FROM activity_log {_where('id < ?')} ORDER BY id DESC LIMIT ?",
            (*src_args, before_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
    else:
        # Initial / latest-N view: newest-first.
        cur.execute(
            f"SELECT {cols} FROM activity_log {_where()} ORDER BY id DESC LIMIT ?",
            (*src_args, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def count_activity_sources():
    """How many retained rows each class of caller holds, plus the id of the
    oldest and newest retained row and their timestamps.

    The feed's chips used to count only what the browser had already fetched, so
    "People 0 · Automation 23" meant "none of the newest 23 rows were a person"
    while the log itself held thousands of them. A count has to come from the
    table or it is not a count."""
    conn = _connect()
    cur = conn.cursor()
    out = {"counts": {s: 0 for s in ACTIVITY_SOURCES}, "total": 0,
           "oldest_id": 0, "newest_id": 0, "oldest_ts": None, "newest_ts": None}
    try:
        for src, n in cur.execute(
                "SELECT COALESCE(source, 'api'), COUNT(*) FROM activity_log GROUP BY 1"):
            out["counts"][src] = out["counts"].get(src, 0) + n
            out["total"] += n
        row = cur.execute("SELECT MIN(id), MAX(id), MIN(timestamp), MAX(timestamp) "
                          "FROM activity_log").fetchone()
        if row and row[1]:
            out["oldest_id"], out["newest_id"] = row[0] or 0, row[1] or 0
            out["oldest_ts"], out["newest_ts"] = row[2], row[3]
    finally:
        conn.close()
    return out


def activity_between(start_ts, end_ts, source=None, limit=0):
    """Every retained activity row in [start_ts, end_ts), oldest-first — the
    report's reading of the log. `limit` of 0 means no cap: a monthly report
    that silently stopped at 200 rows would be worse than no report at all.
    Callers that must bound the response pass one explicitly."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cols = "id, timestamp, username, host, description, command, COALESCE(source, 'api') AS source"
    src_sql, src_args = _activity_where(source)
    parts = [p for p in (src_sql, "timestamp >= ?", "timestamp < ?") if p]
    sql = (f"SELECT {cols} FROM activity_log WHERE " + " AND ".join(parts)
           + " ORDER BY timestamp ASC, id ASC")
    args = [*src_args, float(start_ts), float(end_ts)]
    if limit and limit > 0:
        sql += " LIMIT ?"
        args.append(int(limit))
    rows = [dict(r) for r in cur.execute(sql, args)]
    conn.close()
    return rows


def _forward_row():
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM log_forwarding WHERE id=1")
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT OR IGNORE INTO log_forwarding (id, config_json) VALUES (1, NULL)")
        conn.commit()
        cur.execute("SELECT * FROM log_forwarding WHERE id=1")
        row = cur.fetchone()
    out = dict(row) if row else {}
    conn.close()
    return out


def get_log_forwarding():
    """{config, cursor_id, sent, last_sent_at, last_error, last_error_at}.

    The config is returned RAW (as stored); callers normalize it through
    backend.log_forward so there is one place that decides what a valid value is.
    """
    row = _forward_row()
    cfg = {}
    if row.get("config_json"):
        try:
            cfg = json.loads(row["config_json"])
        except (TypeError, ValueError):
            cfg = {}
    return {"config": cfg if isinstance(cfg, dict) else {},
            "cursor_id": row.get("cursor_id") or 0,
            "sent": row.get("sent") or 0,
            "last_sent_at": row.get("last_sent_at"),
            "last_error": row.get("last_error") or "",
            "last_error_at": row.get("last_error_at")}


def set_log_forwarding(config: dict, start_at=None):
    """Store the config. `start_at` sets the cursor — used when forwarding is
    switched ON, so an operator chooses between 'from now' (the id of the newest
    row) and 'everything retained' (0) instead of discovering which it did by
    watching a SIEM fill up with months of history."""
    _forward_row()           # make sure the row exists
    conn = _connect()
    cur = conn.cursor()
    if start_at is None:
        cur.execute("UPDATE log_forwarding SET config_json=? WHERE id=1",
                    (json.dumps(config or {}),))
    else:
        cur.execute("UPDATE log_forwarding SET config_json=?, cursor_id=?, "
                    "last_error='', last_error_at=NULL WHERE id=1",
                    (json.dumps(config or {}), int(start_at)))
    conn.commit()
    conn.close()
    return get_log_forwarding()


def record_forward_progress(last_id: int, count: int):
    """Advance the cursor to the last row the collector took, and clear the
    error. Called only after a send returned, so a row is never skipped because
    a send failed."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE log_forwarding SET cursor_id=?, sent=COALESCE(sent,0)+?, "
                "last_sent_at=?, last_error='', last_error_at=NULL WHERE id=1",
                (int(last_id), int(count), time.time()))
    conn.commit()
    conn.close()


def record_forward_error(message: str):
    """Remember why nothing is leaving. The cursor is untouched: the rows that
    did not go out are still owed."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("UPDATE log_forwarding SET last_error=?, last_error_at=? WHERE id=1",
                (str(message or "")[:500], time.time()))
    conn.commit()
    conn.close()


def activity_since(cursor_id: int, limit: int = 500, source=None):
    """Activity rows with id > cursor_id, OLDEST FIRST, including the chain hash.

    Oldest-first and contiguous because this feeds the syslog forwarder, which
    advances a cursor: the newest-N shape get_activity_log returns for the
    console would silently skip everything between the cursor and the newest N
    during a fleet-wide burst, and a skipped audit row is never coming back.
    entry_hash rides along so a collector's copy can be reconciled against the
    controller's own tamper-evident chain.
    """
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    src_sql, src_args = _activity_where(source)
    where = "id > ?" + (f" AND {src_sql}" if src_sql else "")
    rows = [dict(r) for r in cur.execute(
        "SELECT id, timestamp, username, host, description, command, "
        "COALESCE(source, 'api') AS source, entry_hash "
        f"FROM activity_log WHERE {where} ORDER BY id ASC LIMIT ?",
        (int(cursor_id), *src_args, int(limit)))]
    conn.close()
    return rows


def newest_activity_id():
    """The id of the newest retained row, or 0. 'Start forwarding from now'."""
    conn = _connect()
    cur = conn.cursor()
    row = cur.execute("SELECT MAX(id) FROM activity_log").fetchone()
    conn.close()
    return (row[0] if row and row[0] else 0)


def get_administrator(username):
    """Full row including password_hash/password_salt - used for
    login verification. Returns None if no such administrator."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("SELECT * FROM administrators WHERE username=?", (username,))
    row = cur.fetchone()
    conn.close()

    return dict(row) if row else None


def add_administrator(username, password_hash, password_salt, must_change_password=1,
                      created_by=None, role="superuser"):
    """Returns True on success, False if the username is already
    taken. role is 'superuser', 'sysadmin', or 'auditor' (read-only)."""
    conn = _connect()
    cur = conn.cursor()

    try:
        cur.execute("""
        INSERT INTO administrators (username, password_hash, password_salt, must_change_password, created, created_by, role)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (username, password_hash, password_salt, int(must_change_password),
              time.time(), created_by, role))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def remove_administrator(username):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("DELETE FROM administrators WHERE username=?", (username,))
    # Kill any live sessions for the removed account in the same breath, so its
    # token stops resolving immediately (resolve_admin_token also cross-checks).
    cur.execute("DELETE FROM admin_tokens WHERE username=?", (username,))
    conn.commit()
    conn.close()


def update_administrator_username(old_username, new_username):
    """Returns True on success, False if new_username is already taken
    by a different administrator."""
    if old_username == new_username:
        return True

    conn = _connect()
    cur = conn.cursor()

    try:
        cur.execute(
            "UPDATE administrators SET username=? WHERE username=?",
            (new_username, old_username)
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def update_administrator_password(username, password_hash, password_salt, must_change_password=0):
    conn = _connect()
    cur = conn.cursor()

    cur.execute("""
    UPDATE administrators
    SET password_hash=?, password_salt=?, must_change_password=?
    WHERE username=?
    """, (password_hash, password_salt, int(must_change_password), username))
    conn.commit()
    conn.close()


def record_administrator_login(username):
    conn = _connect()
    cur = conn.cursor()

    cur.execute(
        "UPDATE administrators SET last_login=? WHERE username=?",
        (time.time(), username)
    )
    conn.commit()
    conn.close()


# =========================================================
# ADMIN AUDIT LOG (login + administrator account changes only)
# =========================================================
def log_admin_audit(event, username, detail=""):
    ts = time.time()
    ev = event or ""
    uname = username or ""
    det = detail or ""
    entry = None
    _new_id = None
    key = _audit_key()
    algo = "hmac-sha256" if key else "sha256"
    if not key:
        # Fail CLOSED by default (SYSIBLE_AUDIT_REQUIRED): an admin/auth event that
        # can't be HMAC-keyed must not be written as a forgeable unkeyed row.
        if _audit_required():
            raise AuditKeyUnavailable(
                "audit HMAC key unavailable (SYSIBLE_AUDIT_REQUIRED=1) — refusing to "
                "write an unkeyed, forgeable admin-audit row")
        _warn_audit_unkeyed_once()
    with _ADMIN_AUDIT_LOCK:
        with contextlib.closing(_connect()) as conn:  # close even if the write raises
            cur = conn.cursor()
            # Chain this row to the most recent one's hash (genesis for the first),
            # so editing or deleting a retained auth/account event breaks the chain.
            cur.execute("SELECT entry_hash FROM admin_audit_log ORDER BY id DESC LIMIT 1")
            _row = cur.fetchone()
            prev = (_row[0] if _row and _row[0] else _ADMIN_AUDIT_GENESIS)
            entry = _admin_audit_digest(prev, ts, ev, uname, det, algo=algo, key=key)
            cur.execute(
                "INSERT INTO admin_audit_log (timestamp, event, username, detail, prev_hash, entry_hash, hash_algo) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, ev, uname, det, prev, entry, algo),
            )
            _new_id = cur.lastrowid
            conn.commit()
    # Advance the chain high-water mark AFTER the append committed — isolated and
    # best-effort, so it can never fail or roll back the audit write above.
    _bump_chain_head("admin_audit", _new_id, entry)


def verify_admin_audit_chain():
    """Recompute the hash chain over admin_audit_log and report the first break.
    Mirrors verify_activity_chain: trimmed history isn't a break, a keyed→unkeyed
    transition is a break (downgrade defence), and `keyed` is True only when every
    checked row is HMAC-keyed."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        "SELECT id, timestamp, event, username, detail, prev_hash, entry_hash, hash_algo "
        "FROM admin_audit_log WHERE entry_hash IS NOT NULL ORDER BY id ASC"
    )
    rows = cur.fetchall()
    conn.close()
    key = _audit_key()
    checked = 0
    expected_prev = None
    seen_keyed = False
    all_keyed = True
    for r in rows:
        if expected_prev is not None and (r["prev_hash"] or "") != expected_prev:
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        algo = (r["hash_algo"] or "sha256") if "hash_algo" in r.keys() else "sha256"
        if algo == "hmac-sha256" and not key:
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        if algo != "hmac-sha256":
            all_keyed = False
            if seen_keyed:
                return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        else:
            seen_keyed = True
        recomputed = _admin_audit_digest(r["prev_hash"], r["timestamp"], r["event"],
                                         r["username"], r["detail"], algo=algo, key=key)
        if recomputed != (r["entry_hash"] or ""):
            return {"ok": False, "checked": checked, "broken_at": r["id"], "keyed": False}
        expected_prev = r["entry_hash"]
        checked += 1
    result = {"ok": True, "checked": checked, "broken_at": None,
              "keyed": bool(checked and all_keyed)}
    _actual_max = rows[-1]["id"] if rows else 0
    _head_id = _chain_head_last_id("admin_audit")
    if _head_id is not None and _head_id > _actual_max:
        result.update({"ok": False, "truncated": True, "broken_at": _actual_max,
                       "recorded_head_id": _head_id})
    return result


def get_admin_audit_log(limit=200):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute("""
    SELECT timestamp, event, username, detail
    FROM admin_audit_log
    ORDER BY timestamp DESC
    LIMIT ?
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    return rows


# =========================================================
# AGENT TASKS (command queue)
# =========================================================
def queue_task(host_id, command, kind="command", run_as=None):
    # closing() so a 'database is locked' between INSERT and close can't leak the
    # connection (and its WAL reservation) on this hot enqueue path.
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()
        cur.execute("""
        INSERT INTO agent_tasks (host_id, command, kind, status, created, run_as)
        VALUES (?, ?, ?, 'pending', ?, ?)
        """,
        (host_id, command, kind, time.time(), run_as))
        task_id = cur.lastrowid
        conn.commit()
    return task_id


def fetch_pending_tasks(host_id):
    """Atomically claim this host's pending tasks and return them.

    A single `UPDATE ... WHERE status='pending' RETURNING` claims and reads in one
    statement, so two concurrent polls for the same host can't both hand out the
    same command: only the rows THIS statement flips to 'dispatched' are returned.
    (The previous SELECT-then-UPDATE could double-dispatch — both readers saw the
    same pending rows before either updated.) Rows are ordered by id client-side
    (autoincrement == queue order) since UPDATE...RETURNING has no ORDER BY.
    Wrapped in closing() so a 'database is locked' error can't leak the connection."""
    with contextlib.closing(_connect()) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "UPDATE agent_tasks SET status='dispatched', dispatched=? "
            "WHERE host_id=? AND status='pending' "
            "RETURNING id, command, kind, run_as",
            (time.time(), host_id),
        )
        rows = [dict(row) for row in cur.fetchall()]
        conn.commit()
    rows.sort(key=lambda r: r["id"])
    return rows


def submit_task_result(task_id, host_id, result):
    """Record a result and mark the task done — but ONLY if it is currently
    'dispatched'. Returns True if it applied, False otherwise. Guarding on the
    status makes result submission idempotent: a duplicate/retried result for an
    already-'done' task is a no-op (no second agent_results row, no re-run of
    side effects like ssh_enable), and an agent cannot mark its own still-
    'pending' task done without it ever being delivered/run.
    Wrapped in closing() so a locked-DB error can't leak the connection."""
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE agent_tasks SET status='done' WHERE id=? AND status='dispatched'",
            (task_id,),
        )
        applied = cur.rowcount == 1
        if applied:
            cur.execute("""
            INSERT INTO agent_results (task_id, host_id, result, completed)
            VALUES (?, ?, ?, ?)
            """,
            (task_id, host_id, result, time.time()))
        conn.commit()
    return applied


def reclaim_stale_tasks(timeout_seconds):
    """Surface tasks stuck in 'dispatched' longer than `timeout_seconds`: move
    them to the terminal 'timed_out' state and record a synthetic result, so a
    lost delivery (the host was handed the command but its result never came
    back) reaches closure and shows up as timed-out instead of silently living
    forever and accumulating.

    It does NOT re-queue the command: the host may have actually run it and only
    the RESULT was lost, so silently re-delivering a privileged command could
    double-execute it (at-most-once by design). An operator re-queues manually if
    they want. Returns the number reclaimed. `dispatched` is stamped by
    fetch_pending_tasks when a task is handed out.

    Also opportunistically prunes terminal task/result rows older than the
    retention window (see _prune_terminal_tasks) — this loop is the natural place
    to keep agent_tasks/agent_results from growing unboundedly with every command
    ever run. Wrapped in closing() so a locked-DB error can't leak the connection."""
    import json as _json
    with contextlib.closing(_connect()) as conn:
        cur = conn.cursor()
        cutoff = time.time() - float(timeout_seconds)
        cur.execute(
            "SELECT id, host_id FROM agent_tasks "
            "WHERE status='dispatched' AND dispatched IS NOT NULL AND dispatched < ?",
            (cutoff,),
        )
        stale = cur.fetchall()
        msg = _json.dumps({
            "stdout": "",
            "stderr": ("[sysible] Task timed out: the host was handed this command but never "
                       "reported a result. It may or may not have run — re-queue it if needed."),
            "returncode": -1,
        })
        now = time.time()
        reclaimed = 0
        for tid, host_id in stale:
            # Guard on status again: if a real result won the race between the SELECT
            # and here, the row is already 'done' -> 0 rows -> don't add a synthetic one.
            cur.execute("UPDATE agent_tasks SET status='timed_out' WHERE id=? AND status='dispatched'", (tid,))
            if cur.rowcount == 1:
                cur.execute(
                    "INSERT INTO agent_results (task_id, host_id, result, completed) VALUES (?, ?, ?, ?)",
                    (tid, host_id, msg, now),
                )
                reclaimed += 1
        _prune_terminal_tasks(cur, now)
        conn.commit()
    return reclaimed


# Retention for finished task/result rows. Terminal tasks (done/timed_out) and
# their results are kept this long for the activity feed, then pruned so the
# agent_tasks/agent_results tables stay bounded. Tunable; 0 disables pruning.
try:
    TASK_RETENTION_DAYS = int(os.getenv("SYSIBLE_TASK_RETENTION_DAYS", "30"))
except ValueError:
    TASK_RETENTION_DAYS = 30


def _prune_terminal_tasks(cur, now):
    """Delete terminal (done/timed_out) tasks and their results older than the
    retention window. Takes an existing cursor so it runs inside the caller's
    transaction. No-op when retention is disabled (<= 0)."""
    if TASK_RETENTION_DAYS <= 0:
        return
    cutoff = now - TASK_RETENTION_DAYS * 24 * 60 * 60
    cur.execute(
        "DELETE FROM agent_results WHERE task_id IN ("
        "  SELECT id FROM agent_tasks "
        "  WHERE status IN ('done','timed_out') AND created IS NOT NULL AND created < ?)",
        (cutoff,),
    )
    cur.execute(
        "DELETE FROM agent_tasks "
        "WHERE status IN ('done','timed_out') AND created IS NOT NULL AND created < ?",
        (cutoff,),
    )


def get_task_kind(task_id):
    """The 'kind' a task was queued with (e.g. 'command', 'ssh_enable'),
    or None if the task no longer exists. Lets the result handler tell
    an ordinary queued command apart from the controller's own
    SSH-terminal auto-enroll task without scanning result text."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT kind FROM agent_tasks WHERE id=?", (task_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def get_task_status(task_id):
    """A queued task's status ('pending' | 'dispatched' | 'done' | 'timed_out'), or
    None if it no longer exists. Used to explain a terminal that opened but has
    drawn nothing: 'pending' means the agent has not collected the pty_open task
    yet, anything later means it did and the silence is on the agent's side."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def get_task_host(task_id):
    """The host_id a task was queued for, or None if the task doesn't exist.
    Used to confirm a result-reporting agent actually owns the task it's
    reporting on (so one host can't post results against another's task)."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SELECT host_id FROM agent_tasks WHERE id=?", (task_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def get_task_result(task_id):
    """Current status of a task plus its stored result text once it's terminal.
    Returns {"status": <str>, "result": <str|None>}, or None if the task is
    unknown. Lets a synchronous caller queue a task and wait for the agent to run
    it (e.g. the terminal open path installing a per-session SSH key)."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
    row = cur.fetchone()
    if row is None:
        conn.close()
        return None
    status = row["status"]
    result = None
    if status in ("done", "timed_out"):
        cur.execute(
            "SELECT result FROM agent_results WHERE task_id=? ORDER BY completed DESC LIMIT 1",
            (task_id,),
        )
        rr = cur.fetchone()
        result = rr["result"] if rr else None
    conn.close()
    return {"status": status, "result": result}


def list_results(host_id, limit=50, kind=None, task_id=None):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    query = """
    SELECT r.id, r.task_id, t.command, t.kind, r.result, r.completed
    FROM agent_results r
    LEFT JOIN agent_tasks t ON t.id = r.task_id
    WHERE r.host_id=?
    """
    params = [host_id]

    if kind is not None:
        query += " AND t.kind=?"
        params.append(kind)

    if task_id is not None:
        query += " AND r.task_id=?"
        params.append(task_id)

    query += " ORDER BY r.completed DESC LIMIT ?"
    params.append(limit)

    cur.execute(query, params)

    rows = [dict(row) for row in cur.fetchall()]

    conn.close()

    return rows


# =========================================================
# INITIALIZE DATABASE ON IMPORT
# =========================================================
init_db()


# =========================================================
# SERVICE ACCOUNTS — named, revocable API identities
# =========================================================
# See the table definition in init_db() for why these exist. The short version:
# the Controller had one unnamed shared API key, so nothing could be revoked
# individually and the audit log could not tell two callers apart.

SERVICE_KEY_PREFIX = "sysa_"          # so a leaked key is recognisable as ours
_SERVICE_PREFIX_LEN = 10              # characters kept in clear, for display


def _service_row(r):
    d = dict(r)
    d.pop("key_hash", None)           # never leaves this module
    d["disabled"] = bool(d.get("disabled"))
    return d


def create_service_account(name, description="", created_by=""):
    """Mint a service account. Returns (row, key) and the KEY IS RETURNED ONCE --
    only its hash is stored, and nothing can read it back afterwards.

    Raises ValueError on a blank or duplicate name: an account nobody can name is
    one nobody can revoke, which is the whole problem this replaces.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("A service account needs a name.")
    key = SERVICE_KEY_PREFIX + secrets.token_urlsafe(32)
    conn = _connect()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO service_accounts(name, description, key_hash, key_prefix,"
            " created, created_by, disabled) VALUES(?,?,?,?,?,?,0)",
            (name, (description or "").strip(), _token_at_rest(key),
             key[:_SERVICE_PREFIX_LEN], time.time(), created_by or ""))
    except sqlite3.IntegrityError:
        conn.close()
        raise ValueError(f"A service account named '{name}' already exists.")
    sid = cur.lastrowid
    conn.commit()
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM service_accounts WHERE id=?", (sid,)).fetchone()
    out = _service_row(row)
    conn.close()
    return out, key


def list_service_accounts():
    conn = _connect()
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM service_accounts ORDER BY name COLLATE NOCASE").fetchall()
    conn.close()
    return [_service_row(r) for r in rows]


def get_service_account(sid):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    r = conn.execute("SELECT * FROM service_accounts WHERE id=?", (int(sid),)).fetchone()
    conn.close()
    return _service_row(r) if r else None


def resolve_service_account(key):
    """The account a presented key belongs to, or None.

    A DISABLED account resolves to None: pausing one has to take effect on the
    next request, not whenever someone remembers to delete it. `last_used` is
    stamped on every successful resolve so an operator can see which accounts are
    still in use before revoking one -- the question you always have and never
    have an answer to.
    """
    if not key or not isinstance(key, str):
        return None
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM service_accounts WHERE key_hash=? AND disabled=0",
                (_token_at_rest(key),))
    row = cur.fetchone()
    if not row:
        conn.close()
        return None
    cur.execute("UPDATE service_accounts SET last_used=? WHERE id=?", (time.time(), row["id"]))
    conn.commit()
    out = _service_row(row)
    conn.close()
    return out


def set_service_account_disabled(sid, disabled):
    conn = _connect()
    conn.execute("UPDATE service_accounts SET disabled=? WHERE id=?",
                 (1 if disabled else 0, int(sid)))
    conn.commit()
    conn.close()


def delete_service_account(sid):
    conn = _connect()
    conn.execute("DELETE FROM service_accounts WHERE id=?", (int(sid),))
    conn.commit()
    conn.close()
