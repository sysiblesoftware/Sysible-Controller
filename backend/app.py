from typing import Optional

from fastapi import Body, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
import hmac
import json
import os
import re
import secrets
import threading
import time

from backend.agent_bundle import mint_agent_bundle, detect_local_ips, resolve_controller_addresses, bundle_addresses, required_cert_addresses
from backend import self_address
from backend.auth import require_api_key, require_superuser, require_activity_viewer, acting_admin_name
from backend.db import (
    create_enroll_token,
    create_reissue_token,
    enroll_token_authorizes_rebind,
    validate_enroll_token,
    resolve_enroll_token_host,
    consume_enroll_token,
    enroll_token_environment,
    create_or_update_agent,
    update_agent_heartbeat,
    upsert_host_health,
    get_all_host_health,
    insert_metric_sample,
    get_metric_series,
    compact_metric_samples,
    METRIC_FIELDS,
    metrics_window_seconds,
    metrics_fine_seconds,
    metrics_bucket_seconds,
    list_agents,
    delete_agent,
    agent_secret_matches,
    revoke_agent,
    is_agent_revoked,
    agent_exists,
    mark_config_poll,
    get_config_poll_times,
    queue_task,
    fetch_pending_tasks,
    submit_task_result,
    reclaim_stale_tasks,
    get_task_kind,
    get_task_host,
    list_results,
    list_environments,
    create_environment,
    delete_environment,
    set_agent_environment,
    list_environment_sudo_defaults,
    set_environment_sudo_default,
    get_controller_config,
    set_controller_config,
    get_license_config,
    set_license_config,
    get_portal_config,
    set_portal_port,
    get_portal_credentials,
    set_portal_credentials,
    delete_portal_credentials,
    get_portal_login_history,
    get_last_portal_login,
    list_portal_sessions,
    delete_portal_session,
    delete_all_portal_sessions,
    log_portal_event,
    list_administrators,
    count_administrators,
    get_administrator,
    add_administrator,
    remove_administrator,
    set_administrator_sudo_connect,
    set_administrator_role,
    adopt_administrator_for_sso,
    count_administrators_by_role,
    update_administrator_password,
    update_administrator_username,
    record_administrator_login,
    log_admin_audit,
    get_admin_audit_log,
    get_environmental_policy,
    set_environmental_policy,
    get_admin_password_policy,
    set_admin_password_policy,
    create_admin_token,
    resolve_admin_token,
    delete_admin_token,
    delete_admin_tokens_for_user,
    log_activity,
    get_activity_log,
    get_agent_hostname,
    set_agent_sudo_password_required,
)
from backend import portal_auth, portal_files, portal_manager, tls_manager
from backend.policy import validate_password_against_policy
from backend.models.agent_models import (
    ActivityLogRequest,
    EnrollRequest,
    HeartbeatRequest,
    PtyOutputRequest,
    SelfDisenrollRequest,
    TaskCreateRequest,
    TaskProgressRequest,
    TaskResultRequest,
)
from backend.models.environment_models import (
    CreateEnvironmentRequest,
    SetEnvironmentRequest,
)
from backend.models.portal_models import (
    SetControllerConfigRequest,
    SetLogForwardingRequest,
    SetLicenseKeyRequest,
    SetPortalCredentialsRequest,
    RemovePortalCredentialsRequest,
    SetPortalPortRequest,
    AdminLoginRequest,
    AdminSetupRequest,
    ChangeAdminCredentialsRequest,
    AddAdministratorRequest,
    ForcePasswordChangeRequest,
    ResetAdministratorPasswordRequest,
    SetSudoConnectRequest,
    SetRoleRequest,
)
from backend.models.policy_models import (
    SetEnvironmentalPolicyRequest,
    SetAdminPasswordPolicyRequest,
)
from backend.remote_routes import router as remote_router
from backend.remote_routes import (
    _ensure_controller_key,
    agent_ssh_enable_command,
    register_agent_ssh_host,
    forget_agent_ssh_host,
    sync_agent_ssh_environment,
    ssh_host_exists,
    get_agent_ssh_state,
    set_agent_ssh_state,
    AGENT_SSH_MARKER,
)

