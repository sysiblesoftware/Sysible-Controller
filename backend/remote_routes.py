"""
Remote host management: enroll SSH hosts and run ad-hoc commands on
them. Mounted under /remote and protected by the shared API key
(see backend/app.py).

Design note: enrollment is a one-time, automated handoff from
password auth to key auth. Sysible keeps a single controller-wide
ed25519 keypair (generated lazily on first use, see
_ensure_controller_key()) instead of a key per host - that's the
"one time setup". /enroll-ssh then uses the host's password exactly
once, in memory, to install that key's public half on the target via
paramiko; the password itself is never persisted anywhere. From then
on, exec_remote() authenticates with the stored private key, so no
further manual key handling is needed for that host.

The private key is the one genuinely sensitive secret this module
manages - it lives at CONTROLLER_KEY_PATH, mode 600, root-only, same
convention as backend/auth.py's api_key.txt. Host metadata (name,
ip, user) is persisted to hosts.json.
"""

import ipaddress
import socket
import io
import json
import os
import tempfile
import posixpath
import re
import select
import shlex
import shutil
import stat as stat_module

# Ceiling for a single SFTP file download buffered into controller memory (getfo reads
# the whole file into RAM, then getvalue() copies it). Bounds the blast radius of a
# superuser fetching a huge/pseudo file. Override with SYSIBLE_SFTP_DOWNLOAD_MAX_BYTES.
try:
    _SFTP_DOWNLOAD_MAX_BYTES = int(os.getenv("SYSIBLE_SFTP_DOWNLOAD_MAX_BYTES", str(100 * 1024 * 1024)))
except (TypeError, ValueError):
    _SFTP_DOWNLOAD_MAX_BYTES = 100 * 1024 * 1024
import subprocess
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from backend.auth import require_superuser

from backend.models.remote_models import (
    AddHostRequest,
    EnrollSSHRequest,
    RepairTrustRequest,
    ExecRequest,
    TerminalResizeRequest,
    TerminalWriteRequest,
)
from backend.models.environment_models import SetEnvironmentRequest
from backend import host_resolver, hosts_file, name_table

router = APIRouter(prefix="/remote", tags=["remote"])

HOST_FILE = Path(os.getenv("SYSIBLE_HOSTS_FILE", "/opt/sysible/hosts.json"))

REMOTE_KEY_DIR = Path(os.getenv("SYSIBLE_REMOTE_KEY_DIR", "/opt/sysible/remote_keys"))
CONTROLLER_KEY_PATH = REMOTE_KEY_DIR / "controller_ed25519"
CONTROLLER_PUB_KEY_PATH = REMOTE_KEY_DIR / "controller_ed25519.pub"

# Where these lived before the container image redirected them onto the /data
# volume. The move is a FIX -- /opt/sysible is an image layer, so anything
# written there is discarded by the next recreate -- but on its own it is also a
# quiet catastrophe: a Controller that generates a FRESH keypair has lost the one
# every enrolled host authorised, and the entire SSH fleet goes unreachable with
# no error raised anywhere. So a readable key at the old path is ADOPTED, once,
# before any decision to generate one.
_LEGACY_HOME = Path("/opt/sysible")
_adopted = False

_SSH_PUBLIC_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521)"
    r" [A-Za-z0-9+/=]+(\s+\S+)?$"
)


def _looks_like_ssh_public_key(key: str) -> bool:
    return bool(_SSH_PUBLIC_KEY_RE.match(key.strip()))


# =========================================================
# INTERACTIVE TERMINAL SESSIONS
#
# One real PTY-backed shell per host, kept open across requests so
# sudo prompts, vim, multi-step interactive sessions etc. all behave
# like a genuine terminal instead of the one-shot exec below. Sessions
# live only in this process's memory (keyed by host name) - they
# don't survive a controller restart, which is fine since the GUI
# re-opens one automatically the next time the operator selects that
# host's terminal.
# =========================================================
_TERMINAL_SESSIONS: dict[str, dict] = {}
_TERMINAL_SESSIONS_LOCK = threading.Lock()

TERMINAL_READ_CHUNK = 4096

# How long /terminal/read is allowed to block waiting for output before
# answering "nothing yet" anyway. This is what turns it into a real
# long-poll instead of a bare "drain whatever's buffered" call - new
# remote output now reaches the GUI the instant select() wakes up
# (typically milliseconds) rather than waiting for that side's next
# fixed-interval timer tick. Bounded so a quiet session still gets a
# prompt response (keeps "did the connection close" detection snappy)
# and so a route handler thread can't block indefinitely. Safe to do
# in a plain `def` FastAPI route - Starlette runs these in its worker
# thread pool, so blocking here doesn't stall the asyncio event loop.
TERMINAL_LONG_POLL_S = 0.5

# Sessions are keyed by an opaque session_id (not host name), so a single
# host can have several independent shells open at once. Each open()
# mints a new id; read/write/close address that id. The trade-off of
# per-session (vs per-host) state is that a GUI that dies without calling
# /close leaks its session here. The GUI long-polls /read continuously,
# so an *active* session's last_activity stays fresh; a dead one goes
# quiet and is reaped on the next open() after this timeout.
TERMINAL_IDLE_TIMEOUT_S = 180


def _get_terminal_session(session_id):
    with _TERMINAL_SESSIONS_LOCK:
        return _TERMINAL_SESSIONS.get(session_id)


def _touch_session(session):
    session["last_activity"] = time.time()


def _reap_idle_sessions():
    now = time.time()
    stale = []
    with _TERMINAL_SESSIONS_LOCK:
        for sid in list(_TERMINAL_SESSIONS):
            s = _TERMINAL_SESSIONS[sid]
            if now - s.get("last_activity", now) > TERMINAL_IDLE_TIMEOUT_S:
                stale.append(_TERMINAL_SESSIONS.pop(sid))
    for s in stale:
        _close_session(s)


def _close_session(session):
    try:
        session["channel"].close()
    except Exception:
        pass
    try:
        session["client"].close()
    except Exception:
        pass
    # Revoke this session's per-session key on the host (agent hosts only).
    _queue_ephemeral_revoke(session.get("revoke"))


def _reaper_loop():
    import time as _t
    while True:
        _t.sleep(60)
        try:
            _reap_idle_sessions()
        except Exception:
            pass
        try:
            _reap_pty_sessions()
        except Exception:
            pass


# Reap idle terminal sessions on a TIMER, not only when a new terminal opens.
# Otherwise a browser that dies abruptly (and whose cleanup RPC is lost) leaves
# an orphaned paramiko client + channel + transport thread alive for the whole
# process lifetime if no further terminal is ever opened. daemon=True so it
# never blocks shutdown; started once at import.


# ---------------------------------------------------------------------------
# Background loops: on in the service, off in a test process.
#
# These start at import, so anything that imports this module -- a test, a
# migration script, `python -c "import backend.remote_routes"` -- gets long-lived threads that
# touch the database. The test suite re-points db.DB_PATH at a temp file and
# its autouse fixture UNLINKS that file and its -wal/-shm sidecars before every
# test. Deleting a WAL index out from under an open connection is explicitly
# unsafe in SQLite: the running thread keeps the old -shm mmap'd, and reading
# through that stale mapping once the file is recreated raises SIGBUS, which
# kills the whole process. Two full runs of the suite died that way, at
# db.py:71 (PRAGMA journal_mode=WAL) with sysible-task-reclaim as the other
# thread -- a crash with no failing test, and so nothing to read.
#
# Default is ON, so the service is unchanged. tests/conftest.py sets the
# variable before importing anything.
# ---------------------------------------------------------------------------
def _background_loops_enabled() -> bool:
    return os.getenv("SYSIBLE_DISABLE_BACKGROUND_LOOPS", "").strip().lower() \
        not in ("1", "true", "yes", "on")

_REAPER_THREAD = threading.Thread(target=_reaper_loop, name="sysible-term-reaper",
                                  daemon=True)
if _background_loops_enabled():
    _REAPER_THREAD.start()


# =========================================================
# PERSISTENT STORAGE
# =========================================================
def load_hosts():
    if HOST_FILE.exists():
        try:
            data = json.loads(HOST_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_hosts(hosts):
    """Atomic write (temp file + os.replace) so a crash / disk-full / concurrent
    writer can't truncate hosts.json into invalid JSON — which load_hosts would
    then read as {}, making the entire SSH-host inventory silently disappear.
    (A residual lost-update race remains between concurrent load->mutate->save
    mutators; it self-heals as the agent re-reports SSH state / the operator
    re-runs, whereas the truncation this fixes was permanent.)"""
    HOST_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(HOST_FILE.parent), prefix=".hosts-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(hosts, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, HOST_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# =========================================================
# CONTROLLER SSH KEY (one keypair, shared across all enrolled
# hosts - generated on first use, then reused forever)
# =========================================================
def _adopt_legacy_state():
    """Carry a keypair, known_hosts or hosts.json left at the pre-/data location
    across to where they live now. Runs once, copies only into empty slots, and
    never raises: a Controller that cannot read the old path is in exactly the
    state it would have been in without this.

    Without it, the move onto the volume reads as "no key here" and the next
    enrollment generates a new one -- leaving every host that already trusts the
    old key unreachable, and nothing on screen to say why.
    """
    global _adopted
    if _adopted:
        return
    _adopted = True
    if _LEGACY_HOME == REMOTE_KEY_DIR.parent and _LEGACY_HOME == HOST_FILE.parent:
        return  # a native install: already where it was
    pairs = [(_LEGACY_HOME / "remote_keys" / n, REMOTE_KEY_DIR / n)
             for n in ("controller_ed25519", "controller_ed25519.pub", "known_hosts")]
    pairs.append((_LEGACY_HOME / "hosts.json", HOST_FILE))
    for src, dst in pairs:
        try:
            if dst.exists() or not src.is_file():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if dst.name.endswith("ed25519") or dst.name == "known_hosts":
                os.chmod(dst, 0o600)
            print(f"[sysible] adopted {src} -> {dst}", flush=True)
        except OSError:
            # Unreadable, unwritable, or gone between the check and the copy.
            # Carry on: this is a best-effort rescue, not a precondition.
            continue


def _ensure_controller_key() -> str:
    """Make sure the controller's ed25519 keypair exists on disk and
    return the public key text. Generating it is the one "one-time
    setup" step this module needs - everything after this is
    automatic."""
    _adopt_legacy_state()
    if CONTROLLER_KEY_PATH.exists() and CONTROLLER_PUB_KEY_PATH.exists():
        return CONTROLLER_PUB_KEY_PATH.read_text().strip()

    # Everything below can fail for a reason the operator can act on, and every
    # one of those reasons used to arrive as a bare "Internal Server Error".
    # FileNotFoundError and PermissionError are both OSError, and this runs
    # BEFORE the enrollment route's try/except -- so an unwritable directory and
    # a missing ssh-keygen were indistinguishable from a bug in the code.
    try:
        REMOTE_KEY_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=(f"Cannot create {REMOTE_KEY_DIR} for the Controller's SSH key: {e}. "
                    f"In a container this directory must be on the /data volume "
                    f"(SYSIBLE_REMOTE_KEY_DIR); anywhere else is read-only to the "
                    f"service user and would be discarded on the next update."))

    # ssh-keygen refuses to overwrite, so if only one half exists
    # (interrupted previous run) clear both and start clean.
    CONTROLLER_KEY_PATH.unlink(missing_ok=True)
    CONTROLLER_PUB_KEY_PATH.unlink(missing_ok=True)

    try:
        proc = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(CONTROLLER_KEY_PATH)],
            capture_output=True,
            text=True,
            timeout=30,  # never let a stuck ssh-keygen (e.g. blocked entropy) hang the worker
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=500,
            detail=("ssh-keygen is not installed on the Controller, so it cannot "
                    "generate the key it uses to reach managed hosts. Install the "
                    "openssh-client package (the container image carries it; a "
                    "native install needs it too)."))
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=504,
            detail=("ssh-keygen did not finish within 30s. On a machine with no "
                    "entropy source this can block indefinitely; check "
                    "/dev/urandom is available."))
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not run ssh-keygen: {e}")

    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=proc.stderr or "ssh-keygen failed"
        )

    os.chmod(CONTROLLER_KEY_PATH, 0o600)

    return CONTROLLER_PUB_KEY_PATH.read_text().strip()


# Controller-side SSH known_hosts backing trust-on-first-use (TOFU)
# verification of managed hosts. The FIRST time the controller connects to a
# host (SSH enrollment - where the operator supplied the password - or the
# agent-channel-authenticated key install) its host key is recorded here; every
# LATER connection is checked against that pinned key, so a host that presents a
# DIFFERENT key (a possible man-in-the-middle, or a rebuilt box) is refused
# instead of being silently re-trusted the way paramiko's AutoAddPolicy did.
# One file shared by every SSH path - the paramiko sites below and exec_remote's
# OpenSSH CLI (via -o UserKnownHostsFile) - so a key pinned by one is honoured
# by all. Same dir/permissions (0600, root-only) convention as the controller
# private key.
KNOWN_HOSTS_PATH = REMOTE_KEY_DIR / "known_hosts"


def _ensure_known_hosts_file():
    REMOTE_KEY_DIR.mkdir(parents=True, exist_ok=True)
    if not KNOWN_HOSTS_PATH.exists():
        KNOWN_HOSTS_PATH.touch()
    try:
        os.chmod(KNOWN_HOSTS_PATH, 0o600)
    except OSError:
        pass


def _forget_known_host(ip: str):
    """Drop any pinned host-key entry for `ip` from the TOFU known_hosts, so a
    legitimately rebuilt or reassigned machine can re-enroll at the same IP
    without tripping the changed-key check. Called when a host is removed.
    Entries are written unhashed (HashKnownHosts=no / paramiko's plain format),
    so a textual match on the first field is sufficient."""
    if not ip or not KNOWN_HOSTS_PATH.exists():
        return
    try:
        kept = []
        for line in KNOWN_HOSTS_PATH.read_text().splitlines():
            if not line.strip():
                continue
            names = line.split(" ", 1)[0].split(",")
            if ip in names or f"[{ip}]:22" in names:
                continue
            kept.append(line)
        KNOWN_HOSTS_PATH.write_text("".join(l + "\n" for l in kept))
        os.chmod(KNOWN_HOSTS_PATH, 0o600)
    except OSError:
        pass


def _new_ssh_client():
    """A paramiko SSHClient wired for TOFU host-key verification against
    KNOWN_HOSTS_PATH instead of the old AutoAddPolicy() (which accepted any key,
    every time, with no verification - the MITM gap this closes).

    Behaviour: a host already in known_hosts is verified - paramiko raises
    BadHostKeyException and the connection is refused if the presented key
    doesn't match the pinned one. A first-seen host is pinned (its key recorded,
    0600) and allowed - trust on first use. The policy class is defined here
    rather than at module scope because paramiko is an optional import that may
    not be installed."""
    import paramiko

    class _PinOnFirstUse(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            client.get_host_keys().add(hostname, key.get_name(), key)
            try:
                client.save_host_keys(str(KNOWN_HOSTS_PATH))
                os.chmod(KNOWN_HOSTS_PATH, 0o600)
            except OSError:
                pass

    _ensure_known_hosts_file()
    client = paramiko.SSHClient()
    try:
        client.load_host_keys(str(KNOWN_HOSTS_PATH))
    except OSError:
        pass
    client.set_missing_host_key_policy(_PinOnFirstUse())
    return client


# =========================================================
# RELAY / BASTION TRANSPORT (Sysible Relay)
#
# A host behind a jump box is reached by tunnelling through the bastion rather
# than dialling it directly. At the transport level that is one SSH ProxyJump,
# so it drops into the paths below without a second connection model: `ssh -J`
# for the subprocess path, a paramiko `direct-tcpip` channel for the rest.
#
# BOTH HOPS ARE PINNED. The bastion is TOFU host-key-verified through the same
# known_hosts store as everything else here (_new_ssh_client), and the tunneled
# target is then verified over the channel by the outer client. Routing through
# a relay does not weaken host-key verification at either end.
#
# Which hosts route is decided by backend.relay — explicit per-host opt-in, or
# the auto-route allowlist of the networks behind the bastion.
# =========================================================
def _host_proxy(host):
    """The validated ProxyJump spec for reaching ``host`` through a relay/jump
    box, or ``None`` when it's directly reachable. Never raises — a relay fault
    degrades to a direct connection rather than breaking transport for hosts that
    never needed the relay."""
    try:
        from backend import relay
        return relay.resolve_ssh_proxy(host)
    except Exception:
        return None


def _parse_jump_hop(hop):
    """Split a validated ``[user@]host[:port]`` jump hop into ``(user, host,
    port)``. ``host`` may be a bracketed IPv6 literal. Because the hop is
    pre-validated by backend.relay.valid_jump, this parse is total and safe."""
    user = None
    if "@" in hop:
        user, hop = hop.split("@", 1)
    port = 22
    if hop.startswith("["):                      # [ipv6](:port)
        end = hop.find("]")
        host = hop[1:end]
        rest = hop[end + 1:]
        if rest.startswith(":"):
            port = int(rest[1:])
    elif ":" in hop:
        host, p = hop.rsplit(":", 1)
        port = int(p)
    else:
        host = hop
    return user, host, port


def _proxy_sock(proxy, dest_ip, dest_port=22):
    """Open a paramiko ``direct-tcpip`` channel to ``dest_ip:dest_port`` THROUGH
    the bastion described by the validated ``proxy`` dict, for use as
    ``SSHClient.connect(sock=)``. The jump client rides on the returned channel as
    ``sysible_jump_client`` so the caller can tear it down."""
    user, host, port = _parse_jump_hop(proxy["jump"].split(",")[0])
    jclient = _new_ssh_client()
    try:
        jclient.connect(
            host, port=port, username=(user or "root"), timeout=10,
            banner_timeout=15, auth_timeout=15,
            key_filename=proxy.get("identity") or str(CONTROLLER_KEY_PATH),
        )
        chan = jclient.get_transport().open_channel(
            "direct-tcpip", (dest_ip, dest_port), ("127.0.0.1", 0), timeout=10)
    except Exception:
        # The bastion may have connected before the channel open failed, leaving a
        # live SSH session that would otherwise leak a socket and a transport thread.
        try:
            jclient.close()
        except Exception:
            pass
        raise
    chan.sysible_jump_client = jclient
    return chan


def _ssh_connect(client, ip, proxy=None, **connect_kwargs):
    """``client.connect(ip, ...)``, optionally tunnelled through a relay.

    On the relay path the outer client's own ``close`` is wrapped so it also
    closes the jump client. That is deliberate: this module closes clients from
    a dozen places, and a per-call-site teardown would leak a whole SSH session
    (socket + transport thread) from whichever one got missed. Raising leaves
    nothing half-open — the jump client is closed before the exception
    propagates."""
    # Bound the banner and auth phases too, not just the TCP connect: a host that
    # completes the TCP handshake then stalls at the banner/kex/auth (firewalled-
    # but-listening, overloaded sshd, TCP black-hole) would otherwise tie up a
    # worker for paramiko's much longer defaults.
    connect_kwargs.setdefault("banner_timeout", 15)
    connect_kwargs.setdefault("auth_timeout", 15)
    if not proxy:
        client.connect(ip, **connect_kwargs)
        return
    sock = _proxy_sock(proxy, ip, 22)
    jump = getattr(sock, "sysible_jump_client", None)
    connect_kwargs["sock"] = sock
    try:
        client.connect(ip, **connect_kwargs)
    except Exception:
        _close_jump(jump)
        raise
    _attach_jump(client, jump)


def _attach_jump(client, jump):
    """Make ``client.close()`` also close the relay hop underneath it."""
    if jump is None:
        return
    client._sysible_jump_client = jump
    _orig_close = client.close

    def _close_both():
        try:
            _orig_close()
        finally:
            _close_jump(jump)

    client.close = _close_both


def _close_jump(jump):
    try:
        if jump is not None:
            jump.close()
    except Exception:
        pass


@router.get("/controller-key")
def get_controller_key():
    """Public key text only - safe to display/copy in the GUI for
    advanced/manual installs (e.g. baking it into a host's image)."""
    return {"public_key": _ensure_controller_key()}


# =========================================================
# AGENT -> SSH TERMINAL AUTO-ENROLLMENT
#
# An agent already runs as root on its host and polls the controller
# for queued commands, but that command channel is one-shot (no
# interactive shell). To give every agent host a *real* terminal, the
# controller queues a single root command (built by
# agent_ssh_enable_command below) that installs the controller's own
# SSH public key into root's authorized_keys and reports whether an
# SSH server is actually running. If it is, the controller registers
# the host as an SSH connection too (register_agent_ssh_host) and
# Remote Administration shows it as "Agent + SSH" with a live PTY.
#
# Deliberately non-invasive: it never installs packages or starts
# services. If sshd isn't running it just reports SYSIBLE_SSHD=stopped
# and the controller leaves the host agent-only and records
# "sshd_missing" so the GUI can tell the operator to install/start it.
# The per-host state is tracked in agent_ssh_state.json (next to
# hosts.json) so enrollment doesn't re-fire the command on every
# heartbeat. See backend/app.py for where this is triggered/consumed.
# =========================================================
AGENT_SSH_MARKER = "SYSIBLE_SSHD="

_AGENT_SSH_STATE_FILE = HOST_FILE.parent / "agent_ssh_state.json"

# hosts.json and agent_ssh_state.json are both mutated with load->mutate->save
# and are reached from the heartbeat path (via _maybe_enroll_agent_ssh /
# _consume_ssh_enable_result), which FastAPI runs in a threadpool — so
# concurrent heartbeats otherwise lost each other's updates (atomic-write only
# stops truncation, not lost updates). Hold these across the whole
# load->mutate->save in every mutator. RLock: some mutators nest (a host edit
# that also touches SSH state). Single process, so a plain lock suffices.
_HOSTS_LOCK = threading.RLock()
_SSH_STATE_LOCK = threading.RLock()


def agent_ssh_enable_command(public_key: str) -> str:
    """Root shell one-liner the agent runs: install the controller key
    into root's authorized_keys (idempotently) and report whether an
    SSH server is up. Never touches packages or services."""
    # shlex.quote rather than the old strip-quotes-and-single-quote trick, to
    # match the enroll_ssh install path and be safe by construction regardless
    # of what's in the key (it's the controller's own pubkey, but defense in
    # depth costs nothing here).
    key = shlex.quote(public_key.strip())
    return (
        "mkdir -p /root/.ssh && chmod 700 /root/.ssh; "
        f"grep -qxF {key} /root/.ssh/authorized_keys 2>/dev/null || "
        f"echo {key} >> /root/.ssh/authorized_keys; "
        "chmod 600 /root/.ssh/authorized_keys; "
        "if systemctl is-active --quiet sshd 2>/dev/null "
        "|| systemctl is-active --quiet ssh 2>/dev/null "
        "|| pgrep -x sshd >/dev/null 2>&1; then "
        f"echo {AGENT_SSH_MARKER}running; else echo {AGENT_SSH_MARKER}stopped; fi"
    )


def ssh_host_exists(name: str) -> bool:
    return name in load_hosts()


def _norm_ip(ip) -> str:
    return (ip or "").strip()


def _resolve_addrs(target: str) -> set:
    """Every IP `target` resolves to right now, or an empty set.

    One lookup, used for two things: proving a name the operator typed is
    reachable before trying to enroll it, and recognising that `web-01` and
    `10.0.0.6` are the same machine. Never raises -- an unresolvable name is a
    normal answer here, and the caller decides what it means.
    """
    target = _norm_ip(target)
    if not target:
        return set()
    try:
        ipaddress.ip_address(target)
        return {target}          # already an address; no lookup to do
    except ValueError:
        pass
    # What the OPERATOR wrote down, before what the network says. The
    # Controller usually runs in a container, so the platform host's
    # /etc/hosts is not its own -- without this, a name that resolves
    # perfectly well everywhere else on that machine is unknown here.
    written = name_table.lookup(target)
    if written:
        return set(written)
    # THROUGH THE HOST. The container's resolver is not the platform host's:
    # different servers, no search domain, none of the local names. This asks
    # the host's own nameservers, read from its resolver config, which is what
    # makes a name the operator resolves every day resolvable in here.
    through_host, _via = host_resolver.resolve(target)
    if through_host:
        return set(through_host)
    try:
        return {info[4][0] for info in socket.getaddrinfo(target, None)}
    except (OSError, UnicodeError):
        return set()


def _ip_owner(ip: str, exclude_name=None):
    """If `ip` is already managed - by another SSH host record or by an
    enrolled agent - return the name it's known by, else None. This is what
    makes it impossible to enroll the same physical machine twice (the same
    box reached two ways would otherwise show up as two separate rows). IP is
    the one identifier that pins the machine regardless of what name each
    path used."""
    ip = _norm_ip(ip)
    if not ip:
        return None
    # What this candidate IS, by every name it answers to. The address an
    # operator typed and the name they typed are the same machine, and storing
    # one of each used to read as two -- so the duplicate-IP check, which is the
    # only thing stopping one box becoming two rows, missed exactly the case
    # that made it easy to create.
    mine = {ip} | _resolve_addrs(ip)
    # Host names are case-insensitive, here as in DNS. Comparing exactly meant
    # that re-enrolling "Ubuntu-Lab" over the record "ubuntu-lab" failed the
    # exclusion and came back 409 against the host's own record.
    skip = (exclude_name or "").strip().lower()
    for n, h in (load_hosts() or {}).items():
        if skip and n.strip().lower() == skip:
            continue
        theirs = {_norm_ip(h.get("ip")), _norm_ip(h.get("addr"))} - {""}
        if theirs & mine:
            return n
    try:
        from backend.db import list_agents
        for a in list_agents():
            owner = a.get("hostname") or a.get("host_id")
            if (owner or "").strip().lower() != skip and _norm_ip(a.get("ip")) == ip:
                return owner
    except Exception:
        pass
    return None


def register_agent_ssh_host(name: str, ip: str, environment: str = ""):
    """Add/refresh an SSH host record for an agent host that now accepts
    the controller key, so Remote Administration can open a real
    terminal to it. Connects as root with the shared controller key,
    exactly like any manually-enrolled SSH host.

    The agent's own hostname is the canonical identity for the box, so if a
    manually-enrolled SSH host already exists at this IP under a DIFFERENT
    name, we do NOT delete it — see the security note below. Returns True if a
    record was written, False if it was skipped because the IP already belongs
    to another host."""
    with _HOSTS_LOCK:
        hosts = load_hosts()
        ip_n = _norm_ip(ip)
        # SECURITY: `ip` originates from the agent's own request body and is never
        # verified against the socket peer (agents are commonly NAT'd, so the peer
        # address isn't the agent's real IP). A malicious agent could therefore
        # report a VICTIM host's IP and, under the old "delete any record at this
        # IP" behaviour, erase or repoint the victim's inventory entry (fleet DoS
        # / mislabelling). So never delete or overwrite a DIFFERENT-named record
        # here: if this IP is already owned by another host, skip the auto-SSH
        # record and surface the conflict for an admin to resolve, rather than
        # silently destroying data. A same-name refresh (its own record, or the
        # host's IP changing) still updates in place.
        for n, h in hosts.items():
            if n != name and ip_n and _norm_ip(h.get("ip")) == ip_n:
                return False
        hosts[name] = {
            "ip": ip,
            "user": "root",
            "key_path": str(CONTROLLER_KEY_PATH),
            "environment": environment or "",
        }
        save_hosts(hosts)
        return True


def forget_agent_ssh_host(name: str = None, ip: str = None, match_all: bool = False):
    """Remove the auto-created SSH record for an agent host (and forget its
    pinned host key) when that agent is disenrolled. Without this the SSH
    record register_agent_ssh_host() created lingers in hosts.json as an
    orphan — showing up as a separate, usually 'Unassigned' host everywhere
    that lists merged hosts (fleet health, Sysible Connect, the tools).

    match_all=False (default) matches by record name OR IP — a lenient cleanup
    that also catches a host renamed after auto-enrollment. match_all=True
    requires BOTH name AND IP to match, for the security-sensitive
    delete-a-specific-agent path: a rogue agent that reused a valid host's
    hostname at a different IP must not be able to wipe the valid host's SSH
    record / un-pin its known_hosts key. Returns the number of records removed."""
    with _HOSTS_LOCK:
        hosts = load_hosts()
        ip_n = _norm_ip(ip) if ip else ""
        if match_all:
            victims = [
                n for n, h in hosts.items()
                if name and n == name and ip_n and _norm_ip(h.get("ip")) == ip_n
            ]
        else:
            victims = [
                n for n, h in hosts.items()
                if (name and n == name) or (ip_n and _norm_ip(h.get("ip")) == ip_n)
            ]
        for n in victims:
            removed = hosts.pop(n, None)
            if removed and removed.get("ip"):
                _forget_known_host(removed["ip"])
        if victims:
            save_hosts(hosts)
        return len(victims)


def sync_agent_ssh_environment(name: str = None, ip: str = None, environment: str = ""):
    """Keep an agent host's auto-created SSH record tagged with the same
    environment as the agent, so reassigning the agent's environment doesn't
    leave the SSH side stale (the merged view prefers the agent's value, but an
    out-of-sync SSH record still misleads anything that reads it directly).
    Matches by name first, then IP. No-op if there's no SSH record. Returns the
    number of records updated."""
    with _HOSTS_LOCK:
        hosts = load_hosts()
        ip_n = _norm_ip(ip) if ip else ""
        updated = 0
        for n, h in hosts.items():
            if (name and n == name) or (ip_n and _norm_ip(h.get("ip")) == ip_n):
                if h.get("environment", "") != (environment or ""):
                    h["environment"] = environment or ""
                    updated += 1
        if updated:
            save_hosts(hosts)
        return updated


def _load_agent_ssh_state():
    if _AGENT_SSH_STATE_FILE.exists():
        try:
            data = json.loads(_AGENT_SSH_STATE_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_agent_ssh_state(state):
    _AGENT_SSH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(_AGENT_SSH_STATE_FILE.parent), prefix=".sshstate-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _AGENT_SSH_STATE_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_agent_ssh_state(host_id: str):
    """Return the recorded SSH-terminal auto-enroll state for an agent
    host: a dict like {"status": "pending"|"enabled"|"sshd_missing"|
    "error", "task_id": int} - or None if never attempted."""
    return _load_agent_ssh_state().get(host_id)


def get_all_agent_ssh_states():
    """Return {host_id: state} for EVERY agent from a SINGLE file read, so the
    dashboard roster indexes in-memory instead of calling get_agent_ssh_state()
    per host in a loop (which re-read and re-parsed the whole file each time —
    the O(N^2) that made GET /agents slow at fleet scale)."""
    return _load_agent_ssh_state()


def set_agent_ssh_state(host_id: str, value):
    with _SSH_STATE_LOCK:
        state = _load_agent_ssh_state()
        if value is None:
            state.pop(host_id, None)
        else:
            state[host_id] = value
        _save_agent_ssh_state(state)


# =========================================================
# HOST MANAGEMENT
# =========================================================
@router.post("/hosts", dependencies=[Depends(require_superuser)])
def add_host(body: AddHostRequest):
    from backend.edition import enforce_host_limit
    enforce_host_limit(body.name)

    owner = _ip_owner(body.ip, exclude_name=body.name)
    if owner:
        raise HTTPException(
            status_code=409,
            detail=f"{body.ip} is already managed as '{owner}'.")

    with _HOSTS_LOCK:
        hosts = load_hosts()
        hosts[body.name] = {
            "ip": body.ip,
            "user": body.user,
            "key_path": str(CONTROLLER_KEY_PATH),
            "environment": body.environment or "",
            # Only stored when set: an absent key means "decide by the relay's
            # auto-route allowlist", which is not the same as an explicit "no".
            **({"relay": body.relay} if body.relay else {}),
        }
        save_hosts(hosts)

    return {"added": True, "host": body.name}


@router.get("/hosts")
def list_hosts():
    # Return name/ip/user/environment only — NOT key_path. The controller's private
    # SSH key path adds no operator value to the inventory view and needn't be
    # disclosed to every API-key holder (it hinted at the on-disk key location).
    # exec_remote/_connect_sftp read key_path straight from the local hosts.json
    # (load_hosts()), never from this response, so dropping it changes no behaviour.
    hosts = load_hosts()
    out = {}
    for name, h in hosts.items():
        if isinstance(h, dict):
            out[name] = {k: v for k, v in h.items() if k != "key_path"}
        else:
            out[name] = h
    return out


@router.get("/agent-bundle")
def download_agent_bundle(environment: str = ""):
    """Mint a fresh one-time AGENT enrollment bundle (zip) for a trusted machine peer
    to install on a host it owns — e.g. SLEP enrolling the VMs it just built. This is
    the agent (pull) enrollment path: the target runs run_agent.sh from the zip and
    self-enrolls over its own outbound channel, so nothing here reaches into the host
    and no human superuser console token is needed (unlike POST /hosts, which is the
    Sysible-Connect SSH-transport path). Authenticated by the machine API key — the
    whole /remote router requires X-API-Key. Each call bakes a NEW single-use token,
    so a caller fetches one bundle PER host it enrolls.

    `environment` (optional query param) stamps the bundle so the host lands directly
    in that Controller environment on enroll — this is how SLEP builds VMs straight
    into a chosen environment instead of "Unassigned". It's accepted only if it names a
    real, existing environment (an unknown value is ignored → the host stays
    unassigned rather than spawning a phantom group off a typo)."""
    from backend.db import get_controller_config, list_environments
    from backend.agent_bundle import (mint_agent_bundle, bundle_addresses,
                                      cert_uncovered_addresses, _trust_cert_path)
    config = get_controller_config()
    addresses = bundle_addresses(config)
    if not addresses:
        raise HTTPException(
            status_code=409,
            detail="The controller has no configured address, so an agent bundle "
                   "can't be built. Set one in Controller Configuration first.")
    # THE PIN MUST AUTHENTICATE THE ADDRESS THE BUNDLE BAKES IN.
    #
    # They are decided in two different places: the self-signed cert comes from
    # docker/entrypoint.sh, which can only see localhost, the container hostname
    # and the container's own docker-bridge IPs, and the address comes from
    # Controller Configuration, which is the HOST's address and is never one of
    # those. Nothing compared them, so a bundle could carry an address its own
    # pinned certificate cannot authenticate -- and the agent, which pins by
    # design, installs cleanly and then fails the TLS name check for ever.
    #
    # Reported as 0/4 enrolled, four times, on four distributions. Refused here,
    # with the remedy, rather than discovered one crash-looping VM at a time.
    # CHECKED AGAINST THE LEAF, not the trust anchor.
    #
    # It used to read the anchor, which was correct only while the anchor WAS the
    # leaf. Since the local CA, the anchor is the CA certificate -- which carries
    # no SAN at all -- and cert_uncovered_addresses deliberately returns [] for a
    # certificate it cannot read a SAN from ("a check that cannot run must not
    # become a refusal"). So this gate did not start refusing everything; it
    # silently stopped checking, which is worse: the 0/4 enrolment it exists to
    # prevent would have come back with the guard still apparently in place.
    #
    # What an agent name-checks is the certificate the controller PRESENTS. The
    # anchor's job is to vouch for it, and cert_health's check 3 tests that.
    from backend import tls_manager as _tls
    _leaf = _tls.CERT_FILE if _tls.CERT_FILE.exists() else _trust_cert_path()
    _uncovered = cert_uncovered_addresses(_leaf, addresses) if _leaf else []
    if _uncovered:
        raise HTTPException(
            status_code=409,
            detail=(
                "The controller's TLS certificate does not cover "
                + ", ".join(_uncovered)
                + ", which is the address this bundle would tell the agent to "
                "call. The agent verifies against that pinned certificate, so it "
                "would install and then never register. Regenerate the "
                "certificate for that address (Settings -> Regenerate "
                "certificate) and enrol again."))
    env = (environment or "").strip()
    if env:
        known = {(e.get("name") if isinstance(e, dict) else e) for e in list_environments()}
        if env not in known:
            env = ""   # ignore an unknown environment rather than creating a phantom group
    filename, zip_bytes = mint_agent_bundle(addresses, config["port"], environment=env)
    return Response(
        content=zip_bytes, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.delete("/hosts/{name}", dependencies=[Depends(require_superuser)])
def delete_host(name: str):
    with _HOSTS_LOCK:
        hosts = load_hosts()
        removed = hosts.pop(name, None)
        save_hosts(hosts)
    # Forget the pinned SSH host key too, so a rebuilt box can re-enroll at the
    # same IP without a manual known_hosts edit.
    if removed and removed.get("ip"):
        _forget_known_host(removed["ip"])
    return {"deleted": True}


@router.delete("/hosts", dependencies=[Depends(require_superuser)])
def delete_all_hosts():
    """Forget EVERY standalone SSH host record (and un-pin each host key) in one shot —
    the "remove all SSH hosts" cleanup for phasing SSH connections out. This clears the
    SSH connection inventory only, including the legacy "Agent + SSH" shadow records;
    agent enrollments themselves are untouched (they live in a separate table). Superuser
    only. New agent enrollments no longer create SSH shadows, so this stays clear."""
    with _HOSTS_LOCK:
        hosts = load_hosts()
        names = list(hosts.keys())
        ips = [h.get("ip") for h in hosts.values() if isinstance(h, dict)]
        save_hosts({})
    for ip in ips:
        if ip:
            try:
                _forget_known_host(ip)
            except Exception:
                pass
    return {"deleted": len(names), "hosts": names}


@router.post("/hosts/{name}/environment", dependencies=[Depends(require_superuser)])
def set_host_environment(name: str, body: SetEnvironmentRequest):
    """Re-tag an already-connected SSH host's environment without
    re-running the connect flow - mirrors POST /agents/{host_id}/environment
    for agent hosts, so both host kinds use the same reassignment UX."""
    with _HOSTS_LOCK:
        hosts = load_hosts()

        if name not in hosts:
            raise HTTPException(status_code=404, detail="host not found")

        hosts[name]["environment"] = body.environment
        save_hosts(hosts)

    return {"host": name, "environment": body.environment}


# =========================================================
# CONNECT HOST VIA SSH PASSWORD (route kept as /enroll-ssh for
# compatibility - the GUI calls this "Connect Host", reserving
# "enroll" for the token-based host_agent flow) - one click, fully
# automated: the password is used exactly once (in memory) to
# install the controller's public key, then discarded. After this
# the host is reachable by exec_remote() with no further setup.
# =========================================================
# =========================================================
# READ A HOSTS FILE (preview only - enrolls nothing)
# =========================================================
@router.get("/names", dependencies=[Depends(require_superuser)])
def names_get():
    """The names this Controller can resolve on its own, and where they come from.

    Shown rather than merely used: "the Controller cannot resolve this name"
    and "the host's /etc/hosts was never mounted" produce the same failure
    from the console, and the fix for each is a different one.
    """
    return {"text": name_table.read_own(),
            "entries": name_table.entries(),
            "sources": name_table.sources()}


@router.post("/names/entry", dependencies=[Depends(require_superuser)])
def names_add(body: dict = Body(...)):
    """Add one name to this Controller's own list."""
    try:
        count = name_table.add_entry(body.get("name", ""), body.get("address", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=(f"Could not write {name_table.own_table_path()}: "
                    f"{exc.strerror or exc}.")) from exc
    return {"names": count, "entries": name_table.entries(),
            "sources": name_table.sources()}


@router.delete("/names/entry", dependencies=[Depends(require_superuser)])
def names_remove(name: str = ""):
    """Remove one name from this Controller's own list.

    Only ever touches OUR file. A name that came from the platform host's
    /etc/hosts is not ours to delete, and a console button that silently did
    nothing would be worse than one that is not offered.
    """
    try:
        count = name_table.remove_entry(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=(f"Could not write {name_table.own_table_path()}: "
                    f"{exc.strerror or exc}.")) from exc
    return {"names": count, "entries": name_table.entries(),
            "sources": name_table.sources()}


@router.get("/names/check", dependencies=[Depends(require_superuser)])
def names_check(name: str = ""):
    """What this Controller gets when it resolves `name`, and from where.

    The console had no way to ask. An operator who had mounted the file,
    saved a list, or both, and still could not enroll by name was left to
    guess which of the three was not doing its job -- and so was anyone
    helping them.

    Resolves only. It opens no connection to the host.
    """
    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Give a name to check.")
    host_via = ""
    addrs, via = name_table.where(name)
    if not addrs:
        try:
            ipaddress.ip_address(name)
            addrs, via = [name], "literal"
        except ValueError:
            # The host's resolver FIRST, and named as such: "DNS" alone does
            # not tell an operator whether the answer came from the machine
            # they are standing on or from the container.
            through_host, how = host_resolver.resolve(name)
            if through_host:
                addrs, via, host_via = sorted(through_host), "host-dns", how
            else:
                resolved = _resolve_addrs(name)
                if resolved:
                    addrs, via = sorted(resolved), "dns"
    labels = {
        "literal": "it is already an address",
        "own": "this Controller's own list",
        "server": "the server's /etc/hosts",
        "host-dns": host_via or "the platform host's DNS",
        "dns": "the container's own resolver",
    }
    return {
        "name": name,
        "addresses": addrs,
        "via": via,
        "via_label": labels.get(via, ""),
        "reason": "" if addrs else name_table.diagnose(name),
        "sources": name_table.sources(),
    }


@router.get("/names/server-hosts", dependencies=[Depends(require_superuser)])
def names_server_hosts():
    """The server's /etc/hosts, verbatim, for the enrollment list to read.

    The list an operator wants to enroll from is almost always the one the
    server already keeps, and asking them to go and fetch it by hand -- from
    a machine the Controller can read directly -- is asking them to do the
    Controller's job.

    Verbatim, comments included: this is text to pick hosts out of, and a
    rebuilt copy would have dropped the comments that say what each block is
    for. Nothing is enrolled and nothing is stored; the caller still has to
    read it, pick, and confirm.
    """
    src = next((x for x in name_table.sources() if x["key"] == "server"), {})
    return {
        "text": name_table.read_server_hosts(),
        "path": name_table.server_hosts_path(),
        "present": bool(src.get("present")),
        # A frozen mount reads perfectly and serves the file as it was when
        # the container started, so "I pasted it and the name is still not
        # here" needs this flag to be answerable at all.
        "live": bool(src.get("live", True)),
        "stale_note": src.get("stale_note", ""),
        "in_container": bool(src.get("in_container")),
    }


@router.put("/names", dependencies=[Depends(require_superuser)])
def names_put(body: dict = Body(...)):
    """Replace this Controller's own name list with a hosts-file body.

    This is a LOOKUP TABLE, not /etc/hosts: it is read when enrollment needs
    to turn a name into an address and at no other time, nothing on this
    machine or any other consults it, and writing it changes no system file.
    Addresses that cannot name a machine to manage -- loopback, link-local,
    multicast -- are dropped on the way in rather than stored and skipped
    later.
    """
    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="Expected a 'text' field.")
    if len(text) > name_table.MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail="That list is larger than 4 MB; a hosts file is not.")
    try:
        count = name_table.save(text)
    except OSError as exc:
        # The volume is the usual culprit, and saying so beats "500".
        raise HTTPException(
            status_code=500,
            detail=(f"Could not write the name list to "
                    f"{name_table.own_table_path()}: {exc.strerror or exc}. "
                    f"The Controller needs a writable /data (set "
                    f"SYSIBLE_NAME_TABLE to put it elsewhere).")) from exc
    return {"names": count, "entries": name_table.entries(),
            "sources": name_table.sources()}


@router.post("/hosts-file/preview", dependencies=[Depends(require_superuser)])
def hosts_file_preview(body: dict = Body(...)):
    """Read a hosts file and say which machines in it could be enrolled.

    Enrolls NOTHING and touches no machine. The caller posts each candidate it
    wants to the existing /enroll-ssh route, one at a time, so the duplicate-IP
    check, the host limit and the superuser gate all stay in the single place
    they already live. A bulk enrollment ENDPOINT would be a second path onto a
    host and a second place for those to be forgotten.

    Every line comes back, including the ones that cannot be enrolled and why:
    an operator looking at a 40-line file that produced 12 candidates needs to
    be able to see where the other 28 went.
    """
    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="Expected a 'text' field.")
    if len(text) > 1_000_000:
        raise HTTPException(status_code=413,
                            detail="That file is larger than 1 MB; a hosts file is not.")

    rows = hosts_file.parse(text)

    # What is already here. Done once over the inventory rather than per row:
    # a 500-line file would otherwise be 500 passes over every host record.
    existing_names = {n.lower() for n in (load_hosts() or {})}
    for row in rows:
        if not row["enrollable"]:
            continue
        # The TARGET, not the address: a bare-name line has no address, and
        # checking "" against the inventory would match nothing and quietly
        # offer a machine that is already managed.
        #
        # exclude_name, exactly as /enroll-ssh passes it. Without it this
        # preview was STRICTER than the route it previews: a line naming a
        # host that is already enrolled under that same name came back
        # "already managed as 'ubuntu-lab'" and unticked, while posting it to
        # /enroll-ssh would have been accepted. Re-enrolling a host under its
        # own name is how an operator repairs one whose key is broken, and the
        # screen was refusing it on the route's behalf -- so a file of hosts
        # that were all already enrolled read "0 of 1 can be enrolled" with no
        # way forward anywhere on the page.
        owner = _ip_owner(row.get("target") or row["address"],
                          exclude_name=row["name"])
        if owner:
            row["enrollable"] = False
            row["skip"] = "managed"
            row["skip_reason"] = f"already managed as '{owner}'"
        elif row["name"].lower() in existing_names:
            # Offered, but never ticked by default: it replaces the key on a
            # machine that is already being managed, which is a thing to mean
            # rather than a thing to miss.
            row["conflict"] = (f"'{row['name']}' is already enrolled \u2014 "
                               f"enrolling again replaces its key")

    usable = [r for r in rows if r["enrollable"]]
    return {
        "rows": rows,
        "candidates": len(usable),
        "lines": len(rows),
        "skipped": len(rows) - len(usable),
    }


def _enrollment_actor(request):
    """Who to attribute an enrollment to, best effort and never raising."""
    try:
        token = request.headers.get("X-Sysible-Admin-Token") if request else None
        if token:
            from backend.db import resolve_admin_token
            admin = resolve_admin_token(token)
            if admin and admin.get("username"):
                return admin["username"]
    except Exception:
        pass
    return "superuser"


def _log_enrollment(request, body, outcome, detail):
    """Put every enrollment ATTEMPT in the activity log, not just the ones that
    worked.

    An enrollment that fails is the single most common thing an operator needs
    to look at afterwards, and until now it existed only as a red line in one
    browser tab until the next click replaced it. The console shows a live run
    log too, but that one goes when the page does -- this is the copy that is
    still there tomorrow, and the one that says WHO tried.

    Never raises. A controller that could not write the audit row must not
    turn a successful enrollment into a failure, nor a failed one into a 500
    that hides the real reason.
    """
    try:
        from backend.db import log_activity
        target = (getattr(body, "ip", "") or getattr(body, "name", "") or "?")
        note = f"SSH enrollment {outcome}"
        if detail:
            note += f" \u2014 {str(detail)[:400]}"
        log_activity(_enrollment_actor(request), getattr(body, "name", "") or target,
                     note, f"ssh {getattr(body, 'username', '?')}@{target}")
    except Exception as exc:                                  # noqa: BLE001
        print(f"[controller] could not log the enrollment attempt: {exc}")


# How long one host gets. Short: this is a file copy and a service restart, and
# a fleet-wide button must not be held up for minutes by one wedged box.
_REPAIR_TIMEOUT_S = 90


def _agent_pin_path() -> str:
    """Where the agent reads its pinned anchor, taken from the module that
    INSTALLS it rather than written out again here.

    Two modules each keeping their own copy of one path is the exact fault that
    made a containerised controller ship the wrong trust anchor for months, so
    this one is imported."""
    from backend.agent_bundle import _CERT_INSTALL_PATH
    return _CERT_INSTALL_PATH


def _repair_one(target: str, body: RepairTrustRequest, anchor: bytes,
                controller_url: str) -> dict:
    """Push the trust anchor to one host, restart its agent, and PROVE it worked.

    The proof is the point. Writing a file and restarting a service tells you
    the file was written and the service restarted -- which is exactly what was
    reported as done, several times, while the fleet stayed down. So the last
    step asks OpenSSL, on the host, whether the anchor it now holds actually
    verifies the controller it is about to dial. That is the question the
    operator has.
    """
    import secrets

    out = {"host": target, "ok": False, "stage": "connect", "detail": ""}
    client = None
    try:
        client = _new_ssh_client()
        _ssh_connect(client, target, proxy=body.relay,
                     username=body.username, password=body.password,
                     timeout=20, allow_agent=False, look_for_keys=False)
    except Exception as exc:                                   # noqa: BLE001
        out["detail"] = f"could not connect: {exc}"
        if client is not None:
            try: client.close()
            except Exception: pass
        return out

    try:
        # Staged in /tmp then moved with install(1): a half-written anchor at the
        # pinned path would take the agent down rather than fix it, and this file
        # is the one thing standing between the agent and the controller.
        out["stage"] = "copy"
        tmp = f"/tmp/.sysible-trust-{secrets.token_hex(8)}.crt"
        try:
            sftp = client.open_sftp()
        except Exception as exc:                               # noqa: BLE001
            out["detail"] = f"SFTP is not available: {exc}"
            return out
        try:
            with sftp.file(tmp, "wb") as fh:
                fh.write(anchor)
            sftp.chmod(tmp, 0o600)
        finally:
            try: sftp.close()
            except Exception: pass

        q_tmp = shlex.quote(tmp)
        q_pin = shlex.quote(_agent_pin_path())
        q_url = shlex.quote(controller_url)
        steps = [
            # Refuse to install anything that is not a certificate. The same
            # mistake by hand -- a failed download writing an error body over the
            # anchor -- is what made one host's failure unreadable.
            f"grep -q 'BEGIN CERTIFICATE' {q_tmp}",
            f"install -D -m 0644 {q_tmp} {q_pin}",
        ]
        if body.restart_agent:
            steps.append("systemctl restart sysible-agent")
        # THE PROOF: does the anchor now on disk verify the controller on the
        # wire, from this host? -verify_return_error turns a verification failure
        # into a non-zero exit instead of a line in the middle of the output.
        steps.append(
            f"openssl s_client -connect {q_url} -CAfile {q_pin} "
            f"-verify_return_error -brief </dev/null"
        )
        run = " && ".join(steps) + f"; rc=$?; rm -f {q_tmp}; exit $rc"
        needs_sudo = (body.username or "").strip() != "root"
        if needs_sudo:
            run = f"sudo -S -p '' bash -lc {shlex.quote(run)}"

        out["stage"] = "install"
        stdin, stdout, stderr = client.exec_command(run, timeout=_REPAIR_TIMEOUT_S)
        if needs_sudo:
            stdin.write((body.password or "") + "\n")
            stdin.flush()
        text = (stdout.read().decode(errors="replace")
                + stderr.read().decode(errors="replace"))
        rc = stdout.channel.recv_exit_status()
        tail = "\n".join([ln for ln in text.splitlines() if ln.strip()][-8:])
        if rc == 0:
            out.update(ok=True, stage="verified",
                       detail="anchor installed and verified against the controller"
                              + (", agent restarted" if body.restart_agent else ""))
        else:
            out["detail"] = f"exited {rc}: {tail or '(no output)'}"
        return out
    except Exception as exc:                                   # noqa: BLE001
        out["detail"] = f"{out['stage']} failed: {exc}"
        return out
    finally:
        try: client.close()
        except Exception: pass


@router.post("/repair-trust", dependencies=[Depends(require_superuser)])
def repair_trust(body: RepairTrustRequest):
    """Put every stranded agent back on the air from one set of credentials.

    Asked for as "1 button click with creds to get everything back online",
    after a certificate rotation left a fleet unable to verify the controller and
    the only cure on offer was copying a file onto each host by hand.

    IT REFUSES BEFORE IT FANS OUT when the controller's own certificate cannot
    be verified at the address agents are told to dial. That check is the whole
    lesson of the incident this was built for: a containerised controller issues
    its certificate from the container's hostname and bridge IP, agents dial the
    Docker host's address, and no trust anchor on earth bridges that gap.
    Pushing one to forty hosts would have reported forty successes and changed
    nothing. Better to decline and name the fix.
    """
    from backend import cert_health, db, tls_manager
    from backend.agent_bundle import resolve_controller_addresses
    from backend.db import get_controller_config

    try:
        anchor = tls_manager.trust_bundle_bytes()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if b"BEGIN CERTIFICATE" not in anchor:
        raise HTTPException(
            status_code=500,
            detail="This controller's own trust anchor is not a PEM certificate. "
                   "Regenerate it from Settings -> TLS before pushing it anywhere.")

    cfg = get_controller_config()

    # THE PRE-FLIGHT, and it is cert_health's answer rather than a second
    # opinion. Its `problems` list is empty only when nothing stops a TLS
    # handshake anywhere in the fleet, and it checks things a comparison against
    # the saved address cannot: the certificate UVICORN IS SERVING against the
    # one on disk (a reissue whose restart never happened leaves those
    # disagreeing, invisible to any file-based check), the trust anchor against
    # the certificate it is meant to anchor, and expiry.
    #
    # Computing this here a second time is exactly the drift cert_health's own
    # docstring warns about -- "a checker that computed the set a second time
    # would be free to drift from the thing that actually issues the cert, and
    # then confidently clear a cert the next regenerate would change". A first
    # draft of this route did precisely that, with its own SAN comparison.
    health = cert_health.report(cfg)
    problems = health.get("problems") or []
    if problems:
        lines = "; ".join(f"{p.get('code')}: {p.get('detail')}" for p in problems)
        raise HTTPException(
            status_code=409,
            detail=("This controller's own TLS identity is not usable by the "
                    f"fleet, so pushing its trust anchor to every host would "
                    f"change nothing. {lines} Run `sysiblectl certs --fix` (or "
                    f"Settings -> TLS -> Regenerate) first, then repair the "
                    f"agents."))

    addresses = list(resolve_controller_addresses(cfg))
    advertised = addresses[0] if addresses else ""
    san = (health.get("san_dns") or []) + (health.get("san_ips") or [])
    port = cfg.get("port") or 9000
    controller_url = f"{advertised}:{port}"

    roster = [a for a in db.list_agents() if not a.get("revoked")]
    wanted = {h.strip().lower() for h in (body.hosts or []) if h.strip()}
    if wanted:
        roster = [a for a in roster
                  if str(a.get("host_id", "")).lower() in wanted
                  or str(a.get("hostname", "")).lower() in wanted]
        if not roster:
            raise HTTPException(status_code=404,
                                detail="None of the named hosts are enrolled agents.")
    if not roster:
        raise HTTPException(
            status_code=400,
            detail="There are no enrolled agents to repair. Enroll a host first.")

    results = []
    for agent in roster:
        # The address the controller already knows for this host; its name is the
        # fallback, resolved the way everything else here resolves one.
        target = (agent.get("ip") or "").strip() or (agent.get("hostname") or "").strip()
        if not target:
            results.append({"host": agent.get("hostname") or agent.get("host_id"),
                            "ok": False, "stage": "resolve",
                            "detail": "no address or name on record for this agent"})
            continue
        r = _repair_one(target, body, anchor, controller_url)
        r["hostname"] = agent.get("hostname")
        results.append(r)

    repaired = [r for r in results if r["ok"]]
    return {
        "controller": controller_url,
        "certificate_covers": san,
        "attempted": len(results),
        "repaired": len(repaired),
        "failed": len(results) - len(repaired),
        "results": results,
    }


@router.post("/enroll-ssh", dependencies=[Depends(require_superuser)])
def enroll_ssh(body: EnrollSSHRequest, request: Request = None):
    """Enroll over SSH, and write down what happened either way.

    A thin wrapper so that EVERY exit from the work below -- the eight
    different HTTPExceptions it can raise, and anything unforeseen -- is
    recorded. Auditing inside the function would have meant eight call sites
    and a ninth failure mode nobody wrote a line for."""
    try:
        out = _enroll_ssh(body)
    except HTTPException as e:
        _log_enrollment(request, body, "failed", e.detail)
        raise
    except Exception as e:                                    # noqa: BLE001
        _log_enrollment(request, body, "failed", f"{type(e).__name__}: {e}")
        raise
    _log_enrollment(request, body, "succeeded", "")
    return out


# =========================================================
# PUT THE AGENT ON THE HOST
# =========================================================
# The gap this closes, which is the whole reason "enrolment" has not been
# working: this route installed the controller's SSH KEY and nothing else. Its
# own header still says so -- "the GUI calls this Connect Host, reserving
# 'enroll' for the token-based host_agent flow" -- but the console's tab is
# "Enroll a Host" and its first line promises it "installs its own key and
# enrolls the agent". It did not. One click produced a host record, a key, and
# a machine with no agent: no health, no terminal, no updates, no config
# backup. The console then listed it as "SSH only -- no agent", which read as
# a failure of the agent rather than of the thing that was supposed to install
# it.
#
# So the promise is made true. The bundle is the SAME one the download button
# mints -- one function, one single-use token, one host-cap check -- pushed
# over the connection we already have open and authenticated.
_AGENT_PUSH_TIMEOUT_S = 300


def _push_agent_over_ssh(client, body, target):
    """Install the agent on a host we have just installed our key on.

    Returns a dict describing what happened. Raises HTTPException only when
    the agent could NOT be installed, because a host that has to be enrolled
    again is better than a host that is quietly half-enrolled -- which is the
    state this whole function exists to stop producing.
    """
    from backend.db import get_controller_config
    from backend.agent_bundle import mint_agent_bundle, bundle_addresses

    config = get_controller_config()
    addresses = bundle_addresses(config)
    if not addresses:
        raise HTTPException(
            status_code=500,
            detail="This Controller has no address to give the agent, so the "
                   "agent would have nowhere to report to. Set the Controller's "
                   "address under Settings and enroll again.")
    filename, zip_bytes = mint_agent_bundle(
        addresses, config["port"], environment=body.environment or "")

    # /tmp, and a name nobody can predict: the zip carries a single-use
    # enrollment token, and a fixed path in a world-writable directory is one
    # unprivileged local user away from being read before we unpack it.
    import secrets
    workdir = f"/tmp/.sysible-enroll-{secrets.token_hex(8)}"
    remote_zip = f"{workdir}/{filename}"

    try:
        sftp = client.open_sftp()
    except Exception as exc:                                   # noqa: BLE001
        raise HTTPException(
            status_code=400,
            detail=f"The key went on, but SFTP is not available on {target}, so "
                   f"the agent could not be copied over ({exc}). Enable the "
                   f"sftp subsystem, or install the agent from the bundle.")
    try:
        sftp.mkdir(workdir)
        sftp.chmod(workdir, 0o700)
        with sftp.file(remote_zip, "wb") as fh:
            fh.write(zip_bytes)
    except Exception as exc:                                   # noqa: BLE001
        raise HTTPException(
            status_code=400,
            detail=f"The key went on, but the agent bundle could not be written "
                   f"to {workdir} on {target}: {exc}")
    finally:
        try:
            sftp.close()
        except Exception:                                      # noqa: BLE001
            pass

    # python3 unpacks it, not `unzip`: the agent needs python3 anyway, and
    # unzip is absent from plenty of minimal images -- which would have turned
    # "your host has no unzip" into "enrollment failed" with no way to tell.
    # One command that cleans up after ITSELF, whatever happens, and still
    # reports the installer's exit code. The zip carries a live single-use
    # enrollment token; a second exec to tidy up would not run if this one
    # died, and after sudo the unpacked files are root-owned, so a later
    # unprivileged rm could not have removed them anyway.
    q_dir, q_zip = shlex.quote(workdir), shlex.quote(remote_zip)
    run = (
        f"cd {q_dir} && "
        f"python3 -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall(\".\")' "
        f"{q_zip} && chmod +x run_agent.sh && ./run_agent.sh; "
        f"rc=$?; cd /; rm -rf {q_dir}; exit $rc"
    )
    needs_sudo = (body.username or "").strip() != "root"
    if needs_sudo:
        # -S reads the password from stdin; -p '' keeps the prompt out of the
        # output we show the operator. It never appears in the command line,
        # so it is not in the remote process table or anybody's shell history.
        run = f"sudo -S -p '' bash -lc {shlex.quote(run)}"

    out, rc = "", None
    try:
        stdin, stdout, stderr = client.exec_command(run, timeout=_AGENT_PUSH_TIMEOUT_S)
        if needs_sudo:
            stdin.write((body.password or "") + "\n")
            stdin.flush()
        out = (stdout.read().decode(errors="replace")
               + stderr.read().decode(errors="replace"))
        rc = stdout.channel.recv_exit_status()
    except Exception as exc:                                   # noqa: BLE001
        raise HTTPException(
            status_code=400,
            detail=f"The key went on, but running the agent installer on {target} "
                   f"failed: {exc}")

    if rc != 0:
        tail = "\n".join([ln for ln in out.splitlines() if ln.strip()][-12:])
        raise HTTPException(
            status_code=400,
            detail=(f"The controller's key is installed on {target}, but the agent "
                    f"installer exited {rc}. Nothing was enrolled. The last of its "
                    f"output:\n{tail or '(it printed nothing)'}"))
    return {"installed": True, "bundle": filename,
            "output_tail": "\n".join(out.splitlines()[-5:])}


def _enroll_ssh(body: EnrollSSHRequest):
    from backend.edition import enforce_host_limit
    enforce_host_limit(body.name)

    # No address given: connect to the NAME. A fleet whose names are already in
    # /etc/hosts or DNS should not have to write each machine's identity twice,
    # and the name is the better thing to keep -- an address goes stale the next
    # time DHCP moves the host, a name does not.
    target = _norm_ip(body.ip) or _norm_ip(body.name)
    resolved = _resolve_addrs(target)
    if not resolved:
        raise HTTPException(
            status_code=400,
            detail=(f"Could not resolve '{target}'. The Controller looks in its "
                    f"own list, then the server's /etc/hosts, then asks the "
                    f"server's DNS. "
                    # WHAT IT CAN ACTUALLY SEE, not just what it could not do.
                    # Without this, "still cannot resolve" has four causes --
                    # no mount, a mount frozen at container-creation time, a
                    # file that does not list the name, and DNS that does not
                    # have it -- that look identical from the console and are
                    # fixed four different ways.
                    f"{name_table.diagnose(target)} "
                    # The panel this names has to be the panel that exists.
                    # It was 'Hosts list' in a column beside the form; it is a
                    # fold under the form now, and the fold opens itself when
                    # this message appears.
                    f"Either give the address, or add it under 'Names this "
                    f"Controller can resolve' below \u2014 that is read before "
                    f"anything else and takes effect at once."))

    # Refuse to enroll a machine that's already managed at this address (by an
    # agent or another SSH host). Same physical box, two records = the
    # duplicate rows we want to make impossible.
    owner = _ip_owner(target, exclude_name=body.name)
    if owner:
        raise HTTPException(
            status_code=409,
            detail=(f"{target} is already managed as '{owner}'. Remove that host "
                    f"first if you want to re-enroll it under a different name."))

    public_key = _ensure_controller_key()

    if not _looks_like_ssh_public_key(public_key):
        raise HTTPException(status_code=500, detail="generated controller key looks malformed")

    try:
        import paramiko
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="paramiko is not installed - password-based SSH enrollment is unavailable"
        )

    client = _new_ssh_client()

    quoted_key = shlex.quote(public_key)

    install_cmd = (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        f"echo {quoted_key} >> ~/.ssh/authorized_keys && "
        "sort -u -o ~/.ssh/authorized_keys ~/.ssh/authorized_keys && "
        "chmod 600 ~/.ssh/authorized_keys"
    )

    # A host being enrolled can itself be behind the bastion, so resolve the relay
    # from the values the request carries (there is no host record yet).
    proxy = _host_proxy({"name": getattr(body, "name", None), "ip": target,
                         "user": body.username,
                         "relay": getattr(body, "relay", None)})

    agent_result = None
    try:
        _ssh_connect(
            client, target, proxy=proxy,
            username=body.username,
            password=body.password,
            timeout=10,
        )

        stdin, stdout, stderr = client.exec_command(install_cmd)
        exit_status = stdout.channel.recv_exit_status()

        if exit_status != 0:
            raise HTTPException(status_code=400, detail=stderr.read().decode(errors="replace"))

        # THE AGENT, on the connection we already have, and BEFORE the host
        # record is written. If it cannot go on, nothing is written down: an
        # operator re-enrolling a host that failed is a far better place to be
        # than one holding a record for a machine that is managed in name only
        # -- the "SSH only, no agent" row that made enrollment look broken for
        # a week. The key stays on the host either way, which is harmless and
        # makes the retry cheaper.
        #
        # Here rather than after the `finally` below, because that finally
        # closes this connection: pushing the bundle afterwards would have
        # meant opening a second one, with a password we have promised to use
        # exactly once.
        if getattr(body, "install_agent", True):
            agent_result = _push_agent_over_ssh(client, body, target)

    except paramiko.BadHostKeyException as e:
        # This IP is already pinned in known_hosts with a DIFFERENT key than the
        # host is now presenting. Either the IP now points at a different
        # machine (rebuilt/reassigned), or someone is intercepting the
        # connection. Refuse rather than silently re-trust.
        raise HTTPException(
            status_code=409,
            detail=(f"Host key for {target} does not match the key pinned on first "
                    f"contact - possible man-in-the-middle, or the machine at this IP "
                    f"was rebuilt/reassigned. If you trust the change, remove the pinned "
                    f"entry for this IP from {KNOWN_HOSTS_PATH} and enroll again. ({e})"))
    except paramiko.AuthenticationException:
        # 400, NOT 401. This is the MANAGED HOST refusing the credentials the
        # operator typed into a form -- it says nothing about their console
        # session. A 401 travels back through the BFF, which mirrors the
        # upstream status verbatim, to a browser where 401 means exactly one
        # thing: your session is over. So a mistyped SSH password signed the
        # operator out of the Controller, which is what "when I click enroll a
        # host it logs me out" was.
        #
        # 400 matches "Could not reach host" a few lines below: both are the
        # machine you asked us to connect to saying no.
        raise HTTPException(status_code=400, detail="SSH authentication failed")
    except OSError as e:
        raise HTTPException(status_code=400, detail=f"Could not reach host: {e}")
    except paramiko.SSHException as e:
        # Covers anything else paramiko can raise that isn't a plain
        # connectivity (OSError) or auth (AuthenticationException)
        # problem - e.g. protocol negotiation failure, wrong port
        # answering with a non-SSH service. Without this it would
        # propagate as an unhandled 500 with no useful detail.
        raise HTTPException(status_code=400, detail=f"SSH error: {e}")
    finally:
        client.close()

    # Key is installed and working - now persist the host record so
    # exec_remote() (and the GUI's host list) knows about it.
    with _HOSTS_LOCK:
        hosts = load_hosts()
        hosts[body.name] = {
            # What to CONNECT to -- the name when that is what was given, so the
            # record survives the next time DHCP moves the machine.
            "ip": target,
            # What it resolved to AT ENROLMENT. Not used for connecting: it is
            # how `web-01` and `10.0.0.6` are recognised as one machine later,
            # without a DNS lookup per record on every enrolment.
            "addr": sorted(resolved)[0] if resolved else "",
            "user": body.username,
            "key_path": str(CONTROLLER_KEY_PATH),
            "environment": body.environment or "",
            **({"relay": body.relay} if body.relay else {}),
        }
        save_hosts(hosts)

    return {"enrolled": True, "host": body.name, "agent": agent_result}