# docs_url/redoc_url disabled: the interactive Swagger/ReDoc consoles are
# an unauthenticated map of the whole API (and a ready-made request
# builder) for anyone who can reach the port. openapi_url is disabled too and
# re-served loopback-only below: the only consumer is `sysible_controller`'s
# readiness self-check, a local curl to 127.0.0.1 — so remote callers get 404
# instead of a full map of the control-plane API.
app = FastAPI(title="Sysible Controller", docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------------------
# Scrub a per-host agent secret from access logs. Current agents send the secret
# in the X-Agent-Secret header (never logged), but the poll/pty endpoints also
# accept it as a `?agent_secret=` query param for backward compatibility with
# older field agents — and a secret in the URL lands in the uvicorn access log
# (and any TLS-terminating proxy log) in cleartext. Redact it there so the
# compat fallback can't leak a bearer secret into logs.
# ---------------------------------------------------------------------------
import logging as _logging
import re as _re_log


class _RedactAgentSecretFilter(_logging.Filter):
    _PAT = _re_log.compile(r"(agent_secret=)[^&\s\"']+", _re_log.IGNORECASE)

    def filter(self, record):
        try:
            if record.args:
                args = tuple(
                    self._PAT.sub(r"\1[redacted]", a) if isinstance(a, str) and "agent_secret=" in a.lower() else a
                    for a in record.args
                )
                record.args = args
            if isinstance(record.msg, str) and "agent_secret=" in record.msg.lower():
                record.msg = self._PAT.sub(r"\1[redacted]", record.msg)
        except Exception:
            pass
        return True


_logging.getLogger("uvicorn.access").addFilter(_RedactAgentSecretFilter())


# ---- the Controller's own recent log --------------------------------------
#
# /controller-log shelled out to `journalctl -u sysible-backend` and answered
# "(journalctl not available on this host)" when that failed. On the
# CONTAINERISED platform -- which is how SLOP ships -- that is every time: the
# image is python:3.12-slim, there is no systemd in it and no journal to read.
# So the one view an operator opens to find out what the Controller is doing
# replied with a sentence about a tool that was never going to be there, and
# the docstring asserted "the backend runs under systemd" as though it settled
# the matter.
#
# The Controller keeps its own tail instead. A bounded ring in memory, filled
# by a logging handler: it costs nothing, and it reads the same under systemd,
# under compose, and when somebody runs the app by hand.
import collections as _collections

_LOG_RING_MAX = max(100, int(os.getenv("SYSIBLE_LOG_RING", "2000")))
_log_ring = _collections.deque(maxlen=_LOG_RING_MAX)


class _RingHandler(_logging.Handler):
    """Keeps the last _LOG_RING_MAX formatted records, and never raises: a
    logging handler that throws takes out the thing it was there to watch."""

    def emit(self, record):
        try:
            _log_ring.append(self.format(record))
        except Exception:
            pass


def _install_log_ring() -> None:
    h = _RingHandler()
    h.setFormatter(_logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S"))
    # THE SAME REDACTION the access log gets. A ring quietly keeping the
    # secrets the log is careful not to print would be worse than no ring.
    h.addFilter(_RedactAgentSecretFilter())
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = _logging.getLogger(name)
        if not any(isinstance(x, _RingHandler) for x in lg.handlers):
            lg.addHandler(h)


_install_log_ring()


def _journal_tail(unit: str, lines: int) -> str:
    """The last `lines` of a systemd unit's journal, or "" when there is no
    journal to read. Returns the empty string rather than an explanation: the
    caller decides what to do about it, and "journalctl is missing" is not log
    output and must never be shown as though it were."""
    import subprocess
    try:
        proc = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=10,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _max_request_bytes() -> int:
    """Global request-body ceiling for the controller API. The high-volume agent
    endpoints (heartbeat, task result, metrics) otherwise accept an
    UNBOUNDED JSON body that Starlette buffers into RAM before validation, so a
    single authenticated/compromised agent could exhaust memory. 16 MiB is far above
    any legitimate heartbeat/result yet bounds the blast radius. Set
    SYSIBLE_MAX_REQUEST_BYTES=0 to disable."""
    try:
        v = int(os.getenv("SYSIBLE_MAX_REQUEST_BYTES", str(16 * 1024 * 1024)))
        return v if v >= 0 else 16 * 1024 * 1024
    except (TypeError, ValueError):
        return 16 * 1024 * 1024


# Ceiling for a single staged portal-download file (the multipart body bypasses the
# global JSON body limit above). Bounds the in-memory read in stage_portal_download_route.
try:
    _PORTAL_STAGE_MAX_BYTES = int(os.getenv("SYSIBLE_PORTAL_FILE_MAX_BYTES", str(100 * 1024 * 1024)))
except (TypeError, ValueError):
    _PORTAL_STAGE_MAX_BYTES = 100 * 1024 * 1024


class _BodyLimitMiddleware:
    """Reject an over-large request body BEFORE it is buffered into memory. Checks a
    declared Content-Length up front (the common case — `requests`/`httpx` always set
    it) and returns 413; for a chunked/mis-declared body it counts bytes as they
    stream and cuts the stream off once the cap is crossed, so memory stays bounded."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = int(max_bytes)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or self.max_bytes <= 0:
            return await self.app(scope, receive, send)
        for k, v in scope.get("headers") or []:
            if k == b"content-length":
                try:
                    if int(v) > self.max_bytes:
                        return await self._too_large(send)
                except ValueError:
                    pass
                break
        seen = {"n": 0}
        cap = self.max_bytes

        async def _guarded_receive():
            message = await receive()
            if message.get("type") == "http.request":
                seen["n"] += len(message.get("body", b"") or b"")
                if seen["n"] > cap:
                    # Stop the app buffering more; the handler sees end-of-stream.
                    return {"type": "http.disconnect"}
            return message

        return await self.app(scope, _guarded_receive, send)

    async def _too_large(self, send):
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body",
                    "body": b'{"detail":"Request body too large."}'})


app.add_middleware(_BodyLimitMiddleware, max_bytes=_max_request_bytes())


def _clamp_limit(limit, lo: int = 1, hi: int = 1000) -> int:
    """Bound an operator-supplied list `limit` so a huge value can't force an
    unbounded result set / memory spike. Non-numeric falls back to the max."""
    try:
        return max(lo, min(int(limit), hi))
    except (TypeError, ValueError):
        return hi


@app.get("/openapi.json", include_in_schema=False)
def _openapi_loopback(request: Request):
    """Serve the OpenAPI schema ONLY to a loopback caller (the readiness self-check
    in `sysible_controller`). The schema maps the entire control plane, so a remote
    caller — direct or via a proxy — gets a 404, not a request-builder blueprint."""
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=404, detail="Not found")
    return app.openapi()


# =========================================================
# Gateway / loopback trust helpers
# =========================================================
_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


def _is_loopback(request: Request) -> bool:
    """True when the TCP peer is loopback. uvicorn is launched WITHOUT proxy-header
    trust on :9000 (see docker/supervisord.conf), so request.client.host is the real
    socket peer and cannot be spoofed via X-Forwarded-For by a LAN caller. The
    co-located BFF/CLI reach the backend over 127.0.0.1:9000 (SYSIBLE_API_URL); a
    LAN attacker hitting the host's routable :9000 arrives with a non-loopback peer."""
    client = request.client.host if request.client else ""
    return client in _LOOPBACK_HOSTS


def _gateway_secret_ok(request: Request) -> bool:
    """True when the request carries the SLOP gateway shared secret (constant-time),
    proving it transited the gateway/BFF rather than being sent straight to the
    LAN-exposed backend. Fails closed when the secret is unset (SSO not configured)."""
    secret = os.getenv("SYSIBLE_SSO_SHARED_SECRET", "") or ""
    if not secret:
        return False
    presented = request.headers.get("x-sysible-auth", "") or ""
    return hmac.compare_digest(presented, secret)


def require_api_key_or_gateway(request: Request):
    """Accept EITHER the machine API key OR the SLOP gateway shared secret. Used to gate
    the fleet/remote read + transport routes so a co-located app behind the gateway (e.g.
    Sysible Connect attaching to the LOCAL Controller in the SLOP stack) can reach them
    with the SSO trust it already holds — no separate machine API key to provision. The
    shared-secret path proves the request transited the gateway (the same trust boundary
    the console SSO exchange uses); superuser-gated routes keep their own admin-token
    check on top, so this only opens the api-key floor, never the role floor."""
    # api_caller, not valid_api_key: it accepts the machine key OR a named
    # service account. Checking only the machine key here would accept a service
    # account on every route gated by require_api_key and 401 it on the fleet and
    # remote-transport routes gated by this one -- a credential that works on
    # some of the API is worse than one that works on none of it, because the
    # failure looks like a bug in the caller.
    from backend.auth import api_caller
    if api_caller(request.headers.get("x-api-key")):
        return
    if _gateway_secret_ok(request):
        return
    raise HTTPException(status_code=401, detail="Missing or invalid API key")

# Log which directory + commit is actually running, so a wrong-directory deploy is
# obvious in `journalctl -u sysible-backend` (see backend/build_info.py).
try:
    from backend import build_info as _build_info
    _build_info.log_startup()
except Exception:
    pass


@app.middleware("http")
async def _security_headers(request, call_next):
    """Defense-in-depth response headers. The API is HTTPS-only (uvicorn
    is launched with a cert), so HSTS is safe to assert; the rest harden
    against sniffing/clickjacking/referrer leakage and tell caches never
    to store API responses (which can carry host data and tokens)."""
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    return response


# ---------------------------------------------------------- address self-repair
#
# Why this is not just "ask the box what its IP is": inside a container
# detect_local_ips() returns only SYSIBLE_CONTROLLER_ADDR, which was baked in when
# the container was created. When the host's network changed under it, that value
# — and therefore everything derived from it — stayed on the dead address, and
# db.get_controller_config's ip_stale check could not fire because the saved IP
# always equalled "detected". So instead we watch the address the world actually
# reaches us at, which needs nothing from the container's own NICs.
#
# The tally is in memory on the request path and persisted by the loop below;
# backend/self_address.py holds the policy and what it takes to move.
_addr_sightings: dict = {}
_addr_last_heal: dict = {}


@app.middleware("http")
async def _observe_own_address(request, call_next):
    try:
        addr, peer = self_address.from_request(request.headers, 
                                               request.client.host if request.client else "")
        self_address.observe(_addr_sightings, addr, peer)
    except Exception:  # noqa: BLE001
        pass          # never let bookkeeping fail a request
    return await call_next(request)


_ADDR_CHECK_SECONDS = int(os.getenv("SYSIBLE_ADDRESS_CHECK_SECONDS", "60"))
# Off by default is the wrong default here: the whole point is that nobody is
# watching when the lease changes. Set SYSIBLE_ADDRESS_SELF_REPAIR=0 to opt out —
# e.g. a controller deliberately advertised at an address it is never dialled on.
_ADDR_SELF_REPAIR = os.getenv("SYSIBLE_ADDRESS_SELF_REPAIR", "1") != "0"


def _note_stranded(verdict: dict, cfg: dict, _db) -> None:
    """Report a dead advertised address even when there is no replacement for it.

    This is the case the self-repair exists for and the one it cannot act on.
    assess() will only name a candidate that agents have demonstrably reached --
    MIN_SIGHTINGS times, from MIN_SOURCES distinct peers, spread over MIN_SPREAD.
    When every agent in the fleet is pinned to one literal IP and the controller's
    host comes back from a reboot on a different lease, NOTHING reaches the
    controller at the new address: the agents fail at TCP, and the only traffic
    left is the operator's own browser, which is one peer. So assess() returns
    stale with no candidate, forever, and until now the pass returned here and
    recorded nothing at all. The console stayed blank in exactly the situation it
    was built to describe, and the operator found out from a silent fleet.

    There is no candidate to offer and there never will be, but there is
    something to say: the hosts that ought to be dialling this address are not.
    """
    import time as _t
    if not verdict.get("stale"):
        # The address is live. If a previous pass reported it stranded, that
        # condition is over and the warning goes with it -- unlike a completed
        # move, which is history an operator still needs after the fact.
        if _addr_last_heal.get("stranded"):
            _addr_last_heal.clear()
        return
    try:
        enrolled = [a for a in _db.list_agents() if not a.get("revoked")]
    except Exception:  # noqa: BLE001
        return        # cannot tell who should be dialling; say nothing
    if not enrolled:
        # Nothing has ever been told to dial this address, so its silence is not
        # evidence of anything. A controller waiting for its first enrollment is
        # not a stranded one, and a standing warning on a fresh install is how
        # this notice would get ignored when it matters.
        return
    if _addr_last_heal.get("stranded") and _addr_last_heal.get("old") == (cfg.get("ip") or ""):
        return        # already reported; don't keep moving the timestamp
    _addr_last_heal.clear()
    _addr_last_heal.update({"at": _t.time(), "healed": False, "stranded": True,
                            "old": cfg.get("ip") or "",
                            "enrolled": len(enrolled),
                            "reason": verdict["reason"]})
    print("[controller] stranded: " + verdict["reason"]
          + f" ({len(enrolled)} enrolled agent(s) are pointed at it)")


def _address_watch_pass():
    """One pass of the watch: persist the tally, and move the address if it has
    earned it. Separate from the loop below so that both outcomes -- repaired,
    and reported-but-not-repaired -- are reachable from a test without a thread.
    """
    import time as _t
    from backend import db as _db, tls_manager as _tls
    self_address.prune(_addr_sightings)
    self_address.save(_db, _addr_sightings)
    cfg = _db.get_controller_config()
    if cfg.get("address_mode") != "ip":
        return            # "all" mode re-resolves on every bundle already
    verdict = self_address.assess(_addr_sightings, cfg.get("ip") or "")
    if not verdict["candidate"]:
        _note_stranded(verdict, cfg, _db)
        return
    if not _ADDR_SELF_REPAIR:
        print("[controller] address drift: " + verdict["reason"]
              + " (self-repair is off)")
        _addr_last_heal.clear()
        # The reason goes in too, not just to the log. The console shows this
        # verbatim, and "the configured address is wrong" without the evidence
        # for it is an assertion an operator has no way to check.
        _addr_last_heal.update({"at": _t.time(), "healed": False,
                                "old": cfg.get("ip") or "",
                                "new": verdict["candidate"],
                                "reason": verdict["reason"],
                                "note": "self-repair is off"})
        return
    out = self_address.heal(_db, _tls, cfg, verdict["candidate"])
    out["at"] = _t.time()
    out["reason"] = verdict["reason"]
    _addr_last_heal.clear()
    _addr_last_heal.update(out)
    print("[controller] " + ("moved from " if out["healed"] else "could not move from ")
          + f"{out['old']} to {out['new']}: {verdict['reason']}"
          + (f" — {out['note']}" if out["note"] else ""))


def _address_watch_loop():
    import time as _t
    from backend import db as _db
    try:
        _addr_sightings.update(self_address.load(_db))
    except Exception:  # noqa: BLE001
        pass
    while True:
        _t.sleep(_ADDR_CHECK_SECONDS)
        try:
            _address_watch_pass()
        except Exception as _exc:  # noqa: BLE001
            print(f"[controller] address watch: {_exc}")




# ---------------------------------------------------------------------------
# Background loops: on in the service, off in a test process.
#
# These start at import, so anything that imports this module -- a test, a
# migration script, `python -c "import backend.app"` -- gets long-lived threads that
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

if _background_loops_enabled():
    threading.Thread(target=_address_watch_loop, name="sysible-address-watch",
                     daemon=True).start()


app.include_router(remote_router, dependencies=[Depends(require_api_key_or_gateway)])


def verify_agent(host_id: str, agent_secret: str):
    """Authenticate a request as coming from a previously-enrolled agent."""

    if not agent_exists(host_id):
        # TWO DIFFERENT ANSWERS, and the difference is the whole point.
        #
        # 410 means we let this host go on purpose, and the agent takes itself
        # off the machine. 404 means we have never heard of it, which is also
        # what a controller whose database was reset or restored from backup
        # says to a perfectly healthy fleet -- so that one must never trigger
        # an uninstall. Only a host_id with a tombstone gets the 410.
        from backend.db import disenrollment_record
        gone = disenrollment_record(host_id)
        if gone:
            raise HTTPException(
                status_code=410,
                detail="Disenrolled — this host was removed from the controller.")
        raise HTTPException(status_code=404, detail="Unknown host_id")

    # Revoked hosts are locked out regardless of a correct secret, until an admin
    # re-enrolls them (which mints a fresh secret and clears revocation).
    if is_agent_revoked(host_id):
        raise HTTPException(
            status_code=403,
            detail="Agent secret revoked — re-enroll this host to restore it.",
        )

    if not agent_secret_matches(host_id, agent_secret):
        raise HTTPException(status_code=401, detail="Invalid agent secret")


# =========================================================
# SERVICE ACCOUNTS (superuser-only)
# =========================================================
# Named, individually revocable API identities. They replace reaching for the one
# machine key in /opt/sysible/api_key.txt for every integration: that key has no
# name, no owner and no individual revocation, so the audit log could only ever
# say "an API key" and taking one integration's access away meant rotating the
# credential for all of them.
#
# SCOPE IS THE API-KEY FLOOR, DELIBERATELY NOT THE ROLE FLOOR. A service account
# satisfies require_api_key; it does NOT satisfy require_superuser, whose comment
# spells out why that separation exists. Handing automation the superuser role is
# a decision with real consequences and it is not made implicitly here.
#
# Managing them is itself superuser work -- minting an API credential is granting
# access -- so these routes carry both gates, like every other admin route.
@app.get("/admin/service-accounts",
         dependencies=[Depends(require_api_key), Depends(require_superuser)])
def list_service_accounts_route():
    from backend.db import list_service_accounts
    return {"accounts": list_service_accounts()}


@app.post("/admin/service-accounts",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def create_service_account_route(body: dict = Body(...),
                                 actor: str = Depends(acting_admin_name)):
    """Mint one. THE KEY IS IN THIS RESPONSE AND NOWHERE ELSE -- only its hash is
    stored, and no endpoint can read it back. Said plainly in the payload so the
    console can say it to the operator before they close the dialog."""
    from backend.db import create_service_account, log_activity
    try:
        account, key = create_service_account(
            (body or {}).get("name"), (body or {}).get("description", ""), actor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    log_activity(actor, "", f"created service account '{account['name']}'",
                 source="service-accounts")
    return {"account": account, "key": key,
            "note": "This key is shown once. Store it now — it cannot be retrieved."}


@app.post("/admin/service-accounts/{sid}/disabled",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_service_account_disabled_route(sid: int, body: dict = Body(...),
                                       actor: str = Depends(acting_admin_name)):
    """Pause or resume one. Disabling takes effect on the NEXT request, because
    resolve_service_account refuses a disabled row rather than filtering later."""
    from backend.db import get_service_account, set_service_account_disabled, log_activity
    acct = get_service_account(sid)
    if not acct:
        raise HTTPException(status_code=404, detail="No such service account.")
    disabled = bool((body or {}).get("disabled"))
    set_service_account_disabled(sid, disabled)
    log_activity(actor, "", f"{'disabled' if disabled else 'enabled'} service "
                            f"account '{acct['name']}'", source="service-accounts")
    return {"status": "ok", "disabled": disabled}


@app.delete("/admin/service-accounts/{sid}",
            dependencies=[Depends(require_api_key), Depends(require_superuser)])
def delete_service_account_route(sid: int, actor: str = Depends(acting_admin_name)):
    from backend.db import get_service_account, delete_service_account, log_activity
    acct = get_service_account(sid)
    if not acct:
        raise HTTPException(status_code=404, detail="No such service account.")
    delete_service_account(sid)
    log_activity(actor, "", f"deleted service account '{acct['name']}'",
                 source="service-accounts")
    return {"status": "deleted"}


# =========================================================
# SERVER TOKEN GENERATION (admin-only: localhost + API key)
# =========================================================
@app.post("/admin/enroll-token/generate", dependencies=[Depends(require_api_key), Depends(require_superuser)])
async def generate_token(request: Request):

    client_ip = request.client.host

    if client_ip not in [
        "127.0.0.1",
        "::1",
        "localhost"
    ]:
        raise HTTPException(
            status_code=403,
            detail="Forbidden"
        )

    # Early guardrail: a freshly-minted token always binds to a NEW host, so if
    # we're already at the community host cap, refuse here instead of letting the
    # operator set up an agent that would only be rejected at the final enroll
    # step. (Re-enrolling a wiped host reuses its original token, not this one.)
    from backend.edition import enforce_host_limit
    enforce_host_limit()

    token = secrets.token_hex(16)

    create_enroll_token(token)

    from backend.db import ENROLL_TOKEN_VALID_DAYS
    return {
        "token": token,
        "valid_days": ENROLL_TOKEN_VALID_DAYS
    }


@app.post("/admin/enroll-token/reissue", dependencies=[Depends(require_api_key), Depends(require_superuser)])
async def reissue_token(request: Request, body: dict = Body(...),
                        acting: str = Depends(acting_admin_name)):
    """Mint a REISSUE token that authorizes re-binding one EXISTING host_id.

    Re-enrolling an already-registered host (e.g. after a reinstall that wiped the
    agent's saved secret) is otherwise refused: a bearer enroll token alone must not
    be able to take over a host's identity. An administrator issues this host-bound,
    single-use token deliberately, hands it to the reinstalled host, and enrollment
    then re-binds exactly that host_id and no other. Superuser + localhost gated and
    audited, like token generation."""
    client_ip = request.client.host
    if client_ip not in ["127.0.0.1", "::1", "localhost"]:
        raise HTTPException(status_code=403, detail="Forbidden")

    host_id = (body.get("host_id") or "").strip() if isinstance(body, dict) else ""
    if not host_id:
        raise HTTPException(status_code=400, detail="host_id is required.")
    if not _find_agent(host_id):
        raise HTTPException(
            status_code=404,
            detail="No such enrolled host. Reissue is for re-binding an EXISTING host; "
                   "use Generate token to enroll a brand-new host.")

    token = secrets.token_hex(16)
    create_reissue_token(token, host_id)
    log_admin_audit("enroll_token_reissued", acting,
                    f"reissue token minted to re-bind host {host_id}")

    from backend.db import ENROLL_TOKEN_VALID_DAYS
    return {"token": token, "host_id": host_id, "valid_days": ENROLL_TOKEN_VALID_DAYS}


@app.get("/admin/enrollment-pause", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_enrollment_pause_route():
    """Whether new agent enrollment is currently paused (the runaway kill-switch)."""
    from backend.db import get_enrollment_control
    return get_enrollment_control()


@app.post("/admin/enrollment-pause", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_enrollment_pause_route(body: dict = Body(...),
                               acting: str = Depends(acting_admin_name)):
    """Pause or resume all new agent enrollment. Paused, /agents/enroll refuses
    every new host — the emergency brake for a runaway that re-enrolls faster than
    you can delete it. Existing agents are unaffected. Superuser-gated, audited."""
    from backend.db import set_enrollment_paused, get_enrollment_control
    paused = bool(body.get("paused")) if isinstance(body, dict) else False
    set_enrollment_paused(paused, actor=acting)
    log_admin_audit("enrollment_paused" if paused else "enrollment_resumed",
                    acting, "new agent enrollment " + ("PAUSED" if paused else "resumed"))
    return get_enrollment_control()


# =========================================================
# SYSIBLE RELAY — the bastion / jump-box transport.
#
# Configure which jump box the controller reaches segmented hosts THROUGH, hand
# an admin the setup script for the bastion, and show the public key the bastion
# has to authorize. The transport itself lives in backend/relay.py and is applied
# in backend/remote_routes.py; these are the console's controls for it.
# =========================================================
@app.get("/admin/relay", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_relay_route():
    """The effective relay configuration plus the public key to authorize on the
    bastion. No secret is returned — only the PATH of the private key, never the
    key itself."""
    from backend import relay
    cfg = relay.config()
    return {"relay": cfg, "configured": relay.configured(),
            "relay_id": relay.RELAY_ID, "public_key": relay.public_key()}


@app.post("/admin/relay", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_relay_route(body: dict = Body(...), acting: str = Depends(acting_admin_name)):
    """Point the controller at a bastion, or clear it (blank relay host = off).

    Validation REFUSES a configuration that cannot work rather than storing it.
    Everywhere else a bad relay config degrades to "connect directly", which is
    safe at connect time; here that same behaviour would mean quietly reaching
    hosts AROUND the bastion an operator believes they are going through."""
    from backend import relay
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected an object")
    try:
        cfg = relay.save_config(body, actor=acting)
    except relay.RelayConfigError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Mint the identity key now if it doesn't exist, so the operator can copy the
    # public half straight into the bastion instead of hunting for ssh-keygen.
    # Never regenerates an existing key.
    relay.ensure_identity()
    log_admin_audit("relay_configured", acting,
                    "relay host -> " + (cfg.get("relay_host") or "(cleared)"))
    return {"relay": cfg, "configured": relay.configured(),
            "public_key": relay.public_key()}


@app.get("/api/relay/bastion-script")
def relay_bastion_script_route(os: str = ""):
    """PUBLIC download of the jump-box setup script, so the bastion can fetch it
    with one line instead of the operator copying it over. Public code only — it
    holds no secrets. Query: os = 'windows' | 'linux'."""
    from backend import relay
    fam = (os or "").strip().lower()
    if fam not in ("windows", "linux"):
        raise HTTPException(status_code=400, detail="os must be 'windows' or 'linux'")
    text = relay.bastion_script(fam)
    if not text:
        raise HTTPException(status_code=404,
                            detail=f"This build ships no bastion setup script for '{fam}'.")
    name = "install-windows-bastion.ps1" if fam == "windows" else "install-linux-bastion.sh"
    return Response(content=text, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/admin/enroll-allowlist", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_enroll_allowlist_route():
    """The enrollment source-IP allowlist. Empty == all sources allowed (a valid
    token is still required); a non-empty list restricts which networks may enroll."""
    from backend.db import list_enroll_allowlist
    return {"entries": list_enroll_allowlist()}


@app.post("/admin/enroll-allowlist", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def add_enroll_allowlist_route(body: dict = Body(...), acting: str = Depends(acting_admin_name)):
    """Add an allowed source CIDR (or bare IP) to the enrollment allowlist.
    Superuser-gated, audited."""
    from backend.db import add_enroll_allowlist_cidr, list_enroll_allowlist
    cidr = (body.get("cidr") or "").strip() if isinstance(body, dict) else ""
    note = (body.get("note") or "").strip() if isinstance(body, dict) else ""
    try:
        norm = add_enroll_allowlist_cidr(cidr, note, actor=acting)
    except ValueError:
        raise HTTPException(status_code=400,
                            detail=f"Not a valid CIDR or IP address: {cidr!r}")
    log_admin_audit("enroll_allowlist_add", acting,
                    f"allow {norm}" + (f" ({note})" if note else ""))
    return {"entries": list_enroll_allowlist()}


@app.delete("/admin/enroll-allowlist/{entry_id}",
            dependencies=[Depends(require_api_key), Depends(require_superuser)])
def remove_enroll_allowlist_route(entry_id: int, acting: str = Depends(acting_admin_name)):
    """Remove an enrollment-allowlist entry by id. Superuser-gated, audited.
    Removing the last entry re-opens enrollment to all sources (token still required)."""
    from backend.db import remove_enroll_allowlist_cidr, list_enroll_allowlist
    if remove_enroll_allowlist_cidr(entry_id, actor=acting):
        log_admin_audit("enroll_allowlist_remove", acting, f"entry {entry_id}")
    return {"entries": list_enroll_allowlist()}


# =========================================================
# AGENT ENROLLMENT (agent-facing: authenticated by one-time token)
#
# A token may be reused by the SAME host within
# ENROLL_TOKEN_REUSE_WINDOW of its last use (see backend/db.py) - this
# covers disenroll-then-reenroll with the same bundle, where the
# host's local agent_state.json was wiped and it has no way to report
# its old host_id. resolve_enroll_token_host() swaps in the token's
# originally-bound host_id on that within-window reuse, so the host
# lands back on its existing inventory entry instead of silently
# failing to appear under a new, orphaned host_id.
# =========================================================
# =========================================================
# AGENT -> SSH TERMINAL AUTO-ENROLLMENT (see backend/remote_routes.py)
#
# When an agent enrolls (or heartbeats without ever having been set
# up), the controller queues one root command on it that installs the
# controller's SSH key and reports whether sshd is running. The result
# comes back through the normal task-result path below, where
# _consume_ssh_enable_result() registers the host as an SSH connection
# (giving it a real interactive terminal) or records that sshd is
# missing so the GUI can tell the operator.
# =========================================================
def _find_agent(host_id):
    for a in list_agents():
        if a.get("host_id") == host_id:
            return a
    return None


def _find_supersedable_agent(hostname, ip, exclude_host_id):
    """An existing inventory entry that is the SAME machine now re-enrolling and is
    safe to take over instead of creating a duplicate "zombie" record.

    A host that reinstalls loses its agent_state.json and mints a brand-new random
    host_id; if it also enrolls with a FRESH token (e.g. because its old one was
    tied to a now-revoked host), the token carries no bound_host_id, so without this
    the enroll would create a second record for the same box. Match on IP AND the
    same hostname, and only when the old record is NOT currently live (a live agent
    still holds that identity — never hijack it). Returns the best candidate to
    adopt, or None.

    SECURITY: `ip` and `hostname` are unauthenticated request-body fields, so
    adoption is deliberately narrow. A REVOKED record is never adopted here:
    adopting-by-address would let anyone holding a fresh enroll token resurrect an
    admin-revoked host just by claiming its hostname/IP (revocation bypass /
    identity takeover). A revoked host must be re-issued from the console instead
    (the enroll revoked-guard enforces that). We also require the hostname to
    match, not IP alone, so a bare IP claim can't seize an unrelated record."""
    if not ip:
        return None
    in_host = (hostname or "").strip()
    now = time.time()
    candidates = []
    for a in list_agents():
        if a.get("host_id") == exclude_host_id:
            continue
        if (a.get("ip") or "") != ip:
            continue
        # Same box: when BOTH sides report a hostname they must match (a bare IP
        # claim can't seize an unrelated record). But an agent that reports NO
        # hostname (empty — some minimal/bastion hosts) must still adopt its own
        # offline record at this IP instead of spawning a duplicate, so fall back
        # to IP alone in that case.
        a_host = (a.get("hostname") or "").strip()
        if in_host and a_host and a_host != in_host:
            continue
        if a.get("revoked"):                   # never resurrect a revoked host
            continue
        if now - (a.get("last_seen") or 0) < _REENROLL_LIVE_HOST_GRACE_S:
            continue                      # a live agent still owns this identity
        candidates.append(a)
    if not candidates:
        return None
    candidates.sort(key=lambda a: -(a.get("last_seen") or 0))   # most-recently seen
    return candidates[0]


def _forget_ssh_for_deleted_agent(deleted_host_id, agent):
    """Remove the auto-created SSH record for a just-deleted agent — matching on
    BOTH the agent's hostname AND its IP (match_all), so we only ever forget the
    record that genuinely belongs to this agent.

    SECURITY: forgetting by hostname (or IP) alone let a rogue agent that reused a
    still-valid host's hostname (at a different IP) trigger deletion of the VALID
    host's SSH record and un-pin its known_hosts key on disenroll — a TOFU MITM /
    DoS. Requiring hostname AND IP to match the deleted agent closes that: a
    rogue at a different IP can't match the victim's record."""
    if not agent:
        return
    try:
        forget_agent_ssh_host(agent.get("hostname"), agent.get("ip"), match_all=True)
    except Exception:
        pass


def _agent_ssh_shadow_enabled():
    """Whether an agent host should ALSO be auto-registered as an SSH connection
    (the "Agent + SSH" shadow record). OFF by default: agent hosts are fully
    manageable over the agent's own outbound channel — including the web terminal,
    which streams a local PTY over that channel and needs no inbound SSH — so the
    shadow record is redundant and only clutters the inventory with a second entry
    per host that (before this) couldn't be individually deleted. We are phasing
    SSH connections out; set SYSIBLE_AGENT_SSH_TERMINAL=1 to restore the legacy
    auto-SSH behaviour."""
    return os.getenv("SYSIBLE_AGENT_SSH_TERMINAL", "0").strip().lower() in (
        "1", "true", "yes", "on")


def _maybe_enroll_agent_ssh(host_id, hostname, ip, environment, force=False):
    """Queue the one-time SSH-enable command on an agent host, unless we
    already have an SSH connection for it or an attempt is already
    pending. force=True (a fresh /enroll) always re-queues - the
    operator may have just installed sshd after a prior 'sshd_missing'.

    No-op unless the legacy auto-SSH shadow is explicitly enabled
    (SYSIBLE_AGENT_SSH_TERMINAL=1) — see _agent_ssh_shadow_enabled()."""
    if not _agent_ssh_shadow_enabled():
        return
    if not hostname or not ip:
        return
    if ssh_host_exists(hostname):
        set_agent_ssh_state(host_id, {"status": "enabled"})
        return
    state = get_agent_ssh_state(host_id)
    if not force and state and state.get("status") in ("pending", "enabled"):
        return
    try:
        pubkey = _ensure_controller_key()
        task_id = queue_task(host_id, agent_ssh_enable_command(pubkey), kind="ssh_enable")
    except Exception:
        return
    set_agent_ssh_state(host_id, {
        "status": "pending",
        "task_id": task_id,
        "hostname": hostname,
        "ip": ip,
        "environment": environment or "",
    })


def _consume_ssh_enable_result(host_id, result_str):
    """Process the agent's reply to the SSH-enable command: register the
    host as an SSH connection if sshd is up, else record sshd_missing."""
    state = get_agent_ssh_state(host_id) or {}
    hostname = state.get("hostname")
    ip = state.get("ip")
    environment = state.get("environment", "")
    if not hostname or not ip:
        agent = _find_agent(host_id)
        if agent:
            hostname = hostname or agent.get("hostname")
            ip = ip or agent.get("ip")
            environment = environment or agent.get("environment") or ""

    stdout = ""
    try:
        parsed = json.loads(result_str)
        if isinstance(parsed, dict):
            stdout = parsed.get("stdout") or ""
    except (ValueError, TypeError):
        stdout = result_str or ""

    if f"{AGENT_SSH_MARKER}running" in stdout:
        if hostname and ip:
            try:
                if register_agent_ssh_host(hostname, ip, environment):
                    set_agent_ssh_state(host_id, {"status": "enabled"})
                else:
                    # IP already owned by another host — auto-SSH skipped rather
                    # than clobbering that record. Surface it for an admin.
                    set_agent_ssh_state(host_id, {
                        "status": "error",
                        "detail": f"SSH auto-enroll skipped: {ip} is already managed as another host",
                    })
                return
            except Exception:
                pass
        set_agent_ssh_state(host_id, {"status": "error"})
    elif f"{AGENT_SSH_MARKER}stopped" in stdout:
        set_agent_ssh_state(host_id, {"status": "sshd_missing"})
    else:
        set_agent_ssh_state(host_id, {"status": "error"})


# host_id values reserved for internal meaning that must never be a real host.
_RESERVED_HOST_IDS = {"*"}


# Coarse in-process per-IP flood guard for /agents/enroll (see _enroll_rate_limited).
_ENROLL_RATE = {}          # ip -> list[float] recent request timestamps
_ENROLL_RATE_LOCK = threading.Lock()


def _enroll_rate_limited(ip):
    """Return retry-after seconds if `ip` has exceeded the enroll flood limit, else 0.

    Allows up to SYSIBLE_ENROLL_RATE_MAX requests per SYSIBLE_ENROLL_RATE_WINDOW
    seconds per SOURCE IP (default 240 / 60s) — high enough for a legitimate staggered
    mass rollout, even many hosts behind one NAT, but it caps a pathological flood that
    would otherwise hold the enroll lock and starve the threadpool. In-process guard;
    the DB enroll-token consume stays the authoritative anti-replay.
    Set SYSIBLE_ENROLL_RATE_MAX=0 to disable."""
    if not ip:
        return 0
    try:
        maxn = int(os.getenv("SYSIBLE_ENROLL_RATE_MAX", "240"))
    except (TypeError, ValueError):
        maxn = 240
    if maxn <= 0:
        return 0
    try:
        window = int(os.getenv("SYSIBLE_ENROLL_RATE_WINDOW", "60"))
    except (TypeError, ValueError):
        window = 60
    if window <= 0:
        return 0
    now = time.time()
    cutoff = now - window
    with _ENROLL_RATE_LOCK:
        hits = [t for t in _ENROLL_RATE.get(ip, ()) if t >= cutoff]
        if len(hits) >= maxn:
            _ENROLL_RATE[ip] = hits
            return max(1, int(hits[0] + window - now))
        hits.append(now)
        _ENROLL_RATE[ip] = hits
        # Bound memory: drop IPs with no recent hits once the table grows large.
        if len(_ENROLL_RATE) > 10000:
            for k in [k for k, v in list(_ENROLL_RATE.items())
                      if not v or v[-1] < cutoff]:
                _ENROLL_RATE.pop(k, None)
        return 0


@app.post("/agents/enroll")
def enroll(req: EnrollRequest, request: Request):
    # Plain `def` (threadpooled) for the same reason as heartbeat below: the
    # body is all blocking DB/token work and shouldn't occupy the event loop.

    # host_id is client-supplied and used verbatim on a first enroll, so it must
    # be a safe token — no shell/path metacharacters, and never a reserved
    # sentinel. Rejecting it outright (rather than relying on parameterized
    # queries to render it inert) closes injection and reserved-id abuse.
    hid_in = (req.host_id or "").strip()
    if hid_in and (hid_in in _RESERVED_HOST_IDS or
                   not all(c.isalnum() or c in "._-" for c in hid_in)):
        raise HTTPException(status_code=400, detail="Invalid host_id.")

    # Coarse per-source-IP flood guard: shed an enrollment storm before it takes the
    # enroll lock and expensive token validation (a compromised/looping source can't
    # starve the threadpool). Generous by default so legitimate mass rollout is fine.
    _client_ip = request.client.host if request.client else ""
    _retry_after = _enroll_rate_limited(_client_ip)
    if _retry_after:
        raise HTTPException(
            status_code=429,
            detail="Too many enrollment attempts from this source; retry shortly.",
            headers={"Retry-After": str(_retry_after)})

    # Source-IP allowlist: a non-empty allowlist restricts WHICH networks may
    # enroll a new host (the token is still required on top). Empty == allow all
    # (backward compatible); loopback is always allowed (self-enroll / BFF). This
    # narrows the leaked-bundle exposure — a valid token can't be presented from an
    # off-subnet source. Managed from Settings → Enrollment Access.
    from backend.db import enroll_ip_allowed
    if not enroll_ip_allowed(_client_ip):
        raise HTTPException(
            status_code=403,
            detail="Enrollment from this network is not permitted.")

    # Emergency brake: when an admin has paused enrollment (the runaway
    # kill-switch), refuse ALL new enrollments so a crash-looping/re-provisioning
    # agent can't keep spawning rows faster than they're deleted. Existing agents
    # keep heartbeating; only /agents/enroll is closed. 503 (not 403) so a healthy
    # agent's client treats it as retryable rather than a hard auth failure.
    from backend.db import get_enrollment_paused
    if get_enrollment_paused():
        raise HTTPException(
            status_code=503,
            detail="Enrollment is paused by an administrator. New hosts cannot enroll "
                   "until it is resumed from the console.")

    # Hold the enroll lock across validate→consume so a single-use token can't
    # be claimed by two concurrent requests (TOCTOU). enforce_host_limit's
    # count + create_or_update_agent also live inside it, so the cap can't be
    # raced past either.
    with _ENROLL_LOCK:
        if not validate_enroll_token(req.token):
            raise HTTPException(
                status_code=403,
                detail="Invalid or expired token"
            )

        host_id = resolve_enroll_token_host(req.token, req.host_id)

        # Re-enroll takeover guard. On a within-window token REUSE,
        # resolve_enroll_token_host returns the ORIGINAL bound host_id, so this
        # is a re-bind of an existing inventory entry (a fresh first-ever enroll
        # instead lands on a brand-new random host_id with no existing record).
        existing = _find_agent(host_id)

        # Duplicate reconciliation: if this looks like a brand-new host_id but the
        # same machine (same hostname AND IP) already has a stale, NON-revoked
        # record — the classic "reinstall with a fresh token" case, which otherwise
        # spawns a same-IP zombie — adopt that record instead of creating a
        # duplicate. _find_supersedable_agent deliberately never returns a revoked
        # record, so adoption can never silently un-revoke a host.
        if not existing:
            dup = _find_supersedable_agent(req.hostname, req.ip, exclude_host_id=host_id)
            if dup:
                host_id = dup["host_id"]
                existing = dup

        # Refuse the two dangerous re-binds a stolen token enables:
        if existing:
            # (a) An admin deliberately revoked this host — a replayed/fresh token
            #     must never silently un-revoke and resurrect it. The admin has to
            #     re-issue enrollment from the console (which mints a fresh secret
            #     and clears revocation deliberately).
            if existing.get("revoked"):
                raise HTTPException(
                    status_code=403,
                    detail="This host was revoked by an administrator. A superuser "
                           "can Restore it in place (POST /agents/{host_id}/restore) "
                           "if the agent is still installed; a reimaged host must be "
                           "Force-Deleted and enrolled fresh.",
                )
            # (b) Re-binding an EXISTING host's identity requires proof that the caller
            #     is authorized to take it over — a bearer enroll token alone is NOT
            #     enough. A fresh token echoes the caller's requested host_id verbatim
            #     (resolve_enroll_token_host) and host_id is a non-secret,
            #     machine-derivable identifier, so without this gate any token holder
            #     who knows (or computes) a victim's host_id could overwrite its
            #     agent_secret and take it over — locking out the real host, whether it
            #     is online OR merely offline. Authorization is one of:
            #       P1  the caller presents the CURRENT agent_secret (it genuinely IS
            #           the incumbent host — e.g. a deliberate secret refresh), or
            #       P3  an administrator minted a REISSUE token bound to this exact
            #           host_id (the supported path for a reinstall that lost its
            #           secret; mint it from the console / the reissue endpoint).
            #     Absent proof, an online host is refused (409) and an offline one is
            #     refused (403) directing the operator to Reissue or Force Delete —
            #     never a silent takeover. (EE additionally accepts a signature from the
            #     host's registered key as proof; see its enroll handler.)
            #     NOTE: do NOT "supersede when req.host_id == resolved host_id" — that
            #     comparison is a tautology for a fresh token (resolve echoes the input),
            #     so it authenticates nothing and reintroduces the takeover.
            proven = False
            if req.prev_agent_secret and agent_secret_matches(host_id, req.prev_agent_secret):
                proven = True   # P1: holds the incumbent secret
            if not proven and enroll_token_authorizes_rebind(req.token, host_id):
                proven = True       # P3: admin-authorized reissue token for this host

            if not proven and _ENROLL_REQUIRE_REBIND_AUTH:
                last_seen = existing.get("last_seen") or 0
                if time.time() - last_seen < _REENROLL_LIVE_HOST_GRACE_S:
                    raise HTTPException(
                        status_code=409,
                        detail="A live agent is already enrolled for this host and is "
                               "still online, so re-enrollment is blocked (this stops a "
                               "token holder from hijacking a live host). Wait until it "
                               "goes offline, or Force Delete its record first.",
                    )
                raise HTTPException(
                    status_code=403,
                    detail="This host_id is already enrolled. Re-enrolling an existing "
                           "host requires authorization — either the current agent "
                           "credential, or an admin-issued reissue token for this host "
                           "(console: host → Reissue enrollment). To replace it "
                           "outright, Force Delete the record first, then enroll fresh.",
                )

        # Community-edition host cap (no-op in an unlimited/Enterprise build).
        # Keyed on host_id: a new agent host_id always counts against the cap,
        # even if its hostname collides with an already-enrolled host.
        from backend.edition import enforce_host_limit
        enforce_host_limit(req.hostname or host_id, candidate_host_id=host_id)

        agent_secret = secrets.token_hex(24)

        # Bind/consume the token BEFORE inserting the agent row. If the row insert
        # fails (e.g. transient DB lock), the token is already bound to this
        # host_id, so a retry with the same token resolves back to it and updates
        # the one row — rather than the reverse order, where a row could exist
        # with an unbound token and the next fresh-uuid enroll would spawn a
        # duplicate. (Both live inside _ENROLL_LOCK.) The claim is atomic at the DB
        # (conditional UPDATE), so even if a second replica raced past validate with
        # the same fresh token, only one claim wins; the loser gets 409 here rather
        # than both enrolling distinct hosts off one token.
        # Brand-new host? (No existing/adopted record before this enroll.) Only a
        # first enroll inherits the bundle's environment — a re-enroll must never
        # clobber an environment an admin later set on the host.
        is_fresh_enroll = existing is None

        if not consume_enroll_token(req.token, host_id):
            raise HTTPException(
                status_code=409,
                detail="This enrollment token was just claimed by another host. "
                       "Generate a fresh token and try again.",
            )

        create_or_update_agent(
            host_id,
            req.hostname,
            req.platform,
            req.kernel,
            "online",
            time.time(),
            agent_secret,
            req.ip
        )
        # It is enrolled again, so it is no longer one we let go. Without this
        # the host_id -- which is machine-derived, so a re-enroll lands on the
        # same one -- would meet its own tombstone on the first heartbeat and
        # uninstall itself seconds after an operator put it back.
        from backend.db import clear_disenrollment
        clear_disenrollment(host_id)

        # A bundle minted for a specific environment (e.g. SLEP building VMs INTO a
        # chosen Controller environment) stamps that environment on the token; apply
        # it now so an agent-enrolled VM arrives already grouped instead of landing in
        # "Unassigned". Fresh enrolls only, and set_agent_environment also inherits the
        # environment's sudo-password default — same as an admin assigning it by hand.
        if is_fresh_enroll:
            _bundle_env = enroll_token_environment(req.token)
            if _bundle_env:
                set_agent_environment(host_id, _bundle_env)

        # Re-seal the integrity baseline for this (re-)enrollment. The baseline is
        # keyed by host_id and SURVIVES disenroll, but a re-enroll reuses the same
        # host_id with a freshly-installed agent whose self-measurement legitimately
        # differs (the bundle patches the controller address into agent.py at build
        # time, and the agent may be a newer build). Without dropping the stale
        # flashback the very next heartbeat compares against it and quarantines a
        # perfectly healthy re-enrolled host. Dropping it now makes the next
        # heartbeat re-seal from the current measurement — exactly what an admin
        # Rebaseline/Restore does. Harmless no-op on a brand-new host_id.
        from backend import agent_integrity as _agent_integrity
        _agent_integrity.rebaseline(host_id)

    # Give this agent host a real SSH terminal automatically: queue the
    # controller's key-install + sshd-check command. force=True so a
    # re-enroll retries even if a previous attempt found sshd missing.
    agent = _find_agent(host_id)
    _maybe_enroll_agent_ssh(
        host_id,
        req.hostname or (agent or {}).get("hostname"),
        req.ip or (agent or {}).get("ip"),
        (agent or {}).get("environment"),
        force=True,
    )

    # Surface the enrollment as a fleet event: it lands in the activity feed
    # (Live Activity & Logs) and the web console pops a toast when it notices the
    # new host. The actor is the host itself (enrollment is token-driven, not an
    # operator action), so attribute it to "enrollment". Best-effort — a logging
    # hiccup must never fail the enroll.
    try:
        log_activity("enrollment", req.hostname or host_id,
                     f"Host enrolled ({req.platform or 'agent'}) at {req.ip or 'unknown IP'}", "",
                     source="automation")
    except Exception:
        pass

    return {
        "host_id": host_id,
        "agent_secret": agent_secret,
        "status": "enrolled"
    }


# =========================================================
# HEARTBEAT (agent-facing: authenticated by per-host secret)
# =========================================================
@app.post("/agents/heartbeat")
def heartbeat(req: HeartbeatRequest):
    # Plain `def` (not async) on purpose: the body does blocking SQLite work
    # (verify, update_agent_heartbeat) and FastAPI runs sync handlers in a
    # threadpool. As an `async def` it ran on the single event loop, so every
    # agent's heartbeat - the most frequent request in the system, once per
    # SYSIBLE_POLL_INTERVAL per host - serialized through one thread and
    # became the throughput ceiling for large fleets. Threadpooling lets many
    # heartbeats land concurrently.

    verify_agent(req.host_id, req.agent_secret)

    update_agent_heartbeat(req.host_id, req.ip, req.hostname, agent_version=req.agent_version)

    # Keep the fleet on one build: a host reporting an older agent gets the
    # self-update queued automatically (see _maybe_auto_update_agent — memoized
    # per host+build, so this costs one string compare on a current fleet).
    _maybe_auto_update_agent(req.host_id, req.agent_version)

    # Agent integrity (Tier 1): when the agent reports a self-measurement,
    # compare it against this host's sealed baseline (trust-on-first-use) and
    # quarantine on mismatch. evaluate() never raises, so integrity can't break
    # the heartbeat path. Quarantine is enforced in poll_agent_tasks below.
    from backend import agent_integrity
    if req.measurements is not None:
        agent_integrity.evaluate(req.host_id, req.measurements)
    else:
        # No manifest on this heartbeat. Harmless for an agent that never
        # measured, but a host that HAS a sealed baseline and stops reporting is
        # a compromised agent trying to evade the check by dropping the field —
        # note_missing() quarantines it once the omission outlives the grace
        # window. Never raises.
        agent_integrity.note_missing(req.host_id)

    # Persist the latest fleet-health reading if this heartbeat carried metrics
    # (newer agents attach them ~once per SYSIBLE_METRICS_INTERVAL, including
    # failed/sysd/oom so the dashboard can render health without a live probe).
    # Best-effort: a malformed payload or a transient write error must never fail
    # the heartbeat itself - a miss just means that host gets live-probed next
    # sweep, and a 500 here would spam the agent log. Any extra keys an older
    # agent still sends alongside these are simply ignored.
    if req.metrics:
        def _num(key, cast):
            v = req.metrics.get(key)
            return None if v is None else cast(v)
        _mts = time.time()
        try:
            upsert_host_health(
                req.host_id, _mts,
                _num("disk", int), _num("mem", int), _num("load1", float),
                _num("cores", int), _num("failed", int), _num("oom", int),
                _num("uptime", int),
                (req.metrics.get("sysd") or None),
                (req.metrics.get("mount") or None),
                req.metrics.get("units") or [],
                (req.metrics.get("hyp") or None),
                _num("vms", int),
                (req.metrics.get("vm_names") or []),
            )
        except Exception:
            pass

        # The same reading, appended as history so the host page can draw it
        # over time. host_health above is ONE row per host, overwritten on every
        # heartbeat, which can only ever answer "right now"; this is the series
        # behind the CPU / memory / load / disk charts. Separate try: a failure
        # to append a sample must not cost the fleet-health row (or the reverse),
        # and neither may fail the heartbeat.
        try:
            insert_metric_sample(req.host_id, _mts, req.metrics)
        except Exception:
            pass
        # Keep the series bounded. Gated on elapsed time, not on every heartbeat:
        # at fleet scale this path runs once per host per interval, and the
        # compaction is a whole-table pass. See _maybe_compact_metrics.
        _maybe_compact_metrics(_mts)

    # Catch up already-enrolled agents that predate SSH auto-enrollment.
    # Heartbeats are frequent, so gate on the cheap state read first:
    # only when a host has *never* been attempted (state is None) do we
    # pay for the agent lookup + queue. Once set (pending/enabled/
    # sshd_missing/error) this is a single small file read and returns.
    if get_agent_ssh_state(req.host_id) is None:
        agent = _find_agent(req.host_id)
        if agent:
            _maybe_enroll_agent_ssh(
                req.host_id,
                agent.get("hostname"),
                req.ip or agent.get("ip"),
                agent.get("environment"),
            )

    return {
        "status": "ok"
    }


# =========================================================
# TASK QUEUE
# =========================================================
# Become-passwords (sudo passwords for password-sudo hosts) are held ONLY in
# this process's memory, keyed by task id, and never written to the DB or
# logged. They're handed to the host's authenticated agent exactly once when
# it polls for the task, then deleted; a TTL sweep drops any that were never
# collected (e.g. an offline host) so a password can't linger.
# Task kinds that are background/internal reads, not operator actions -
# kept out of the activity feed (e.g. the User & Group panel's user-list
# sync that fires automatically after any change).
_NON_LOGGED_KINDS = {"sync_users", "ssh_enable", "ssh_grant", "ssh_revoke"}

_PENDING_BECOME = {}            # task_id -> {"password": str, "expiry": float}
_PENDING_BECOME_LOCK = threading.Lock()
_BECOME_TTL_S = 300

# task_id -> expiry, for tasks whose caller promised root. Same RAM-only,
# take-once delivery as the become-password beside it, and for the same reason:
# it is per-dispatch, worthless after the agent has collected it, and not worth
# a schema migration on every existing install to carry.
_PENDING_WANT_ROOT = {}
_PENDING_WANT_ROOT_LOCK = threading.Lock()

# Serializes the agent-enrollment critical section. Enrollment validates a
# single-use token, then (separately) consumes it; without this lock two
# concurrent requests carrying the SAME token can both pass validation before
# either consumes it (a TOCTOU race), letting one leaked bundle enroll more
# than one host and slip past the host cap. Enrollment is infrequent and the
# controller is single-process, so a coarse lock here is cheap and correct.
_ENROLL_LOCK = threading.Lock()

# Re-enroll (enroll-token reuse within the grace window) hardening. The enroll
# token is a bearer credential baked into the downloadable bundle, so a leaked
# token could otherwise be replayed to re-bind an existing host_id — minting a
# fresh agent_secret (locking out the real host and handing the attacker its
# queued tasks) and clearing a prior admin revocation. A host that is still
# actively heartbeating within this window has its identity and never needs to
# re-enroll, so a re-bind against a live host is treated as a takeover attempt.
try:
    _REENROLL_LIVE_HOST_GRACE_S = int(os.getenv("SYSIBLE_REENROLL_LIVE_HOST_GRACE_S", "300"))
except ValueError:
    _REENROLL_LIVE_HOST_GRACE_S = 300

# Require proof-of-possession (current agent_secret) or an admin reissue token before
# re-binding an ALREADY-ENROLLED host_id. Default ON — this closes the offline-host
# takeover where a bearer enroll-token holder overwrites a host's credential. It can be
# set to "0" as a temporary escape hatch during a fleet migration that predates the
# reissue flow, but leaving it off re-opens the takeover, so keep it on in production.
_ENROLL_REQUIRE_REBIND_AUTH = os.getenv("SYSIBLE_ENROLL_REQUIRE_REBIND_AUTH", "1") != "0"

# Reclaim tasks stuck in 'dispatched' (the host was handed the command but its
# result never came back — lost in transit, or the agent died on receipt) so they
# reach a terminal 'timed_out' state with a synthetic result instead of living
# forever. Well beyond the agent's 300s command timeout + the 300s become TTL, so
# a legitimately-long task is never reclaimed early. NOT re-queued (see
# db.reclaim_stale_tasks): at-most-once, to avoid double-running a privileged
# command whose result was merely lost.
_TASK_RECLAIM_SECONDS = int(os.getenv("SYSIBLE_TASK_RECLAIM_SECONDS", "900"))


def _task_reclaim_loop():
    import time as _t
    _first = True
    while True:
        # Reclaim once at startup BEFORE the first sleep: a command dispatched
        # seconds before a backend restart would otherwise sit "in progress" for up
        # to the reclaim window (default 15 min) before being marked timed_out.
        if not _first:
            _t.sleep(60)
        _first = False
        try:
            n = reclaim_stale_tasks(_TASK_RECLAIM_SECONDS)
            if n:
                print(f"[controller] reclaimed {n} stale task(s) as timed_out")
        except Exception:
            pass


if _background_loops_enabled():
    threading.Thread(target=_task_reclaim_loop, name="sysible-task-reclaim",
                     daemon=True).start()


# The syslog offload. Its own module decides whether it has anything to do: with
# no collector configured the thread costs one wait per poll interval, and
# starting it unconditionally means enabling the feature does not need a restart.
if _background_loops_enabled():
    from backend import log_forward as _log_forward
    _log_forward.start()


def _sweep_become(now=None):
    now = now or time.time()
    with _PENDING_BECOME_LOCK:
        for tid in [t for t, v in _PENDING_BECOME.items() if v["expiry"] < now]:
            _PENDING_BECOME.pop(tid, None)


def _store_become(task_id, password):
    if not password:
        return
    _sweep_become()
    with _PENDING_BECOME_LOCK:
        _PENDING_BECOME[task_id] = {"password": password, "expiry": time.time() + _BECOME_TTL_S}


def _take_become(task_id):
    with _PENDING_BECOME_LOCK:
        rec = _PENDING_BECOME.pop(task_id, None)
    return rec["password"] if rec else None


def _sweep_want_root(now=None):
    now = now or time.time()
    with _PENDING_WANT_ROOT_LOCK:
        for tid in [t for t, e in _PENDING_WANT_ROOT.items() if e < now]:
            _PENDING_WANT_ROOT.pop(tid, None)


def _store_want_root(task_id):
    _sweep_want_root()
    with _PENDING_WANT_ROOT_LOCK:
        _PENDING_WANT_ROOT[task_id] = time.time() + _BECOME_TTL_S


def _take_want_root(task_id):
    with _PENDING_WANT_ROOT_LOCK:
        return _PENDING_WANT_ROOT.pop(task_id, None) is not None


_AGENT_ENV_FILE = "/opt/sysible-agent/sysible_agent.env"


def _normalize_controller_url(raw) -> str:
    """Validate + normalize a NEW controller address to `scheme://host:port`.

    Accepts a bare host ("10.0.0.5"), host:port, or a full URL; defaults the scheme
    to https and the port to 9000 when omitted (the agent-API default). Rejects
    empty/garbage so a typo can't push a broken SYSIBLE_CONTROLLER to the fleet."""
    from urllib.parse import urlparse
    s = str(raw or "").strip()
    if not s:
        raise HTTPException(status_code=400, detail="new_url is required.")
    if "://" not in s:
        s = "https://" + s          # default scheme
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="new_url must be http:// or https://.")
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="new_url must include a host (IP or hostname).")
    # Host char whitelist (IPv4 / hostname). Keeps the value shell-safe for the
    # re-point command below (no quoting surprises when it lands on the agent).
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise HTTPException(status_code=400, detail="new_url host contains invalid characters.")
    try:
        port = parsed.port          # raises ValueError on a non-numeric port
    except ValueError:
        raise HTTPException(status_code=400, detail="new_url port must be a number.")
    if port is None:
        port = 9000                 # default agent-API port
    if not (1 <= port <= 65535):
        raise HTTPException(status_code=400, detail="new_url port is out of range.")
    return f"{parsed.scheme}://{host}:{port}"


def _repoint_command(new_url: str) -> str:
    """Shell command run on each agent to re-point it at `new_url`.

    Mirrors migrate_agent.sh's update_env: rewrite SYSIBLE_CONTROLLER in the installed
    env file in place when the key is present, append it when absent, re-tighten the
    mode, then restart the service so the agent reconnects to the new controller.
    `new_url` is already normalized/whitelisted, so it's safe to embed."""
    return (
        f'set -e; ENV_FILE={_AGENT_ENV_FILE}; '
        f'if grep -q "^SYSIBLE_CONTROLLER=" "$ENV_FILE"; then '
        f'sed -i "s#^SYSIBLE_CONTROLLER=.*#SYSIBLE_CONTROLLER={new_url}#" "$ENV_FILE"; '
        f'else echo "SYSIBLE_CONTROLLER={new_url}" >> "$ENV_FILE"; fi; '
        f'chmod 600 "$ENV_FILE"; systemctl restart sysible-agent'
    )


@app.post("/controller/migrate-agents",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def migrate_agents_route(body: dict = Body(...), acting: str = Depends(acting_admin_name)):
    """Same-identity migration: re-point selected agents at a NEW controller address.

    For an IP change, DNS cutover, or failover to a restored/replica controller that
    SHARES this controller's database, each selected agent only needs its
    SYSIBLE_CONTROLLER address rewritten and the service restarted — exactly what
    agent_bundle.py's migrate_agent.sh does. The agent keeps its host_id/agent_secret
    and re-attaches to the same identity on the new box (no re-enroll).

    Body: {"new_url": "<ip/host[:port]>", "host_ids": ["..."]}. `new_url` is validated
    and normalized to scheme://host:port (default https / 9000).

    Note: the re-point task's final step restarts the agent, which tears it down before
    it can report the task result back — so a task with no returned result is EXPECTED
    here, not a failure. The real signal of success is the host checking in again
    against the new controller. Superuser-gated and audited like the other
    controller-wide superuser actions."""
    new_url = _normalize_controller_url((body or {}).get("new_url"))
    host_ids = (body or {}).get("host_ids") or []
    if not isinstance(host_ids, list) or not host_ids:
        raise HTTPException(status_code=400, detail="host_ids must be a non-empty list.")

    command = _repoint_command(new_url)
    results = []
    dispatched = 0
    for raw_id in host_ids:
        hid = str(raw_id)
        agent = _find_agent(hid)
        if not agent:
            results.append({"host_id": hid, "hostname": None, "ok": False, "error": "Unknown host_id"})
            continue
        hostname = agent.get("hostname") or hid
        try:
            # Reuse the SAME low-level enqueue helper queue_agent_task() uses
            # (queue_task). This is a controller-issued fleet operation — like SSH
            # auto-enroll / user sync — so it enqueues directly rather than re-entering
            # the HTTP dispatch endpoint. run_as=None => the agent runs it in its own
            # (root) context, which it must, to edit /opt/sysible-agent and restart its
            # own systemd service.
            queue_task(hid, command, "command", run_as=None)
            # Audit per host under the acting superuser: this is authorization-relevant
            # (it changes which controller the host trusts and reports to).
            log_activity(acting, hostname,
                         f"Migrate agent → {new_url} (re-point SYSIBLE_CONTROLLER + restart)",
                         command)
            results.append({"host_id": hid, "hostname": hostname, "ok": True})
            dispatched += 1
        except Exception as e:  # pragma: no cover - defensive; one host can't sink the batch
            results.append({"host_id": hid, "hostname": hostname, "ok": False, "error": str(e)})

    log_admin_audit("agents_migrated", acting,
                    f"re-pointed {dispatched}/{len(host_ids)} agent(s) to {new_url}")
    return {"results": results, "dispatched": dispatched, "new_url": new_url}


@app.post("/agents/{host_id}/tasks", dependencies=[Depends(require_api_key)])
def queue_agent_task(host_id: str, body: TaskCreateRequest, request: Request):

    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    # RBAC: tag the task with the initiating admin's username, taken from
    # their login token (NOT from any client-supplied field), so the agent
    # runs the command as that matching local user under the host's own
    # sudo policy. A present-but-invalid/expired token is rejected. No token
    # at all => an internal/controller-issued task (e.g. SSH auto-enroll,
    # user sync) that runs as the agent itself (root).
    run_as = None
    token = request.headers.get("X-Sysible-Admin-Token")
    if token:
        admin = resolve_admin_token(token)
        if not admin:
            raise HTTPException(status_code=401, detail="Invalid or expired admin token")
        # Read-only 'auditor' accounts can never dispatch a command to a host.
        # Enforced here (front-end independent) so it holds for the web console
        # or a hand-crafted API call alike.
        if admin.get("role") == "auditor":
            raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
        run_as = admin["username"]

    task_id = queue_task(host_id, body.command, body.kind, run_as=run_as)

    # Become-password (for password-sudo hosts): RAM only, keyed to this task,
    # delivered to the agent on its next poll. Never stored in the DB/log.
    if run_as and body.become_password:
        _store_become(task_id, body.become_password)
    # Only meaningful on the RBAC path: without run_as the agent is already
    # running the task in its own root context, so there is nothing to elevate.
    if run_as and body.want_root:
        _store_want_root(task_id)

    # Activity feed: record who did what, where — UNCONDITIONALLY of run_as, so a
    # key-only (no admin token) dispatch, which the agent runs as ROOT, can no
    # longer land on a host completely unattributed and untraceable. Attribution:
    # the initiating admin when a token was presented, else 'api-key' for a
    # machine/key-only call. An operator (run_as set) may still suppress the
    # per-host row via body.log=False — the BFF does this for a grouped multi-host
    # run and writes ONE summary via /activity — but a key-only caller cannot use
    # log=False to silence the audit of a root command. Genuine controller-internal
    # reads (sync_users, ssh_* — the background probes) stay out of the feed as
    # before via _NON_LOGGED_KINDS.
    if body.kind not in _NON_LOGGED_KINDS:
        # An unattended scheduled run has no operator token by design — it fires at
        # 02:00 with nobody logged in — so it used to land here as a nameless
        # 'api-key' row, indistinguishable from any other key-only call, and the
        # console's "what did people do" view hid it. It is now attributed to
        # 'schedule', but ONLY for the loopback caller: the co-located BFF is what
        # runs the scheduler, and a key-holder off the network must not be able to
        # dress its own dispatch up as one of the controller's own schedules.
        scheduled = bool(getattr(body, "scheduled", False)) and _internal_caller(request)
        actor = run_as or ("schedule" if scheduled else "api-key")
        should_log = body.log if run_as else True
        if should_log:
            desc = body.description or _describe_command(body.command)
            log_activity(actor, get_agent_hostname(host_id), desc, body.command,
                         source=_classify_activity(body.command, desc, bool(run_as),
                                                   scheduled=scheduled))

    return {
        "task_id": task_id,
        "status": "queued"
    }


@app.post("/activity", dependencies=[Depends(require_api_key)])
def post_activity_route(body: ActivityLogRequest, request: Request):
    """Record ONE attributed activity entry. The web console uses this to log a
    single grouped summary for a multi-host tool run (e.g. "List disks · dev1,
    prod1, prod2") instead of one near-identical row per host. Attributed to the
    caller's admin token; read-only auditors are refused."""
    token = request.headers.get("X-Sysible-Admin-Token")
    admin = resolve_admin_token(token) if token else None
    # The scheduler writes ONE summary row per run ("Nightly patching · 9/10
    # hosts succeeded · 1 offline") and has no operator token to present: it
    # fires at 02:00 with nobody logged in. Accepted only from the loopback
    # caller — the co-located BFF that runs it — and recorded as 'schedule',
    # never as a person. A key-holder off the network gets the 401 below.
    scheduled = bool(getattr(body, "scheduled", False))
    if not admin and not (scheduled and _internal_caller(request)):
        raise HTTPException(status_code=401, detail="A login token is required for this action.")
    if admin and admin.get("role") == "auditor":
        raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
    # Bound the free-text fields — this is a one-line summary, not a payload.
    desc = (body.description or "").strip()[:200]
    if not desc:
        raise HTTPException(status_code=400, detail="description required")
    if admin:
        # An admin token resolved, so this is unambiguously a person.
        log_activity(admin["username"], (body.host or "")[:200], desc, "", source="user")
    else:
        log_activity("schedule", (body.host or "")[:200], desc, "", source="schedule")
    return {"ok": True}


def _build_agent_update_command():
    """(version, command) that updates a managed host's agent in place. The
    controller's current host_agent/agent.py is shipped inline (base64) so the
    task needs no extra fetch/credentials, decoded over the installed agent.py,
    py_compiled as a guard (a corrupt transfer leaves the old agent untouched),
    then the agent service is restarted OUT OF BAND (a scheduled transient unit
    / detached shell) so the task can report success before the agent bounces -
    a plain `systemctl restart` would kill the agent process running this task."""
    import base64
    import gzip
    import shlex
    from backend.agent_bundle import (AGENT_SOURCE_FILE, _AGENT_INSTALL_DIR,
                                      _SERVICE_NAME, agent_version_of)

    src = AGENT_SOURCE_FILE.read_text(encoding="utf-8")
    # GZIP before base64: agent.py is now ~117 KB, whose raw base64 (~156 KB)
    # exceeds Linux's MAX_ARG_STRLEN (128 KB) single-argument limit. The agent
    # runs this command inline via `sh -c '<command>'`, so a 156 KB command fails
    # with "Argument list too long" BEFORE it writes anything — the self-update
    # silently no-op'd on every host once the file grew past ~96 KB. gzip -9 drops
    # the payload to ~40 KB, well under the limit, and `gzip -d` is universal.
    b64 = base64.b64encode(gzip.compress(src.encode("utf-8"), 9)).decode("ascii")
    # Match what the agent reports post-update (AGENT_VERSION normalizes the
    # baked controller-URL default out before hashing) so rollout tracking and
    # the "updated to X" message agree with the fleet's heartbeat version.
    ver = agent_version_of(src)
    install = f"{_AGENT_INSTALL_DIR}/agent.py"
    svc = _SERVICE_NAME
    # The out-of-band restart must be BULLETPROOF — it's the only thing that makes
    # the on-disk update take effect. Earlier it used a FIXED transient-unit name
    # (--unit=sysible-agent-selfupdate); once that name lingered from a prior run
    # (or the unit tripped systemd's start-limit after repeated restarts),
    # systemd-run failed AND the in-cgroup `setsid` fallback got killed when the
    # service stopped — so the file was replaced but the process never reloaded,
    # on every host. Now: no fixed name (auto-named, never collides), clear any
    # start-limit lockout first, and use a detached transient unit that survives
    # the restart. The agent also self-heals by re-execing when its on-disk source
    # changes, so even if this restart is lost the new build loads within ~10s.
    restart = f"systemctl reset-failed {svc} 2>/dev/null; systemctl restart {svc}"
    cmd = (
        "set -e\n"
        f"nf={install}.new\n"
        f"printf '%s' '{b64}' | base64 -d | gzip -d > \"$nf\"\n"
        "python3 -m py_compile \"$nf\"\n"
        f"mv -f \"$nf\" {install}\n"
        "if command -v systemd-run >/dev/null 2>&1; then\n"
        f"  systemd-run --collect --on-active=3 /bin/sh -c {shlex.quote(restart)} </dev/null >/dev/null 2>&1 "
        f"|| setsid /bin/sh -c 'sleep 3; {restart}' </dev/null >/dev/null 2>&1 &\n"
        "else\n"
        f"  setsid /bin/sh -c 'sleep 3; {restart}' </dev/null >/dev/null 2>&1 &\n"
        "fi\n"
        f"echo \"sysible-agent updated to {ver}; restarting\"\n"
    )
    return ver, cmd


@app.post("/agents/update", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def update_agents_route(request: Request):
    """Push the controller's current agent to every managed host over the
    existing task channel: queue a self-update command (runs as root on the
    host - no run_as, so it isn't gated on an operator's local account) on each
    agent. Agents apply it on their next poll and restart with the new code.
    Superuser-only. Offline agents pick it up whenever they next check in."""
    ver, cmd = _build_agent_update_command()
    from backend import agent_integrity
    queued = 0
    for a in list_agents():
        hid = a.get("host_id")
        if not hid:
            continue
        # A disenrolled/revoked host keeps its row (for history / re-enroll), but
        # its agent_secret is revoked so it can never poll this task, and it is no
        # longer a managed host — don't queue an update it would never apply.
        if a.get("revoked"):
            continue
        try:
            queue_task(hid, cmd, kind="agent-update", run_as=None)
            # The agent's own files (and reported version) will change once it
            # applies this update — that's an expected, controller-initiated
            # change, so open a re-seal window instead of quarantining the host
            # when its next heartbeat diverges from the sealed baseline.
            agent_integrity.mark_updating(hid)
            queued += 1
        except Exception:
            pass

    # Attribute the bulk action in the activity feed (single entry, no command
    # text - it's a 50KB base64 blob, and the agent log deliberately omits it).
    token = request.headers.get("X-Sysible-Admin-Token")
    actor = "controller"
    if token:
        admin = resolve_admin_token(token)
        if admin:
            actor = admin.get("username", "controller")
    try:
        log_activity(actor, f"{queued} host(s)",
                     f"Pushed agent update ({ver}) to all managed hosts", "")
    except Exception:
        pass

    return {"queued": queued, "version": ver,
            "message": f"Agent update queued for {queued} host(s). "
                       "Each applies it on its next check-in and restarts."}


# --- automatic agent updates ------------------------------------------------
# An agent whose build differs from the controller's is out of date, and leaving
# it that way means a fleet slowly drifts onto mixed builds until somebody
# remembers to click "Update agents". The heartbeat already tells us each host's
# build on every check-in, so that is the natural place to close the gap: when a
# host reports a version that isn't ours, queue the same self-update the manual
# push sends. Offline hosts are handled for free — they get it on the heartbeat
# after they come back.
#
# The dangerous failure mode is a host that can never finish the update: agents
# heartbeat every ~1.5s, so a naive "version differs -> queue" would enqueue
# thousands of tasks a minute forever. Hence the per-host memo below: at most one
# queued update per host per TARGET BUILD, and a cooldown before re-trying that
# same build, so a host that keeps failing costs one task every half hour instead
# of one per second.
_AGENT_AUTO_UPDATE = os.environ.get("SYSIBLE_AGENT_AUTO_UPDATE", "1") == "1"
_AGENT_AUTO_UPDATE_RETRY_S = int(os.environ.get("SYSIBLE_AGENT_AUTO_UPDATE_RETRY_S", "1800"))
_auto_update_sent = {}          # host_id -> (target_version, queued_at)
_auto_update_lock = threading.Lock()


def _auto_update_should_queue(host_id: str, target: str) -> bool:
    """True at most once per host per target build, then again only after the
    retry cooldown. Holds the lock for a dict read/write only."""
    now = time.time()
    with _auto_update_lock:
        prev = _auto_update_sent.get(host_id)
        if prev and prev[0] == target and (now - prev[1]) < _AGENT_AUTO_UPDATE_RETRY_S:
            return False
        _auto_update_sent[host_id] = (target, now)
        return True


def _maybe_auto_update_agent(host_id: str, reported: str | None) -> None:
    """Queue an agent self-update for a host running an older build. Called from
    the heartbeat, so it must be cheap and must NEVER raise: a failure here is a
    missed update, but an exception would fail the heartbeat itself and take the
    host offline in the console."""
    if not _AGENT_AUTO_UPDATE or not reported:
        return
    try:
        target = _current_agent_version()
        # No target (unreadable agent source) or already current → nothing to do.
        # The cheap comparison comes FIRST: this runs on every heartbeat of every
        # host, and for a healthy fleet it must cost one string compare.
        if not target or reported == target:
            return
        agent = _find_agent(host_id)
        # A revoked/disenrolled host keeps its row but is no longer managed, and
        # its secret can't poll the task anyway.
        if not agent or agent.get("revoked"):
            return
        if not _auto_update_should_queue(host_id, target):
            return
        _, cmd = _build_agent_update_command()
        queue_task(host_id, cmd, kind="agent-update", run_as=None)
        # The agent's files and reported version change as a result — an expected,
        # controller-initiated change, so open a re-seal window rather than
        # quarantining the host when its next measurement diverges.
        from backend import agent_integrity
        agent_integrity.mark_updating(host_id)
        log_activity("controller", agent.get("hostname") or host_id,
                     f"Auto-updating agent {reported} \u2192 {target}", "",
                     source="automation")
    except Exception:
        # Best-effort by design; the next heartbeat retries after the cooldown.
        pass


def _current_agent_version():
    """Short hash of the controller's CURRENT host_agent/agent.py — the build an
    'update agents' push would deliver. Agents report theirs on heartbeat, so a
    mismatch means the agent is out of date. The per-host baked controller-URL
    default is normalized out the same way the agent computes AGENT_VERSION —
    otherwise every enrolled agent (whose bundle patched that line) would look
    permanently outdated."""
    from backend.agent_bundle import AGENT_SOURCE_FILE, agent_version_of
    try:
        return agent_version_of(AGENT_SOURCE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _is_container():
    """True when the controller runs from the Docker image rather than a host
    install. The image sets SYSIBLE_CONTAINER=1; /.dockerenv is the fallback."""
    v = (os.getenv("SYSIBLE_CONTAINER") or "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    try:
        return os.path.exists("/.dockerenv")
    except Exception:
        return False


def _container_update_hint():
    """The message the console shows for updating a CONTAINERIZED controller. It
    can't self-update from inside the browser (no Docker socket, no git creds by
    design), so the update runs on the DOCKER HOST. The reference stack BUILDS the
    image from source, so the correct update is a REBUILD — `docker compose pull`
    does nothing when there's no registry image. The /data volume is preserved.

    NAME THE CLI THE HOST ACTUALLY HAS. This used to say `sysible_controller
    update`, which is the NATIVE install's self-update: it lives in
    /usr/local/bin only after install_sysible.sh has run, and it works by
    rsyncing a git checkout into /opt/sysible — neither of which is true of a
    container deployment. A containerized host has `sysiblectl` (linked by the
    platform installer), and `sysiblectl controller update` is the rebuild +
    recreate this message is describing. `sysible_controller` DOES exist inside
    the image, which made the wrong name doubly confusing: it is there, and its
    `update` is the one subcommand that cannot work there."""
    return ("A containerized controller updates on the DOCKER HOST, not from the browser.\n"
            "The reference stack builds the image from source, so update = rebuild:\n"
            "  sudo sysiblectl controller update   # git pull + rebuild + recreate\n"
            "  sudo sysiblectl update all          # ... or every Sysible product at once\n"
            "or manually from the repo checkout:\n"
            "  git pull --ff-only\n"
            "  docker compose up -d --build\n"
            "(Deploying a pre-built registry image instead? Use `docker compose pull && up -d`.)\n"
            "Your data (the /data volume) is preserved across the recreate.")


def _controller_update_available():
    """Best-effort: is the deployed controller behind its git remote? Reads the
    install checkout path from <base>/.install_src (written at install time),
    fetches, and counts commits behind. Never raises — returns a dict the UI can
    render, with checked=False + a reason when it can't tell (no git, no network,
    private-repo auth, etc.)."""
    import os as _os
    import subprocess as _sp
    # A containerized controller has no git checkout to compare — it's updated by
    # pulling a new image. Report that plainly instead of a scary git error.
    if _is_container():
        ver = None
        try:
            from version import VERSION as _V
            ver = _V
        except Exception:
            ver = None
        return {"checked": False, "container": True, "current": ver,
                "reason": "Running from a container image — update on the Docker host "
                          "(`sysiblectl controller update`, i.e. rebuild + recreate), "
                          "not in place."}
    base = _os.getenv("SYSIBLE_HOME", "/opt/sysible")
    try:
        src = open(_os.path.join(base, ".install_src")).read().strip()
    except Exception:
        return {"checked": False, "reason": "install source unknown (.install_src missing)"}
    if not src or not _os.path.isdir(_os.path.join(src, ".git")):
        return {"checked": False, "reason": "install source is not a git checkout"}

    # Use `git ls-remote` — a READ-ONLY remote query that writes no refs and
    # fetches no objects — instead of `git fetch`. A `git fetch` in the live
    # deployment repo (a) collides with the self-update pull and (b), when killed
    # (timeout / cancelled request / restart), strands *.lock files under
    # .git/refs that then break every later ref update ("cannot lock ref ...
    # .lock: File exists" → "reference already exists"), wedging self-update.
    # ls-remote can't do either, so the periodic check is safe. Bounded so the
    # endpoint (which also carries the instant agent counts) returns promptly.
    tmo = float(os.getenv("SYSIBLE_UPDATE_FETCH_TIMEOUT", "8"))

    def _git(*args, timeout=8):
        return _sp.run(["git", "-C", src, "-c", f"safe.directory={src}", *args],
                       capture_output=True, text=True, timeout=timeout)
    try:
        cur_full = _git("rev-parse", "HEAD").stdout.strip()
        cur = cur_full[:7]
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        up = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").stdout.strip()
        if not up or "/" not in up:
            return {"checked": False, "reason": "no upstream branch configured",
                    "current": cur, "branch": branch}
        remote, rbranch = up.split("/", 1)
        ls = _git("ls-remote", remote, rbranch, timeout=tmo)
        if ls.returncode != 0:
            # Surface the ACTUAL git error (auth prompt, unknown host, TLS, proxy,
            # permission denied…) so the operator can act on it, instead of a generic
            # "network or auth". Trimmed and single-lined for the UI.
            detail = " ".join((ls.stderr or ls.stdout or "").split())[:200]
            return {"checked": False,
                    "reason": f"git ls-remote {remote} {rbranch} failed"
                              + (f": {detail}" if detail else " (network or auth)"),
                    "current": cur, "branch": branch}
        remote_sha = (ls.stdout.split() or [""])[0].strip()
        if not remote_sha:
            return {"checked": False, "reason": "remote branch not found on origin",
                    "current": cur, "branch": branch}
        available = bool(cur_full) and remote_sha != cur_full
        return {"checked": True, "available": available, "current": cur,
                "latest": remote_sha[:7], "branch": branch}
    except Exception as e:
        return {"checked": False, "reason": str(e)[:120]}


@app.get("/update-status", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def update_status_route():
    """Whether the CONTROLLER (git-behind) and AGENTS (build-hash mismatch) have a
    software update available. Superuser-only. The git check does a live fetch, so
    call it on demand, not on a poll."""
    cur_ver = _current_agent_version()
    # Exclude revoked/disenrolled hosts: they keep their row but aren't managed
    # agents anymore, so they must not count as "outdated" or in the fleet total.
    agents = [a for a in list_agents() if not a.get("revoked")]
    outdated = [{"host_id": a.get("host_id"), "hostname": a.get("hostname"),
                 "agent_version": a.get("agent_version")}
                for a in agents if cur_ver and a.get("agent_version") and a.get("agent_version") != cur_ver]
    unknown = sum(1 for a in agents if not a.get("agent_version"))

    controller = _controller_update_available()
    # A "git up to date" verdict compares the on-disk checkout to its remote — it
    # says NOTHING about whether the RUNNING backend process actually loaded that
    # code. If a previous update pulled (or was pulled manually) but the service
    # never restarted, the box serves stale code while this card would otherwise
    # read "up to date", so on-demand actions (regenerate cert, mint bundle) run
    # the OLD path and appear to "do nothing". Fold in build_info.restart_needed so
    # the console flags the pending restart instead of falsely reporting current.
    try:
        from backend import build_info
        _bi = build_info.info()
        if _bi.get("restart_needed"):
            controller["restart_needed"] = True
            controller["running_commit"] = _bi.get("commit_short") or _bi.get("commit")
            controller["message"] = ("Code on disk was updated but the controller backend "
                                      "hasn't restarted to load it — restart sysible-backend "
                                      "to apply the pulled update.")
    except Exception:
        pass

    return {
        "controller": controller,
        "agents": {"current_version": cur_ver, "total": len(agents),
                   "outdated": outdated, "outdated_count": len(outdated),
                   "unknown_count": unknown,
                   # With auto-update on, an outdated agent is a host that hasn't
                   # checked in (or applied it) YET, not one waiting on an
                   # operator — the console says so rather than nagging.
                   "auto_update": _AGENT_AUTO_UPDATE,
                   "auto_update_retry_s": _AGENT_AUTO_UPDATE_RETRY_S},
    }


# The controller's OWN read-only sweeps, recognised by a stable fragment of the
# command each client/_api_dispatch.py builder emits. They run on every dashboard
# load, against every host, so they dominate the activity feed — and with no
# description they all read "ran a command", which is how a fleet-wide audit log
# ends up saying nothing at all.
#
# Matching on a fragment (rather than requiring every call site to remember a
# description) means a caller that forgets one still gets something real.
# tests/test_activity_descriptions.py walks every cmd_* builder and fails if one
# stops matching, so a reworded command can't silently fall back to the generic
# phrase again.
_COMMAND_SIGNATURES = (
    ("POSTURE|",                        "collected host posture", "automation"),
    ("mgr=unknown; total=0; sec=0",     "checked for available package updates", "automation"),
    ("disk_detail=$(df -hPT",           "ran a fleet health check", "automation"),
    ("disk=$(df -P",                    "collected host metrics", "automation"),
    ("== Identity ==",                  "collected support information", None),
    ("sosreport",                       "generated an sos report", None),
    ("journalctl",                      "read the system journal", None),
    ("systemctl --failed",              "listed failed services", None),
    ("df -hT",                          "checked disk usage", None),
    ("free -",                          "checked memory use", None),
    ("uptime",                          "checked uptime", None),
)

# Shell scaffolding that says nothing about what a script DOES; skipped when
# summarising so "ran a 24-line script (export, if)" doesn't happen.
_NOISE_TOKENS = {
    "export", "if", "then", "else", "elif", "fi", "for", "do", "done", "while",
    "case", "esac", "set", "cd", "echo", "printf", "true", "false", ":", "{", "}",
    "(", ")", "#", "local", "return", "exit", "trap", "shift", "read", "eval",
}


def _script_programs(command: str, want=3):
    """The distinctive programs a script actually invokes, in order of first use."""
    seen = []
    for raw in command.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Walk the words so `if command -v dnf` yields "dnf", not "if".
        for word in line.replace(";", " ").replace("|", " ").replace("&", " ").split():
            w = word.strip("`'\"()${}")
            if not w or w in _NOISE_TOKENS or "=" in w or w.startswith("-"):
                continue
            if w in ("command", "sudo", "sh", "bash", "-c", "timeout", "nohup", "env"):
                continue
            if w not in seen:
                seen.append(w)
            break                      # one program per line is enough
        if len(seen) >= want:
            break
    return seen[:want]


def _describe_command(command: str) -> str:
    """Human description when a caller didn't supply one.

    Never echoes raw code into the feed — but "ran a command" for everything
    multi-line was worse than useless: the audit log became a wall of identical
    rows with no way to tell a posture sweep from someone running a script as
    root. A known probe gets its real name; anything else gets its shape and the
    programs it calls, e.g. "ran a 24-line script (systemctl, find, awk)".
    """
    c = (command or "").strip()
    if not c:
        return "ran a command"
    for fragment, text, _src in _COMMAND_SIGNATURES:
        if fragment in c:
            return text
    lines = [l for l in (ln.strip() for ln in c.splitlines()) if l and not l.startswith("#")]
    first = lines[0] if lines else ""
    if len(lines) == 1 and len(first) <= 80:
        return "ran: " + first
    progs = _script_programs(c)
    shape = "a %d-line script" % len(lines) if len(lines) > 1 else "a command"
    if progs:
        return "ran %s (%s)" % (shape, ", ".join(progs))
    return "ran %s" % shape


def _internal_caller(request: Request) -> bool:
    """Whether this request came from a genuine controller-internal principal —
    the co-located BFF on loopback — rather than an API-key holder off the
    network. Delegates to remote_routes._internal_exec_allowed so there is
    exactly ONE answer to that question in the controller; imported inside the
    function to keep the module import order unchanged."""
    try:
        from backend.remote_routes import _internal_exec_allowed
    except Exception:            # pragma: no cover - remote routes always load
        return False
    return _internal_exec_allowed(request)


def _classify_activity(command: str, description: str, has_identity: bool,
                       scheduled: bool = False) -> str:
    """Where an activity row came from: 'schedule' for an unattended run the
    controller's own scheduler started, 'automation' for its read-only sweeps,
    'user' when an operator identity was attributed, else 'api'.

    Derived server-side — a caller does not get to label its own rows. `scheduled`
    is the one input that comes from the request, and only the loopback caller
    (the co-located BFF, which is what runs the scheduler) is allowed to set it:
    see the internal check at each dispatch route. An operator identity still
    wins, because a schedule run by hand from the console IS that person acting."""
    c = (command or "")
    d = (description or "").strip().lower()
    for fragment, text, src in _COMMAND_SIGNATURES:
        if src == "automation" and (fragment in c or d == text):
            return "automation"
    if has_identity:
        return "user"
    return "schedule" if scheduled else "api"


@app.get("/agents/{host_id}/tasks")
def poll_agent_tasks(host_id: str, agent_secret: str = "",
                     x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    # Prefer the header (kept out of URLs/access logs); fall back to the query
    # param so already-deployed agents keep working.
    verify_agent(host_id, x_agent_secret or agent_secret)

    # Agent integrity: a quarantined host (self-measurement diverged from its
    # sealed baseline) keeps heartbeating but is handed NO work — the soft
    # lockout — so a tampered agent is cut off from dispatch. Enforced here on
    # the controller (the trust anchor). Cleared by an admin resume/rebaseline.
    from backend import agent_integrity
    if agent_integrity.is_quarantined(host_id):
        return {"tasks": [], "quarantined": True}

    tasks = fetch_pending_tasks(host_id)
    # Attach any RAM-held become-password to its task, exactly once. Only this
    # host's authenticated agent reaches here (verify_agent above), so a
    # password for host X is only ever handed to host X.
    for t in tasks:
        pw = _take_become(t.get("id"))
        if pw is not None:
            t["become_password"] = pw
        if _take_want_root(t.get("id")):
            t["want_root"] = True

    return {"tasks": tasks}


@app.post("/agents/{host_id}/tasks/result")
def post_task_result(host_id: str, body: TaskResultRequest):

    if host_id != body.host_id:
        raise HTTPException(status_code=400, detail="host_id mismatch")

    verify_agent(body.host_id, body.agent_secret)

    # The (authenticated) agent may only report on a task that was actually
    # queued for IT - otherwise a valid agent could post results against
    # another host's task_id. An unknown task_id (already pruned, never
    # existed) is rejected too.
    owner = get_task_host(body.task_id)
    if owner is None or owner != body.host_id:
        raise HTTPException(status_code=404, detail="Unknown task for this host")

    applied = submit_task_result(body.task_id, body.host_id, body.result)

    # The tail is superseded the moment the real result lands, and leaving it
    # would have the console show a truncated preview beside the full output.
    from backend.remote_routes import task_progress_done
    task_progress_done(body.task_id)

    # Only act on the FIRST valid result for a dispatched task. A duplicate /
    # retried result (task already 'done') or a result for a never-dispatched
    # task is ignored, so side effects like the SSH-enable registration below
    # can't run twice.
    # The controller's own SSH-terminal auto-enroll command reports back
    # through this same path - intercept its result to register the SSH
    # connection (or record sshd_missing) rather than showing it to the
    # operator as an ordinary command result.
    if applied and get_task_kind(body.task_id) == "ssh_enable":
        _consume_ssh_enable_result(body.host_id, body.result)

    return {
        "status": "recorded" if applied else "ignored"
    }


@app.post("/agents/{host_id}/tasks/{task_id}/progress")
def post_task_progress(host_id: str, task_id: int, body: TaskProgressRequest):
    """What a task has printed so far, while it is still running.

    THE COMMAND OUTPUT USED TO ARRIVE ONCE, AT THE END. An agent runs a package
    upgrade for twenty minutes and says nothing until it is over, so the console
    could only show a spinner -- there was nothing to open, which is exactly
    what was reported about watching an install.

    Same ownership rule as a result: an authenticated agent may only report on a
    task that was queued for IT. Without that a valid agent could write into
    another host's live output, which is read by an operator deciding whether an
    upgrade is going well.

    Kept in memory and never written to the task row: this is a tail that is
    superseded seconds later and made meaningless by the final result, and a
    DB write every two seconds per host is a cost with nothing to show for it.
    """
    verify_agent(host_id, body.agent_secret)
    owner = get_task_host(task_id)
    if owner is None or owner != host_id:
        raise HTTPException(status_code=404, detail="Unknown task for this host")
    from backend.remote_routes import task_progress_push
    task_progress_push(task_id, host_id, body.stdout, body.stderr)
    return {"ok": True}


@app.get("/agents/{host_id}/tasks/{task_id}/progress",
         dependencies=[Depends(require_api_key)])
def get_task_progress(host_id: str, task_id: int):
    """The console's side of the same thing, through the controller's own API
    key — the agent secret authenticates writes, never reads."""
    from backend.remote_routes import task_progress_read
    got = task_progress_read(task_id, host_id)
    if got is None:
        return {"running": False, "stdout": "", "stderr": "", "ts": None}
    return {"running": True, **got}


# =========================================================
# AGENT-HOSTED PTY (Option B): the agent runs the shell locally and streams it
# to the controller over these outbound calls, so terminals work with no inbound
# SSH to the host. Authenticated by the per-host agent secret. See
# backend/remote_routes.py for the controller-side session buffers.
# =========================================================
@app.post("/agents/{host_id}/pty/{session_id}/output")
def pty_output(host_id: str, session_id: str, body: PtyOutputRequest):
    verify_agent(host_id, body.agent_secret)
    from backend.remote_routes import pty_push_output
    closed = pty_push_output(session_id, host_id, body.data, body.ended)
    return {"ok": True, "closed": closed}


@app.get("/agents/{host_id}/pty/{session_id}/io")
def pty_io(host_id: str, session_id: str, agent_secret: str = "",
           x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    verify_agent(host_id, x_agent_secret or agent_secret)
    from backend.remote_routes import pty_take_input
    msgs, closed = pty_take_input(session_id, host_id, wait=25.0)
    return {"msgs": msgs, "closed": closed}


# =========================================================
# CONFIG BACKUP (Sysible Flashback) — the agent-facing relay.
#
# Hosts never talk to Flashback directly. Flashback's agent API is guarded by ONE
# bearer token and its endpoints take host_id from the caller, so a token on every
# host would let any compromised host read every other host's stored config and
# queue a restore onto it. Instead the agent posts here over the channel it already
# has, the controller authenticates it with verify_agent(), and the host_id used
# downstream is the one from the URL that just authenticated — never a value the
# agent chose. The token stays on the controller.
#
# Every route degrades rather than breaks: an unconfigured or unreachable Flashback
# answers with a reason the agent logs and backs off from, so config backup being
# down never disturbs check-ins or task execution.
# =========================================================
def _flashback_or_503(fn, *a, **kw):
    from backend.flashback import FlashbackUnavailable
    try:
        return fn(*a, **kw)
    except FlashbackUnavailable as e:
        raise HTTPException(status_code=e.status, detail=e.reason)


@app.post("/agents/{host_id}/config-snapshot")
def agent_config_snapshot(host_id: str, body: dict = Body(...),
                          x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """One config snapshot from an enrolled agent, relayed to Flashback."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    files = (body or {}).get("files") or []
    if not isinstance(files, list):
        raise HTTPException(status_code=400, detail="files must be a list")
    # Bound what one host can push. Flashback dedupes by content, but the relay
    # still has to hold the body, and an agent with a mis-set path list could
    # otherwise hand us a filesystem.
    total = sum(len(str(f.get("content_b64") or "")) for f in files if isinstance(f, dict))
    if total > flashback.MAX_SNAPSHOT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"snapshot too large ({total} bytes); the limit is "
                   f"{flashback.MAX_SNAPSHOT_BYTES}. Narrow SYSIBLE_FLASHBACK_PATHS on this host.")
    label = get_agent_hostname(host_id) or host_id
    return _flashback_or_503(flashback.post_snapshot, host_id, label, files)


# On-demand capture. An operator pressing "Back up now" cannot reach the host —
# agents are outbound-only — so the request is parked here and handed to the agent
# on its next config-backup poll (within a minute). Deliberately in memory: it is
# a transient wish, and losing it across a controller restart just means the next
# scheduled capture covers it, which is not worth a schema change.
_CAPTURE_REQUESTS: set = set()
_CAPTURE_LOCK = threading.Lock()
# The same parking lot for whole-machine restore points. A SEPARATE set, not a
# flag on the first one: a config snapshot is a few kilobytes of /etc and a
# restore point is the machine, so an operator who asked for one must never get
# the other by accident.
_POINT_REQUESTS: set = set()


@app.get("/agents/config-poll-times", dependencies=[Depends(require_api_key)])
def agent_config_poll_times():
    """When each agent last asked for config-backup work.

    The console uses this to explain a host that never captures. An agent that
    has NEVER polled is running a build without config backup — which is
    otherwise indistinguishable from "its next check-in hasn't come round yet",
    and that ambiguity is the whole reason "Back up now" could look like it did
    nothing."""
    from backend import flashback
    return {"hosts": get_config_poll_times(),
            # Whether THIS controller can relay snapshots at all. Without it the
            # console can only reason per-agent, so a controller with no Flashback
            # wiring made every host look like a stale agent — and sent the
            # operator off updating agents that were already current.
            "config_backup_configured": flashback.configured(),
            "config_backup_reason": (None if flashback.configured() else
                                     "this controller has no Flashback wiring "
                                     "(SYSIBLE_FLASHBACK_URL / "
                                     "SYSIBLE_FLASHBACK_AGENT_TOKEN unset), so no "
                                     "host can capture — re-run the SLOP installer "
                                     "or set them in the controller's .env")}


@app.post("/agents/{host_id}/request-capture", dependencies=[Depends(require_api_key)])
def request_config_capture(host_id: str):
    """Ask a host to snapshot its config on its next poll."""
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")
    with _CAPTURE_LOCK:
        _CAPTURE_REQUESTS.add(host_id)
    return {"host_id": host_id, "queued": True,
            "detail": "The host will capture on its next check-in (within a minute)."}


@app.post("/agents/{host_id}/request-restore-point",
          dependencies=[Depends(require_api_key)])
def request_restore_point(host_id: str):
    """Ask a host to capture a whole-machine restore point on its next poll.

    Rides the config-backup poll the agent already makes, for the same reason
    "Back up now" does: agents are outbound-only and nothing can reach in.
    """
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")
    with _CAPTURE_LOCK:
        _POINT_REQUESTS.add(host_id)
    return {"host_id": host_id, "queued": True,
            "detail": "The host captures a restore point on its next check-in."}


# --------------------------------------------------------------------------- #
# Restore points — a whole machine, relayed
# --------------------------------------------------------------------------- #
# THE HOST ID COMES FROM THE URL THAT JUST AUTHENTICATED, in every one of
# these, exactly as it does for config snapshots above. These routes move a
# machine's whole filesystem, so the rule earns its keep twice over: an agent
# that could name a host could capture another machine's image, read its
# contents, or be handed one to become.
@app.post("/agents/{host_id}/restore-point/open")
def agent_rp_open(host_id: str, body: dict = Body(default=None),
                  x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    b = body or {}
    # The HOST's name comes from the Controller's own records, never from the
    # agent, and it is kept separate from the name of the POINT. Flashback has
    # to register a host it has not seen, and one string for both meant a point
    # called "before the upgrade" renamed the machine in the console.
    hostname = get_agent_hostname(host_id) or host_id
    return _flashback_or_503(flashback.rp_open, host_id,
                             str(b.get("label") or hostname),
                             roots=str(b.get("roots") or ""),
                             note=str(b.get("note") or ""),
                             host_label=hostname)


@app.post("/agents/{host_id}/restore-point/manifest")
def agent_rp_manifest(host_id: str, body: dict = Body(...),
                      x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    entries = (body or {}).get("entries") or []
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="entries must be a list")
    if len(entries) > flashback.MAX_MANIFEST_ENTRIES:
        raise HTTPException(
            status_code=413,
            detail=f"{len(entries)} entries in one chunk; the limit is "
                   f"{flashback.MAX_MANIFEST_ENTRIES}. Send the manifest in "
                   "smaller pieces.")
    drop = (body or {}).get("drop") or []
    if not isinstance(drop, list):
        raise HTTPException(status_code=400, detail="drop must be a list")
    if len(drop) > flashback.MAX_MANIFEST_ENTRIES:
        raise HTTPException(
            status_code=413,
            detail=f"{len(drop)} paths to drop in one chunk; the limit is "
                   f"{flashback.MAX_MANIFEST_ENTRIES}.")
    # host_id comes from the PATH, which verify_agent just authenticated --
    # never from the body, which is the agent's to write.
    return _flashback_or_503(flashback.rp_manifest,
                             int((body or {}).get("point_id") or 0), entries, drop,
                             host_id=host_id)


@app.post("/agents/{host_id}/restore-point/blobs")
def agent_rp_blobs(host_id: str, body: dict = Body(...),
                   x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    blobs = (body or {}).get("blobs") or []
    if not isinstance(blobs, list):
        raise HTTPException(status_code=400, detail="blobs must be a list")
    total = sum(len(str(b.get("content_b64") or "")) for b in blobs
                if isinstance(b, dict))
    if total > flashback.MAX_BLOB_BATCH_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"blob batch too large ({total} bytes); the limit is "
                   f"{flashback.MAX_BLOB_BATCH_BYTES}. Upload in smaller batches.")
    return _flashback_or_503(flashback.rp_blobs,
                             int((body or {}).get("point_id") or 0), blobs,
                             host_id=host_id)


@app.post("/agents/{host_id}/restore-point/seal")
def agent_rp_seal(host_id: str, body: dict = Body(...),
                  x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    return _flashback_or_503(flashback.rp_seal,
                             int((body or {}).get("point_id") or 0),
                             host_id=host_id)


@app.post("/agents/{host_id}/restore-point/fail")
def agent_rp_fail(host_id: str, body: dict = Body(...),
                  x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """An agent reporting that its capture stopped. Same authentication as every
    other step of the capture: a host can only speak for itself."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    return _flashback_or_503(flashback.rp_fail,
                             int((body or {}).get("point_id") or 0),
                             str((body or {}).get("reason") or ""),
                             host_id=host_id)


@app.get("/agents/{host_id}/restore-point/pending")
def agent_rp_pending(host_id: str,
                     x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    return _flashback_or_503(flashback.rp_pending, host_id)


@app.post("/agents/{host_id}/restore-point/start")
def agent_rp_start(host_id: str, body: dict = Body(...),
                   x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    return _flashback_or_503(flashback.rp_start, int((body or {}).get("job_id") or 0))


@app.get("/agents/{host_id}/restore-point/manifest")
def agent_rp_fetch_manifest(host_id: str, point_id: int, limit: int = 2000,
                            offset: int = 0,
                            x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """A page of the manifest this host is restoring to.

    THE POINT MUST BE THIS HOST'S. Flashback refuses a cross-host restore when
    the job is queued, but a manifest is readable before any job exists — and
    another machine's manifest is a list of every path and permission on it.
    """
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    job = (_flashback_or_503(flashback.rp_pending, host_id) or {}).get("job")
    if not job or int(job.get("point_id") or 0) != int(point_id):
        raise HTTPException(
            status_code=403,
            detail="that restore point is not the one this host is restoring to")
    return _flashback_or_503(flashback.rp_fetch_manifest, int(point_id),
                             limit=int(limit), offset=int(offset))


@app.get("/agents/{host_id}/restore-point/blob")
def agent_rp_blob(host_id: str, sha256: str,
                  x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """One blob. Only while this host has a restore in flight — content is
    shared across every host, so an agent that could ask for any hash at any
    time could read any file the fleet has ever captured."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    job = (_flashback_or_503(flashback.rp_pending, host_id) or {}).get("job")
    if not job:
        raise HTTPException(status_code=403,
                            detail="this host has no restore in progress")
    content = _flashback_or_503(flashback.rp_blob, sha256)
    return Response(content=content, media_type="application/octet-stream")


@app.post("/agents/{host_id}/restore-point/finish")
def agent_rp_finish(host_id: str, body: dict = Body(...),
                    x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    from backend import flashback
    verify_agent(host_id, x_agent_secret or (body or {}).get("agent_secret") or "")
    b = body or {}
    return _flashback_or_503(flashback.rp_finish, int(b.get("job_id") or 0),
                             bool(b.get("ok", True)), str(b.get("note") or ""))


@app.get("/agents/{host_id}/config-restores")
def agent_config_restores(host_id: str,
                          x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """Restores an operator queued for THIS host in the Flashback console, plus
    whether someone asked for a capture. Both ride the poll the agent already
    makes, so on-demand backup needs no new channel and no inbound reachability."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    # Record that this agent asks for config-backup work at all. An agent whose
    # build predates config backup never reaches this line, and that is the only
    # way the console can tell "wait for the next check-in" from "this host will
    # never capture until its agent is updated".
    mark_config_poll(host_id)
    # Fetch FIRST, consume the capture request second. The other order dropped a
    # "Back up now" on the floor whenever Flashback was unconfigured or briefly
    # unreachable: the request was discarded, then the response 503'd, so the
    # agent never learned a capture had been asked for and the operator's click
    # simply vanished. A capture needs Flashback anyway, so leaving it queued
    # until the poll can actually answer is both safe and what the operator meant.
    restores = _flashback_or_503(flashback.pending_restores, host_id)
    with _CAPTURE_LOCK:
        wanted = host_id in _CAPTURE_REQUESTS
        _CAPTURE_REQUESTS.discard(host_id)     # hand it over exactly once
        point = host_id in _POINT_REQUESTS
        _POINT_REQUESTS.discard(host_id)
    return {"restores": restores, "capture_requested": wanted,
            "restore_point_requested": point}


@app.get("/agents/{host_id}/config-restores/{restore_id}/payload")
def agent_config_restore_payload(host_id: str, restore_id: int,
                                 x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """The file content to write back, plus the digest the agent verifies first."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    meta, content = _flashback_or_503(flashback.restore_payload, host_id, restore_id)
    return Response(
        content=content,
        media_type="application/octet-stream",
        # One header name. Flashback has relayed X-Flashback-* for its whole
        # life; the two days it was called Baseline it sent X-Baseline-*
        # alongside, never instead. Every agent build reads X-Flashback-*, so
        # this reaches all of them — including hosts powered off for weeks.
        # Mode only when there is one. An empty X-Flashback-Mode would read to
        # the agent as a recorded mode rather than as a snapshot that never had
        # one, and those two must not look alike: only the second may fall back.
        headers={"X-Flashback-Path": meta["path"],
                 "X-Flashback-Sha256": meta["sha256"],
                 **({"X-Flashback-Mode": meta["mode"]} if meta.get("mode") else {})},
    )


@app.post("/agents/{host_id}/config-restores/{restore_id}/ack")
def agent_config_restore_ack(host_id: str, restore_id: int, body: dict = Body(default=None),
                             x_agent_secret: str = Header(default=None, alias="X-Agent-Secret")):
    """The agent reporting whether it applied the restore. Unlike a snapshot this
    CHANGED a file on a host, so it is attributed in the activity feed."""
    from backend import flashback
    verify_agent(host_id, x_agent_secret or "")
    ok = True
    if isinstance(body, dict) and "ok" in body:
        ok = bool(body["ok"])
    out = _flashback_or_503(flashback.ack_restore, host_id, restore_id, ok)
    path = (body or {}).get("path") if isinstance(body, dict) else None
    log_activity("flashback", get_agent_hostname(host_id) or host_id,
                 ("restored a config file from backup" if ok
                  else "FAILED to restore a config file from backup")
                 + (f" ({path})" if path else ""),
                 "", source="automation")
    return out


@app.get("/agents/{host_id}/results", dependencies=[Depends(require_api_key)])
def get_agent_results(
    host_id: str,
    kind: Optional[str] = None,
    task_id: Optional[int] = None
):

    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    return {
        "results": list_results(host_id, kind=kind, task_id=task_id)
    }


# =========================================================
# EDITION (host-cap info for the GUI to display)
# =========================================================
@app.get("/edition", dependencies=[Depends(require_api_key)])
def get_edition():
    from backend.edition import edition_info
    return edition_info()


def _checked_source(source: str):
    """The `source` query parameter, validated, or None for "no filter".

    A name that is not a class of caller is REFUSED (400) rather than ignored.
    Ignoring it — the behaviour until now — answered a filtered request with the
    unfiltered feed, which an operator reads as "this is what people did" when it
    is in fact everything. Returning nothing instead would read as "nobody did
    anything". Both are specific, wrong answers to a question the controller
    could not understand; saying so is the only honest third option, and the
    console only ever sends names from a closed set, so nothing in the UI can
    reach this."""
    names = [n.strip() for n in (source or "").split(",") if n.strip()]
    if not names:
        return None
    from backend.db import ACTIVITY_SOURCES
    bad = [n for n in names if n not in ACTIVITY_SOURCES]
    if bad:
        raise HTTPException(
            status_code=400,
            detail=(f"no such activity source: {', '.join(bad)} "
                    f"(valid: {', '.join(ACTIVITY_SOURCES)})"))
    return ",".join(names)


@app.get("/activity-log", dependencies=[Depends(require_api_key), Depends(require_activity_viewer)])
def get_activity_log_route(limit: int = 200, since_id: int = 0, source: str = "",
                           before_id: int = 0):
    """Human-readable, attributed feed of actions the controller carried out
    (who did what, where) - a fleet-wide audit view. Visible to superusers and
    the read-only 'auditor' role (see require_activity_viewer). The controller
    service log below stays superuser-only. `since_id` lets the GUI poll for
    only new rows; `before_id` pages back through older ones.

    `source` narrows the feed to one class of caller — 'user' (an operator did
    it), 'api' (a key-only call), 'automation' (the controller's own read-only
    sweeps) or 'schedule' (an unattended scheduled run). Without it the sweeps,
    which run against every host on every dashboard load, bury everything a
    person actually did. The narrowing happens in SQL, before the limit, so
    asking for 200 operator actions returns 200 operator actions rather than
    whatever survives in the newest 200 rows of everything."""
    return {"entries": get_activity_log(limit=_clamp_limit(limit), since_id=since_id,
                                        source=_checked_source(source), before_id=before_id)}


@app.get("/activity-log/summary",
         dependencies=[Depends(require_api_key), Depends(require_activity_viewer)])
def activity_log_summary_route():
    """How much of each class of caller the RETAINED log actually holds, and the
    id/timestamp of its oldest and newest row. The console's filter chips show
    these, so a count means "the log holds this many" rather than "this many of
    whatever happened to be fetched"."""
    from backend.db import count_activity_sources
    return count_activity_sources()


@app.get("/activity-log/range",
         dependencies=[Depends(require_api_key), Depends(require_activity_viewer)])
def activity_log_range_route(start: float, end: float, source: str = "", limit: int = 0):
    """Every retained activity row in [start, end) as unix seconds, oldest-first —
    the read behind the daily / monthly / yearly report. Unbounded by default: a
    monthly report that silently stopped at 200 rows would be worse than none.
    `limit` caps it when a caller needs a bounded response.

    A range wider than SYSIBLE_REPORT_MAX_DAYS (default 400 days, enough for a
    full year plus the slack a timezone and a leap day need) is refused rather
    than served as a table scan of the whole log."""
    try:
        start_f, end_f = float(start), float(end)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="start and end must be unix timestamps")
    if end_f <= start_f:
        raise HTTPException(status_code=400, detail="end must be after start")
    max_days = float(os.getenv("SYSIBLE_REPORT_MAX_DAYS", "400") or 400)
    if (end_f - start_f) > max_days * 86400:
        raise HTTPException(status_code=400,
                            detail=f"range too wide — at most {int(max_days)} days")
    from backend.db import activity_between
    return {"entries": activity_between(start_f, end_f, source=_checked_source(source),
                                        limit=_clamp_limit(limit, lo=0, hi=200000) if limit else 0),
            "start": start_f, "end": end_f}


@app.get("/log-forwarding",
         dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_log_forwarding_route():
    """Where the activity log is being offloaded to, and whether anything is
    actually leaving.

    Superuser-only, not auditor-visible: this is where the audit trail GOES, and
    changing it is a security decision. The state fields matter as much as the
    config — a forwarder whose only evidence is at the far end cannot be debugged
    from here, which is how an offload stays silently broken for a month."""
    from backend import log_forward
    from backend.db import get_log_forwarding, newest_activity_id
    state = get_log_forwarding()
    cfg = log_forward.normalize(state["config"])
    newest = newest_activity_id()
    return {
        "config": cfg,
        "cursor_id": state["cursor_id"],
        "newest_id": newest,
        # How many retained rows have not been forwarded yet. The number an
        # operator wants: "sent 40000" says nothing on its own.
        "behind": max(0, newest - (state["cursor_id"] or 0)),
        "sent": state["sent"],
        "last_sent_at": state["last_sent_at"],
        "last_error": state["last_error"],
        "last_error_at": state["last_error_at"],
        "protocols": list(log_forward.PROTOCOLS),
        "formats": list(log_forward.FORMATS),
        "framings": list(log_forward.FRAMINGS),
    }


@app.post("/log-forwarding",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_log_forwarding_route(body: SetLogForwardingRequest,
                             acting: str = Depends(acting_admin_name)):
    """Save the offload settings. A config that cannot work is refused HERE,
    naming what is wrong, rather than being stored and then failing on a
    background thread nobody is watching."""
    from backend import log_forward
    from backend.db import set_log_forwarding, newest_activity_id
    cfg = body.model_dump()
    start = (cfg.pop("start_at", "") or "").strip().lower()
    try:
        cfg = log_forward.validate(cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    start_at = None
    if start == "now":
        start_at = newest_activity_id()
    elif start == "all":
        start_at = 0
    state = set_log_forwarding(cfg, start_at=start_at)
    log_forward.wake()      # try the new address now, not after the backoff
    log_admin_audit("log_forwarding_changed", acting,
                    (f"syslog offload {'enabled' if cfg['enabled'] else 'disabled'}"
                     + (f" -> {cfg['host']}:{cfg['port']}/{cfg['protocol']}"
                        if cfg["host"] else "")))
    return {"ok": True, "config": cfg, "cursor_id": state["cursor_id"]}


@app.post("/log-forwarding/test",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def test_log_forwarding_route(body: SetLogForwardingRequest,
                              acting: str = Depends(acting_admin_name)):
    """Send ONE message to the configured collector and report what happened,
    without saving anything.

    The reply says what a success actually proves: over UDP there is no
    acknowledgement, so a send to a wrong address succeeds, and "Test succeeded"
    on a dead collector is exactly the false assurance that makes an audit trail
    look fine until somebody needs it."""
    import socket as _socket
    from backend import log_forward
    cfg = body.model_dump()
    cfg.pop("start_at", None)
    cfg["enabled"] = True            # a test is a test even while the feature is off
    try:
        cfg = log_forward.validate(cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    who = acting or "(unknown)"
    row = {"id": 0, "timestamp": time.time(), "username": who, "host": "",
           "source": "user", "entry_hash": "",
           "description": f"Syslog offload test from the Sysible Controller ({who})",
           "command": ""}
    try:
        sent = log_forward.send_batch([row], cfg, _socket.gethostname())
    except log_forward.ForwardError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "sent": sent, "detail": log_forward.describe_delivery(cfg, sent)}


@app.get("/activity-log/verify",
         dependencies=[Depends(require_api_key), Depends(require_activity_viewer)])
def verify_activity_log_route():
    """Recompute the tamper-evident hash chain over the activity log AND the admin
    audit log and report whether each verifies. Each result is
    {ok, checked, broken_at, keyed} — `ok=false` with `broken_at` pinpoints the
    first altered/removed row; `keyed=true` means the chain is HMAC-keyed
    (unforgeable without the master key) rather than merely SHA-256 tamper-evident.
    Visible to superusers and the read-only auditor role."""
    from backend.db import verify_activity_chain, verify_admin_audit_chain
    result = dict(verify_activity_chain())
    result["admin_audit"] = verify_admin_audit_chain()
    return result


def _cert_fingerprints(path):
    """SHA-256 fingerprints (hex) of every certificate in a PEM file, as a
    frozenset. Parses the DER so PEM whitespace/ordering differences don't
    produce false mismatches. Returns None if the file is missing or can't
    be read/parsed (best-effort — a warning must never be a false alarm just
    because the controller service user can't read a path)."""
    import hashlib
    from pathlib import Path
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        raw = Path(path).read_bytes()
    except Exception:
        return None
    fps = set()
    marker = b"-----BEGIN CERTIFICATE-----"
    try:
        idx = raw.find(marker)
        while idx != -1:
            nxt = raw.find(marker, idx + len(marker))
            block = raw[idx:] if nxt == -1 else raw[idx:nxt]
            try:
                cert = x509.load_pem_x509_certificate(block)
                der = cert.public_bytes(serialization.Encoding.DER)
                fps.add(hashlib.sha256(der).hexdigest())
            except Exception:
                pass
            idx = nxt
    except Exception:
        return None
    return frozenset(fps) if fps else None


def _health_warnings():
    """Cheap, defensive fleet-health signals for the console warning banner.
    Each detector is independently wrapped so a failure in one can't blank the
    others or throw. Returns a list of {id, severity, title, detail, hint}."""
    warnings = []

    # --- Stale pinned TLS cert (the classic "agents can't check in after a
    # controller cert regen / reinstall / new-IP reissue" outage). Compare what
    # the controller now hands out for pinning (trust.crt, falling back to the
    # serving leaf) against the cert the controller's own loopback agent has
    # pinned locally. If they diverge, every agent pinning the old cert will
    # fail TLS verification until re-deployed.
    try:
        from backend import tls_manager
        expected_src = tls_manager.TRUST_FILE if tls_manager.TRUST_FILE.exists() \
            else tls_manager.CERT_FILE
        expected = _cert_fingerprints(expected_src)
        pinned_path = os.getenv("SYSIBLE_CA_CERT", "/etc/sysible/controller.crt")
        pinned = _cert_fingerprints(pinned_path)
        # Only warn when BOTH are readable and genuinely differ — an unreadable
        # pinned file (permissions, not co-located) means "can't tell", not "drift".
        if expected and pinned and expected != pinned:
            warnings.append({
                "id": "tls_cert_pin_drift",
                "severity": "critical",
                "title": "Controller TLS certificate changed — agents can't check in",
                "detail": ("The controller is now serving a TLS certificate that "
                           "differs from the one agents pinned. Agents that pinned "
                           "the old certificate will fail to connect (TLS verify) "
                           "until they receive the new one."),
                "hint": ("Refresh the pinned cert on each host: copy the controller's "
                         "current cert to the agent's pinned path (default "
                         "/etc/sysible/controller.crt) and restart sysible-agent, or "
                         "re-enroll with a fresh bundle. Remote hosts also need the "
                         "new controller address if it moved."),
            })
    except Exception:
        pass

    # --- Mass host silence. A high fraction of enrolled hosts going stale at
    # once is the fleet-wide symptom of the outage above (cert drift, address
    # change, controller down), distinct from a single host being powered off.
    try:
        now = time.time()
        stale_after = int(os.getenv("SYSIBLE_HEALTH_OFFLINE_S",
                                    str(max(300, _REENROLL_LIVE_HOST_GRACE_S))))
        agents = [a for a in list_agents() if not a.get("revoked")]
        total = len(agents)
        offline = [a for a in agents
                   if (now - (a.get("last_seen") or 0)) > stale_after]
        n_off = len(offline)
        if total >= 2 and n_off >= 2 and (n_off / total) >= 0.5:
            mins = max(1, stale_after // 60)
            warnings.append({
                "id": "hosts_offline",
                "severity": "warning",
                "title": f"{n_off} of {total} hosts have stopped checking in",
                "detail": (f"{n_off} of {total} enrolled hosts have not reported in "
                           f"over {mins} min. When most of the fleet goes quiet at "
                           "once it usually points at a controller-side change — a "
                           "regenerated TLS certificate, a moved controller address, "
                           "or the controller being down."),
                "hint": ("Check the controller service and its TLS cert first; if the "
                         "cert or address changed, re-deploy the pinned cert/bundle to "
                         "the affected hosts."),
            })
    except Exception:
        pass

    # --- Audit chain written UNKEYED. When no master key is resolvable the
    # activity/admin-audit chain degrades to plain SHA-256 (tamper-EVIDENT but
    # forgeable by anyone with DB write access) — surface it as an actionable alarm
    # rather than only in verify_*_chain's keyed:False. In strict-audit mode
    # (default) auditable actions fail closed instead, so this fires only where the
    # operator opted out (SYSIBLE_AUDIT_REQUIRED=0) yet the key is missing.
    try:
        from backend.db import _audit_key
        if _audit_key() is None:
            warnings.append({
                "id": "audit_unkeyed",
                "severity": "warning",
                "title": "Audit log is not cryptographically keyed",
                "detail": ("No master key is resolvable, so the activity/admin-audit "
                           "hash chain is written UNKEYED (plain SHA-256). It stays "
                           "tamper-evident on verify, but is forgeable by anyone with "
                           "write access to the controller database."),
                "hint": ("Set SYSIBLE_SECRET_KEY / SYSIBLE_SECRET_KEY_CMD (KMS/Vault) "
                         "so the audit chain is HMAC-keyed, or ensure the local key "
                         "directory is writable. Strict-audit mode "
                         "(SYSIBLE_AUDIT_REQUIRED=1, the default) fails auditable "
                         "actions closed until this is fixed."),
            })
    except Exception:
        pass

    return warnings


@app.get("/admin/health-warnings",
         dependencies=[Depends(require_api_key), Depends(require_superuser)])
def health_warnings_route():
    """Operational warnings for the console banner: stale/mismatched pinned TLS
    cert and mass host silence. Cheap enough to poll; read-only and defensive."""
    return {"warnings": _health_warnings()}


@app.get("/controller-log", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_controller_log_route(lines: int = 400):
    """Recent controller log lines for the Live Activity & Logs view.

    TWO PLACES THIS CAN COME FROM, and which one is right depends on how the
    Controller was started. Under systemd -- the ISO and bare-metal install --
    the journal has it. In a container, which is how the platform ships, there
    is no systemd and no journalctl, and this view used to answer with that
    fact instead of with any logs. The journal is asked first so a systemd
    install behaves exactly as it did; everywhere else the Controller's own
    ring is the log.
    """
    lines = max(1, min(int(lines), 5000))
    out = _journal_tail("sysible-backend", lines)
    if out.strip():
        return {"log": out, "source": "journal"}
    ring = list(_log_ring)[-lines:]
    if ring:
        return {"log": "\n".join(ring), "source": "controller"}
    # Genuinely nothing yet -- say that, rather than naming a tool.
    return {"log": "(the controller has not logged anything yet)",
            "source": "controller"}


# =========================================================
# INVENTORY
# =========================================================
@app.get("/metrics/fleet-health", dependencies=[Depends(require_api_key)])
def get_fleet_health_readings_route():
    """Latest fleet-HEALTH reading for every host, keyed by host_id, from what the
    agents reported on heartbeat (disk/mem/load + failed-units/systemd/OOM). Lets
    the console render the dashboard health donut without a live probe per host.
    Read-only; the console computes the verdict + freshness from these."""
    return {"hosts": get_all_host_health(), "now": time.time()}


# ---------------------------------------------------------------------------
# Per-host performance history (the host page's CPU / memory / load / disk
# charts). The agent has always reported these scalars on its metrics heartbeat;
# db.insert_metric_sample appends them and this serves them back for one host.
#
# ONE HOST AT A TIME, on purpose. The view that asked for the whole fleet's
# series at once was removed and has not been restored: the question an operator
# has is "what has THIS host been doing", and a fleet-wide series costs a scan of
# every host's history to answer a question the dashboard's health tiles already
# answer per host.
# ---------------------------------------------------------------------------
# How often the heartbeat path is allowed to run the (whole-table) compaction.
# Every metrics heartbeat of every host comes through there, so without this a
# hundred-host fleet would compact a hundred times a minute to delete the same
# nothing. Five minutes keeps the table within one bucket of its bound at all
# times and costs one pass per interval however large the fleet is.
_METRICS_COMPACT_EVERY_S = float(os.getenv("SYSIBLE_METRICS_COMPACT_INTERVAL", "300"))
_metrics_compacted_at = 0.0
_metrics_compact_lock = threading.Lock()


def _maybe_compact_metrics(now: float | None = None) -> bool:
    """Run the metric_samples compaction if it is due. Returns whether it ran.

    Called from the heartbeat, so like _maybe_auto_update_agent it must be cheap
    and must NEVER raise — a skipped compaction is a table that is briefly larger
    than its bound, where an exception would fail the heartbeat and take the host
    offline in the console. The lock is held for a float compare and a store, not
    across the compaction, and is what stops two heartbeats landing together from
    both deciding they are the one to run it."""
    now = time.time() if now is None else now
    global _metrics_compacted_at
    try:
        with _metrics_compact_lock:
            if (now - _metrics_compacted_at) < _METRICS_COMPACT_EVERY_S:
                return False
            _metrics_compacted_at = now
        compact_metric_samples(now)
        return True
    except Exception:
        return False


@app.get("/metrics/timeseries/{host_id}", dependencies=[Depends(require_api_key)])
def get_host_timeseries_route(host_id: str, window: float = 0.0):
    """One host's performance history, oldest first, for the host page's charts.

    `window` is how many seconds back to read; 0 (the default) means the whole
    retained window. It is clamped to what is retained rather than refused, so a
    bookmarked link asking for a month returns the week that exists.

    The response states the resolution it is serving — `fine_s` is how much of
    the tail is at full per-heartbeat resolution and `bucket_s` the width
    everything older was averaged into — because a chart drawn from averaged
    buckets has flattened its spikes and must be able to say so."""
    window = metrics_window_seconds() if not window or window <= 0 else \
        min(float(window), metrics_window_seconds())
    now = time.time()
    return {
        "host_id": host_id,
        "samples": get_metric_series(host_id, since=now - window, now=now),
        "fields": list(METRIC_FIELDS),
        "now": now,
        "window_s": window,
        "retention_s": metrics_window_seconds(),
        "fine_s": metrics_fine_seconds(),
        "bucket_s": metrics_bucket_seconds(),
    }


_CTRL_IDENTITY_CACHE = {"ts": 0.0, "val": None}
_CTRL_IDENTITY_TTL = float(os.getenv("SYSIBLE_CONTROLLER_IDENTITY_TTL", "300"))


def _controller_identity():
    """This controller host's own names + IPs, so an enrolled host that IS the
    controller can be labelled as such. Best-effort; empty sets never match.

    DNS-FREE and cached: it must NOT do a reverse-DNS lookup. `socket.getfqdn()`
    (used here originally) can block for SECONDS on a LAN without reverse records,
    and this runs on every GET /agents call — so it stalled every host-list
    refresh (the Set-Environment "took 5s to show up" regression). We use only the
    local hostname (a syscall, no DNS) plus NIC addresses, and cache the result
    for a TTL so repeated refreshes cost nothing. An enrolled controller still
    matches by IP even if only its short name is known."""
    now = time.time()
    cached = _CTRL_IDENTITY_CACHE["val"]
    if cached is not None and (now - _CTRL_IDENTITY_CACHE["ts"]) < _CTRL_IDENTITY_TTL:
        return cached
    import socket as _s
    names = set()
    try:
        hn = _s.gethostname() or ""      # local syscall — never a DNS lookup
        if hn:
            names.add(hn.lower()); names.add(hn.split(".")[0].lower())
    except Exception:
        pass
    names.discard("")
    ips = {"127.0.0.1", "::1"}
    try:
        ips.update(detect_local_ips())
    except Exception:
        pass
    # Also fold in the operator-configured controller address (the same identity
    # baked into agent bundles). The OS hostname / NIC-detected IPs can diverge
    # from how the controller is actually addressed — e.g. after a LAN renumber or
    # on a multi-homed box — which would stop the controller recognising its OWN
    # self-managed host (drawing it as a duplicate managed host on the dashboard).
    # DNS-free: this only reads the stored config row.
    try:
        from backend.db import get_controller_config
        _cfg = get_controller_config() or {}
        _chn = (_cfg.get("hostname") or "").strip().lower()
        if _chn:
            names.add(_chn); names.add(_chn.split(".")[0])
        _cip = (_cfg.get("ip") or "").strip()
        if _cip:
            ips.add(_cip)
    except Exception:
        pass
    val = (names, ips)
    _CTRL_IDENTITY_CACHE["val"] = val
    _CTRL_IDENTITY_CACHE["ts"] = now
    return val


def _is_controller_host(hostname, ip, names, ips):
    hn = (hostname or "").lower()
    if hn and (hn in names or hn.split(".")[0] in names):
        return True
    return bool(ip) and ip in ips


@app.get("/agents", dependencies=[Depends(require_api_key_or_gateway)])
def get_agents():

    from backend import agent_integrity
    agents = list_agents()
    ctrl_names, ctrl_ips = _controller_identity()
    # Load the SSH-terminal and integrity state for the WHOLE fleet once, then index
    # in-memory in the loop below. Previously each iteration re-read and re-parsed the
    # entire state file (get_agent_ssh_state / agent_integrity.status) — an O(N^2)
    # re-parse that made this hot dashboard route crawl at fleet scale.
    from backend.remote_routes import get_all_agent_ssh_states
    ssh_states = get_all_agent_ssh_states()
    integrity_states = agent_integrity.status_all()
    for a in agents:
        st = ssh_states.get(a.get("host_id"))
        # "enabled" | "pending" | "sshd_missing" | "error" | None
        a["ssh_terminal_state"] = (st or {}).get("status")
        # Agent integrity: let the console flag a host whose self-measurement
        # diverged from its sealed baseline ('revoked' already comes from
        # list_agents). integrity_detail carries the mismatch reasons for the UI.
        _ist = integrity_states.get(a.get("host_id")) or {"status": "unknown"}
        a["integrity_quarantined"] = _ist.get("status") == "quarantined"
        a["integrity_detail"] = _ist.get("mismatches", [])
        # Is THIS enrolled host the controller itself (self-managed)? Lets the
        # console label it so an operator never mistakes the control node for an
        # ordinary managed host.
        a["is_controller"] = _is_controller_host(a.get("hostname"), a.get("ip"), ctrl_names, ctrl_ips)

    return {
        "agents": agents
    }


# =========================================================
# DISENROLL
# =========================================================
@app.delete("/agents/{host_id}", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def remove_agent(host_id: str, purge_token: int = 0):
    """Remove an enrolled host from the controller. `purge_token=1` (Force Delete)
    also invalidates the enrollment token bound to this host, so a still-running
    zombie agent — whose token is baked into its sysible_agent.env — can't just
    re-enroll onto the same host_id and resurrect the record you just deleted."""

    # Look up the agent's identity BEFORE deleting it, so we can also clean up
    # the auto-created SSH record (register_agent_ssh_host) that would otherwise
    # linger in hosts.json as an orphan "Unassigned" host.
    agent = _find_agent(host_id)

    # Serialize delete + token purge against the enroll critical section
    # (_ENROLL_LOCK). Otherwise a zombie agent re-enrolling with the bound token
    # can interleave — validating the token and recreating the record AFTER
    # delete_agent runs — defeating the Force Delete it raced.
    tokens_purged = 0
    with _ENROLL_LOCK:
        delete_agent(host_id)
        if purge_token:
            from backend.db import invalidate_enroll_tokens_for_host
            tokens_purged = invalidate_enroll_tokens_for_host(host_id)
    # Forget the integrity baseline too — it's keyed by host_id and would
    # otherwise outlive the host, quarantining a future re-enroll on the same id.
    # (Enroll also re-seals, so this is belt-and-suspenders + state hygiene.)
    from backend import agent_integrity as _agent_integrity
    _agent_integrity.rebaseline(host_id)

    # Clean up the auto-created SSH record (matching hostname AND IP) — outside the
    # enroll lock since it only touches hosts.json, not the agent/token tables.
    _forget_ssh_for_deleted_agent(host_id, agent)

    return {
        "status": "removed",
        "host_id": host_id,
        "tokens_purged": tokens_purged,
    }


def _actor_from_token(x_admin_token):
    """Resolve an admin-token header to a username for audit attribution, or
    None if absent/unknown (callers fall back to "superuser")."""
    if not x_admin_token:
        return None
    admin = resolve_admin_token(x_admin_token)
    return admin["username"] if admin else None


@app.post("/agents/{host_id}/revoke", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def revoke_agent_route(host_id: str,
                       x_admin_token: str = Header(default=None, alias="X-Sysible-Admin-Token")):
    """Hard lock-out: invalidate the host's agent secret so every authenticated
    request (heartbeat/poll/result) is rejected until an admin re-enrolls it with
    a fresh single-use token. This is the escalation from an integrity quarantine
    ('no tasks') to 'cannot talk to the controller at all'. The sealed integrity
    flashback is dropped too, so a re-enrolled/reimaged host re-seals cleanly."""
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    revoke_agent(host_id)
    from backend import agent_integrity
    agent_integrity.rebaseline(host_id)

    actor = _actor_from_token(x_admin_token)
    log_admin_audit("agent_secret_revoked", actor or "superuser", f"host {host_id}")

    return {"status": "revoked", "host_id": host_id}


@app.post("/agents/{host_id}/resume", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def resume_agent_route(host_id: str,
                       x_admin_token: str = Header(default=None, alias="X-Sysible-Admin-Token")):
    """Clear an integrity QUARANTINE (the soft lockout): drop the sealed baseline
    so the next heartbeat re-seals from the host's current measurements and
    dispatch resumes. Use after a legitimate change (e.g. an agent upgrade) that
    tripped the check. Does NOT un-revoke a hard-revoked host — that needs a
    re-enroll."""
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    from backend import agent_integrity
    agent_integrity.rebaseline(host_id)

    actor = _actor_from_token(x_admin_token)
    log_admin_audit("agent_integrity_resumed", actor or "superuser", f"host {host_id}")

    return {"status": "resumed", "host_id": host_id}


@app.post("/agents/{host_id}/restore", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def restore_agent_route(host_id: str,
                        x_admin_token: str = Header(default=None, alias="X-Sysible-Admin-Token")):
    """Undo a hard REVOCATION in place, keeping the existing agent secret so a
    still-installed agent resumes immediately — no re-enroll, host_id/history
    preserved. For a superuser who revoked a host by mistake (or has cleared
    whatever prompted it). Re-enrollment is only needed for a host that was
    reimaged and lost its secret."""
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    from backend.db import unrevoke_agent
    if not unrevoke_agent(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    actor = _actor_from_token(x_admin_token)
    log_admin_audit("agent_secret_restored", actor or "superuser", f"host {host_id}")

    return {"status": "restored", "host_id": host_id}


# =========================================================
# SELF-DISENROLL (agent-facing: authenticated by per-host secret, not
# the controller API key - this is what the agent bundle's
# disenroll_agent.sh calls so a host can clean itself up without
# needing admin credentials, mirroring how heartbeat/fetch_tasks
# already authenticate with host_id+agent_secret)
# =========================================================
@app.post("/agents/{host_id}/disenroll")
def self_disenroll(host_id: str, req: SelfDisenrollRequest):

    if host_id != req.host_id:
        raise HTTPException(status_code=400, detail="host_id mismatch")

    verify_agent(req.host_id, req.agent_secret)

    agent = _find_agent(req.host_id)

    # Serialize the delete against the enroll critical section (_ENROLL_LOCK),
    # same as the admin Force-Delete path: without it a zombie agent re-enrolling
    # with the same token can interleave and recreate the record right after
    # delete_agent runs, defeating the disenroll it raced.
    with _ENROLL_LOCK:
        delete_agent(req.host_id)

    _forget_ssh_for_deleted_agent(req.host_id, agent)

    # Forget the integrity baseline (keyed by host_id) so it can't quarantine a
    # future re-enroll on the same id. Enroll also re-seals — belt-and-suspenders.
    from backend import agent_integrity as _agent_integrity
    _agent_integrity.rebaseline(req.host_id)

    return {
        "status": "disenrolled",
        "host_id": req.host_id
    }


# =========================================================
# AGENT ENVIRONMENT TAGGING (admin-only - the agent itself never
# reports this, it's an operator-assigned label used to group hosts
# in the GUI across Host Enrollment / User Administration / Remote
# Administration)
# =========================================================
@app.post("/agents/{host_id}/environment", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_agent_environment_route(host_id: str, body: SetEnvironmentRequest):

    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")

    set_agent_environment(host_id, body.environment)

    # Keep the agent's auto-created SSH record's environment in sync so the two
    # records don't diverge (e.g. show as assigned vs. Unassigned).
    agent = _find_agent(host_id)
    if agent:
        try:
            sync_agent_ssh_environment(agent.get("hostname"), agent.get("ip"), body.environment)
        except Exception:
            pass

    return {
        "host_id": host_id,
        "environment": body.environment
    }


@app.post("/agents/{host_id}/sudo-password-required",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_agent_sudo_password_required_route(host_id: str, body: dict = Body(...)):
    """Mark whether this host forbids passwordless sudo. When required, the
    GUI supplies the operator's sudo password for dispatched commands and the
    agent elevates with `sudo -S`; when not, the agent uses `sudo -n`."""
    if not agent_exists(host_id):
        raise HTTPException(status_code=404, detail="Unknown host_id")
    required = bool(body.get("required"))
    set_agent_sudo_password_required(host_id, required)
    return {"host_id": host_id, "requires_sudo_password": required}


# =========================================================
# ENVIRONMENTS (dev/stage/prod, etc. - editable registry shared by
# agent hosts and SSH hosts; admin-only)
# =========================================================
@app.get("/environments", dependencies=[Depends(require_api_key)])
def get_environments():

    return {
        "environments": list_environments()
    }


@app.get("/environments/sudo-defaults", dependencies=[Depends(require_api_key)])
def get_environment_sudo_defaults():
    """{environment: bool} - which environments default to password-sudo, so
    hosts assigned to them inherit it."""
    return {"defaults": list_environment_sudo_defaults()}


@app.post("/environments/{name}/sudo-default",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_environment_sudo_default_route(name: str, body: dict = Body(...)):
    required = bool(body.get("required"))
    set_environment_sudo_default(name, required)
    return {"environment": name, "requires_sudo_password": required}


@app.post("/environments", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def add_environment(body: CreateEnvironmentRequest):

    name = body.name.strip()

    if not name:
        raise HTTPException(status_code=400, detail="Environment name cannot be empty")

    # create_environment uses INSERT OR IGNORE, which silently no-ops on a
    # duplicate name and would report success — surface it as a clear 409 so the
    # operator knows the name is taken rather than believing a second one was
    # made (the per-environment sudo policy is keyed by name, so two "prod"s
    # would be indistinguishable).
    if any((e.get("name") if isinstance(e, dict) else e) == name for e in list_environments()):
        raise HTTPException(status_code=409, detail=f"An environment named '{name}' already exists.")

    create_environment(name)

    return {
        "environments": list_environments()
    }


@app.delete("/environments/{name}", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def remove_environment(name: str, force: int = 0):

    # Deleting an environment that still has hosts orphans them (their free-text
    # environment label points at nothing) and silently drops the environment's
    # sudo default. Refuse unless the caller explicitly forces it, telling them
    # how many hosts to reassign first. force=1 keeps the escape hatch.
    if not force:
        in_env = [a for a in list_agents() if (a.get("environment") or "") == name]
        try:
            from backend.remote_routes import load_hosts
            in_env += [n for n, h in load_hosts().items()
                       if (h.get("environment") or "") == name]
        except Exception:
            pass
        if in_env:
            raise HTTPException(
                status_code=409,
                detail=(f"{len(in_env)} host(s) are still in '{name}'. Reassign them "
                        f"to another environment first, or force deletion."))

    delete_environment(name)

    return {
        "environments": list_environments()
    }


# =========================================================
# CONTROLLER CONFIGURATION (admin-only)
# The hostname/port baked into agent bundles the Webserver Portal
# hands out - see backend/agent_bundle.py.
# =========================================================
@app.get("/version", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def version_route():
    """Which directory + git commit the live controller is actually running, and
    whether code on disk changed since start (pulled-but-not-restarted). Lets an
    operator confirm they're updating the directory the service really loads —
    the guard against silently updating a different checkout than the one running.

    Superuser-only: it discloses the absolute install path, exact commit, and PID —
    deployment internals that low-privilege (auditor/sysadmin) roles don't need and
    that would aid targeting."""
    from backend import build_info
    return build_info.info()


@app.get("/controller-config", dependencies=[Depends(require_api_key)])
def get_controller_config_route():

    cfg = get_controller_config()
    # What the address watch last did, so the console can say "we moved you from
    # 192.168.1.22 to 192.168.1.40, and here is what the certificate needs" rather
    # than leaving the operator to find it in the service log.
    cfg["address_repair"] = dict(_addr_last_heal) if _addr_last_heal else None
    # The addresses the fleet is actually reaching us at, newest first — useful on
    # its own when nothing has moved yet.
    cfg["observed_addresses"] = [
        {"address": a, "count": e["count"], "sources": len(e["peers"]), "last": e["last"]}
        for a, e in sorted(_addr_sightings.items(), key=lambda kv: -kv[1]["last"])
    ][:8]
    return cfg


@app.post("/controller-config", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_controller_config_route(body: SetControllerConfigRequest):

    # IP-ONLY by design: agent bundles never bake in a hostname (that assumes DNS
    # is configured on every managed host). A legacy "hostname" mode is coerced to
    # "ip", and any hostname value is dropped.
    ip = body.ip.strip()
    hostname = ""
    address_mode = body.address_mode if body.address_mode in ("ip", "all") else "ip"

    if address_mode == "ip" and not ip:
        raise HTTPException(status_code=400, detail="Enter the controller's IP address (or choose 'all detected IPs').")

    if address_mode == "all" and not detect_local_ips():
        raise HTTPException(
            status_code=400,
            detail="No local IP addresses were detected on this controller - check its network interfaces.",
        )

    if not (1 <= body.port <= 65535):
        raise HTTPException(status_code=400, detail="Port must be between 1 and 65535")

    # Capture the address set BEFORE saving, so we can tell whether the controller's
    # address actually changed (and thus whether the self-signed cert's SAN is now
    # stale) rather than regenerating on every unrelated save.
    try:
        old_addrs = set(resolve_controller_addresses(get_controller_config()))
    except Exception:
        old_addrs = set()

    set_controller_config(hostname, ip, address_mode, body.port)
    result = get_controller_config()

    # When the address changes, the default self-signed cert's SAN no longer matches,
    # so agents/clients that verify the pinned cert would hit a hostname mismatch.
    # Regenerate it to cover the new address. NEVER regenerate over an imported PKI
    # cert — the admin owns that one (and its SAN); just flag that it may need
    # reissuing. uvicorn reads the cert once at startup, so a restart is required to
    # actually serve the new cert (surfaced to the UI, not forced here).
    try:
        from backend import tls_manager
        new_addrs = set(resolve_controller_addresses(result))
        if new_addrs and new_addrs != old_addrs:
            if tls_manager.current_is_ours_to_reissue():
                # Do NOT regenerate the live cert here. uvicorn only rereads its
                # cert on restart, so overwriting the served cert/trust now —
                # while the OLD cert is still being served — leaves every TLS
                # client (including this console over loopback, and the client
                # that pins server.crt) verifying the still-served OLD cert
                # against the just-written NEW one. That fails the handshake
                # (HTTPSConnectionPool / SSL error) and the controller becomes
                # unreachable until a manual restart. Instead just flag it: the
                # "Regenerate self-signed cert" action reissues for the new
                # address AND restarts atomically, so the served cert and the
                # pinned trust move together.
                result["cert_stale"] = True
                result["cert_note"] = (
                    "The controller address changed, so the self-signed TLS certificate "
                    "no longer matches it. Click “Regenerate self-signed cert” to "
                    "reissue it for the new address and restart the controller, then "
                    "redistribute the trust bundle / re-download the agent bundle so "
                    "hosts trust and reach it."
                )
            else:
                result["cert_note"] = (
                    "The controller address changed, but a custom (PKI) certificate is "
                    "installed and was left untouched — make sure its SAN covers the new "
                    "address, or import an updated certificate."
                )
    except Exception as e:
        result["cert_warning"] = f"Could not evaluate the TLS certificate: {e}"

    return result


@app.get("/license-config", dependencies=[Depends(require_api_key)])
def get_license_config_route():

    return get_license_config()


@app.post("/license-config", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_license_config_route(body: SetLicenseKeyRequest):

    return set_license_config(body.license_key.strip())


@app.get("/controller-config/local-ips", dependencies=[Depends(require_api_key)])
def get_local_ips_route():
    """Every non-loopback IPv4 address found on this controller right
    now - powers the IP picker/"All Detected IPs" option in Controller
    Configuration so the admin never has to run `ip addr`/`ifconfig` by
    hand.

    In a CONTAINER this can only see the internal docker-bridge IP (172.x) — the
    Docker host's LAN IP is NAT'd away and invisible from inside. So there we prefer
    the operator-set SYSIBLE_CONTROLLER_ADDR and the currently-saved IP, and return
    a note telling the admin to enter the host IP by hand."""
    ips = detect_local_ips()
    if _is_container():
        preferred = []
        adv = (os.getenv("SYSIBLE_CONTROLLER_ADDR") or "").strip()
        saved = (get_controller_config().get("ip") or "").strip()
        for cand in (adv, saved):
            if cand and cand not in preferred:
                preferred.append(cand)
        merged = preferred + [i for i in ips if i not in preferred]
        return {
            "ips": merged,
            "container": True,
            "note": "This controller runs in a container, so it can't auto-detect the Docker "
                    "host's LAN IP — only its internal bridge address. Enter the host's "
                    "reachable IP here (or set SYSIBLE_CONTROLLER_ADDR in the compose env).",
        }
    return {"ips": ips}


@app.get("/controller-config/agent-bundle", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def download_agent_bundle_route():
    """Build and hand back a ready-to-run agent bundle straight from the
    admin GUI - the same zip the Webserver Portal hands a remote host
    operator (see backend/portal_app.py's /files/bundle), generated here
    so one's available even when the portal isn't running, or isn't
    reachable from wherever this GUI happens to be."""

    config = get_controller_config()
    addresses = bundle_addresses(config)

    if not addresses:
        detail = (
            "No local IP addresses were detected on this controller - check its network interfaces."
            if config.get("address_mode") == "all"
            else "Set a Hostname or IP Address above and save before downloading a bundle."
        )
        raise HTTPException(status_code=400, detail=detail)

    filename, zip_bytes = mint_agent_bundle(addresses, config["port"])

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Rebuilt from current config each call — never let a client cache it.
            "Cache-Control": "no-store",
        },
    )


@app.get("/self-enroll-bundle", dependencies=[Depends(require_api_key)])
def self_enroll_bundle_route():
    """Bundle for enrolling the CONTROLLER ITSELF as a managed host, always built
    against loopback (127.0.0.1) rather than the configured LAN address. The
    controller's own agent runs on the same box, so loopback is the most reliable
    target and — crucially — works on a fresh install BEFORE any hostname/IP has
    been configured (the self-signed cert is always scoped to 127.0.0.1). Used by
    `sysible_controller self-enroll`. Same single-use-token minting and host-cap
    enforcement as every other bundle (mint_agent_bundle)."""
    port = (get_controller_config() or {}).get("port") or 9000
    filename, zip_bytes = mint_agent_bundle(["127.0.0.1"], port)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# =========================================================
# TLS CERTIFICATE (admin-only)
# Lets an admin swap the controller's self-signed cert for one issued
# by an external PKI team. See backend/tls_manager.py for the actual
# parse/validate/install/restart logic - these routes just wire it up
# to HTTP the same multipart-upload way remote_routes.py's
# /hosts/{name}/files/upload route already does.
# =========================================================
@app.get("/controller-config/tls/info", dependencies=[Depends(require_api_key)])
def get_tls_info_route():
    """Metadata about whatever cert is currently in front of uvicorn -
    never returns key material."""

    return tls_manager.get_tls_info()


@app.post("/controller-config/tls/install", dependencies=[Depends(require_api_key), Depends(require_superuser)])
async def install_tls_certificate_route(
    cert_file: UploadFile = File(...),
    key_file: UploadFile = File(...),
    chain_file: Optional[UploadFile] = File(None),
):
    """Validates the uploaded cert/key(/chain), installs them as
    server.crt/server.key/trust.crt, then restarts the backend so
    uvicorn actually picks up the new cert - it only reads
    --ssl-certfile/--ssl-keyfile once, at process start, there's no
    dynamic reload. The restart is deliberately delayed a couple
    seconds (see tls_manager.restart_backend) so this response makes it
    back to the GUI first; the GUI itself is expected to suppress its
    backend watchdog for a few seconds around this call (see
    client/events.py's backend_restart_expected signal) so a deliberate
    restart doesn't get mistaken for a crash."""

    # Cap each upload: a PEM cert/key/chain is a few KB, so a 1 MB ceiling is
    # generous. Reading with an explicit bound (read(cap+1)) means a multi-GB body
    # can't be buffered into RAM before we reject it -- matching the portal/SSH
    # upload paths, which are already capped. (Superuser-gated, so this is DoS
    # defence-in-depth, not a privilege boundary.)
    _CERT_UPLOAD_MAX = 1024 * 1024

    async def _read_capped(upload, label):
        if upload is None:
            return None
        data = await upload.read(_CERT_UPLOAD_MAX + 1)
        if len(data) > _CERT_UPLOAD_MAX:
            raise HTTPException(status_code=413, detail=f"{label} is too large (max 1 MB).")
        return data

    cert_pem = await _read_capped(cert_file, "Certificate")
    key_pem = await _read_capped(key_file, "Private key")
    chain_pem = await _read_capped(chain_file, "Chain")

    try:
        info = tls_manager.install_certificate(cert_pem, key_pem, chain_pem or None)
    except tls_manager.TLSValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))

    tls_manager.restart_backend()

    return {
        **info,
        "restarting": True,
        "message": "Certificate installed. The backend is restarting now to apply it.",
    }


@app.post("/controller-config/tls/regenerate-self-signed",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def regenerate_self_signed_route():
    """Regenerate the self-signed TLS certificate ON DEMAND so its SAN matches the
    controller's CURRENT hostname/IP, then restart the backend to serve it. Use this
    when the address was changed (so agents that verify the pinned cert stop hitting
    a hostname mismatch) — unlike the automatic regen on an address change, this
    works even when the config is already saved at the new value. Refuses to clobber
    an imported PKI certificate (regenerate that from your CA instead)."""
    if not tls_manager.current_is_ours_to_reissue():
        raise HTTPException(
            status_code=400,
            detail="A custom (PKI) certificate is installed — regenerating a self-signed "
                   "cert would replace it. Import an updated PKI cert instead.",
        )
    # ONE definition of what the cert must cover, shared with `sysiblectl certs`,
    # so the check and the regenerate can never disagree about the answer.
    addresses = required_cert_addresses(get_controller_config())
    if not addresses:
        raise HTTPException(
            status_code=400,
            detail="Set the controller Hostname/IP first so the certificate can cover it.",
        )
    try:
        info = tls_manager.reissue_server_cert(hostnames=addresses)
    except RuntimeError as e:
        # The local CA is unusable -- ca.crt present, its key gone. Reissuing
        # would mint a new CA over the one the fleet is pinned to and break every
        # agent at once, so tls_manager refuses. Surface that as a 400 with the
        # explanation rather than a 500 with none.
        raise HTTPException(status_code=400, detail=str(e))
    # Re-trust the controller's OWN agent in place: a rotated self-signed cert
    # invalidates every pin, so without this the controller drops out of its own
    # fleet the instant you regenerate ("regenerate killed the enrollment").
    local_agent_retrusted = tls_manager.refresh_local_agent_trust()
    tls_manager.restart_backend()
    msg = "Self-signed certificate regenerated for the current address. The backend is restarting to serve it."
    if local_agent_retrusted:
        msg += " This controller's own agent was re-trusted automatically."
    msg += (" REMOTE hosts must get the new cert to reconnect — re-download / re-run the agent bundle "
            "(or push the refreshed trust bundle) on each; a self-signed cert can't be rotated without "
            "re-trusting pinned agents.")
    return {
        **info,
        "restarting": True,
        "addresses": addresses,
        "local_agent_retrusted": local_agent_retrusted,
        "message": msg,
    }


@app.post("/controller/restart", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_restart_route():
    """Restart the controller backend service (systemctl restart sysible-backend)
    from the web console, so an admin can bounce it without shell access.
    Superuser-only.

    Unlike a self-update this touches only the backend service, not the web
    console (a separate service), so the operator's session survives — API calls
    just blip for a few seconds while it comes back (systemd Restart=always). The
    restart is fired ~1.5s later on a background thread (see tls_manager) so this
    response flushes to the caller before uvicorn is killed."""
    from backend import tls_manager
    tls_manager.restart_backend()
    return {"restarting": True, "service": "sysible-backend"}


@app.post("/controller/decommission",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_decommission_route(body: dict = Body(...), acting: str = Depends(acting_admin_name)):
    """Decommission this controller: NEUTRALIZE it (drop the whole fleet inventory,
    all enrollment tokens, the advertised-address config and per-host state) so it
    manages no hosts and mints no more bundles — then return the exact command to
    tear the deployment down. Administrators are kept, so the operator stays signed
    in. Superuser-gated; requires typing the confirmation phrase. Irreversible."""
    from backend.db import decommission_wipe
    if str((body or {}).get("confirm") or "").strip() != "DECOMMISSION":
        raise HTTPException(status_code=400, detail="Type DECOMMISSION to confirm.")
    removed = decommission_wipe()
    log_admin_audit("controller_decommissioned", acting,
                    f"controller neutralized — {removed} host(s) removed, tokens + address config wiped")
    if _is_container():
        teardown = "docker compose down -v"
        note = ("Run it on the Docker host. `-v` also removes the data volume, "
                "permanently deleting this controller.")
    else:
        teardown = "sudo sysible_controller destroy"
        note = ("Run it on the controller host to remove /opt/sysible, the systemd "
                "units and the database.")
    return {
        "status": "decommissioned",
        "hosts_removed": removed,
        "container": _is_container(),
        "teardown": teardown,
        "message": "This controller has been neutralized — it no longer manages any hosts "
                   "or issues bundles. Finish teardown on the host:\n  " + teardown + "\n\n" + note,
    }


@app.post("/controller/update", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_update_route(acting: str = Depends(acting_admin_name)):
    """Trigger an in-place controller self-update: the same work as the CLI
    `sysible_controller update` (git pull -> rsync into /opt/sysible -> rebuild
    the web console -> restart services). Superuser-only.

    The update restarts BOTH the backend and the web console, so it must NOT run
    as a child of either service: a `systemctl restart` kills the whole service
    cgroup and would abort the update mid-flight. We launch it as a *transient*
    systemd unit (systemd-run --collect), which gets its own cgroup and survives
    the restarts, and we return immediately so this response reaches the caller
    before anything bounces. Progress is in `journalctl -u sysible-self-update`."""
    import os
    import shutil
    import subprocess

    # Containerized controller: there's no git checkout or systemd to self-update.
    # Return the image-pull guidance (not a 500) so the console shows the operator
    # exactly how to update instead of "systemd-run unavailable".
    if _is_container():
        try:
            log_admin_audit("controller_update_started", acting,
                            "update requested on a containerized controller — image-pull guidance returned")
        except Exception:
            pass
        return {"status": "container", "message": _container_update_hint()}

    cli = shutil.which("sysible_controller") or "/usr/local/bin/sysible_controller"
    if not os.path.exists(cli):
        raise HTTPException(status_code=500, detail="Controller CLI not found on this host.")

    unit = "sysible-self-update"
    # Don't stack updates - if one is already in flight, say so.
    try:
        active = subprocess.run(
            ["systemctl", "is-active", f"{unit}.service"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        if active == "active":
            return {"status": "already-running", "message": "An update is already in progress."}
    except Exception:
        pass

    if not shutil.which("systemd-run"):
        raise HTTPException(
            status_code=500,
            detail="systemd-run is unavailable; run 'sudo sysible_controller update' on the host instead.",
        )

    # --collect reaps the transient unit after it exits so the next update can
    # reuse the name. The update itself re-execs the services from a clean cgroup.
    cmd = ["systemd-run", "--collect", f"--unit={unit}",
           "--description=Sysible Controller self-update", cli, "update"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip() or "failed to launch updater"
        raise HTTPException(status_code=500, detail=f"Could not start update: {detail}")

    # Production code change — record it in the audit trail, attributed to the
    # superuser who triggered it (the agent-fleet update is logged too).
    try:
        log_admin_audit("controller_update_started", acting,
                        "in-place controller self-update triggered")
    except Exception:
        pass

    return {
        "status": "started",
        "message": "Update started. The controller and web console will restart shortly — "
                   "you'll be logged out. Wait ~30–60s, then hard-refresh and sign back in.",
    }


@app.post("/controller/webgui/rebuild", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_webgui_rebuild_route(acting: str = Depends(acting_admin_name)):
    """Rebuild the web console front end (npm install + npm run build) from the browser,
    so an admin never needs shell access after pulling new code. The console serves a
    COMPILED bundle (webgui/frontend/dist, not tracked in git), so source changes only
    show once it's rebuilt — the in-app 'Update controller' already does this; this is the
    same build on demand (e.g. after a manual git pull that restarted only the backend).
    Superuser-only. Returns each step's output so the UI can show exactly what happened."""
    from backend import webgui_manager
    result = webgui_manager.install_dependencies()
    try:
        log_admin_audit("controller_update_started", acting,
                        "web console front end rebuilt from the console")
    except Exception:
        pass
    return result


@app.get("/controller/update-status", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_update_status_route():
    """Report the outcome of the most recent controller self-update, so the
    'Update controller' buttons can show the TRUTH (updated to X / failed:
    reason) instead of guessing from whether the console bounced. The updater
    (sysible_controller cmd_update) writes run/last_update.json at each stage;
    we read it back here. Returns status 'none' if no update has ever run."""
    import json
    import time as _t
    from pathlib import Path

    status_file = Path(__file__).resolve().parent.parent / "run" / "last_update.json"
    try:
        rec = json.loads(status_file.read_text())
    except FileNotFoundError:
        return {"status": "none"}
    except Exception as e:
        return {"status": "unknown", "message": f"could not read update status: {e}"}
    ts = rec.get("ts")
    if isinstance(ts, (int, float)):
        rec["age_seconds"] = max(0, int(_t.time() - ts))
    return rec


def _read_update_log(lines=0):
    """The controller self-update's output. Prefers the persistent file the
    updater tees to (run/last_update.log, one run's full output); falls back to
    the systemd journal of the transient unit. `lines` > 0 returns only the tail."""
    from pathlib import Path
    logf = Path(__file__).resolve().parent.parent / "run" / "last_update.log"
    try:
        if logf.exists():
            text = logf.read_text(errors="replace")
            if lines and lines > 0:
                rows = text.splitlines()
                if len(rows) > lines:
                    text = "\n".join(rows[-lines:])
            return text
    except Exception:
        pass
    import subprocess
    n = str(max(1, min(int(lines or 5000), 20000)))
    try:
        proc = subprocess.run(
            ["journalctl", "-u", "sysible-self-update", "-n", n, "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=10,
        )
        out = proc.stdout
        if proc.returncode != 0 and not out:
            out = f"(no update output yet: {proc.stderr.strip() or 'journalctl returned nothing'})"
        return out
    except FileNotFoundError:
        # No journal either -- in a container there never was one. Point at
        # where the output actually is instead of naming a missing tool.
        return ("(no update log on disk, and this Controller has no systemd "
                "journal — it is running in a container. The update output is "
                "on the container's own log: `sysiblectl controller logs`.)")
    except subprocess.TimeoutExpired:
        return "(timed out reading the update log)"


@app.get("/controller/update-log", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def controller_update_log_route(lines: int = 400):
    """Output of the controller self-update (git pull → rsync → rebuild →
    restart) so the UI can stream the commands running and offer a download.
    Superuser-only. `lines` limits to the tail for the live console; pass 0 for
    the full log (download)."""
    return {"log": _read_update_log(lines)}


@app.get("/controller-config/tls/trust-bundle")
def download_trust_bundle_route():
    """Current trust.crt content - what an admin hands to GUI
    machines/agents that were enrolled before this cert was installed,
    so they can refresh their pinned copy by hand (new agent bundles
    pick this up automatically already - see backend/agent_bundle.py).

    DELIBERATELY UNAUTHENTICATED, with the owner's sign-off. A trust anchor is
    public material: it is the certificate this Controller asks everyone to
    pin, it ships in every agent bundle, and the console offers it as a
    download. It carries a public key, a name and a validity window, and no
    secret whatsoever.

    It reveals strictly LESS than the TLS handshake on this same port already
    gives any caller unasked -- the server certificate, with every hostname and
    IP in its SAN.

    It has to be reachable without a key because the first thing a client needs
    it for is establishing trust, which is the very thing it would need in
    order to send a key safely. While this required one, Sysible Connect could
    not bootstrap at all: it pinned the leaf it was served, which stopped being
    verifiable the moment this Controller began issuing leaves from a local CA,
    and reported

        certificate verify failed: unable to get local issuer certificate

    Requiring the key was also actively worse than not: the only way a client
    could fetch this is over a connection it cannot yet verify, so the rule put
    a credential on exactly the hop where a man in the middle could take it.

    What a client pins is still its own decision. It should accept this only
    after checking the anchor actually signed the certificate it was served --
    which is what Connect's _trust_anchor() does.
    """

    try:
        data = tls_manager.trust_bundle_bytes()
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))

    return Response(
        content=data,
        media_type="application/x-pem-file",
        headers={"Content-Disposition": 'attachment; filename="trust.crt"'},
    )


# =========================================================
# ENVIRONMENTAL POLICIES (admin-only)
# Flashback settings for accounts/sudo/umask on managed target hosts -
# System Administration > Environmental Policies pushes these to
# checked hosts, and User & Group Administration uses the password
# sub-object as the flashback for its own Generate Password / Set
# Password validation (see client/api.py's check_password_strength).
# Not to be confused with admin-password-policy below, which only
# governs this controller's own GUI-login administrator accounts.
# =========================================================
@app.get("/environmental-policy", dependencies=[Depends(require_api_key)])
def get_environmental_policy_route():

    return get_environmental_policy()


@app.post("/environmental-policy", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_environmental_policy_route(body: SetEnvironmentalPolicyRequest):

    policy = body.model_dump()
    set_environmental_policy(policy)

    return policy


# =========================================================
# WEBSERVER PORTAL (admin-only)
# Start/stop the separate portal process and manage its login
# credentials - see backend/portal_manager.py and backend/portal_app.py
# for why this is a standalone process rather than routes on this app.
# =========================================================
@app.get("/portal/status", dependencies=[Depends(require_api_key)])
def get_portal_status_route():

    creds = get_portal_credentials()
    last_login = get_last_portal_login()

    status = portal_manager.status()
    status["credentials_configured"] = bool(creds and creds.get("username"))
    status["username"] = creds.get("username") if creds else None
    status["last_changed"] = creds.get("last_changed") if creds else None
    status["last_login"] = last_login

    return status


@app.post("/portal/start", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def start_portal_route():

    return portal_manager.start()


@app.post("/portal/stop", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def stop_portal_route():

    return portal_manager.stop()


@app.post("/portal/credentials", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_portal_credentials_route(body: SetPortalCredentialsRequest):

    username = body.username.strip()

    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be empty")

    if not body.password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    existing = get_portal_credentials()

    # Only enforced once credentials actually exist - the very first
    # time they're set (fresh install) there's nothing yet to confirm
    # against.
    if existing and existing.get("username"):
        if not body.current_password:
            raise HTTPException(status_code=400, detail="Current password is required to reset credentials")

        if not portal_auth.verify_password(
            body.current_password, existing.get("password_salt"), existing.get("password_hash")
        ):
            raise HTTPException(status_code=400, detail="Current password is incorrect")

    salt, password_hash = portal_auth.hash_password(body.password)
    set_portal_credentials(username, password_hash, salt)

    # Every session issued under the old password is invalidated -
    # otherwise a host operator logged in under credentials that were
    # just reset (e.g. because they were thought to be compromised)
    # could keep using the portal until their cookie's TTL ran out.
    delete_all_portal_sessions()

    log_portal_event("credentials_changed", username)

    return {"username": username, "status": "updated"}


@app.delete("/portal/credentials", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def remove_portal_credentials_route(body: RemovePortalCredentialsRequest):

    existing = get_portal_credentials()

    if not existing or not existing.get("username"):
        raise HTTPException(status_code=400, detail="No login credentials are configured")

    if not portal_auth.verify_password(
        body.current_password, existing.get("password_salt"), existing.get("password_hash")
    ):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    removed_username = existing.get("username")

    delete_portal_credentials()

    # No account left to hold a session against - end every session
    # issued under it, same as a credentials reset.
    delete_all_portal_sessions()

    log_portal_event("credentials_removed", removed_username)

    return {"status": "removed"}


@app.get("/portal/login-history", dependencies=[Depends(require_api_key)])
def get_portal_login_history_route(limit: int = 200):
    return {"history": get_portal_login_history(_clamp_limit(limit))}


@app.get("/portal/sessions", dependencies=[Depends(require_api_key)])
def list_portal_sessions_route():
    return {"sessions": list_portal_sessions()}


@app.post("/portal/sessions/{session_id}/revoke", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def revoke_portal_session_route(session_id: int):
    delete_portal_session(session_id)
    return {"status": "revoked"}


# =========================================================
# ADMINISTRATORS (gates the web console itself - the "Sysible
# Administrator Configuration" page. Separate from portal_credentials
# above, which is what a remote host *operator* logs into in a
# browser, not what a Sysible admin uses. All routes still require
# the admin API key, same as every other route in this section -
# this isn't instead of that trust boundary, it's an additional
# human-facing gate on top of it, since the API key alone just
# proves "this is a legitimate Sysible GUI install", not "the person
# currently sitting at it is allowed to use it".
#
# Multiple named administrator accounts, each with their own
# password - replaces the old single shared admin/admin login.
# Account changes and logins are recorded to admin_audit_log; see
# GET /admin/audit-log below.
# =========================================================
@app.get("/admin/setup-required", dependencies=[Depends(require_api_key)])
def admin_setup_required():
    """True on a fresh install where no administrator exists yet - the GUI
    uses this to show a "create your administrator account" screen instead
    of a login screen (there is no default account to log in with)."""
    return {"setup_required": count_administrators() == 0}


@app.post("/admin/setup", dependencies=[Depends(require_api_key)])
def admin_setup(body: AdminSetupRequest):
    """Create the first administrator. Only allowed while the
    administrators table is still empty, so it can't be used to bypass the
    authenticated add-administrator flow once an account exists. The
    operator chooses their own password here (must_change_password=0) -
    there is no default to change."""
    if count_administrators() != 0:
        raise HTTPException(status_code=409, detail="An administrator already exists")

    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be empty")
    if not body.password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    ok, message = validate_password_against_policy(body.password, get_admin_password_policy())
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    salt, password_hash = portal_auth.hash_password(body.password)
    # The first account is always a superuser - someone has to be able to
    # manage the controller, and there's no one to grant the role yet.
    created = add_administrator(
        username, password_hash, salt, must_change_password=0, created_by="setup",
        role="superuser",
    )
    if not created:
        raise HTTPException(status_code=409, detail="An administrator with that username already exists")

    log_admin_audit("administrator_added", username, "first-run setup (superuser)")

    # Creating the first admin also logs them in: mint the same RBAC identity
    # token /admin/login issues, so the GUI can immediately perform superuser
    # actions (controller config, host enrollment, ...) without a redundant
    # log-out/log-in. Without this the client entered the dashboard with no
    # token and every superuser call 401'd until the operator re-authenticated.
    role = "superuser"
    token = secrets.token_hex(32)
    create_admin_token(token, username, role, time.time() + 12 * 60 * 60)
    record_administrator_login(username)

    return {"username": username, "status": "created", "role": role, "token": token}


# Defense-in-depth brute-force throttle for the GUI admin login. This
# endpoint is already behind the API key (so it isn't a remote guessing
# target without that secret), but a lenient lockout adds a second layer at no
# real usability cost. Backed by the DB (login_throttle table) so the lockout
# SURVIVES a controller restart / crash-loop — an attacker can no longer reset
# accumulated failures by bouncing the process.
_ADMIN_LOGIN_MAX_FAILURES = 10
_ADMIN_LOGIN_WINDOW_S = 15 * 60
_ADMIN_LOGIN_LOCKOUT_S = 10 * 60

# Decoy credential: when the submitted username doesn't exist we still run a full
# PBKDF2 verify against this fixed hash so the response time is the same as for a
# real account — otherwise the short-circuited (fast) miss is a username-enumeration
# timing oracle. Generated once per process from a random password (never matches).
_DECOY_SALT, _DECOY_HASH = portal_auth.hash_password(secrets.token_hex(16))


def _admin_login_locked_for(key):
    from backend import db
    try:
        return db.login_throttle_locked_for(key)
    except Exception:
        return 0  # never let a throttle-store hiccup block a legitimate login


def _admin_login_record_failure(key):
    from backend import db
    try:
        db.login_throttle_record_failure(
            key, _ADMIN_LOGIN_WINDOW_S, _ADMIN_LOGIN_MAX_FAILURES, _ADMIN_LOGIN_LOCKOUT_S)
    except Exception:
        pass


def _admin_login_clear(key):
    from backend import db
    try:
        db.login_throttle_clear(key)
    except Exception:
        pass


@app.post("/admin/login", dependencies=[Depends(require_api_key)])
def admin_login(body: AdminLoginRequest, request: Request):

    username = body.username.strip()

    # Throttle per USERNAME, not per client IP. Every console login reaches the
    # controller from the single BFF process, so an IP key lumped all admins into
    # one bucket — 10 failures locked out the whole console, and one account's
    # failures locked others. Per-username gives each account its own lockout;
    # volumetric abuse is separately bounded by the BFF's per-real-client-IP
    # throttle (webgui/server.py) and the root-only API key.
    throttle_key = username or "(empty)"

    locked = _admin_login_locked_for(throttle_key)
    if locked:
        log_admin_audit("login_throttled", username, f"locked {locked}s")
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in about {max(1, locked // 60)} minute(s).",
        )

    admin = get_administrator(username)

    if admin is not None:
        valid = portal_auth.verify_password(
            body.password, admin["password_salt"], admin["password_hash"])
    else:
        # Decoy verify so a nonexistent username costs the same PBKDF2 time as a
        # real one (closes the username-enumeration timing oracle).
        portal_auth.verify_password(body.password, _DECOY_SALT, _DECOY_HASH)
        valid = False

    if not valid:
        _admin_login_record_failure(throttle_key)
        log_admin_audit("login_failed", username, "Invalid username or password")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # Transparently upgrade a legacy/under-cost password hash to the current PBKDF2
    # cost now that we hold the plaintext and it verified — so no under-cost hash
    # (and the enumeration timing asymmetry it creates vs the fixed-cost decoy) lingers.
    if admin is not None and portal_auth.needs_rehash(admin.get("password_hash")):
        try:
            _salt, _hash = portal_auth.hash_password(body.password)
            update_administrator_password(username, _hash, _salt,
                                          must_change_password=admin.get("must_change_password", 0))
        except Exception:
            pass

    _admin_login_clear(throttle_key)
    record_administrator_login(username)
    log_admin_audit("login_success", username, "")

    # Issue an identity token bound to this admin. The client sends it back
    # on subsequent requests so dispatch can tag tasks with an unforgeable
    # initiating username (see queue_agent_task). 12-hour lifetime.
    # An absent/blank role defaults to least-privilege (auditor), never superuser.
    role = admin.get("role") or "auditor"
    token = secrets.token_hex(32)
    create_admin_token(token, username, role, time.time() + 12 * 60 * 60)

    return {
        "status": "ok",
        "username": username,
        "role": role,
        "token": token,
        "must_change_password": bool(admin["must_change_password"]),
        # Per-admin opt-in for the Sysible Connect terminal's "Send sudo
        # password" button (granted by a superuser). Both front ends read this.
        "sudo_connect": bool(admin.get("sudo_connect")),
    }


@app.post("/auth/api-key")
def issue_api_key_for_superuser(body: AdminLoginRequest, request: Request):
    """Exchange a superuser's console credentials for the backend API key.

    This is the ONE backend route that hands out the admin API key without
    already holding it — it's how a sibling tool (e.g. the Sysible Linux
    Engineering Platform) connects without an operator having to fish the key
    out of /opt/sysible/api_key.txt by hand. It is therefore gated exactly as
    hard as a superuser console login and no softer:

      * same per-username lockout as /admin/login (brute-force bound),
      * constant-time decoy verify for unknown usernames (no enumeration oracle),
      * the key is returned ONLY to an account whose role is 'superuser'. A
        correctly-authenticated sysadmin/auditor is refused (403) — extracting
        the master key is a superuser-only act.

    Deliberately NOT behind require_api_key: needing the key to obtain the key
    is the exact friction this removes. The throttle + role gate + audit trail
    are the compensating controls.

    Network gate (defence against pulling the master key straight off the
    LAN-exposed :9000): the request must either originate from loopback — the
    co-located BFF/CLI reaching the backend over 127.0.0.1 — OR carry the SLOP
    gateway shared secret, mirroring /admin/enroll-token/generate. A superuser's
    console password alone, replayed from another host on the LAN, no longer
    yields the root master key: the exchange only works through the gateway/BFF."""
    if not (_is_loopback(request) or _gateway_secret_ok(request)):
        log_admin_audit("api_key_issue_denied", (body.username or "").strip(),
                        "off-gateway request refused (not loopback / no shared secret)")
        raise HTTPException(
            status_code=403,
            detail="This endpoint is reachable only through the local gateway/BFF.")

    # --- SSO path: no console password (the SLOP login carries through) --------
    # When a sibling relays a gateway-asserted identity (X-Sysible-User/-Role) AND
    # proves trust with the SLOP shared secret, issue the key WITHOUT a password.
    # SSO users authenticate at SLOP and have NO local Controller password, so the
    # shared secret + the SLOP-asserted identity ARE the authentication — the same
    # trust model as /admin/sso-provision. Gated to a superuser identity (extracting
    # the master key is superuser-only) and to a secret-proven request (a bare
    # loopback caller still takes the password path below). Triggered only when an
    # X-Sysible-User header is present, so a normal username/password call is
    # unaffected.
    sso_user = (request.headers.get("x-sysible-user") or "").strip()
    if sso_user and _gateway_secret_ok(request):
        sso_role = (request.headers.get("x-sysible-role") or "").strip().lower()
        if sso_role != "superuser":
            log_admin_audit("api_key_issue_denied", sso_user,
                            f"SSO identity role={sso_role or 'none'} is not superuser")
            raise HTTPException(
                status_code=403,
                detail="Connecting an external tool via SSO requires a superuser identity.")
        log_admin_audit("api_key_issued", sso_user,
                        "backend API key issued to a connecting tool via SLOP SSO (no password)")
        from backend.auth import get_or_create_api_key
        return {"status": "ok", "api_key": get_or_create_api_key()}

    username = body.username.strip()
    throttle_key = username or "(empty)"

    locked = _admin_login_locked_for(throttle_key)
    if locked:
        log_admin_audit("api_key_issue_throttled", username, f"locked {locked}s")
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in about {max(1, locked // 60)} minute(s).",
        )

    admin = get_administrator(username)
    if admin is not None:
        valid = portal_auth.verify_password(
            body.password, admin["password_salt"], admin["password_hash"])
    else:
        portal_auth.verify_password(body.password, _DECOY_SALT, _DECOY_HASH)
        valid = False

    if not valid:
        _admin_login_record_failure(throttle_key)
        log_admin_audit("api_key_issue_failed", username, "Invalid username or password")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # Default an absent/blank role to least-privilege (auditor), never superuser —
    # a null role must not be handed the master API key. (Real admins carry an
    # explicit role via the column default; this only guards a data anomaly.)
    role = admin.get("role") or "auditor"
    if role != "superuser":
        # Password was correct, so this is not a brute-force signal — don't count
        # it toward the lockout; just refuse on insufficient role.
        log_admin_audit("api_key_issue_denied", username, f"role={role}")
        raise HTTPException(
            status_code=403,
            detail="Connecting an external tool requires a superuser account.",
        )

    _admin_login_clear(throttle_key)
    log_admin_audit("api_key_issued", username, "backend API key issued to a connecting tool")

    from backend.auth import get_or_create_api_key
    return {"status": "ok", "api_key": get_or_create_api_key()}


# SLOP role name -> Controller role. SLOP's "operator" is the Controller's
# "sysadmin"; anything unrecognised falls closed to the read-only auditor. Kept
# here (not only in the BFF) because the run-as resolution needs the same mapping
# and two copies of a privilege table drift.
SSO_ROLE_MAP = {"superuser": "superuser", "operator": "sysadmin", "auditor": "auditor"}


def sso_role_for(asserted: str) -> str:
    return SSO_ROLE_MAP.get((asserted or "").strip().lower(), "auditor")


def ensure_sso_account(username: str, role: str, origin: str = "gateway") -> None:
    """Make sure an SSO-owned administrator row exists for `username` at `role`.

    SLOP is the identity authority, so a first-seen SSO user is provisioned and an
    existing SSO-owned account's role is realigned to what SLOP asserts. An account
    NOT created by SSO is never re-graded here (raises ValueError), so this path can
    only manage its OWN accounts and cannot silently promote a locally-managed admin.

    THE CALLER MUST HAVE PROVEN the request transited the gateway (the shared
    secret) before calling this — it creates administrator rows.
    """
    acct = get_administrator(username)
    if acct is None:
        # Validate before CREATING a row (an existing account is left alone, so an
        # older name that predates this check keeps working). The name ends up in the
        # audit trail and, as the run-as, inside a host command — shlex-quoted there,
        # but the Controller's own admin-name policy is the right floor either way.
        # SLOP's own username rule is narrower than this apart from a leading '.'/'-'.
        from backend.models.portal_models import _validate_admin_name
        username = _validate_admin_name(username)     # raises ValueError if malformed
        # Unusable local password — SSO users never authenticate here.
        salt, password_hash = portal_auth.hash_password(secrets.token_urlsafe(32))
        add_administrator(username, password_hash, salt, must_change_password=0,
                          created_by="sso", role=role)
        log_admin_audit("sso_account_provisioned", username,
                        f"role={role} (via SLOP SSO, {origin})")
        return
    if (acct.get("created_by") or "") != "sso":
        # ADOPT it rather than refusing. Refusing looks safe and is actually a
        # dead end: the console can't mint a session, so the operator lands on its
        # own login screen — which in SSO mode answers every credential with "this
        # console has no separate login". A controller set up standalone and later
        # put behind SLOP hit this on the very first sign-in, because both default
        # to the name `admin`, and no amount of retrying cleared it.
        #
        # Adoption escalates nothing: the role written is the one SLOP asserts, and
        # only a SLOP superuser can mint a username at all — they can already reach
        # any role here by choosing a name that is free. What it does do is move
        # ownership, so it is lossy in the safe direction (see the db helper): the
        # local password is scrubbed unusable and sudo_connect is revoked.
        # Hold an adopted name to the SAME policy a new one must pass. The name
        # becomes a run-as — it reaches a host command as the account a shell runs
        # under (see remote_routes._resolve_admin_username) — so a legacy row with
        # a name today's rules would refuse must not become SSO-owned by adoption.
        from backend.models.portal_models import _validate_admin_name
        _validate_admin_name(username)            # raises ValueError if malformed
        prev_role = acct.get("role") or "superuser"
        prev_owner = acct.get("created_by") or "unknown"
        salt, password_hash = portal_auth.hash_password(secrets.token_urlsafe(32))
        adopt_administrator_for_sso(username, role, password_hash, salt)
        log_admin_audit("sso_account_adopted", username,
                        f"local account (created_by={prev_owner}, role={prev_role}) "
                        f"taken over by SLOP SSO at role={role}; local password "
                        f"disabled and sudo_connect revoked ({origin})")
        return
    if (acct.get("role") or "superuser") != role:
        # SLOP is authoritative for identity → keep the local SSO role in lockstep.
        set_administrator_role(username, role)
        log_admin_audit("sso_role_synced", username,
                        f"role -> {role} (via SLOP SSO, {origin})")


@app.post("/admin/sso-provision", dependencies=[Depends(require_api_key)])
def admin_sso_provision(request: Request, body: dict = Body(...)):
    """Bridge for SLOP single sign-on (unified login across the Sysible apps).

    The web console holds the root-only backend API key. When it is fronted by
    the SLOP gateway, the gateway has ALREADY authenticated the browser (against
    SLOP's user store) and asserts the identity to the console. The console then
    calls this endpoint, on the API key AND the gateway shared secret, to turn
    that asserted identity into a normal RBAC token it can use for all the
    console's backend calls:

      * ensure a matching administrator account exists with the asserted role —
        SLOP is the identity authority, so a new SSO user is provisioned and an
        existing SSO-owned account's role is realigned to what SLOP asserts;
      * mint and return a standard admin token for it (the same kind /admin/login
        issues), so every existing token-gated route works unchanged.

    NO password is involved: SSO users authenticate at SLOP, never here. The
    account is created with an unusable random password so it can't be logged
    into locally — it exists only to satisfy token resolution and RBAC.

    Trust boundary (do NOT rely on require_api_key alone): a bare-API-key caller
    on the LAN must NOT be able to mint or promote a superuser through this path.
    So the request must PROVE it transited the gateway — the SLOP shared secret,
    constant-time compared — and SSO must actually be configured (secret set); a
    missing/mismatched secret is refused. And an account NOT created by SSO is
    never re-graded here, so this path can only manage its OWN (created_by='sso')
    accounts and can't silently promote a locally-managed admin to superuser.
    """
    if not _gateway_secret_ok(request):
        raise HTTPException(
            status_code=403,
            detail="SSO provisioning requires the gateway shared secret "
                   "(SYSIBLE_SSO_SHARED_SECRET); refused.")

    username = (str(body.get("username") or "")).strip()
    role = body.get("role")
    if role not in ("superuser", "sysadmin", "auditor"):
        role = "auditor"  # fail closed to least privilege on an unknown role
    if not username:
        raise HTTPException(status_code=400, detail="username is required")

    # Originating identity for the audit trail: the request proved it came through
    # the gateway (secret verified above), so attribute the provision to the
    # gateway acting for this asserted username, not just the target name.
    origin = f"gateway({request.client.host if request.client else '?'})"

    try:
        ensure_sso_account(username, role, origin)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    token = secrets.token_hex(32)
    create_admin_token(token, username, role, time.time() + 12 * 60 * 60)
    record_administrator_login(username)
    # Re-read after ensuring the row: for a freshly provisioned account this is the
    # column default (off), and for an existing one it is that admin's real flag.
    sudo_connect = bool((get_administrator(username) or {}).get("sudo_connect"))
    return {"username": username, "role": role, "token": token, "sudo_connect": sudo_connect}


@app.get("/admin/whoami", dependencies=[Depends(require_api_key)])
def admin_whoami(request: Request):
    """Resolve the caller's admin token to its LIVE identity/role, or 401 if the
    token has been revoked (account removed, role changed, expired). The web
    console calls this periodically so a demoted or removed admin's session is
    dropped promptly instead of coasting on a still-signed cookie until the 12h
    token expiry. resolve_admin_token does the live-account cross-check."""
    token = request.headers.get("X-Sysible-Admin-Token")
    admin = resolve_admin_token(token) if token else None
    if not admin:
        raise HTTPException(status_code=401, detail="Invalid or expired admin token")
    return {"username": admin["username"], "role": admin["role"]}


@app.post("/admin/logout", dependencies=[Depends(require_api_key)])
def admin_logout(request: Request):
    """Invalidate the caller's RBAC identity token so it can't be reused after
    they log out. Best-effort and idempotent: a missing/unknown token is a
    no-op (the client clears its own copy regardless). The admin's account is
    untouched - this only revokes the current session's token."""
    token = request.headers.get("X-Sysible-Admin-Token")
    username = ""
    if token:
        admin = resolve_admin_token(token)
        if admin:
            username = admin.get("username", "")
        delete_admin_token(token)
    if username:
        log_admin_audit("logout", username, "")
    return {"status": "ok"}


@app.get("/admin/administrators", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def list_administrators_route():
    """Username, account metadata only - never password hash/salt.
    Superuser-gated: the administrator roster is a superuser surface (a
    sysadmin has no business enumerating the other admins and their roles)."""

    return {"administrators": list_administrators()}


@app.post("/admin/administrators", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def add_administrator_route(body: AddAdministratorRequest, acting: str = Depends(acting_admin_name)):
    from backend.edition import enforce_role_limit
    from backend.db import count_administrators_by_role

    username = body.username.strip()

    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be empty")

    if not body.password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    role = (body.role or "sysadmin").strip().lower()
    if role not in ("superuser", "sysadmin", "auditor"):
        raise HTTPException(status_code=400, detail="Role must be 'superuser', 'sysadmin', or 'auditor'")

    # Edition seat cap (Community: 2 superusers, 5 sysadmins; 'auditor' is
    # read-only and uncapped — enforce_role_limit no-ops for unknown roles).
    enforce_role_limit(role, count_administrators_by_role(role))

    ok, message = validate_password_against_policy(body.password, get_admin_password_policy())
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    salt, password_hash = portal_auth.hash_password(body.password)
    created = add_administrator(
        username, password_hash, salt, must_change_password=1,
        created_by=acting, role=role,
    )

    if not created:
        raise HTTPException(status_code=409, detail="An administrator with that username already exists")

    log_admin_audit("administrator_added", username, f"{role} added by {acting}")

    return {"username": username, "status": "added", "role": role}


@app.delete("/admin/administrators/{username}", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def remove_administrator_route(username: str, acting: str = Depends(acting_admin_name)):

    target = get_administrator(username)
    if target is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    if count_administrators() <= 1:
        raise HTTPException(status_code=400, detail="Cannot remove the last remaining administrator")

    # Deleting the LAST superuser leaves nobody who can manage admins, enroll/
    # remove hosts, change controller config, or run the portal — the same
    # lockout the role-demote path already refuses. The total-admin check above
    # doesn't catch it (sysadmins/auditors can still exist), so guard the role
    # count explicitly. Recovery would otherwise require `sysible_controller
    # reset-admin` on the host console.
    if (target.get("role") or "superuser") == "superuser" and \
            count_administrators_by_role("superuser") <= 1:
        raise HTTPException(
            status_code=400,
            detail="Cannot remove the last remaining superuser — promote another "
                   "administrator to superuser first.")

    remove_administrator(username)
    log_admin_audit("administrator_removed", username, f"removed by {acting}")

    return {"username": username, "status": "removed"}


@app.post("/admin/administrators/{username}/sudo-connect",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_administrator_sudo_connect_route(username: str, body: SetSudoConnectRequest,
                                         acting: str = Depends(acting_admin_name)):
    """Superuser-gated: grant or revoke an administrator's access to the
    Sysible Connect terminal's "Send sudo password" button. Off by default;
    applies to every account (a superuser can grant their own)."""
    if get_administrator(username) is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    set_administrator_sudo_connect(username, body.allowed)
    log_admin_audit(
        "sudo_connect_set", username,
        f"{'granted' if body.allowed else 'revoked'} by {acting}")

    return {"username": username, "sudo_connect": bool(body.allowed)}


@app.post("/admin/administrators/{username}/role",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_administrator_role_route(username: str, body: SetRoleRequest,
                                 acting: str = Depends(acting_admin_name)):
    """Superuser-gated promote/demote of an administrator's role
    ('superuser' | 'sysadmin' | 'auditor'). Guards:
      - refuse to demote the LAST superuser (would lock everyone out of admin
        management, controller config, the portal, ...);
      - honour the edition seat caps when promoting into a capped role.
    The role takes full effect at the target admin's next login (their current
    token keeps its old role until it expires / they re-log in)."""
    from backend.edition import enforce_role_limit

    admin = get_administrator(username)
    if admin is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    new_role = (body.role or "").strip().lower()
    if new_role not in ("superuser", "sysadmin", "auditor"):
        raise HTTPException(status_code=400, detail="Role must be 'superuser', 'sysadmin', or 'auditor'")

    current = (admin.get("role") or "superuser")
    if new_role == current:
        return {"username": username, "role": new_role, "status": "unchanged"}

    if current == "superuser" and count_administrators_by_role("superuser") <= 1:
        raise HTTPException(status_code=400, detail="Cannot change the role of the last remaining superuser.")

    # Edition seat cap on the destination role (auditor is uncapped -> no-op).
    enforce_role_limit(new_role, count_administrators_by_role(new_role))

    set_administrator_role(username, new_role)
    # Revoke the target's live sessions so the new role takes effect immediately
    # (a demoted superuser must not keep superuser powers on their old token).
    delete_admin_tokens_for_user(username)
    log_admin_audit("administrator_role_changed", username,
                    f"{current} -> {new_role} by {acting}")
    return {"username": username, "role": new_role, "status": "updated"}


@app.post("/admin/credentials", dependencies=[Depends(require_api_key)])
def change_admin_credentials(body: ChangeAdminCredentialsRequest):
    """Self-service username/password change for the currently
    logged-in administrator named in body.username."""

    admin = get_administrator(body.username)

    if admin is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    if not portal_auth.verify_password(
        body.current_password, admin["password_salt"], admin["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    # Both fields are optional (the UI labels them so): a blank new username keeps
    # the current one, a blank new password keeps the current one. This lets an
    # admin rename WITHOUT also setting a new password (which used to be rejected
    # with "Password cannot be empty", making a username-only change impossible).
    new_username = body.new_username.strip() or body.username

    changed = False
    if new_username != body.username:
        renamed = update_administrator_username(body.username, new_username)
        if not renamed:
            raise HTTPException(status_code=409, detail="An administrator with that username already exists")
        changed = True

    if body.new_password:
        ok, message = validate_password_against_policy(body.new_password, get_admin_password_policy())
        if not ok:
            raise HTTPException(status_code=400, detail=message)
        salt, password_hash = portal_auth.hash_password(body.new_password)
        update_administrator_password(new_username, password_hash, salt, must_change_password=0)
        changed = True

    if not changed:
        raise HTTPException(status_code=400, detail="Enter a new username or a new password to change.")

    # Invalidate every live admin token for this account after a credential change,
    # matching the admin-reset path — a password change must not leave other
    # already-issued sessions valid (resolve_admin_token can't retroactively catch
    # them). The caller re-authenticates with the new credentials on their next call.
    delete_admin_tokens_for_user(body.username)
    if new_username != body.username:
        delete_admin_tokens_for_user(new_username)

    log_admin_audit("credentials_changed", new_username, "self-service username/password change")

    return {"username": new_username, "status": "updated"}


@app.post("/admin/force-password-change", dependencies=[Depends(require_api_key)])
def force_admin_password_change(body: ForcePasswordChangeRequest):
    """Used right after login when must_change_password is set -
    same verification as change_admin_credentials but no username
    change, and clears the forced-change flag."""

    admin = get_administrator(body.username)

    if admin is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    if not portal_auth.verify_password(
        body.current_password, admin["password_salt"], admin["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    if not body.new_password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    ok, message = validate_password_against_policy(body.new_password, get_admin_password_policy())
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    salt, password_hash = portal_auth.hash_password(body.new_password)
    update_administrator_password(body.username, password_hash, salt, must_change_password=0)

    # Drop any tokens issued against the temporary/expired credential so the forced
    # change can't leave a pre-rotation session valid — the admin re-logs in with the
    # new password (matching the reset path).
    delete_admin_tokens_for_user(body.username)

    log_admin_audit("forced_password_change_completed", body.username, "")

    return {"username": body.username, "status": "updated"}


@app.post("/admin/administrators/{username}/password",
          dependencies=[Depends(require_api_key), Depends(require_superuser)])
def reset_administrator_password_route(username: str, body: ResetAdministratorPasswordRequest,
                                       acting: str = Depends(acting_admin_name)):
    """Superuser resets ANOTHER administrator's password without knowing the
    target's current password. The target must change it on next login."""

    admin = get_administrator(username)

    if admin is None:
        raise HTTPException(status_code=404, detail="No such administrator")

    if not body.new_password:
        raise HTTPException(status_code=400, detail="Password cannot be empty")

    ok, message = validate_password_against_policy(body.new_password, get_admin_password_policy())
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    salt, password_hash = portal_auth.hash_password(body.new_password)
    update_administrator_password(username, password_hash, salt, must_change_password=1)
    # Kill the target's existing sessions — a password reset on a suspected-
    # compromised account must invalidate any token the attacker already holds
    # (username/role are unchanged, so resolve_admin_token can't catch this).
    delete_admin_tokens_for_user(username)

    log_admin_audit("password_reset", username, f"reset by {acting}")

    return {"username": username, "status": "reset"}


@app.get("/admin/audit-log", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def get_admin_audit_log_route(limit: int = 200):
    # Superuser-gated: login attempts and administrator-account changes.
    return {"entries": get_admin_audit_log(_clamp_limit(limit))}


# =========================================================
# ADMINISTRATOR PASSWORD POLICY (admin-only)
# Governs the Sysible Controller's own GUI-login administrator
# accounts only - completely separate from environmental-policy
# above, which governs target Linux accounts on managed hosts.
# Configured from Sysible Controller Settings; enforced above in
# add_administrator_route / change_admin_credentials /
# force_admin_password_change.
# =========================================================
@app.get("/admin/password-policy", dependencies=[Depends(require_api_key)])
def get_admin_password_policy_route():

    return get_admin_password_policy()


@app.post("/admin/password-policy", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_admin_password_policy_route(body: SetAdminPasswordPolicyRequest):

    policy = body.model_dump()
    set_admin_password_policy(policy)

    return policy


@app.get("/portal/config", dependencies=[Depends(require_api_key)])
def get_portal_config_route():

    return get_portal_config()


@app.post("/portal/config", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def set_portal_config_route(body: SetPortalPortRequest):

    if not (1 <= body.port <= 65535):
        raise HTTPException(status_code=400, detail="Port must be between 1 and 65535")

    set_portal_port(body.port)

    return get_portal_config()


# =========================================================
# WEBSERVER PORTAL FILE POOL (admin-only)
# Shared pool, not per-host: "uploads" are files a host operator sent
# in through the portal, "downloads" are files the admin staged there
# for a host operator to grab. See backend/portal_files.py.
# =========================================================
@app.get("/portal/files/uploads", dependencies=[Depends(require_api_key)])
def list_portal_uploads_route():

    return {"files": portal_files.list_uploads()}


@app.get("/portal/files/uploads/{filename}", dependencies=[Depends(require_api_key)])
def fetch_portal_upload_route(filename: str):

    try:
        path = portal_files.upload_path(filename)
    except (portal_files.InvalidFilename, FileNotFoundError):
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(path, filename=path.name)


@app.delete("/portal/files/uploads/{filename}", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def delete_portal_upload_route(filename: str):

    try:
        deleted = portal_files.delete_upload(filename)
    except portal_files.InvalidFilename:
        raise HTTPException(status_code=404, detail="File not found")

    if not deleted:
        raise HTTPException(status_code=404, detail="File not found")

    return {"status": "deleted", "filename": filename}


@app.get("/portal/files/downloads", dependencies=[Depends(require_api_key)])
def list_portal_downloads_route():

    return {"files": portal_files.list_downloads()}


@app.post("/portal/files/downloads", dependencies=[Depends(require_api_key), Depends(require_superuser)])
async def stage_portal_download_route(request: Request, file: UploadFile = File(...)):

    # Bounded read so a single staged upload can't drive unbounded memory: reject an
    # oversized declared Content-Length up front, and cap the actual read so a
    # mis-declared/chunked body can't exceed the ceiling either.
    _max = _PORTAL_STAGE_MAX_BYTES
    _clen = request.headers.get("content-length")
    if _clen:
        try:
            if int(_clen) > _max + 4096:
                raise HTTPException(status_code=413,
                                    detail=f"File exceeds the {_max}-byte staging limit.")
        except ValueError:
            pass
    data = await file.read(_max + 1)
    if len(data) > _max:
        raise HTTPException(status_code=413,
                            detail=f"File exceeds the {_max}-byte staging limit.")

    try:
        saved_as = portal_files.save_download(file.filename, data)
    except portal_files.InvalidFilename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    return {"status": "staged", "filename": saved_as}


@app.delete("/portal/files/downloads/{filename}", dependencies=[Depends(require_api_key), Depends(require_superuser)])
def delete_portal_download_route(filename: str):

    try:
        deleted = portal_files.delete_download(filename)
    except portal_files.InvalidFilename:
        raise HTTPException(status_code=404, detail="File not found")

    if not deleted:
        raise HTTPException(status_code=404, detail="File not found")

    return {"status": "deleted", "filename": filename}


# =========================================================
# ROOT
# =========================================================
@app.get("/")
def root():

    return {
        "application": "Sysible Controller",
        "status": "running"
    }