# =========================================================
# SSH EXECUTION (key-based - the target must already have the
# controller's public key installed via /enroll-ssh or out-of-band)
# =========================================================
# "This failed because it needs more privilege" — mirrors the agent's
# _looks_like_privilege_error so SSH dispatch escalates the SAME, safe way (retry
# under sudo ONLY on a genuine privilege error, never on an ordinary failure).
_SSH_PRIV_ERR = re.compile(
    r"permission denied|operation not permitted|must be run as root|must be root|"
    r"not in the sudoers|a terminal is required|no tty present|password is required|"
    r"not allowed to execute|are not allowed|superuser privileges|run with superuser|"
    r"unless you are root",  # pacman (Arch): "you cannot perform this operation unless you are root"
    re.I)


def _ssh_argv(key_path, target, remote_cmd, proxy=None):
    argv = [
        "ssh", "-i", key_path,
        "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS_PATH}",
        "-o", "HashKnownHosts=no", "-o", "ConnectTimeout=10",
    ]
    if proxy:
        # Route through the bastion. `proxy` comes from backend.relay, which
        # guarantees `jump` is `[user@]host[:port]` with no shell metacharacters
        # and no leading dash, so it can't smuggle an extra ssh option. `-J` is a
        # first-class option; the bastion is host-key-verified the same way
        # (accept-new against our known_hosts). An optional relay identity is
        # added for the jump hop only.
        argv += ["-J", proxy["jump"]]
        if proxy.get("identity"):
            argv += ["-o", f"ProxyJump={proxy['jump']}",
                     "-o", f"IdentityFile={proxy['identity']}"]
    argv += [
        # "--" ends option parsing so a `target` like "-oProxyCommand=..." can't be
        # read as an ssh option (which would run code on THIS controller as root).
        # Defence-in-depth behind the charset validation on user/ip at ingest — the
        # host record's user@ip flows straight into `target` here.
        "--", target, remote_cmd,
    ]
    return argv


def _as_admin_remote(ssh_user: str, admin: str, cmd: str, elevate=False, password=False) -> str:
    """Remote command that runs `cmd` AS the initiating admin (per-user) — the
    same least-privilege model as agent hosts and the SSH terminal: `runuser`
    from a root SSH login, else the login user's `sudo -u`. `elevate` runs it
    under the admin's OWN sudo (for a privileged op; `-S` reads their password
    from stdin). Exits 126 with a clear message if the admin has no local account
    here, rather than silently running as the SSH login user."""
    u = shlex.quote(admin)
    inner_c = shlex.quote(cmd)
    if elevate:
        inner = f"sudo -S -p '' bash -c {inner_c}" if password else f"sudo -n bash -c {inner_c}"
    else:
        inner = f"bash -c {inner_c}"
    switch = f"runuser -u {u} -- {inner}" if ssh_user == "root" else f"sudo -n -u {u} -- {inner}"
    # NB: emit the username as its own shlex-quoted word ({u}), never the raw value —
    # interpolating {admin} into this echo would let a crafted username (e.g. one holding
    # $(...) / backticks) execute as the SSH login user (root) on hosts where the admin has
    # no local account. Admin usernames are also charset-validated at ingest; this is the
    # in-depth backstop.
    return (f"id {u} >/dev/null 2>&1 || {{ echo \"[sysible] user\" {u} \"does not exist on this "
            f"host - create it (with the sudo policy you want) so commands run as that role\" >&2; "
            f"exit 126; }}; {switch}")


def _internal_exec_allowed(request: Request) -> bool:
    """Whether a TOKENLESS exec is permitted — i.e. the caller is a genuine
    controller-internal principal, NOT an API-key holder coming in off the
    network. The co-located BFF reaches the backend over 127.0.0.1:9000 for its
    background probes (posture/metrics sweeps, user-list sync, scheduled jobs), so
    a loopback peer is trusted. uvicorn on :9000 runs WITHOUT proxy-header trust
    (docker/supervisord.conf), so request.client.host is the real socket peer and
    a LAN caller can't spoof it to loopback. A split BFF/backend topology (BFF on a
    different host) can opt in explicitly with SYSIBLE_REMOTE_INTERNAL_EXEC=1 —
    mirroring require_remote_file_access's SYSIBLE_REMOTE_FILE_API flag."""
    client = request.client.host if request.client else ""
    if client in ("127.0.0.1", "::1", "localhost"):
        return True
    return os.getenv("SYSIBLE_REMOTE_INTERNAL_EXEC", "").strip().lower() in ("1", "true", "yes")


def _authorize_exec(request: Request):
    """Authorize a /hosts/{name}/exec call and return the attributed admin
    username, or None for an authorized tokenless INTERNAL caller. Raises 401/403
    otherwise. Exec on an enrolled host is arbitrary command execution as the SSH
    login user (root), so authorization must match that blast radius:

      * a resolvable OPERATOR admin token (superuser or sysadmin) → the attributed
        path (runs AS that admin, per-user least privilege, audited). A read-only
        auditor is refused (403); an invalid/expired token is 401.
      * NO token → allowed ONLY for a genuine controller-internal caller
        (_internal_exec_allowed): the co-located BFF's background probes. Any other
        tokenless caller — e.g. an API-key holder hitting the LAN-exposed :9000 —
        is refused (403). This closes the previous "no token => run body.cmd as
        root, unattributed" bypass that any machine-key holder could reach.
    """
    token = request.headers.get("X-Sysible-Admin-Token")
    if token:
        from backend.db import resolve_admin_token
        admin = resolve_admin_token(token)
        if not admin:
            raise HTTPException(status_code=401, detail="Invalid or expired admin token")
        if admin.get("role") == "auditor":
            raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
        return admin["username"]
    if _internal_exec_allowed(request):
        return None
    raise HTTPException(
        status_code=403,
        detail="Remote command execution requires an operator login token.")


@router.post("/hosts/{name}/exec")
def exec_remote(name: str, body: ExecRequest, request: Request):
    hosts = load_hosts()

    if name not in hosts:
        raise HTTPException(status_code=404, detail="host not found")

    # Authorize BEFORE doing anything (see _authorize_exec): an operator token, or
    # a genuine controller-internal tokenless caller — nothing else. Read-only
    # auditors are rejected regardless of the client-supplied body.log (a caller
    # could otherwise set log=False to slip past both the role check and the audit
    # write). The tokenless=root branch is no longer reachable by an API-key holder
    # off the network.
    admin = _authorize_exec(request)

    # Activity feed: record admin-initiated SSH exec (identity from the token),
    # unless this is a background/internal read (body.log=False, e.g. the user-list
    # sync) which isn't an operator action. Tokenless internal probes carry no admin.
    #
    # A SCHEDULED run is tokenless too — it fires at 02:00 with nobody logged in —
    # and so fell through this `if admin` and wrote NOTHING. A nightly fleet patch
    # therefore left no trace in the activity feed at all; the only record was the
    # schedule's own "last run" field. It is now recorded as 'schedule', which is
    # what it is: not a person, and not an integration either. `admin is None` here
    # already means _authorize_exec accepted a controller-internal caller (any other
    # tokenless request was refused above), so this cannot be forged off the network.
    if admin and body.log:
        from backend.db import log_activity
        log_activity(admin, name, body.description or ("ran: " + body.cmd[:80]), body.cmd)
    elif body.scheduled and body.log and admin is None:
        from backend.db import log_activity
        log_activity("schedule", name,
                     body.description or ("ran: " + body.cmd[:80]), body.cmd,
                     source="schedule")

    host = hosts[name]
    ssh_user = host["user"]
    target = f"{ssh_user}@{host['ip']}"
    key_path = host.get("key_path") or str(CONTROLLER_KEY_PATH)

    # Share the one TOFU trust store with the paramiko paths above.
    _ensure_known_hosts_file()

    # Relay routing: if this host sits behind a jump box, tunnel through it.
    # None => connect directly, exactly as before.
    proxy = _host_proxy({"name": name, "ip": host.get("ip"), "user": ssh_user,
                         "relay": host.get("relay")})

    def _run(remote_cmd, stdin=None):
        # errors="replace": an SSH host can emit non-UTF-8 bytes (a binary/log
        # cat, a locale-encoded message). Strict decoding (the text=True default)
        # would raise UnicodeDecodeError and 500 the whole dispatch; replace keeps
        # it a normal result. Matches the other decode sites in this module.
        return subprocess.run(_ssh_argv(key_path, target, remote_cmd, proxy=proxy),
                              capture_output=True, text=True, errors="replace",
                              input=stdin, timeout=60)

    try:
        if admin:
            # Per-user (attributed) dispatch: run AS the initiating admin, then
            # escalate via THEIR own sudo only on a genuine privilege error —
            # exactly like the agent's _run_as_user (no unsafe blind retry). This
            # aligns SSH hosts with agent hosts: an operator is constrained by
            # their per-user account + sudo, not handed the SSH login user (root).
            result = _run(_as_admin_remote(ssh_user, admin, body.cmd))
            combined = (result.stderr or "") + "\n" + (result.stdout or "")
            if result.returncode not in (0, 126) and _SSH_PRIV_ERR.search(combined):
                if body.become_password:
                    result = _run(_as_admin_remote(ssh_user, admin, body.cmd, elevate=True, password=True),
                                  stdin=body.become_password + "\n")
                else:
                    result = _run(_as_admin_remote(ssh_user, admin, body.cmd, elevate=True))
        else:
            # Tokenless / internal (background reads, e.g. user-list sync, the
            # fleet-health/query probes) run as the SSH login user — the SSH
            # analogue of the agent's tokenless=root path.
            result = _run(body.cmd)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Command timed out")

    return {
        "host": name,
        "cmd": body.cmd,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "code": result.returncode,
    }


# =========================================================
# SSH INTERACTIVE TERMINAL (persistent PTY via invoke_shell - this is
# what the GUI's Terminal panel actually drives now, in place of the
# one-shot exec above, so sudo password prompts, vim, top, and other
# interactive programs all work as they would in a real terminal)
# =========================================================
def _become_user_command(ssh_user: str, target: str) -> str:
    """Shell command that turns the SSH login shell into an interactive
    shell for `target` (the controller admin's username), so the terminal
    runs as that user with their own host sudo rights - matching how
    dispatched commands run. From a root SSH session this is runuser (no
    password); from a non-root session it's that user's sudo. If `target`
    doesn't exist on the host, it falls back to a normal shell with a note
    rather than killing the session.

    The inner setup (run AS the target) gives the shell a valid HOME (the
    user's real home, or /tmp if it has none - many AD/role accounts don't),
    a UTF-8 locale (so readline is 8-bit clean and typed characters don't
    render as replacement boxes), and TERM, then exec's an interactive bash.
    This also avoids `runuser -l`'s noisy "cannot change directory to
    /home/<user>" warning when the home is missing."""
    t = shlex.quote(target)
    inner = (
        f'h=$(getent passwd {t} | cut -d: -f6); [ -n "$h" ] && [ -d "$h" ] || h=/tmp; '
        'cd "$h" 2>/dev/null || cd /tmp; export HOME="$h"; '
        'export TERM="${TERM:-xterm}"; export LANG="${LANG:-C.UTF-8}"; '
        'export LC_ALL="${LC_ALL:-$LANG}"; exec bash -i'
    )
    inner_q = shlex.quote(inner)
    if ssh_user == "root":
        switch = f"exec runuser -u {t} -- /bin/sh -c {inner_q}"
    else:
        switch = f"exec sudo -u {t} /bin/sh -c {inner_q}"
    # {t} is shlex-quoted; never interpolate the raw {target} here — a single quote in the
    # value would break out of this echo and run as the SSH login user (root).
    return (
        f"if id {t} >/dev/null 2>&1; then {switch}; "
        f"else echo '[sysible] user' {t} 'does not exist on this host - opening a "
        f"normal shell instead.'; exec bash -l 2>/dev/null || exec sh; fi"
    )


def _resolve_admin_username(request: Request):
    """The acting operator's Controller username, or None. This is the "run as"
    identity: terminals and remote exec run as this account on the host (with its
    own sudo) instead of the SSH login user, and the audit trail attributes them to
    it. None means "no run-as" — the default account, unattributed.

    Two authenticated sources:

      * X-Sysible-Admin-Token — a Controller console login, resolved against the
        admin token store. Used by standalone Connect / an API-key attach.
      * X-Sysible-User asserted by the SLOP gateway, honored ONLY when the request
        also carries the gateway shared secret (_gateway_secret_ok: constant-time,
        and fails closed when the secret is unset).

    The second one is not optional under SLOP. An SSO operator has NO local
    Controller password — the SLOP sign-in IS the login — so there is no admin token
    to mint, and reading the token alone made this return None for every request
    that came in through the gateway. Every SSO terminal then ran as the Controller's
    default account with no attribution, which is what Connect reported as
    "API-key connect (no run-as)".

    The asserted username is resolved against the administrators table (SLOP
    provisions a row on first sign-in — see /admin/sso-provision), so a run-as can
    only ever be a real Controller administrator and never an arbitrary string off a
    header: the value reaches a host command (_become_user_command / the agent's
    pty_open), and although that path shlex-quotes it, "the header said so" is not a
    basis for choosing whose account a shell runs as.
    """
    token = request.headers.get("X-Sysible-Admin-Token")
    if token:
        from backend.db import resolve_admin_token
        admin = resolve_admin_token(token)
        return admin["username"] if admin else None
    # Lazy import: backend.app imports this module, and _gateway_secret_ok is the
    # single place the shared secret is compared — duplicating that check here
    # would be a second, driftable copy of a security boundary.
    from backend.app import _gateway_secret_ok
    who = (request.headers.get("x-sysible-user") or "").strip()
    if not who or not _gateway_secret_ok(request):
        return None
    # Provision on first sight, and keep the role in lockstep after that — the same
    # thing the console's BFF does on its first page load, on the same terms
    # (/admin/sso-provision's logic, reused). Doing it here matters because an
    # operator who goes straight to Sysible Connect never loads the console page, so
    # their administrator row would not exist and their shells would silently run as
    # the default account: a run-as that depended on which app you opened first.
    #
    # ValueError means either a malformed asserted name (refused before any row is
    # created) or a name already owned by a LOCALLY-managed admin. The second is an
    # identity collision we cannot resolve — SSO manages only the accounts it
    # created, and the console's SSO path refuses the same case — so fall back to no
    # run-as (the default account) rather than borrowing someone else's account.
    from backend.app import ensure_sso_account, sso_role_for
    from backend.db import get_administrator
    try:
        ensure_sso_account(who, sso_role_for(request.headers.get("x-sysible-role") or ""),
                           "gateway(run-as)")
    except ValueError:
        return None
    rec = get_administrator(who)
    return rec["username"] if rec else None


def _reject_auditor(request: Request):
    """Read-only 'auditor' accounts must never run a command or open a shell on
    an SSH host. The agent dispatch path already blocks this in backend/app.py;
    the SSH exec/terminal path resolves identity but never checked the role, so
    a token-bearing auditor could execute here. Enforce it controller-side too
    (defence-in-depth alongside the BFF's require_operator gate).

    Covers both identity sources. An SSO auditor arrives with a gateway-asserted
    role and no admin token, so checking the token alone would have let them
    straight through this gate once the gateway path started resolving an identity
    at all. Both the asserted role AND the provisioned row are checked, and either
    one saying 'auditor' refuses."""
    token = request.headers.get("X-Sysible-Admin-Token")
    if token:
        from backend.db import resolve_admin_token
        admin = resolve_admin_token(token)
        if admin and admin.get("role") == "auditor":
            raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
        return
    from backend.app import _gateway_secret_ok
    if not _gateway_secret_ok(request):
        return                       # no trusted identity to judge
    if (request.headers.get("x-sysible-role") or "").strip().lower() == "auditor":
        raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
    who = (request.headers.get("x-sysible-user") or "").strip()
    if who:
        from backend.db import get_administrator
        rec = get_administrator(who)
        if rec and (rec.get("role") or "") == "auditor":
            raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")


# =========================================================
# AGENT-HOSTED PTY BRIDGE (terminals with NO inbound SSH)
#
# The agent only ever connects OUTBOUND to the controller, so on a fleet where
# the controller can't reach the host (NAT / firewall / non-routable IP) an SSH
# terminal — which needs controller→host connectivity — can't work at all.
# Instead the agent, already running on the host, opens the shell LOCALLY on a
# PTY and streams it to the controller over its existing outbound channel:
#   - the agent POSTs shell output up to  /agents/{id}/pty/{sid}/output
#   - the agent long-polls input/resize/close from /agents/{id}/pty/{sid}/io
# The controller buffers both directions here so the browser terminal endpoints
# (read/write/resize/close) drive it exactly like an SSH session.
# =========================================================
_PTY_LOCK = threading.Lock()
_PTY = {}   # session_id -> {host_id, out[], inq[], cols, rows, closed, ended, last}

# Cap the per-session output buffer. The agent streams shell output faster than
# a browser drains it (or a compromised agent floods it deliberately), and the
# buffer would otherwise grow without bound in controller RAM. Keep the most
# recent bytes (terminal scrollback semantics) and drop the oldest once over the
# cap, so a flood can't OOM the controller. Env-tunable.
try:
    _PTY_OUT_MAX = int(os.getenv("SYSIBLE_MAX_PTY_BUFFER_BYTES", str(4 * 1024 * 1024)))
except ValueError:
    _PTY_OUT_MAX = 4 * 1024 * 1024


def pty_create(host_id, cols=80, rows=24, owner=None):
    sid = uuid.uuid4().hex
    with _PTY_LOCK:
        # task_id/seen exist to explain a session that opens and then draws
        # NOTHING — the failure an operator sees as a blank pane with a cursor.
        # The open only queues work for the agent, so silence afterwards can mean
        # the agent never collected the task, or collected it and never streamed.
        # Those have completely different fixes, and without recording which task
        # this session is waiting on there is no way to tell them apart.
        _PTY[sid] = {"host_id": host_id, "out": [], "inq": [], "cols": cols, "rows": rows,
                     "closed": False, "ended": False, "last": time.time(), "owner": owner,
                     "task_id": None, "seen": False, "opened": time.time()}
    return sid


def pty_note_task(session_id, task_id):
    """Record the pty_open task this session is waiting on."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if s is not None:
            s["task_id"] = task_id


# Grace before a silent session is reported as stalled. An agent polls on its own
# cadence, so a second or two of quiet at the start is normal, not a fault.
_PTY_STALL_AFTER_S = float(os.getenv("SYSIBLE_TERMINAL_STALL_AFTER_S", "6"))


def pty_wait_reason(session_id):
    """Why a PTY session has drawn nothing yet, or None when there is nothing to
    explain (output has flowed, the session is young, or it isn't a PTY session).

    Returned to the client so a stalled terminal says what it is waiting for
    instead of showing an empty screen. Every branch names something the operator
    can act on."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if s is None or s["seen"] or s["closed"] or s["ended"]:
            return None
        if time.time() - s["opened"] < _PTY_STALL_AFTER_S:
            return None
        host_id, task_id = s["host_id"], s["task_id"]

    from backend.db import get_task_status, list_agents
    rec = next((a for a in list_agents() if a.get("host_id") == host_id), None)
    seen_ago = int(time.time() - ((rec or {}).get("last_seen") or 0))
    if rec is None:
        return (f"the controller has no agent record for this host ({host_id}), so "
                "there is nothing to open a shell on.")
    if seen_ago > 120:
        return (f"this host's agent last checked in {seen_ago}s ago, so it has not "
                "picked up the request. Check the agent is running: "
                "systemctl status sysible-agent")

    status = get_task_status(task_id) if task_id is not None else None
    if status == "pending":
        return ("waiting for this host's agent to collect the terminal request "
                "(it checks in periodically) — nothing is wrong yet.")
    if status in ("dispatched", "done"):
        return ("this host's agent collected the terminal request but has not sent "
                "any output. That usually means its build predates agent-hosted "
                "terminals, or it could not open a shell. Check the agent log: "
                "journalctl -u sysible-agent -n 50")
    if status == "timed_out":
        return ("the terminal request timed out before this host's agent collected it.")
    return ("the terminal request is no longer queued and no output arrived — "
            "check the agent log: journalctl -u sysible-agent -n 50")


def _terminal_owner(session_id):
    """The admin username that opened this terminal session (PTY or SSH), or
    None for a legacy/unowned session."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if s is not None:
            return s.get("owner")
    with _TERMINAL_SESSIONS_LOCK:
        s = _TERMINAL_SESSIONS.get(session_id)
        return s.get("owner") if s else None


def _check_terminal_owner(session_id, request):
    """Bind a live terminal to the operator who opened it. session_ids never
    leave the BFF process today (uuid4, server-side), so this is defence-in-depth
    against a future path that routes terminal I/O with a user token or a leaked
    id: if a token is presented it MUST match the session's owner and must not be
    an auditor. A tokenless call (the current BFF pump, gated by the controller
    API key) is allowed — the API key is the trust boundary there."""
    owner = _terminal_owner(session_id)
    if owner is None:
        return
    token = request.headers.get("X-Sysible-Admin-Token")
    if not token:
        return
    from backend.db import resolve_admin_token
    admin = resolve_admin_token(token)
    if not admin or admin.get("role") == "auditor" or admin.get("username") != owner:
        raise HTTPException(status_code=403,
                            detail="This terminal session belongs to another operator.")


def pty_is_session(session_id):
    with _PTY_LOCK:
        return session_id in _PTY


# ---------------------------------------------------------------------------
# LIVE TASK OUTPUT. What a command has printed so far, while it still runs.
#
# Beside the PTY buffers because it is the same kind of thing: ephemeral state
# streamed outbound by the agent, meaningful for seconds, and replaced by an
# authoritative record (there, the session ending; here, the task result) that
# IS stored. Losing all of it on a restart costs a tail nobody can act on any
# more, which is why none of it goes near the database.
# ---------------------------------------------------------------------------
_PROGRESS_LOCK = threading.Lock()
_PROGRESS = {}       # task_id -> {host_id, stdout, stderr, ts}
# Bounded two ways, because both are reachable: a fleet-wide install puts one
# entry per host in here at once, and nothing deletes an entry whose agent died
# mid-command without ever reporting a result.
_PROGRESS_MAX_TASKS = int(os.getenv("SYSIBLE_MAX_PROGRESS_TASKS", "500"))
_PROGRESS_TTL = float(os.getenv("SYSIBLE_PROGRESS_TTL", "3600"))


def task_progress_push(task_id, host_id, stdout, stderr):
    """Replace this task's tail. REPLACE, not append: the agent sends the last
    N characters of each stream every couple of seconds, so the newest report
    is the whole truth and a re-run under sudo overwrites its own probe."""
    now = time.time()
    with _PROGRESS_LOCK:
        _PROGRESS[int(task_id)] = {"host_id": host_id, "stdout": stdout or "",
                                   "stderr": stderr or "", "ts": now}
        if len(_PROGRESS) > _PROGRESS_MAX_TASKS:
            for tid, v in sorted(_PROGRESS.items(), key=lambda kv: kv[1]["ts"]):
                if len(_PROGRESS) <= _PROGRESS_MAX_TASKS:
                    break
                _PROGRESS.pop(tid, None)


def task_progress_read(task_id, host_id=None):
    """The tail, or None when there is none for this task.

    A STALE ENTRY IS NO ENTRY. An agent that was killed mid-command never sends
    a result, so its last tail would otherwise sit here reading as live for as
    long as the controller runs -- a console showing an install still going an
    hour after the machine rebooted.
    """
    with _PROGRESS_LOCK:
        got = _PROGRESS.get(int(task_id))
        if not got:
            return None
        if host_id is not None and got["host_id"] != host_id:
            return None
        if time.time() - got["ts"] > _PROGRESS_TTL:
            _PROGRESS.pop(int(task_id), None)
            return None
        return dict(got)


def task_progress_done(task_id):
    """Drop a finished task's tail -- the result supersedes it."""
    with _PROGRESS_LOCK:
        _PROGRESS.pop(int(task_id), None)


def pty_push_output(session_id, host_id, data, ended=False):
    """Agent -> controller: append shell output. Returns True if the browser has
    closed the session, which tells the agent to stop and kill the shell."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if not s or s["host_id"] != host_id:
            return True
        s["last"] = time.time()
        if data:
            s["seen"] = True
            s["out"].append(data)
            # Bound the buffer: if it has outgrown the cap (browser not draining,
            # or a flood), coalesce and keep only the most recent bytes.
            total = sum(len(c) for c in s["out"])
            if total > _PTY_OUT_MAX:
                s["out"] = ["".join(s["out"])[-_PTY_OUT_MAX:]]
        if ended:
            s["ended"] = True
        return s["closed"]


def pty_read_output(session_id):
    """Browser read: drain buffered output; closed once the shell ended or the
    session was closed. Returns None if this isn't a PTY session."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if not s:
            return None
        s["last"] = time.time()
        data = "".join(s["out"])
        s["out"] = []
        return {"data": data, "closed": s["closed"] or s["ended"]}


def pty_queue_input(session_id, msg):
    """Browser -> controller: queue a keystroke/resize/close for the agent."""
    with _PTY_LOCK:
        s = _PTY.get(session_id)
        if not s:
            return False
        s["last"] = time.time()
        if msg.get("t") == "close":
            s["closed"] = True
        else:
            s["inq"].append(msg)
        return True


def pty_take_input(session_id, host_id, wait=25.0):
    """Agent long-poll: return queued input/resize msgs (and the closed flag),
    waiting briefly for something to arrive so typing stays responsive."""
    import time as _t
    deadline = _t.time() + wait
    while True:
        with _PTY_LOCK:
            s = _PTY.get(session_id)
            if not s or s["host_id"] != host_id:
                return [], True
            if s["inq"] or s["closed"]:
                msgs = s["inq"]
                s["inq"] = []
                return msgs, s["closed"]
        if _t.time() >= deadline:
            return [], False
        _t.sleep(0.08)


def _reap_pty_sessions():
    now = time.time()
    with _PTY_LOCK:
        for sid in list(_PTY):
            s = _PTY[sid]
            if s["ended"] or (now - s["last"]) > TERMINAL_IDLE_TIMEOUT_S:
                s["closed"] = True   # signal the agent to stop
                # Drop the session (and its buffered output). Fast path: a cleanly
                # ended session goes 30s after it ended. Staleness path: a session
                # whose agent went offline BEFORE POSTing ended=True (it never
                # does) previously leaked forever — `closed` got set but the entry
                # was never popped. Now anything idle past the timeout + grace is
                # reaped regardless of `ended`, so a dead session can't accumulate.
                if (s["ended"] and (now - s["last"]) > 30) or (now - s["last"]) > TERMINAL_IDLE_TIMEOUT_S + 30:
                    _PTY.pop(sid, None)


# =========================================================
# EPHEMERAL, PER-SESSION SSH ACCESS (agent-provisioned terminals)
#
# For an AGENT host we don't rely on a standing controller key in the host's
# authorized_keys. Instead, each terminal open asks the agent (already root,
# already authenticated over its task channel) to install a throwaway key just
# for this session, we connect with it, and we ask the agent to revoke it when
# the session closes. This makes the terminal work as long as the agent is
# online — no dependency on a persistent SSH enrollment — and leaves no standing
# root credential on the host. A crash-safe backstop: each key line carries an
# expiry in its comment, and every grant prunes ephemeral lines whose expiry has
# passed, so a controller that dies mid-session can't leave a usable key behind.
# =========================================================
_EPHEMERAL_LINE_TTL = 6 * 3600     # seconds before an unrevoked key line is pruned
_EPHEMERAL_GRANT_TIMEOUT = 15.0    # seconds to wait for the agent to install the key


def _resolve_agent_target(name: str):
    """If `name` is an enrolled agent host (matched by host_id, else hostname),
    return (host_id, ip, hostname); else None. Agent hosts get just-in-time
    terminal access through the agent rather than a standing SSH key."""
    try:
        from backend.db import list_agents
        agents = list_agents()
    except Exception:
        return None
    by_name = None
    for a in agents:
        if a.get("host_id") == name and a.get("ip"):
            return a.get("host_id"), a.get("ip"), a.get("hostname")
        if by_name is None and a.get("hostname") == name and a.get("ip"):
            by_name = (a.get("host_id"), a.get("ip"), a.get("hostname"))
    return by_name


def _generate_ephemeral_keypair():
    """Throwaway ed25519 keypair (the controller's own key type, which hosts
    already accept). Returns (paramiko_pkey, pub_body) where pub_body is
    'ssh-ed25519 AAAA…' with no comment. The private key is written to a 0700
    temp dir only long enough for paramiko to load it, then removed — it never
    persists and lives only in the session's memory afterwards."""
    import paramiko
    import tempfile
    import shutil
    d = tempfile.mkdtemp(prefix="sysible-eph-")
    try:
        os.chmod(d, 0o700)
        kp = os.path.join(d, "k")
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-f", kp],
                       check=True, timeout=30, capture_output=True)
        pkey = paramiko.Ed25519Key.from_private_key_file(kp)
        with open(kp + ".pub") as f:
            parts = f.read().split()
        return pkey, parts[0] + " " + parts[1]
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ephemeral_grant_command(user: str, pub_line: str) -> str:
    """Root sh one-liner that installs this session's key into <user>'s
    authorized_keys — so the controller logs in AS that operator (not root), and
    a host with root SSH disabled is never in the way. The agent runs as root, so
    it can write into any user's ~/.ssh; it fixes ownership, perms, and (on
    SELinux hosts) the file context so sshd's StrictModes accepts the file.

    Prunes expired sysible-ephemeral entries first (comment ends -<expiry-epoch>),
    so a controller that died mid-session leaves nothing usable. Reports
    SYSIBLE_GRANT_NOUSER if the account doesn't exist on the host, or
    SYSIBLE_GRANT_OK once the key is verified present."""
    parts = pub_line.split()
    b64 = parts[2] if len(parts) > 2 else pub_line
    qu = shlex.quote(user)
    q = shlex.quote(pub_line)
    qb = shlex.quote(b64)
    awk = ("awk -v now=\"$now\" '/sysible-ephemeral-/"
           "{n=split($NF,a,\"-\");e=a[n];if(e ~ /^[0-9]+$/ && e+0<now)next}{print}'")
    return "\n".join([
        f'U={qu}',
        'h=$(getent passwd "$U" | cut -d: -f6)',
        '[ -n "$h" ] || { echo SYSIBLE_GRANT_NOUSER; exit 0; }',
        'D="$h/.ssh"; K="$D/authorized_keys"',
        'mkdir -p "$D"; touch "$K"',
        'now=$(date +%s)',
        'tmp=$(mktemp "$D/.ak.XXXXXX") || exit 1',
        f'{awk} "$K" > "$tmp"',
        'mv "$tmp" "$K"',
        f'printf "%s\\n" {q} >> "$K"',
        # Own it by the user (the agent is root, so fresh files are root-owned;
        # sshd StrictModes would then reject them) and restore the SELinux label.
        'g=$(id -gn "$U" 2>/dev/null || echo "$U")',
        'chown "$U":"$g" "$D" "$K" 2>/dev/null || chown "$U" "$D" "$K" 2>/dev/null || true',
        'chmod 700 "$D"; chmod 600 "$K"',
        'command -v restorecon >/dev/null 2>&1 && restorecon -R "$D" 2>/dev/null || true',
        # Confirm the key actually landed, so SYSIBLE_GRANT_OK is proof it's there.
        f'grep -qF {qb} "$K" && echo SYSIBLE_GRANT_OK || echo SYSIBLE_GRANT_FAIL',
    ])


def _ephemeral_revoke_command(user: str, tag: str) -> str:
    """Root sh one-liner: delete this session's key line from <user>'s
    authorized_keys (tag is hex-only, safe in a sed address)."""
    qu = shlex.quote(user)
    return ("\n".join([
        f'U={qu}',
        'h=$(getent passwd "$U" | cut -d: -f6)',
        f'[ -n "$h" ] && K="$h/.ssh/authorized_keys" && [ -f "$K" ] && sed -i "/{tag}/d" "$K"',
        'echo SYSIBLE_REVOKE_OK',
    ]))


def _run_agent_task_sync(host_id, command, kind, timeout):
    """Queue a root command on the agent and block (bounded) until it reports
    back. Returns {"status", "stdout", "stderr"}; status is 'done' on success,
    'timeout' if the agent didn't answer in time (offline / slow poll)."""
    from backend.db import queue_task, get_task_result
    tid = queue_task(host_id, command, kind=kind)   # run_as=None -> runs as the root agent
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = get_task_result(tid)
        if r and r.get("status") in ("done", "timed_out"):
            stdout = stderr = ""
            raw = r.get("result")
            if raw:
                try:
                    d = json.loads(raw)
                    if isinstance(d, dict):
                        stdout = d.get("stdout") or ""
                        stderr = d.get("stderr") or ""
                    else:
                        stdout = str(raw)
                except (ValueError, TypeError):
                    stdout = raw
            return {"status": r["status"], "stdout": stdout, "stderr": stderr}
        time.sleep(0.25)
    return {"status": "timeout", "stdout": "", "stderr": ""}


def _queue_ephemeral_revoke(revoke):
    """Best-effort: queue the revoke of a session's ephemeral key. If the agent
    is offline the task waits; the key's embedded expiry is the backstop."""
    if not revoke:
        return
    try:
        from backend.db import queue_task
        queue_task(revoke["host_id"],
                   _ephemeral_revoke_command(revoke.get("user", "root"), revoke["tag"]),
                   kind="ssh_revoke")
    except Exception:
        pass


@router.post("/hosts/{name}/terminal/open")
def open_terminal(name: str, request: Request):
    # An interactive shell is never a read-only action — auditors are blocked
    # controller-side (the BFF websocket also rejects them), defence-in-depth.
    _reject_auditor(request)
    # Each open mints a brand-new, independent session so a host can have
    # several shells at once; reap sessions abandoned by a dead GUI first.
    _reap_idle_sessions()

    # AGENT host → the agent hosts the shell locally and streams it over its own
    # outbound channel (no inbound SSH to the host at all). Create the bridge
    # session, ask the agent to attach, and return immediately — output starts
    # flowing as soon as the agent's next poll picks up the pty_open task.
    _agent_tgt = _resolve_agent_target(name)
    if _agent_tgt:
        host_id = _agent_tgt[0]
        # Reject the open if the agent isn't currently polling. Otherwise the
        # pty_open task queues, the offline agent never picks it up, and the
        # browser shows "Connected." then a dead cursor for minutes until the idle
        # reaper closes it — with no error. Fail fast with a clear reason instead.
        from backend.db import list_agents as _list_agents
        _rec = next((a for a in _list_agents() if a.get("host_id") == host_id), None)
        _ls = (_rec or {}).get("last_seen") or 0
        if time.time() - _ls > float(os.getenv("SYSIBLE_TERMINAL_ONLINE_WINDOW", "30")):
            raise HTTPException(
                status_code=503,
                detail="This host's agent isn't checking in right now, so an interactive "
                       "terminal can't attach. Try again once it's back online.")
        from backend.db import queue_task
        # Run the shell as the operator (their token identifies them), not root;
        # the agent falls back to a root shell only if that user doesn't exist.
        who = _resolve_admin_username(request) or ""
        session_id = pty_create(host_id, owner=(who or None))
        _tid = queue_task(host_id, json.dumps({"session_id": session_id, "user": who,
                                               "cols": 80, "rows": 24}), kind="pty_open")
        pty_note_task(session_id, _tid)
        return {"host": name, "session_id": session_id, "opened": True, "via": "agent"}

    # Non-agent (pure SSH / Connect) host: the standing controller-key SSH path.
    try:
        import paramiko
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="paramiko is not installed - interactive terminal is unavailable"
        )
    hosts = load_hosts()
    if name not in hosts:
        raise HTTPException(status_code=404, detail="host not found")
    host = hosts[name]
    ip = host["ip"]
    ssh_user = host.get("user", "root")
    connect_kwargs = {"key_filename": host.get("key_path") or str(CONTROLLER_KEY_PATH)}

    # Run the terminal as the controller admin (their token identifies them), so
    # it behaves like dispatched commands: as <admin> on the host with that
    # user's own sudo. Falls back to the SSH login shell when no admin identity
    # is presented or the admin is already the SSH user.
    admin_user = _resolve_admin_username(request)
    become = None
    if admin_user and admin_user != ssh_user:
        become = _become_user_command(ssh_user, admin_user)

    client = _new_ssh_client()
    session_id = uuid.uuid4().hex
    try:
        _ssh_connect(client, ip, proxy=_host_proxy({**host, "name": name}),
                     username=ssh_user, timeout=10, **connect_kwargs)
        # Keepalive on the interactive session: an idle PTY whose TCP is silently
        # dropped (NAT timeout, network blip) would otherwise linger until the 180s
        # idle reaper. Server-alive probes surface a dead peer within ~30s.
        try:
            _tr = client.get_transport()
            if _tr is not None:
                _tr.set_keepalive(30)
        except Exception:
            pass
        if become:
            channel = client.get_transport().open_session()
            channel.get_pty(term="xterm", width=120, height=32)
            channel.exec_command(become)
        else:
            channel = client.invoke_shell(term="xterm", width=120, height=32)
        channel.settimeout(0.0)  # non-blocking - /terminal/read polls instead of blocking
    except paramiko.BadHostKeyException as e:
        client.close()
        raise HTTPException(
            status_code=409,
            detail=(f"Host key for {ip} does not match the key pinned on first "
                    f"contact - possible man-in-the-middle, or the host was rebuilt. "
                    f"If you trust the change, remove its entry from {KNOWN_HOSTS_PATH} "
                    f"and reconnect. ({e})"))
    except paramiko.AuthenticationException:
        client.close()
        # 400, not 401 -- see the note in enroll_ssh. The host refused the key;
        # the operator's console session is fine, and telling the browser 401
        # ends it.
        raise HTTPException(status_code=400, detail="SSH authentication failed")
    except OSError as e:
        client.close()
        raise HTTPException(status_code=400, detail=f"Could not reach host: {e}")
    except paramiko.SSHException as e:
        client.close()
        raise HTTPException(status_code=400, detail=f"SSH error: {e}")

    with _TERMINAL_SESSIONS_LOCK:
        _TERMINAL_SESSIONS[session_id] = {
            "client": client,
            "channel": channel,
            "lock": threading.Lock(),
            "name": name,
            "last_activity": time.time(),
            "owner": admin_user,
        }

    return {"host": name, "session_id": session_id, "opened": True}


@router.post("/terminal/{session_id}/write")
def write_terminal(session_id: str, body: TerminalWriteRequest, request: Request):
    _check_terminal_owner(session_id, request)
    if pty_is_session(session_id):
        pty_queue_input(session_id, {"t": "i", "d": body.data})
        return {"session_id": session_id, "written": len(body.data)}
    session = _get_terminal_session(session_id)

    if session is None:
        raise HTTPException(
            status_code=404,
            detail="no open terminal session - call /terminal/open first"
        )

    _touch_session(session)
    with session["lock"]:
        try:
            session["channel"].send(body.data)
        except OSError as e:
            raise HTTPException(status_code=400, detail=f"Could not write to terminal: {e}")

    return {"session_id": session_id, "written": len(body.data)}


@router.get("/terminal/{session_id}/read")
def read_terminal(session_id: str, request: Request):
    _check_terminal_owner(session_id, request)
    if pty_is_session(session_id):
        # Agent-hosted PTY: drain the controller-side output buffer, with a short
        # long-poll so an idle shell doesn't spin the browser's read loop.
        import time as _t
        deadline = _t.time() + TERMINAL_LONG_POLL_S
        while True:
            r = pty_read_output(session_id)
            if r is None:
                return {"session_id": session_id, "data": "", "closed": True}
            if r["data"] or r["closed"] or _t.time() >= deadline:
                out = {"session_id": session_id, "data": r["data"], "closed": r["closed"]}
                if not r["data"] and not r["closed"]:
                    # Nothing has been drawn. Say what the session is waiting for,
                    # so a stalled terminal is a diagnosis instead of a blank pane.
                    why = pty_wait_reason(session_id)
                    if why:
                        out["waiting"] = why
                return out
            _t.sleep(0.08)

    session = _get_terminal_session(session_id)

    if session is None:
        raise HTTPException(
            status_code=404,
            detail="no open terminal session - call /terminal/open first"
        )

    _touch_session(session)
    channel = session["channel"]
    chunks = []

    # Wait for output to arrive WITHOUT holding the session lock.
    #
    # This wait must stay outside `session["lock"]`. The lock serializes
    # real channel I/O (the recv drain below and /terminal/write's
    # send()), but select() only watches for readability - it consumes
    # nothing - so it doesn't need the lock. Holding the lock across
    # this blocking wait was the bug behind "the SSH terminal blinks but
    # won't accept typing": the GUI runs a continuous, back-to-back read
    # loop, so this long-poll kept the lock held almost permanently,
    # leaving /terminal/write unable to acquire it to send a keystroke.
    # And because an idle shell emits no output, every wait ran the full
    # TERMINAL_LONG_POLL_S before releasing - while a keystroke can't
    # echo until it's been sent, and couldn't be sent until the read
    # released the lock, so the two sides starved each other.
    #
    # channel.recv_ready()/recv_stderr_ready() are non-mutating
    # readiness checks (safe unlocked), and channel.fileno() is
    # paramiko's internal event pipe made for exactly this kind of
    # select() wait, not a real socket.
    try:
        if not channel.recv_ready() and not channel.recv_stderr_ready():
            select.select([channel], [], [], TERMINAL_LONG_POLL_S)
    except OSError:
        pass

    with session["lock"]:
        try:
            while channel.recv_ready():
                chunks.append(channel.recv(TERMINAL_READ_CHUNK).decode(errors="replace"))
            while channel.recv_stderr_ready():
                chunks.append(channel.recv_stderr(TERMINAL_READ_CHUNK).decode(errors="replace"))
        except OSError:
            pass

    # Same transport-aliveness gap as /terminal/open's reuse check:
    # channel.closed alone misses a transport that died mid-session
    # (host rebooted, network dropped) without this side ever calling
    # .close() - that left the read loop above silently long-polling
    # forever with nothing to show for it instead of ever reporting
    # "closed" so the UI can surface "[remote session ended...]".
    transport = session["client"].get_transport()
    closed = (
        channel.closed
        or channel.exit_status_ready()
        or transport is None
        or not transport.is_active()
    )

    return {"session_id": session_id, "data": "".join(chunks), "closed": closed}


@router.post("/terminal/{session_id}/close")
def close_terminal(session_id: str, request: Request):
    _check_terminal_owner(session_id, request)
    if pty_is_session(session_id):
        pty_queue_input(session_id, {"t": "close"})   # agent kills the shell on its next poll
        return {"session_id": session_id, "closed": True}

    with _TERMINAL_SESSIONS_LOCK:
        session = _TERMINAL_SESSIONS.pop(session_id, None)

    if session is not None:
        _close_session(session)

    return {"session_id": session_id, "closed": True}


@router.post("/terminal/{session_id}/resize")
def resize_terminal(session_id: str, body: TerminalResizeRequest, request: Request):
    _check_terminal_owner(session_id, request)
    cols = max(8, min(500, body.cols))
    rows = max(4, min(300, body.rows))
    if pty_is_session(session_id):
        pty_queue_input(session_id, {"t": "r", "cols": cols, "rows": rows})
        return {"session_id": session_id, "cols": cols, "rows": rows}

    session = _get_terminal_session(session_id)

    if session is None:
        raise HTTPException(
            status_code=404,
            detail="no open terminal session - call /terminal/open first"
        )

    _touch_session(session)
    with session["lock"]:
        try:
            session["channel"].resize_pty(width=cols, height=rows)
        except OSError as e:
            raise HTTPException(status_code=400, detail=f"Could not resize terminal: {e}")

    return {"session_id": session_id, "cols": cols, "rows": rows}


# =========================================================
# FILE TRANSFER (SFTP - key-based, same controller key as exec/terminal
# above). Each call opens its own short-lived SSH+SFTP connection and
# closes it when done, rather than keeping one open like the terminal
# sessions do - uploads/downloads are one-shot, not an ongoing
# interactive session, so there's nothing to keep alive between calls.
# =========================================================
def _connect_sftp(name: str):
    """Open a fresh SSH connection + SFTP client for an enrolled SSH
    host, using the same stored controller key as exec_remote()/
    open_terminal() above - never password auth. Caller is responsible
    for closing both the returned sftp client and ssh client."""
    hosts = load_hosts()

    if name not in hosts:
        raise HTTPException(status_code=404, detail="host not found")

    try:
        import paramiko
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="paramiko is not installed - file transfer is unavailable"
        )

    host = hosts[name]
    key_path = host.get("key_path") or str(CONTROLLER_KEY_PATH)

    client = _new_ssh_client()

    try:
        _ssh_connect(
            client, host["ip"], proxy=_host_proxy({**host, "name": name}),
            username=host.get("user", "root"),
            key_filename=key_path,
            timeout=10,
        )
        sftp = client.open_sftp()
    except paramiko.BadHostKeyException as e:
        client.close()
        raise HTTPException(
            status_code=409,
            detail=(f"Host key for {host['ip']} does not match the key pinned on first "
                    f"contact - possible man-in-the-middle, or the host was rebuilt. "
                    f"If you trust the change, remove its entry from {KNOWN_HOSTS_PATH} "
                    f"and retry. ({e})"))
    except paramiko.AuthenticationException:
        client.close()
        # 400, not 401 -- see the note in enroll_ssh. The host refused the key;
        # the operator's console session is fine, and telling the browser 401
        # ends it.
        raise HTTPException(status_code=400, detail="SSH authentication failed")
    except OSError as e:
        client.close()
        raise HTTPException(status_code=400, detail=f"Could not reach host: {e}")
    except paramiko.SSHException as e:
        client.close()
        raise HTTPException(status_code=400, detail=f"SSH error: {e}")

    return client, sftp


def _resolve_remote_upload_path(sftp, remote_path: str, filename: str) -> str:
    """If `remote_path` is an existing remote directory, upload into it
    under the original filename rather than failing/overwriting the
    directory itself - mirrors how every desktop SFTP client treats
    "drop a file onto a folder"."""
    remote_path = (remote_path or "").strip() or "."

    try:
        st = sftp.stat(remote_path)
    except (FileNotFoundError, OSError):
        return remote_path

    if stat_module.S_ISDIR(st.st_mode):
        # Basename the client-supplied filename so a crafted "../" can't place the
        # file outside the chosen directory on the remote host.
        safe = posixpath.basename((filename or "").strip()) or "uploaded_file"
        return posixpath.join(remote_path.rstrip("/") or "/", safe)

    return remote_path


def require_remote_file_access(request: Request):
    """Authorize file transfer over the /remote API. Default: a superuser admin token
    (the standing rule). F1 opt-in: when the operator sets SYSIBLE_REMOTE_FILE_API=1 on
    the controller, the machine API key alone is accepted (the /remote router already
    verified X-API-Key) — so a trusted machine peer like Sysible Connect can transfer
    files with its scoped key instead of a human superuser token. Off by default → no
    behaviour change."""
    tok = request.headers.get("X-Sysible-Admin-Token")
    if tok:
        require_superuser(x_admin_token=tok)   # raises unless a valid superuser
        return
    if os.getenv("SYSIBLE_REMOTE_FILE_API", "").lower() in ("1", "true", "yes"):
        return
    raise HTTPException(
        status_code=403,
        detail="File transfer requires a superuser session, or the machine-key file API "
               "to be enabled on the controller (set SYSIBLE_REMOTE_FILE_API=1).")


@router.post("/hosts/{name}/files/upload", dependencies=[Depends(require_remote_file_access)])
async def upload_file(
    name: str,
    request: Request,
    remote_path: str = Form(...),
    file: UploadFile = File(...),
):
    """Upload one local file to an SSH-enrolled host over SFTP.
    `remote_path` may be a full destination path, or an existing
    remote directory (the original filename is appended in that
    case)."""
    client, sftp = _connect_sftp(name)

    try:
        data = await file.read()
        full_path = _resolve_remote_upload_path(
            sftp, remote_path, file.filename or "uploaded_file"
        )
        sftp.putfo(io.BytesIO(data), full_path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Upload failed: {e}")
    finally:
        sftp.close()
        client.close()

    # Attribute the transfer in the activity feed (identity from the token) — an
    # SFTP write as the SSH login user is a privileged, superuser-only action.
    admin = _resolve_admin_username(request)
    if admin:
        from backend.db import log_activity
        log_activity(admin, name, f"Uploaded file to {full_path} (SFTP)")

    return {"host": name, "uploaded": True, "remote_path": full_path, "size": len(data)}


@router.get("/hosts/{name}/files/download", dependencies=[Depends(require_remote_file_access)])
def download_file(name: str, path: str, request: Request):
    """Download one file from an SSH-enrolled host over SFTP. Returns
    the raw bytes with a Content-Disposition header, same convention
    as the agent-bundle and portal-file-pool downloads in backend/app.py."""
    client, sftp = _connect_sftp(name)

    try:
        try:
            st = sftp.stat(path)
        except (FileNotFoundError, OSError):
            raise HTTPException(status_code=404, detail="Remote file not found")

        if stat_module.S_ISDIR(st.st_mode):
            raise HTTPException(status_code=400, detail="That remote path is a directory, not a file")
        # Require a REGULAR file — a device/pipe/proc pseudo-file (e.g. /dev/zero,
        # /proc/kcore) reports size 0 but streams unbounded, hanging the read.
        if not stat_module.S_ISREG(st.st_mode):
            raise HTTPException(status_code=400, detail="That remote path is not a regular file")
        # Bound the in-memory read so a huge remote file can't exhaust controller RAM
        # (getfo buffers the whole file, then getvalue() copies it again).
        _max = _SFTP_DOWNLOAD_MAX_BYTES
        if getattr(st, "st_size", 0) and st.st_size > _max:
            raise HTTPException(status_code=413,
                                detail=f"Remote file is {st.st_size} bytes, over the "
                                       f"{_max}-byte download limit.")

        buf = io.BytesIO()
        sftp.getfo(path, buf)
        data = buf.getvalue()
        if len(data) > _max:   # mis-declared size — cut it off
            raise HTTPException(status_code=413,
                                detail=f"Remote file exceeds the {_max}-byte download limit.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Download failed: {e}")
    finally:
        sftp.close()
        client.close()

    # Attribute the read in the activity feed (superuser-only SFTP as root).
    admin = _resolve_admin_username(request)
    if admin:
        from backend.db import log_activity
        log_activity(admin, name, f"Downloaded file {path} (SFTP)")

    filename = posixpath.basename(path.rstrip("/")) or "download"

    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
