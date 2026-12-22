"""
Sysible Web GUI - the browser-based front end to the Sysible Controller,
reachable from any machine on the network, no local install required.

Architecture (why it's shaped this way)
---------------------------------------
This is a thin **backend-for-frontend (BFF)**. It does NOT re-implement
any host-management logic. Instead it imports the shared, battle-tested
helpers under client/:

  * client.api               - admin login, agents, edition, base-URL/key
  * client._api_dispatch     - list_merged_hosts(), run_on_entry(),
                               poll_entry_result()  (agent-queue vs. SSH
                               dispatch hidden behind one call)
  * client._api_* (cmd_*)    - the hundreds of pure-Python shell-command
                               builders the tool catalog uses

The React SPA never builds shell commands and never sees the controller
API key. It sends {action, params, targets}; this service looks the
action up in webgui/actions.py, calls the matching cmd_* builder to get
the exact shell string to run, dispatches it across the selected hosts,
and returns per-host results. Adding a tool is therefore a matter of
registering more actions, not re-writing dispatch logic per tool.

Auth: the browser logs in with a controller administrator's credentials.
We verify them against the controller's /admin/login (through client.api,
which holds the API key server-side) and then set a signed, http-only
session cookie via Starlette's SessionMiddleware. The API key stays on
this server; it is never exposed to the browser.

Run:
    cd webgui
    pip install -r requirements.txt
    # the controller API key + base URL are read by client.api from the
    # usual env/files (SYSIBLE_API_BASE_URL, SYSIBLE_API_KEY / key file)
    SYSIBLE_WEBGUI_SECRET="<random>" uvicorn server:app --host 0.0.0.0 --port 8800

Serve the built SPA (frontend/dist) from the same service, or put both
behind a TLS-terminating reverse proxy. See README.md.
"""
import asyncio
import os
import re
import secrets
import shlex
import sys
import tempfile
import threading
from pathlib import Path

# Make the repo root importable so `import client.*` works whether this
# service is launched from webgui/ or the repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fastapi import (
    FastAPI, HTTPException, Request, Depends,
    UploadFile, File, Form,
)
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.middleware.sessions import SessionMiddleware

from client import api
from client import _api_dispatch as dispatch
from client import _api_users
from webgui import actions

import logging as _logging
_log = _logging.getLogger("sysible.webgui")


def _bad_gateway(exc):
    """A 502 for a failed controller round-trip. The exception text (which can carry
    the controller's internal hostname/IP/port) is logged server-side, NOT echoed to
    the browser -- the client only sees a constant message."""
    _log.warning("controller round-trip failed: %s", exc)
    return HTTPException(status_code=502, detail="Controller unreachable.")


# docs_url/redoc_url/openapi_url disabled: this console is built to be
# network-reachable, so we don't publish the interactive Swagger/ReDoc consoles
# or the OpenAPI schema (a full map of the API surface) to anyone who can reach
# the port — matching the controller backend and the portal.
app = FastAPI(title="Sysible Web GUI", docs_url=None, redoc_url=None, openapi_url=None)

# Signed http-only session cookie. Set SYSIBLE_WEBGUI_SECRET in the
# environment for a stable secret across restarts; a random per-process
# secret (the last-resort fallback) logs everyone out whenever the service
# restarts — and if it differs between the process that SET a login cookie and
# the one that READS the next request, every login "flashes then bounces back
# to the login page" (the cookie can't be verified).
#
# Resolution order, most-stable first:
#   1. $SYSIBLE_WEBGUI_SECRET (webgui_manager sets this for native installs).
#   2. The persisted secret file — run/webgui.secret — which BOTH the native
#      webgui_manager and the container entrypoint write. Reading it directly
#      means sessions stay valid even if the env var didn't propagate to this
#      process (e.g. through supervisord in the container image).
#   3. A random per-process secret, with a loud warning (sessions won't survive
#      a restart / a second worker).
def _resolve_session_secret():
    env = os.getenv("SYSIBLE_WEBGUI_SECRET")
    if env:
        return env
    run_dir = os.getenv("SYSIBLE_RUN_DIR") or os.getenv("SYSIBLE_DATA_DIR")
    candidates = []
    if run_dir:
        candidates.append(os.path.join(run_dir, "webgui.secret"))
        candidates.append(os.path.join(run_dir, "run", "webgui.secret"))
    for path in candidates:
        try:
            with open(path) as fh:
                val = fh.read().strip()
            if val:
                return val
        except OSError:
            continue
    _log.warning(
        "SYSIBLE_WEBGUI_SECRET is not set and no persisted webgui.secret was found; "
        "using a random per-process session secret. Sessions will NOT survive a "
        "restart, and logins may bounce back to the login page. Set "
        "SYSIBLE_WEBGUI_SECRET (or ensure run/webgui.secret is readable)."
    )
    return secrets.token_hex(32)

_SECRET = _resolve_session_secret()

# Sessions expire so an unattended browser doesn't stay logged in forever.
# Default 12h; override with SYSIBLE_WEBGUI_SESSION_MAX_AGE (seconds).
try:
    _SESSION_MAX_AGE = int(os.getenv("SYSIBLE_WEBGUI_SESSION_MAX_AGE", "43200"))
except ValueError:
    _SESSION_MAX_AGE = 43200

# Hard ceiling on how much of a file upload this BFF will buffer for a pure-SSH
# host (agent hosts are separately capped far lower by the in-task transfer
# limit). Prevents a single upload from OOM'ing the shared single-process BFF.
# Default 100 MB; tune with SYSIBLE_MAX_SSH_UPLOAD_BYTES.
try:
    _MAX_SSH_UPLOAD_BYTES = int(os.getenv("SYSIBLE_MAX_SSH_UPLOAD_BYTES", str(100 * 1024 * 1024)))
except ValueError:
    _MAX_SSH_UPLOAD_BYTES = 100 * 1024 * 1024

# Only trust X-Forwarded-For/Host (for the login throttle's client-IP and the CSRF
# host check) when a trusted reverse proxy is actually in front; otherwise the header
# is client-spoofable.
_TRUST_PROXY = os.getenv("SYSIBLE_WEBGUI_TRUSTED_PROXY", "0") == "1"
# Session-cookie Secure flag. Enterprise-safe default: ON. The controller serves HTTPS
# (self-signed certs are generated at install) and any real deployment terminates TLS at
# the app or a reverse proxy, so the session cookie MUST carry the Secure attribute — an
# insecure default let it ride a plain-HTTP request where a network sniffer could lift it.
# A deliberate plain-HTTP dev/lab run opts OUT with SYSIBLE_WEBGUI_ALLOW_INSECURE_COOKIE=1
# (which also makes login work over http://). same_site="lax" is the primary CSRF
# control (Strict broke legitimate same-origin logins — see the middleware below);
# csrf_origin_guard below is a defense-in-depth backstop.
_ALLOW_INSECURE_COOKIE = os.getenv("SYSIBLE_WEBGUI_ALLOW_INSECURE_COOKIE", "0") == "1"
_HTTPS_ONLY = (not _ALLOW_INSECURE_COOKIE) or os.getenv("SYSIBLE_WEBGUI_HTTPS_ONLY", "0") == "1" or _TRUST_PROXY
if _ALLOW_INSECURE_COOKIE and not (os.getenv("SYSIBLE_WEBGUI_HTTPS_ONLY", "0") == "1" or _TRUST_PROXY):
    _log.warning("SYSIBLE_WEBGUI_ALLOW_INSECURE_COOKIE=1: session cookie 'Secure' flag is OFF. "
                 "Use only for plain-HTTP dev/lab — never in production.")
class _BodyLimitMiddleware:
    """Reject an over-large request body BEFORE Starlette buffers it — the same guard
    the controller API carries. The BFF is the internet-facing service and has an
    unauthenticated POST /api/login, so without this an oversized body is a trivial
    unauthenticated memory-exhaustion DoS. Checks a declared Content-Length up front
    (returns 413), and byte-counts a chunked/mis-declared body to stay bounded."""
    def __init__(self, app, max_bytes):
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
                    return {"type": "http.disconnect"}
            return message
        return await self.app(scope, _guarded_receive, send)

    async def _too_large(self, send):
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": b'{"detail":"Request body too large."}'})


# Global ceiling must sit ABOVE the largest legitimate upload (the file-transfer /
# package routes cap themselves at _MAX_SSH_UPLOAD_BYTES), so it bounds memory without
# rejecting a valid upload. Everything else (e.g. the unauthenticated /api/login body)
# is then bounded too, closing the unbounded-body DoS. Override with the env var.
try:
    _MAX_BFF_BODY_BYTES = int(os.getenv("SYSIBLE_WEBGUI_MAX_REQUEST_BYTES",
                                        str(_MAX_SSH_UPLOAD_BYTES + 4096)))
except ValueError:
    _MAX_BFF_BODY_BYTES = _MAX_SSH_UPLOAD_BYTES + 4096

app.add_middleware(
    SessionMiddleware,
    secret_key=_SECRET,
    session_cookie="sysible_web",
    https_only=_HTTPS_ONLY,
    # "lax" (the browser default), not "strict": Strict withholds the cookie on
    # some legitimate same-origin flows (e.g. a top-level navigation into the
    # console from a link/bookmark, or via a proxy/hostname the browser scopes
    # differently) — which shows up as "log in, the console flashes, then it
    # bounces back to the login screen" because the follow-up /api/me arrives
    # without the session cookie. Lax still sends the cookie on same-origin
    # requests and is standard CSRF-safe; csrf_origin_guard is the backstop.
    same_site="lax",
    max_age=_SESSION_MAX_AGE,
)
# Registered LAST so it wraps OUTERMOST (Starlette applies add_middleware in reverse),
# rejecting oversized bodies before SessionMiddleware or any handler buffers them.
app.add_middleware(_BodyLimitMiddleware, max_bytes=_MAX_BFF_BODY_BYTES)


# State-changing HTTP methods carry a same-origin backstop. The session cookie is
# SameSite=Lax (see SessionMiddleware below — Strict breaks legitimate top-level
# navigations into the console), so an explicit Origin/Referer check is the canonical
# CSRF control. If the browser sent an Origin (or Referer) on a mutating /api call, its
# host must match ours; a forged cross-site POST carries the attacker's origin and is
# refused. When BOTH are absent we FAIL CLOSED *if the request carries our session
# cookie* — a CSRF attack rides that ambient cookie, and a real browser always attaches
# Origin/Referer to a script-initiated mutating request, so a cookie'd mutating call with
# neither header is not a normal same-origin fetch. Cookieless callers (API-key/CLI
# tooling) have no ambient credential to abuse and are still allowed through.
_CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
_SESSION_COOKIE_NAME = "sysible_web"


@app.middleware("http")
async def csrf_origin_guard(request: Request, call_next):
    if request.method not in _CSRF_SAFE_METHODS and request.url.path.startswith("/api/"):
        source = request.headers.get("origin") or request.headers.get("referer") or ""
        if source:
            host = ((_TRUST_PROXY and request.headers.get("x-forwarded-host")) or
                    request.headers.get("host") or "")
            try:
                from urllib.parse import urlparse
                if urlparse(source).netloc != host:
                    return JSONResponse({"detail": "Cross-origin request rejected."}, status_code=403)
            except Exception:
                return JSONResponse({"detail": "Cross-origin request rejected."}, status_code=403)
        elif request.cookies.get(_SESSION_COOKIE_NAME):
            # Ambient session cookie present but no Origin/Referer on a mutating call:
            # fail closed. (This middleware runs OUTSIDE SessionMiddleware, so read the
            # raw cookie, not request.session.)
            return JSONResponse(
                {"detail": "Cross-origin request rejected."}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Defense-in-depth headers for a console that may be exposed on a
    network. CSP keeps everything same-origin (the SPA bundles all its
    own assets); 'unsafe-inline' style is needed because xterm.js injects
    inline styles, and connect-src 'self' covers the same-origin
    terminal websocket."""
    resp = await call_next(request)
    # SAMEORIGIN / frame-ancestors 'self', not DENY / 'none': behind SLOP every
    # app shares ONE origin, and SLOP Administration hosts this console's own
    # settings UI in-page rather than maintaining a second copy of it that drifts.
    # 'self' still refuses every OTHER site, so the clickjacking protection on the
    # destructive panels is unchanged. Standalone, 'self' is equally restrictive.
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; "
        "script-src 'self'; object-src 'none'; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "frame-ancestors 'self'; base-uri 'self'; form-action 'self'",
    )
    if _HTTPS_ONLY:
        resp.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    # Authenticated console responses carry sensitive fleet data (host inventory,
    # posture, sudo scopes, /api/me). Mark them uncacheable so a shared/proxy cache
    # or browser history can't retain them after logout. Static assets under /assets
    # keep their own long-cache headers (set by the file handler, not overridden here).
    if not request.url.path.startswith("/assets"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


_FRONTEND_DIST = _REPO_ROOT / "webgui" / "frontend" / "dist"


# ----------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------
# --- SLOP single sign-on: trust the gateway-asserted identity ---------------
# When the console runs behind the SLOP gateway, the gateway has already
# authenticated the browser against SLOP (the suite's identity provider) and
# asserts the identity as request headers. We trust them ONLY when SSO mode is
# on AND the request carries the shared secret proving it came through the
# gateway — a browser hitting the console directly can't know the secret, so it
# can't forge an identity. Both default OFF, so a standalone console is unchanged.
_TRUST_SSO = os.getenv("SYSIBLE_WEBGUI_TRUST_SSO", "0") == "1"
_SSO_SECRET = os.getenv("SYSIBLE_SSO_SHARED_SECRET", "")
if _TRUST_SSO and not _SSO_SECRET:
    _log.warning("SYSIBLE_WEBGUI_TRUST_SSO=1 but SYSIBLE_SSO_SHARED_SECRET is empty — "
                 "gateway identity will be IGNORED (fail closed). Set the shared secret.")
# SLOP's canonical roles map onto the controller's (superuser / sysadmin / auditor).
_SSO_ROLE_MAP = {"superuser": "superuser", "operator": "sysadmin", "auditor": "auditor"}


def _sso_identity(request: Request):
    """(user, controller_role) asserted by the SLOP gateway for this request, or
    None. Guarded by the shared secret so it can't be spoofed by a direct client."""
    if not (_TRUST_SSO and _SSO_SECRET):
        return None
    import hmac
    if not hmac.compare_digest(request.headers.get("x-sysible-auth", ""), _SSO_SECRET):
        return None
    user = (request.headers.get("x-sysible-user") or "").strip()
    if not user:
        return None
    role = _SSO_ROLE_MAP.get((request.headers.get("x-sysible-role") or "").strip().lower(), "auditor")
    return user, role


def _ensure_sso_session(request: Request):
    """If the SLOP gateway asserts an identity, make the BFF session reflect it —
    provisioning a backend token for that user on first sight (or when SLOP changes
    the user/role). Called at the top of every auth gate, so every protected route
    inherits SSO with no per-route change. A no-op when SSO mode is off or the
    request didn't come through the gateway. Never raises: on a provisioning
    failure the session is left as-is and the caller's normal 401 path applies."""
    ident = _sso_identity(request)
    if not ident:
        return
    user, role = ident
    sess = request.session
    # Already an SSO session for this exact identity, with a live token → reuse it
    # (no backend round-trip). Re-provision only on first hit / a changed identity.
    if sess.get("_sso") and sess.get("user") == user and sess.get("role") == role \
            and _token_from_session(sess):
        return
    try:
        result = api.sso_provision(user, role)
    except Exception as e:
        _log.warning("SSO provision failed for %r: %s", user, e)
        return
    request.session.clear()  # session-fixation hardening, mirrors /api/login
    sess = request.session
    sess["_sso"] = True
    sess["user"] = user
    sess["role"] = result.get("role") or role
    sess["sudo_connect"] = bool(result.get("sudo_connect"))
    sess["must_change_password"] = False  # SSO users have no local password to rotate
    if result.get("token"):
        sess["token_enc"] = _encrypt_token(result["token"])


def sso_only() -> bool:
    """True when SLOP is the identity authority for this console.

    In that mode the gateway is the ONLY way in. That matters because this BFF
    also listens on its own published port: a session cookie minted from an SSO
    visit would otherwise keep working there after the user signed out of SLOP,
    and the local /api/login would be a second account SLOP does not manage.
    """
    return bool(_TRUST_SSO and _SSO_SECRET)


def _require_gateway_when_sso(request: Request):
    """Refuse a request that carries no gateway assertion while SLOP owns identity.

    The BFF mints a session cookie from the SSO headers, so without this a cookie
    picked up through the gateway goes on working directly against the console's
    own published port — outliving the SLOP sign-out that was supposed to end it,
    for the cookie's full life. Clear it and refuse.

    EVERY auth gate must call this, including /api/me, which does its own session
    check rather than depending on require_login and would otherwise still answer
    from that cookie. For a long time only require_login and /api/me did:
    require_operator and require_superuser_session called _ensure_sso_session,
    which MINTS a session from gateway headers but does not REQUIRE them, so the
    replay stayed open on every write and superuser route — fleet dispatch (which
    runs as root), schedules, enrolment, the portal, TLS install. Those are the
    routes a replay is worth doing.

    tests/test_sso_is_the_only_door.py now walks the route table for every
    `require_*` dependency and asserts each one refuses, so a gate added without
    this call fails there rather than quietly.
    """
    if sso_only() and not _sso_identity(request):
        request.session.clear()
        raise HTTPException(status_code=401,
                            detail="Sign in at the Sysible Linux Operations Platform.")


def require_login(request: Request):
    """Dependency: 401 unless the session cookie carries a logged-in
    admin username. Every /api route except /api/login uses this."""
    _ensure_sso_session(request)
    _require_gateway_when_sso(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # Drop the session promptly if the underlying admin token was revoked
    # (account removed / role changed) — otherwise the signed cookie coasts until
    # its 12h expiry. TTL-cached, so this is at most one controller call per minute
    # per session.
    _revalidate_session(request)
    return user


def require_login_changed(request: Request):
    """require_login PLUS the forced first-login/reset password-change gate. Use on
    MUTATING routes that are otherwise superuser/sysadmin-neutral require_login
    routes (admin management, controller/policy config, environment + host-sudo
    writes): a temporary/reset credential must be rotated before it can create a
    second admin, hijack another admin's password, or rewrite controller config —
    the SPA only SHOWS a change-password modal, which the API can bypass. Read-only
    GETs (get_policy, get_cfg, license, me) and the change-credentials route itself
    stay on plain require_login so the flag can still be cleared."""
    user = require_login(request)
    if request.session.get("must_change_password"):
        raise HTTPException(
            status_code=403,
            detail="You must change your temporary password before performing this action.")
    return user


def require_operator(request: Request):
    """Dependency for any write/dispatch route: 401 if not logged in, 403 for
    the read-only 'auditor' role. Superuser-only routes don't need this (they
    proxy through the controller's require_superuser, which already rejects an
    auditor); this guards the routes that superusers AND sysadmins may use but
    auditors may not (running tools, fleet actions, terminals, etc.). The
    controller also blocks command dispatch for auditors server-side, so this
    is the front-of-house half of a defence-in-depth pair."""
    _ensure_sso_session(request)
    _require_gateway_when_sso(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _revalidate_session(request)  # drop a revoked/demoted admin before any write
    if request.session.get("role") == "auditor":
        raise HTTPException(status_code=403, detail="Auditor accounts are read-only.")
    # Forced first-login password change: gate every write/dispatch route until the
    # operator actually rotates the temporary password. The frontend shows a modal,
    # but that's cosmetic — without this server-side gate an operator could skip it
    # and drive the API directly on a known/shared initial credential. The
    # change-credentials route itself is require_login (not require_operator), so it
    # stays reachable to clear the flag.
    if request.session.get("must_change_password"):
        raise HTTPException(status_code=403,
                            detail="You must change your temporary password before performing this action.")
    return user


def require_superuser_session(request: Request):
    """Dependency for superuser-only surfaces whose controller routes are NOT
    themselves require_superuser (the webserver portal and TLS-cert install are
    api-key-only on the controller). Those screens are superuser-only in the UI,
    but without this a sysadmin could still drive them via the API. A sysadmin
    reaches the controller ONLY through this BFF (the admin API key is root-only
    on the controller host), so enforcing the superuser/sysadmin split here is
    the effective control; the high-value writes also get controller-side
    require_superuser as defence-in-depth."""
    _ensure_sso_session(request)
    _require_gateway_when_sso(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # Revalidate FIRST so a just-demoted superuser is caught here (their token is
    # invalid → session cleared → 401) rather than passing on a stale session role.
    _revalidate_session(request)
    if request.session.get("role") != "superuser":
        raise HTTPException(status_code=403, detail="This action requires a superuser account.")
    # Same forced-password-change gate as require_operator: a superuser still on a
    # temporary/reset credential must not be able to drive superuser-only surfaces
    # (portal, TLS install, enrollment ACLs) until they rotate it. The
    # change-credentials route is require_login, so it stays reachable to clear the flag.
    if request.session.get("must_change_password"):
        raise HTTPException(status_code=403,
                            detail="You must change your temporary password before performing this action.")
    return user


class LoginRequest(BaseModel):
    username: str
    password: str


class SetupRequest(BaseModel):
    # First-run only: the admin picks their own username + password in the browser.
    username: str
    password: str


# In-memory login throttle: slows password guessing against an exposed
# console without a datastore. Per client IP, allow a burst then lock out
# for a cooldown. Successful login clears the counter. State is per-process;
# the deployed service is a single uvicorn process, so that's sufficient.
_LOGIN_MAX_ATTEMPTS = int(os.getenv("SYSIBLE_WEBGUI_LOGIN_MAX_ATTEMPTS", "8"))
_LOGIN_WINDOW_S = int(os.getenv("SYSIBLE_WEBGUI_LOGIN_WINDOW", "300"))
_login_attempts: dict[str, list] = {}
_login_attempts_lock = threading.Lock()  # guards _login_attempts across worker threads
# Number of trusted proxy hops in front of the BFF (each APPENDS its peer to XFF).
# _client_ip indexes this many entries from the RIGHT to recover the real peer.
_TRUSTED_HOPS = max(1, int(os.getenv("SYSIBLE_WEBGUI_TRUSTED_HOPS", "1")))
# Global (all-IP) login-attempt backstop: even if XFF spoofing or a botnet spreads
# guesses across many per-IP buckets, the total failed-login rate is capped so an
# attacker can't drive unbounded PBKDF2/verify load or brute volume from one source.
# Generous by default (a busy console still logs in) — 0 disables it.
_LOGIN_GLOBAL_MAX = int(os.getenv("SYSIBLE_WEBGUI_LOGIN_GLOBAL_MAX", "60"))
_login_global: list = []

# The controller admin token is a privileged bearer credential. We keep it in
# the session cookie but ENCRYPTED with a server-side key (the same 0600 key
# the sudo store uses): the browser only ever sees ciphertext (can't read the
# token out of the cookie), and because the key is persisted on disk this
# survives a controller restart — unlike an in-memory store, which would log
# everyone out of superuser actions on every restart.
def _encrypt_token(token: str):
    """Encrypt the controller admin token for storage in the session cookie, using
    the sudo store's PRIMARY key (master-derived when a vault key is resolvable,
    else the persisted 0600 run/webgui_sudo.key). Returns None if unavailable.

    NOTE: this used to call sudo_store._get_key(), which no longer exists (the
    store was refactored to _primary_key()/_read_keys()). The AttributeError was
    swallowed, so the token was NEVER encrypted — token_enc stayed unset and every
    superuser-gated route (update-status, health-warnings, activity …) 401'd,
    which the console surfaced as "log in, flash, bounce back to login"."""
    if not token:
        return None
    try:
        from cryptography.fernet import Fernet
        from webgui import sudo_store
        key = sudo_store._primary_key()
        return Fernet(key).encrypt(token.encode()).decode() if key else None
    except Exception:
        return None


def _token_from_session(session):
    """Decrypt the admin token from the session, trying every custody key (derived,
    then the legacy file key) so a token written under one key still decrypts after
    the store migrates to a master key."""
    enc = (session or {}).get("token_enc")
    if not enc:
        return None
    try:
        from cryptography.fernet import Fernet
        from webgui import sudo_store
        for key in sudo_store._read_keys():
            try:
                return Fernet(key).decrypt(enc.encode()).decode()
            except Exception:
                continue
    except Exception:
        return None
    return None


def _session_token(request: "Request"):
    return _token_from_session(getattr(request, "session", None))


def _safe_upload_name(name, default):
    """Reduce a client-supplied upload filename to a bare basename so it can't
    traverse out of the temp dir when joined (`tmp / name`). An absolute path or
    `../` in the multipart filename would otherwise let an authenticated operator
    write anywhere on the CONTROLLER as root (`Path(tmp) / '/etc/...'` discards
    tmp; `../` escapes it). Strip directory components and reject empty/dotted."""
    base = os.path.basename((name or "").strip().replace("\\", "/"))
    if not base or base in (".", ".."):
        return default
    return base


# Run `fn` with the admin token set on client.api for its duration. Serialized
# so concurrent requests can't clobber the process-global token. Used both for
# superuser-gated routes AND for dispatch/terminal calls, so the controller can
# derive the run-as user (runuser -u <admin>) and attribute the activity feed.
def _with_token(token, fn):
    # Thread-scoped: the BFF serves many admins concurrently, and fleet-health
    # runs its probes in parallel threads. Setting the token per-thread (rather
    # than on the process-global) means a concurrent request can't leak its
    # token into another thread's call. token=None explicitly forces NO token
    # for this thread, so the read-only metrics probe truly runs as root and
    # never depends on the viewer having a host account (e.g. an auditor).
    api.set_admin_token_override(token)
    try:
        return fn()
    finally:
        api.clear_admin_token_override()


_SESSION_REVAL_TTL = float(os.getenv("SYSIBLE_SESSION_REVALIDATE_TTL", "60"))


def _revalidate_session(request: "Request"):
    """Periodically re-check the session's admin token against the controller so a
    DEMOTED or REMOVED admin's still-signed cookie stops working within
    _SESSION_REVAL_TTL instead of coasting until the 12h token expiry. The Starlette
    session is a stateless signed cookie the server can't invalidate, and several
    routes are gated only by this BFF session (fleet reads, superuser-only portal
    file ops), so without a live re-check a revoked admin keeps those powers.

    resolve_admin_token on the controller rejects a token whose account was removed
    or whose role changed, so a 401 here means 'revoked' → clear the session. A
    transport error (controller blip) leaves the session intact — fail open on an
    outage, closed on a real revocation. Cached per-session to one call / TTL."""
    import time as _t
    sess = request.session
    tok = _token_from_session(sess)
    if not tok:
        return  # no token to validate (shouldn't happen for a console session)
    now = _t.time()
    if now - (sess.get("_reval_at") or 0) < _SESSION_REVAL_TTL:
        return
    try:
        who = _with_token(tok, api.whoami)
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status in (401, 403):
            sess.clear()
            raise HTTPException(status_code=401,
                                detail="Your session is no longer valid. Please log in again.")
        return  # transport/other error → keep the session (fail open on a blip)
    sess["_reval_at"] = now
    # Keep the session role in lockstep with the live account (belt-and-suspenders;
    # a role change already invalidates the token above, forcing a re-login).
    if who and who.get("role"):
        sess["role"] = who["role"]


def _client_ip(request: Request) -> str:
    # Only honor X-Forwarded-For when we're explicitly told a trusted proxy sits
    # in front (SYSIBLE_WEBGUI_TRUSTED_PROXY=1) — otherwise a direct client could
    # spoof the header to evade the per-IP login throttle. Default to the real
    # socket peer.
    #
    # Take the RIGHTMOST hop, not the leftmost. X-Forwarded-For is client-appendable:
    # a brute-forcer sending `X-Forwarded-For: <random>` on each attempt controls the
    # LEFTMOST value, so keying the throttle on it gave every guess a fresh bucket and
    # the lockout never tripped. The trusted proxy APPENDS the real peer to the right,
    # so the entry _SYSIBLE_WEBGUI_TRUSTED_HOPS from the end is the peer as the proxy
    # saw it (default 1 = the single co-located gateway). Indexing from the right by the
    # known hop count is the spoof-resistant choice for this fixed topology.
    if _TRUST_PROXY:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                idx = min(_TRUSTED_HOPS, len(parts))
                return parts[-idx]
    return request.client.host if request.client else "unknown"


def _throttle_check(ip: str):
    import time
    now = time.time()
    with _login_attempts_lock:
        hits = [t for t in _login_attempts.get(ip, []) if now - t < _LOGIN_WINDOW_S]
        _login_attempts[ip] = hits
        over = len(hits) >= _LOGIN_MAX_ATTEMPTS
        first = hits[0] if hits else now
        # Global backstop: total failed logins across ALL IPs in the window. Keys the
        # decision on nothing the client controls, so XFF spoofing / a spread-out botnet
        # can't sidestep it the way it sidesteps the per-IP bucket.
        global _login_global
        _login_global = [t for t in _login_global if now - t < _LOGIN_WINDOW_S]
        global_over = _LOGIN_GLOBAL_MAX > 0 and len(_login_global) >= _LOGIN_GLOBAL_MAX
        global_first = _login_global[0] if _login_global else now
    if over:
        retry = int(_LOGIN_WINDOW_S - (now - first))
        raise HTTPException(
            status_code=429,
            detail=f"Too many login attempts. Try again in {max(retry, 1)} seconds.",
        )
    if global_over:
        retry = int(_LOGIN_WINDOW_S - (now - global_first))
        raise HTTPException(
            status_code=429,
            detail=f"The console is temporarily rate-limiting logins. Try again in "
                   f"{max(retry, 1)} seconds.",
        )


def _throttle_record_failure(ip: str):
    import time
    now = time.time()
    with _login_attempts_lock:
        _login_attempts.setdefault(ip, []).append(now)
        _login_global.append(now)


@app.post("/api/login")
def login(body: LoginRequest, request: Request):
    """Verify credentials against the controller (client.api holds the
    API key) and, on success, store the username in the signed session
    cookie. Mirrors the desktop admin login exactly."""
    if sso_only():
        # No second login when SLOP owns identity: accounts live in SLOP
        # Administration, and leaving this open would let someone reach the
        # console's published port with a controller-local credential the
        # platform's sign-out does not touch.
        raise HTTPException(status_code=403,
                            detail="This console has no separate login — sign in at the "
                                   "Sysible Linux Operations Platform. Accounts are "
                                   "managed in SLOP Administration.")
    import requests
    ip = _client_ip(request)
    _throttle_check(ip)
    try:
        result = api.admin_login(body.username.strip(), body.password)
    except requests.exceptions.HTTPError as e:
        # The controller responded with an HTTP error. A 401 is genuinely bad
        # credentials; anything else (e.g. 429 throttle) is passed through so
        # it isn't mistaken for a wrong password.
        resp = getattr(e, "response", None)
        code = resp.status_code if resp is not None else 401
        if code == 401:
            _throttle_record_failure(ip)
            raise HTTPException(status_code=401, detail="Invalid username or password")
        detail = None
        try:
            detail = resp.json().get("detail")
        except Exception:
            pass
        raise HTTPException(status_code=code, detail=detail or "Controller rejected the login.")
    except Exception as e:
        # Could NOT reach the controller (down, wrong base URL, unreadable API
        # key, or TLS verification failed) — this is NOT a wrong password, so
        # don't throttle and don't claim "invalid credentials". Log the real cause
        # server-side, but do NOT leak it to this UNAUTHENTICATED endpoint: the raw
        # exception discloses the internal controller address/port and TLS details.
        _log.warning("login: controller round-trip failed: %s", e)
        raise HTTPException(
            status_code=502,
            detail="Could not reach the controller to verify the login. "
                   "Check the controller is running and the web console can read "
                   "its API key and TLS cert (see 'sysible_controller webgui logs').",
        )

    with _login_attempts_lock:
        _login_attempts.pop(ip, None)  # clear on success
    # Drop any pre-login session identifier so a fixed/known cookie can't be
    # carried into the authenticated session (session-fixation hardening).
    request.session.clear()
    request.session["user"] = body.username.strip()
    # Fail CLOSED on a missing role: default to the least-privileged 'auditor', not
    # 'superuser'. The controller always returns a role today, so this only matters
    # as defense-in-depth against an unexpected/degraded response.
    request.session["role"] = result.get("role") or "auditor"
    # Per-admin opt-in for the Sysible Connect terminal's "Send sudo password"
    # button (granted by a superuser). Surfaced to the session so the standalone
    # Sysible Connect app can consume it; the interactive terminal itself now
    # lives in that separate app rather than this console.
    request.session["sudo_connect"] = bool(result.get("sudo_connect"))
    # Keep the controller-issued admin token (encrypted) so the BFF can call
    # superuser-gated controller routes on this admin's behalf. Encrypted with
    # a server-side key, so it's unreadable from the cookie and never echoed.
    if result.get("token"):
        request.session["token_enc"] = _encrypt_token(result["token"])
    # Persist the forced-change flag in the session so it also survives a page
    # reload (which restores auth via /api/me, not /api/login) — the frontend
    # gate below must keep blocking until the password is actually rotated.
    request.session["must_change_password"] = bool(result.get("must_change_password"))
    return {
        "username": body.username.strip(),
        "role": request.session["role"],
        "sudo_connect": request.session["sudo_connect"],
        "must_change_password": bool(result.get("must_change_password")),
    }


@app.get("/api/admin/setup-required")
def admin_setup_required_route():
    """PUBLIC (pre-login): true on a fresh controller that has no administrator
    yet, so the console shows a 'create your administrator' screen instead of a
    login form. No session — there is no account to authenticate as. Fails SAFE:
    if the controller can't be reached we report NOT required (show login), so a
    create-admin form is never offered on a controller that actually has admins.

    Always false when SLOP owns identity. Nothing creates the controller's local
    admin row until someone visits through the gateway (sso_provision does it),
    so on a fresh platform install the controller genuinely HAS no administrator
    and would answer "yes" — putting a create-your-administrator wizard in front
    of whoever opened the console's published port first. There is no first-run
    administrator to create in this mode; accounts live in SLOP Administration."""
    if sso_only():
        return {"setup_required": False}
    try:
        return {"setup_required": bool(api.admin_setup_required())}
    except Exception as e:
        _log.warning("setup-required: controller round-trip failed: %s", e)
        return {"setup_required": False}


@app.post("/api/admin/setup")
def admin_setup_route(body: SetupRequest, request: Request):
    """PUBLIC (pre-login): create the FIRST administrator and log them straight in.
    The controller returns 409 once any admin exists, so this can't add accounts
    later. On success we establish the session exactly like /api/login.

    Refused outright when SLOP owns identity, for the same reason /api/login is:
    the "409 once any admin exists" backstop does not arm here. The controller's
    local admin row is created by sso_provision on the first gateway visit, so
    before that visit a fresh platform install has no administrator and this
    route would mint a superuser — with its own password and session — that SLOP
    Administration can neither see nor revoke."""
    if sso_only():
        raise HTTPException(status_code=403,
                            detail="This console has no first-run setup — sign in at the "
                                   "Sysible Linux Operations Platform. Accounts are "
                                   "managed in SLOP Administration.")
    import requests
    username = body.username.strip()
    if not username or not body.password:
        raise HTTPException(status_code=400, detail="Username and password are required.")
    try:
        result = api.admin_setup(username, body.password)
    except requests.exceptions.HTTPError as e:
        resp = getattr(e, "response", None)
        code = resp.status_code if resp is not None else 400
        detail = None
        try:
            detail = resp.json().get("detail")
        except Exception:
            pass
        raise HTTPException(status_code=code, detail=detail or "Could not create the administrator.")
    except Exception as e:
        _log.warning("setup: controller round-trip failed: %s", e)
        raise HTTPException(
            status_code=502,
            detail="Could not reach the controller to create the administrator.")
    # Log the new admin straight in — mirror /api/login's session establishment.
    request.session.clear()
    request.session["user"] = username
    request.session["role"] = result.get("role") or "superuser"
    request.session["sudo_connect"] = bool(result.get("sudo_connect"))
    if result.get("token"):
        request.session["token_enc"] = _encrypt_token(result["token"])
    request.session["must_change_password"] = False  # they just chose it
    return {"username": username, "role": request.session["role"], "status": "created"}


@app.get("/api/health")
def health():
    """Unauthenticated liveness probe used by the controller's
    webgui_manager to confirm the service actually came up."""
    return {"status": "ok"}


# ----------------------------------------------------------------------
# Sudo (become) password — encrypted at rest on the controller, per admin.
# ----------------------------------------------------------------------
from webgui import sudo_store  # noqa: E402


class SudoRequest(BaseModel):
    password: str = ""
    scope: str = sudo_store.ALL   # "__all__" (fleet default) or a host label


@app.get("/api/sudo")
def sudo_status(user: str = Depends(require_login)):
    """Which scopes the current admin has a stored sudo password for, so the
    dialog can show 'a password is stored for this scope'. Never returns the
    password itself."""
    return {
        "encryption_available": sudo_store.encryption_available(),
        "scopes": sudo_store.scopes_set(user),
        "all_scope": sudo_store.ALL,
    }


@app.post("/api/sudo")
def sudo_set(body: SudoRequest, user: str = Depends(require_operator)):
    if not body.password:
        raise HTTPException(status_code=400, detail="Password is required.")
    ok = sudo_store.set_password(user, body.scope or sudo_store.ALL, body.password)
    if not ok:
        raise HTTPException(
            status_code=503,
            detail="Encryption isn't available on the controller, so the password "
                   "was not stored (it is never written in clear text).",
        )
    return {"stored": True, "scope": body.scope or sudo_store.ALL}


@app.delete("/api/sudo")
def sudo_clear(body: SudoRequest, user: str = Depends(require_operator)):
    sudo_store.clear(user, body.scope or sudo_store.ALL)
    return {"cleared": True, "scope": body.scope or sudo_store.ALL}


@app.post("/api/logout")
def logout(request: Request):
    # Revoke the controller-side admin token too, not just the local session. A
    # Starlette session is a stateless signed cookie that can't be server-
    # invalidated, so without this the underlying admin token would linger valid
    # (up to its 12h expiry) after "logout" — a captured token/cookie would still
    # work. Best-effort: clear the session regardless of the revoke call's outcome.
    token = _session_token(request)
    if token:
        try:
            _with_token(token, api.admin_logout)
        except Exception:
            pass
    request.session.clear()
    return {"status": "ok"}


@app.get("/api/me")
def me(request: Request):
    _ensure_sso_session(request)
    _require_gateway_when_sso(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {
        "username": user,
        # Fail CLOSED on a missing role, matching the login handler: default to the
        # least-privileged 'auditor', never 'superuser'. /api/me restores auth on
        # every page reload, so a fail-open default here would silently hand full
        # admin powers to any session that somehow lost its role.
        "role": request.session.get("role") or "auditor",
        "sudo_connect": bool(request.session.get("sudo_connect")),
        "must_change_password": bool(request.session.get("must_change_password")),
        # SLOP owns identity here, so the console must not offer account
        # management of its own: "Administrators" and "My Account" would be a
        # SECOND account store, which is the very thing single sign-on removes.
        # The SPA hides those tabs and points at SLOP Administration instead.
        "sso": sso_only(),
    }


@app.get("/api/auth-mode")
def auth_mode():
    """PUBLIC: which sign-in this console uses. The SPA asks this after a 401 so it
    can tell "your session expired, here is the login form" from "SLOP owns
    identity here" — in SSO mode the login POST answers 403 to every credential,
    so rendering the form at all strands the operator on a screen that cannot
    work. Says nothing beyond the mode; the reason a particular SSO sign-in failed
    stays in the server log, where it is not readable by an anonymous caller."""
    return {"sso": sso_only()}


@app.get("/api/auth/verify")
def auth_verify(request: Request, response: Response):
    """SSO auth-probe for the SLOP gateway's forward_auth (Controller as IdP).

    Answers one question about THIS browser's Controller session: is it signed in?
      * 200 + response headers X-Sysible-User / X-Sysible-Role when a valid admin
        session cookie is present — the gateway copies those headers onto the
        request it forwards upstream, so a fronted app can trust the identity;
      * 401 otherwise, so the gateway redirects the browser to the login.

    It is a pure probe: it takes no action and (deliberately) does NOT do the
    per-request revocation re-check — that would be a controller round-trip on
    every proxied asset/API call, and forward_auth can't persist the session's
    TTL cache. In the current phase each fronted app still runs its own
    require_login (which DOES revalidate), so a demoted/removed admin is still
    caught there; when apps move to trusting this header outright (SSO phase 3),
    add a token-keyed revocation cache here. Safe GET, so the CSRF guard lets it
    through; Cache-Control:no-store keeps any proxy from caching the decision.
    See Sysible-Linux-Operations-Platform/docs/SSO.md.
    """
    _ensure_sso_session(request)
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    role = request.session.get("role") or "auditor"
    response.headers["X-Sysible-User"] = user
    response.headers["X-Sysible-Role"] = role
    response.headers["Cache-Control"] = "no-store"
    return {"user": user, "role": role}


class PathCriticalRequest(BaseModel):
    paths: list[str] = []


@app.post("/api/path-critical")
def path_critical(body: PathCriticalRequest, user: str = Depends(require_login)):
    """Classify whether any of `paths` is a system-critical file/mount, so the
    UI can warn (superuser) or block (sysadmin) before a delete/unmount/fstab
    removal. Single source of truth = client/system_paths (also enforced by
    the cmd_* builder backstop)."""
    from client import system_paths
    for p in body.paths:
        reason = system_paths.system_critical_reason(p)
        if reason:
            return {"critical": True, "path": system_paths.normalize(p), "reason": reason}
    return {"critical": False, "path": "", "reason": ""}


# ----------------------------------------------------------------------
# Read-only data the dashboard + host picker need
# ----------------------------------------------------------------------
@app.get("/api/edition")
def edition(user: str = Depends(require_login)):
    try:
        return api.get_edition() or {}
    except Exception:
        return {}


@app.get("/api/hosts")
def hosts(user: str = Depends(require_login)):
    """All enrolled hosts (agent + SSH, duplicates merged) in the shape
    the desktop host picker uses. agent_only=False so SSH-only hosts
    show too; the UI marks which tools require an agent."""
    try:
        entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception as e:
        raise _bad_gateway(e)

    # Agent heartbeat ages -> passive online/offline (no traffic to the host).
    # An agent heartbeats every ~1.5s; stale past _AGENT_ONLINE_SECONDS = offline
    # (matches desktop's CHECKIN_ONLINE_SECONDS). SSH-only hosts can't be judged
    # without an active probe, so their `online` is null -- run Ping from Quick
    # System Actions for those. This used to offer two names for that, and the
    # first of them was an endpoint no interface had ever reached. (Paraphrased
    # deliberately: a test forbids that phrase anywhere in this file, and a
    # comment quoting it verbatim would trip the guard with its own explanation
    # -- which has now happened often enough in this repo to be worth naming.)
    import time as _t
    now = _t.time()
    last_seen = _agent_last_seen()

    # When each agent last asked for config-backup work. Flashback reads this to
    # explain a host that never captures: an agent that has NEVER polled is
    # running a build without config backup, which is otherwise indistinguishable
    # from "the next check-in hasn't come round yet".
    # NOTE THE ENVELOPE. The controller answers {"hosts": {...}} — reading the
    # reply as the map itself made every lookup miss, so last_config_poll came out
    # None for EVERY host. Flashback reads None as "this agent's build predates
    # config backup" and told the operator to update agents that were perfectly
    # current, on every row, forever. Accept a bare mapping too, so an older
    # controller that answers without the envelope still works.
    try:
        _poll = api.get_config_poll_times() or {}
        config_poll = _poll.get("hosts") if isinstance(_poll.get("hosts"), dict) else _poll
    except Exception:
        config_poll = {}
        _poll = {}

    # Merge a read-only "critical" flag from the cached posture sweep so the host
    # picker can flag hosts with an active sev-1 finding. Cache-only: we never
    # force a sweep here, so a cold posture cache simply leaves `critical` null
    # (no highlighting) until the dashboard or a posture_scan job warms it.
    posture_by_id = {h.get("id"): h for h in (_POSTURE_CACHE["hosts"] or [])}
    # Latest heartbeat health per agent host_id, for the hypervisor role + running
    # VM count (drives the "this is a VM host" badge and the reboot/power-off
    # warning). Best-effort: a controller blip just leaves those fields absent.
    try:
        health_by_id = (api.get_fleet_health_readings() or {}).get("hosts") or {}
    except Exception:
        health_by_id = {}
    try:
        from webgui import suppressions
        supps = suppressions.list_all()
    except Exception:
        supps = []

    out = []
    for e in entries:
        agent_id = None
        if e["kind"] == "agent":
            agent_id = e["id"]
        elif e["kind"] == "merged":
            agent_id = (e.get("agent_entry") or {}).get("id") or e["id"]
        ls = last_seen.get(agent_id) if agent_id else None
        online = None
        if agent_id is not None:
            online = bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)
        pc = posture_by_id.get(e["id"])
        reasons = (_host_critical_reasons(pc.get("flags") or {}, e["label"],
                                          e.get("environment") or "", supps)
                   if pc else [])
        hr = health_by_id.get(agent_id) if agent_id else None
        # Hypervisor role + guest count: prefer the fast heartbeat reading; fall
        # back to the cached posture sweep (which covers SSH hosts and agents whose
        # heartbeat predates hypervisor reporting). null when neither knows yet.
        hyp = (hr or {}).get("hyp")
        vms = (hr or {}).get("vms")
        vm_names = (hr or {}).get("vm_names") or []
        if hyp is None and pc:
            hyp = pc.get("hypervisor")
            vms = pc.get("vms")
            vm_names = pc.get("vm_names") or vm_names
        out.append({
            "id": e["id"],
            "label": e["label"],
            "kind": e["kind"],
            "type_text": e.get("type_text", ""),
            "address": e.get("address", ""),
            "environment": e.get("environment", ""),
            "has_agent": e["kind"] in ("agent", "merged"),
            "last_seen": ls,
            "online": online,
            # None = this agent has never asked for config-backup work (its build
            # predates it). Absent meaning is deliberate: 0 would read as "polled
            # at the epoch".
            "last_config_poll": config_poll.get(agent_id) if agent_id else None,
            # null when posture hasn't been gathered for this host yet.
            "critical": (len(reasons) > 0) if pc else None,
            "critical_reasons": reasons,
            # Hypervisor role + running-guest count (null when not a VM host or
            # nothing has reported yet), so reboot/power-off flows can warn.
            "hypervisor": hyp,
            "vms": vms,
            # Guest domain names (agent-reported), so the console can nest VMs
            # under their host in the topology. Empty until a hypervisor agent
            # reports them.
            "vm_names": vm_names,
        })
    return {"hosts": out,
            # Controller-wide config-backup wiring, so a console can say "this
            # controller cannot capture" instead of blaming each agent in turn.
            # Absent from an older controller, which is why the default is None
            # (unknown) rather than False (broken).
            "config_backup_configured": _poll.get("config_backup_configured"),
            "config_backup_reason": _poll.get("config_backup_reason")}


def _parse_sysmetrics(text):
    """Parse the one-line `SYSMETRICS|k=v|...` snapshot (client._api_dispatch
    .cmd_metrics_snapshot) into a dict, or None if not present."""
    for line in (text or "").splitlines():
        if line.startswith("SYSMETRICS|"):
            d = {}
            for kv in line.split("|")[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k] = v

            def num(k, cast):
                try:
                    return cast(d[k])
                except (KeyError, TypeError, ValueError):
                    return None
            units = d.get("units", "-")
            hyp = d.get("hyp")
            hyp = None if hyp in ("none", "", "-", None) else hyp
            return {
                "verdict": d.get("verdict", "OK"),
                "disk": num("disk", int), "mount": d.get("mount", "/"),
                "mem": num("mem", int), "load1": num("load1", float),
                "cores": num("cores", int) or 1, "failed": num("failed", int) or 0,
                "uptime": num("uptime", int) or 0,
                "sysd": d.get("sysd", ""),
                "units": [] if units in ("-", "", None) else units.split(","),
                "oom": num("oom", int) or 0,
                # Hypervisor role + running-guest count (a live-probed host still
                # reports whether it's a VM host, for the reboot warning/badge).
                "hyp": hyp, "vms": num("vms", int), "vm_names": d.get("vm_names") or [],
            }
    return None


# Fleet-health cache, mirroring the posture cache above. Without it, EVERY
# dashboard load re-probed every agent host live, and several admins loading the
# dashboard at once each launched an independent fleet-wide sweep — at scale the
# GET blocked on batches × per-host-timeout and starved the thread pool. A short
# TTL coalesces a burst of loads into one sweep; ?refresh=1 forces a fresh one.
_HEALTH_CACHE = {"ts": 0.0, "hosts": None, "access": 0.0}
try:
    _HEALTH_TTL = float(os.getenv("SYSIBLE_FLEET_HEALTH_TTL", "15"))
except ValueError:
    _HEALTH_TTL = 15.0
# How stale a heartbeat-reported health reading may be before we fall back to a
# live probe for that host. Agents report metrics every METRICS_INTERVAL (60s
# default), so ~2 intervals keeps the donut fresh while still serving almost
# everything from the heartbeat instead of probing the fleet on every load.
try:
    _HEALTH_STORE_MAX_AGE = float(os.getenv("SYSIBLE_HEALTH_STORE_MAX_AGE", "120"))
except ValueError:
    _HEALTH_STORE_MAX_AGE = 120.0
_HEALTH_LOCK = threading.Lock()


def _tokenless_entry(e):
    """Copy of a host entry with the password-sudo flag cleared (and on its
    nested agent_entry), so a read-only, tokenless probe never fail-fasts on a
    password-sudo host (the controller has no operator become-password here)."""
    pe = {**e, "requires_sudo_password": False}
    if e.get("agent_entry"):
        pe["agent_entry"] = {**e["agent_entry"], "requires_sudo_password": False}
    return pe


def _health_verdict(disk, failed, sysd, oom):
    """OK/WARNING/CRITICAL from the raw signals — the SAME thresholds the on-host
    cmd_metrics_snapshot() shell applies, so a heartbeat-derived reading grades
    identically to a live probe."""
    try:
        d = int(disk)
    except (TypeError, ValueError):
        d = 0
    f = int(failed or 0)
    o = int(oom or 0)
    v = "OK"
    if d >= 80 or f >= 1 or sysd == "degraded" or o >= 1:
        v = "WARNING"
    if d >= 90 or f >= 3:
        v = "CRITICAL"
    return v


def _health_from_stored(base, hr):
    """Build a fleet-health reading from a stored heartbeat reading `hr` (same
    shape a live probe returns), computing the verdict server-side."""
    disk = hr.get("disk")
    failed = hr.get("failed") or 0
    sysd = hr.get("sysd") or ""
    oom = hr.get("oom") or 0
    # "partial": a reading from an agent that reports disk/mem/load but not yet the
    # sysd/failed/oom health signals (pre-upgrade). It's graded on disk alone — the
    # failed-units/systemd/OOM dimensions are unknown until the agent is updated.
    return {
        **base, "online": True, "ok": True, "error": None,
        "from": "heartbeat" if sysd else "heartbeat-partial",
        "verdict": _health_verdict(disk, failed, sysd, oom),
        "disk": disk, "mount": hr.get("mount") or "/", "mem": hr.get("mem"),
        "load1": hr.get("load1"), "cores": hr.get("cores") or 1, "failed": failed,
        "uptime": hr.get("uptime") or 0, "sysd": sysd, "units": hr.get("units") or [],
        "oom": oom, "hyp": hr.get("hyp"), "vms": hr.get("vms"), "vm_names": hr.get("vm_names") or [],
    }


@app.get("/api/fleet-health")
def fleet_health(refresh: int = 0, user: str = Depends(require_login)):
    """Snapshot health for the dashboard fleet overview: run the compact
    metrics command on every reachable host (in parallel) and return parsed
    per-host disk/mem/load/failed + a verdict. Offline agent hosts are reported
    without probing (so the sweep can't hang on them); read-only, dispatched
    without an admin token so it isn't attributed/logged as an operator action.
    Cached for a few seconds (shared across concurrent loads) unless ?refresh=1."""
    import time as _t

    _HEALTH_CACHE["access"] = _t.time()   # mark active use (drives background priming)

    # Worked out ONCE per request, and not at all when we are re-sweeping
    # regardless: a cache that predates an enrollment does not describe this
    # fleet, however young it is.
    _fleet_ids = None if refresh else _fleet_ids_or_none()

    def _fresh():
        return (not refresh) and _HEALTH_CACHE["hosts"] is not None \
            and (_t.time() - _HEALTH_CACHE["ts"]) < _HEALTH_TTL \
            and _cache_covers(_HEALTH_CACHE, _fleet_ids)

    # THROUGH THE FRESHENER, like the other two sweeps. This endpoint served its
    # cache raw, so it carried both faults the freshener exists to fix: a host
    # back online still reading offline, and -- the reported one -- a host moved
    # to another environment still grouped under the old one. A fifteen-second
    # TTL makes that a short wrong answer rather than a long one, which is why it
    # went unnoticed while posture and updates were fixed. Short and wrong is
    # still wrong, and it is this screen's numbers the dashboard draws.
    if _fresh():
        return {"hosts": _with_live_facts(_HEALTH_CACHE["hosts"]),
                "cached": True, "ts": _HEALTH_CACHE["ts"]}

    with _HEALTH_LOCK:
        # Another request may have completed the sweep while we waited on the
        # lock — serve its result instead of re-sweeping.
        if _fresh():
            return {"hosts": _with_live_facts(_HEALTH_CACHE["hosts"]),
                    "cached": True, "ts": _HEALTH_CACHE["ts"]}
        return _fleet_health_sweep(force_live=bool(refresh))


# The fleet-id lookup below is consulted on EVERY read of the three sweep caches,
# including the cheap cached ones — and the dashboard polls fleet-health every
# _HEALTH_TTL (15s) from every open tab. A cached read used to cost ZERO
# controller calls; without this memo it costs one apiece, which is a steady
# stream of inventory reads the controller does not need while it is also serving
# every agent's poll. Measured: 20 cached polls went from 0 controller calls to
# 20. A few seconds of memo collapses them back to one, and a host enrolled is
# still picked up within those seconds.
_FLEET_IDS_CACHE = {"ts": 0.0, "ids": None}
_FLEET_IDS_TTL = float(os.getenv("SYSIBLE_FLEET_IDS_TTL", "5"))


def _fleet_ids_or_none():
    """Host ids enrolled RIGHT NOW, or None if the controller cannot be asked.

    Cheap — an inventory read, no probing, memoized for a few seconds. It exists
    because a sweep cache keyed on AGE alone silently stops describing the fleet
    the moment a host is enrolled: the Update Hosts page went on showing the 3 hosts its last sweep
    covered, and saying "All 3 hosts up to date", for the whole 15-minute TTL,
    while the dashboard beside it — which reads the instant inventory — showed 16
    enrolled. Two screens in the same process, disagreeing, with nothing to
    suggest the newer one was merely stale. The hosts did turn up "eventually",
    which is exactly the TTL expiring.
    """
    import time as _t
    now = _t.time()
    if _FLEET_IDS_CACHE["ids"] is not None and (now - _FLEET_IDS_CACHE["ts"]) < _FLEET_IDS_TTL:
        return _FLEET_IDS_CACHE["ids"]
    try:
        ids = {e["id"] for e in dispatch.list_merged_hosts(agent_only=True)}
    except Exception:
        # Cannot tell. Never throw away a usable cache over a controller blip —
        # a stale list beats a 502. Not memoized: a blip must not pin "unknown"
        # for the next few seconds.
        return None
    _FLEET_IDS_CACHE["ids"] = ids
    _FLEET_IDS_CACHE["ts"] = now
    return ids


def _cache_covers(cache, fleet_ids):
    """Whether a cached sweep covers exactly the hosts enrolled now."""
    if fleet_ids is None:
        return True
    return {h.get("id") for h in (cache.get("hosts") or [])} == fleet_ids


# One definition of "recently heard from", used everywhere a screen decides
# whether a host is online. It was a bare `20` repeated at each site, which is
# how two screens come to disagree about the same fleet.
_AGENT_ONLINE_SECONDS = float(os.getenv("SYSIBLE_AGENT_ONLINE_SECONDS", "20"))


def _agent_last_seen():
    """{host_id: last_seen} for every agent, or None when it could not be read.

    NONE IS NOT AN EMPTY FLEET, and that distinction is the whole point. Six
    callers used to write this as

        try:    last_seen = {... for a in api.get_agents()}
        except: last_seen = {}

    while every liveness gate reads a missing entry as "offline". So one failed
    call to the controller -- a restart, a blip, a timeout -- did not degrade a
    sweep, it INVERTED it: every host came back marked unreachable, every probe
    was skipped, and for the patch sweep that verdict was then cached for
    fifteen minutes. Reported as sixteen of sixteen hosts reading "not scanned",
    directly beneath a strip saying 16/16 agents online.

    With None, callers do not gate on liveness at all. Probing a host that turns
    out to be down costs one timeout; skipping a fleet that is up fills the
    screen with confident wrong answers and caches them.
    """
    try:
        return {a.get("host_id"): a.get("last_seen") for a in api.get_agents()}
    except Exception:
        return None


def _sweep_workers(n):
    """Concurrency for fleet sweeps (health / posture / metrics). Higher than the
    old fixed 12 so a 20+ host fleet completes in far fewer waves — each worker
    is I/O-bound (waiting on an agent round-trip, not CPU), so a larger pool
    scales cheaply. Overridable via SYSIBLE_SWEEP_CONCURRENCY."""
    try:
        cap = int(os.getenv("SYSIBLE_SWEEP_CONCURRENCY", "32"))
    except ValueError:
        cap = 32
    return min(max(1, cap), max(1, n))


def _fleet_health_sweep(force_live=False):
    import concurrent.futures
    import time as _t
    try:
        # Dashboard fleet health is agent-only: SSH-only hosts are a Sysible
        # Connect concept and don't belong in the fleet donut/health rollup.
        entries = dispatch.list_merged_hosts(agent_only=True)
    except Exception as e:
        raise _bad_gateway(e)

    last_seen = _agent_last_seen()
    # Latest per-host health the agents reported on heartbeat. This is what lets
    # the sweep serve most hosts WITHOUT a live probe: a host whose agent reported
    # health recently (sysd present, ts fresh) is graded from that reading; only
    # stale/missing hosts (or ?refresh=1) fall back to the live command dispatch.
    # Best-effort — if the controller call fails, health_readings is empty and
    # every host is live-probed (the pre-existing behaviour).
    health_readings = {}
    if not force_live:
        try:
            health_readings = (api.get_fleet_health_readings() or {}).get("hosts") or {}
        except Exception:
            health_readings = {}
    now = _t.time()
    cmd = api.cmd_metrics_snapshot()

    def agent_id_of(e):
        if e["kind"] == "agent":
            return e["id"]
        if e["kind"] == "merged":
            return (e.get("agent_entry") or {}).get("id") or e["id"]
        return None

    def probe(e):
        base = {"id": e.get("id"), "host": e.get("label"), "environment": e.get("environment") or "Unassigned",
                "is_controller": bool(e.get("is_controller"))}
        aid = agent_id_of(e)
        # Carry the agent host_id alongside the entry id: for a MERGED host the
        # entry id is the label, so the dashboard needs the agent id to line this
        # reading up with the agent inventory (agents are keyed by host_id).
        base["agent_id"] = aid
        ls = (last_seen or {}).get(aid) if aid else None
        online = None if last_seen is None else ((bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)) if aid else None)
        # Don't probe an agent host we already know is offline — avoids waiting
        # out the task timeout on a host that won't answer.
        if last_seen is not None and aid is not None and not online:
            return {**base, "online": False, "ok": False, "verdict": "OFFLINE", "error": "offline"}
        # FAST PATH: an online host whose agent reported health on a recent
        # heartbeat is graded from that reading — no live probe, no agent
        # round-trip. `sysd` present marks an agent new enough to report the full
        # health signal; a null/too-old reading falls through to the live probe.
        hr = health_readings.get(aid) if aid else None
        # Grade from the last heartbeat-reported reading instead of a live probe.
        # Gate on a fresh reading that carries `disk` (the primary CRITICAL/WARNING
        # driver) rather than on `sysd`: older agents attach disk/mem/load every
        # metrics tick but NOT the newer sysd/failed/oom signals, so gating on
        # `sysd` sent the ENTIRE pre-upgrade fleet through a live probe on every
        # ~10s dashboard poll — the exact stampede this fast path exists to avoid.
        # A reading without sysd grades on disk alone (failed-units count unknown
        # until the agent is upgraded); _health_from_stored marks it "partial" so
        # the UI can distinguish it from a full-fidelity reading.
        if hr and hr.get("disk") is not None and (now - (hr.get("ts") or 0)) <= _HEALTH_STORE_MAX_AGE:
            return _health_from_stored(base, hr)
        # The metrics command is read-only and runs as the agent (root) / SSH
        # user with no sudo, so it must NOT be gated on a stored become-password.
        # Clear the password-sudo flag on a copy of the entry so run_on_entry
        # doesn't fail-fast on password-sudo hosts (the controller, where this
        # runs, has no operator become-password to supply).
        pe = _tokenless_entry(e)
        # Short poll cap: a health probe must never hold a worker for the full
        # 60s action timeout. A host that's heartbeating but not answering tasks
        # within ~8s is reported as an unreachable/timed-out probe, so the sweep
        # can't stack up and starve the thread pool (which stalled everything).
        r = _dispatch_one(pe, cmd, "command", None, None, None,  # no token: read-only, unlogged
                          poll_timeout=float(os.getenv("SYSIBLE_HEALTH_PROBE_TIMEOUT", "8")),
                          exec_timeout=float(os.getenv("SYSIBLE_RECON_EXEC_TIMEOUT", "60")))
        m = _parse_sysmetrics((r.get("stdout") or "") + "\n" + (r.get("stderr") or ""))
        return {
            **base,
            "online": True if m else online,
            "ok": bool(r.get("ok")) and m is not None,
            "error": None if m else (r.get("error") or "no metrics returned"),
            **(m or {}),
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
        hosts = list(ex.map(probe, entries)) if entries else []
    _HEALTH_CACHE["hosts"] = hosts
    _HEALTH_CACHE["ts"] = now
    return {"hosts": hosts, "cached": False, "ts": now}


# ----------------------------------------------------------------------
# Host posture / compliance (Phase 1 — read-only, on-demand sweep)
# ----------------------------------------------------------------------
#
# Mirrors the fleet-health sweep: run the read-only posture command on hosts
# (tokenless, as root), parse the POSTURE|cat.key=value stream, and surface a
# per-host posture object plus a curated set of high-ticket flags the dashboard
# aggregates into a Compliance strip. Read-only throughout (require_login), so
# the auditor role can view it; nothing here dispatches a mutating command.

# Best-effort end-of-life table for the dashboard's "EOL / unsupported OS"
# signal. Keyed by os-release ID then VERSION_ID; value is the end-of-support
# date (ISO). A host past this date (or a version not in a known-supported set)
# flags as EOL. Intentionally small and conservative — unknowns never flag.
_EOL_TABLE = {
    "ubuntu": {"16.04": "2021-04-30", "18.04": "2023-05-31", "20.04": "2025-05-31",
               "22.04": "2027-04-30", "24.04": "2029-05-31"},
    "debian": {"9": "2022-06-30", "10": "2024-06-30", "11": "2026-08-31", "12": "2028-06-30"},
    "centos": {"7": "2024-06-30", "8": "2021-12-31"},
    "rhel": {"7": "2024-06-30", "8": "2029-05-31", "9": "2032-05-31"},
    "rocky": {"8": "2029-05-31", "9": "2032-05-31"},
    "almalinux": {"8": "2029-05-31", "9": "2032-05-31"},
    "fedora": {"38": "2024-05-21", "39": "2024-11-12", "40": "2025-05-13", "41": "2025-11-19"},
    "opensuse-leap": {"15.4": "2023-12-31", "15.5": "2024-12-31", "15.6": "2025-12-31"},
    "sles": {"12": "2024-10-31", "15": "2031-07-31"},
}


def _parse_posture(text):
    """Parse the `POSTURE|<cat>.<key>=<value>` stream from cmd_posture_snapshot
    into a nested {category: {key: value}} dict, or None if no lines present.
    Values are kept as strings (the gather command already single-lines them)."""
    flat = {}
    for line in (text or "").splitlines():
        if line.startswith("POSTURE|"):
            body = line[len("POSTURE|"):]
            if "=" in body:
                k, v = body.split("=", 1)
                flat[k.strip()] = v
    if not flat:
        return None
    nested = {}
    for k, v in flat.items():
        cat, _, sub = k.partition(".")
        nested.setdefault(cat, {})[sub or cat] = v
    return nested


def _eol_status(distro, version):
    """Return True (EOL), False (supported), or None (unknown) for a distro."""
    if not distro or not version:
        return None
    table = _EOL_TABLE.get((distro or "").lower())
    if not table:
        return None
    eol = table.get(version) or table.get(version.split(".")[0])
    if not eol:
        return None  # unknown point release -> don't flag
    import datetime
    try:
        return datetime.date.today().isoformat() > eol
    except Exception:
        return None


def _posture_flags(p):
    """Compute the curated high-ticket compliance signals from a parsed posture
    dict. Each value is True (a problem), False (clean), or None (couldn't
    determine). The dashboard counts the True ones per signal across the fleet."""
    if not p:
        return {}
    g = lambda c, k, d=None: (p.get(c) or {}).get(k, d)

    def as_int(v):
        try:
            return int(str(v).strip())
        except (TypeError, ValueError):
            return None

    # SSH root login: "yes" is the risk; key-only forms are acceptable.
    rl = (g("ssh", "permit_root_login") or "").strip().lower()
    ssh_root = (rl == "yes") if rl else None

    # MAC: flag only when NEITHER SELinux nor AppArmor is actively enforcing.
    se = (g("mac", "selinux") or "").strip().lower()
    aa = (g("mac", "apparmor") or "").strip().lower()
    se_enf = se == "enforcing"
    aa_enf = aa == "enabled"
    mac_off = (not se_enf and not aa_enf) if (se or aa) else None

    fw = g("fw", "active")
    # "Nothing is running" has two causes that need opposite responses, and
    # reporting both as "Firewall disabled" is how an operator who HAS turned the
    # firewall on is told, every morning, that they have not. A host configured to
    # bring a firewall up at boot and then found without one did not have it
    # switched off — it failed to start, and pressing Enable again will not fix
    # that. (Absent from an older agent that predates the probe key, in which case
    # this reads exactly as it did before.)
    fw_boot = (g("fw", "enabled_at_boot") or "").strip().lower()
    fw_configured = fw_boot not in ("", "none")
    # Did the host actually MANAGE to look? active=0 used to mean both "no
    # firewall is running" and "every way of asking failed", and because
    # enabled_at_boot comes from systemd while active comes from the firewall's
    # own CLI, a CLI that could not answer produced active=0 next to a perfectly
    # good enabled_at_boot — which read as "Firewall enabled but not running",
    # in red, on hosts whose firewall was up the whole time.
    #
    # An older agent sends no fw.determined at all. Treat that as determined, so
    # this behaves exactly as before until the agent is updated; the new key is
    # what lets a host say "I could not tell" rather than "it is off".
    fw_det = g("fw", "determined")
    fw_known = True if fw_det is None else str(fw_det).strip() == "1"
    sync = (g("time", "synced") or "").strip().lower()
    uid0 = as_int(g("users", "uid0_count"))
    emptypw = as_int(g("users", "empty_pw_count"))
    cert30 = as_int(g("cert", "expiring_30d"))
    eol = _eol_status(g("os", "distro"), g("os", "version"))

    return {
        "reboot_required": (g("reboot", "required") == "1") if g("reboot", "required") is not None else None,
        "ssh_root_login": ssh_root,
        # None, not False, when the host could not determine its own state: the
        # dashboard counts only True, and "unknown" must not be reported as
        # either a problem or an all-clear.
        "firewall_disabled": ((fw == "0" and not fw_configured)
                              if (fw is not None and fw_known) else None),
        "firewall_failed_to_start": ((fw == "0" and fw_configured)
                                     if (fw is not None and fw_known) else None),
        "mac_not_enforcing": mac_off,
        "eol_os": eol,
        "risky_accounts": ((uid0 or 0) > 1 or (emptypw or 0) > 0)
        if (uid0 is not None or emptypw is not None) else None,
        "cert_expiring": (cert30 > 0) if cert30 is not None else None,
        "time_unsynced": (sync in ("no", "false", "0")) if sync else None,
    }


# Posture signals that mark a host "critical" (severity 1 on the dashboard —
# an active compromise vector or imminent outage). Mirrors the sev-1 posture
# keys in the SPA's SIGNAL_SEV; disk_critical is a health signal (not a posture
# flag) so it isn't included here.
_CRITICAL_POSTURE_LABELS = {
    "firewall_disabled": "No firewall configured",
    # Just as critical — the host is unprotected either way — but a different
    # thing to go and do about it.
    "firewall_failed_to_start": "Firewall enabled but not running",
    "ssh_root_login": "SSH root login enabled",
    "risky_accounts": "UID-0 / empty-password accounts",
    "eol_os": "EOL / unsupported OS",
}


def _host_critical_reasons(flags, host_name, env, supps):
    """Sev-1 posture signals that are firing on this host and not silenced.

    TWO WAYS TO NOT BE CRITICAL, and they mean different things:

      * a SUPPRESSION says this finding is accepted on this host or in this
        environment -- the metric is still watched and still shown, it just
        stops counting here;
      * the POSTURE POLICY says this estate does not judge hosts on that metric
        at all, so there is nothing to accept.

    The policy is checked first because it is the cheaper answer and the more
    absolute one: a metric nobody watches cannot be a reason for anything.
    Returns the list of human labels; an empty list means the host isn't
    currently critical.
    """
    from webgui import posture_policy
    try:
        not_judged = posture_policy.disabled_signals(host=host_name, env=env)
    except Exception:  # noqa: BLE001
        # A policy that cannot be read must not quietly make a fleet look
        # healthy. Falling back to "judge everything" keeps the dashboard
        # honest, which is the direction an unreadable config should fail in.
        not_judged = set()
    reasons = []
    for key, label in _CRITICAL_POSTURE_LABELS.items():
        if flags.get(key) is not True:
            continue
        if key in not_judged:
            continue
        suppressed = any(
            s.get("key") == key
            and ((s.get("scope") == "host" and s.get("target") == host_name)
                 or (s.get("scope") == "env" and s.get("target") == env))
            for s in supps)
        if not suppressed:
            reasons.append(label)
    return reasons


def _posture_command():
    return api.cmd_posture_snapshot()


def _probe_posture(e, cmd, last_seen, now):
    """Run the read-only posture command on one host entry and return its parsed
    posture + flags. Mirrors fleet_health.probe: offline agents are reported
    without probing; dispatch is tokenless (read-only, root, unattributed)."""
    base = {"id": e.get("id"), "host": e.get("label"),
            "environment": e.get("environment") or "Unassigned"}
    aid = None
    if e["kind"] == "agent":
        aid = e["id"]
    elif e["kind"] == "merged":
        aid = (e.get("agent_entry") or {}).get("id") or e["id"]
    ls = (last_seen or {}).get(aid) if aid else None
    online = None if last_seen is None else ((bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)) if aid else None)
    if last_seen is not None and aid is not None and not online:
        return {**base, "online": False, "ok": False, "error": "offline",
                "posture": None, "flags": {}, "limited": False}
    # Quarantined agents get no tasks — fail fast so one can't stall the sweep.
    if e.get("integrity_quarantined"):
        return {**base, "online": True, "ok": False, "error": "integrity-quarantined",
                "posture": None, "flags": {}, "limited": False}
    pe = _tokenless_entry(e)
    r = _dispatch_one(pe, cmd, "command", None, None, None,  # no token: read-only, unlogged
                      poll_timeout=float(os.getenv("SYSIBLE_POSTURE_PROBE_TIMEOUT", "30")),
                      exec_timeout=float(os.getenv("SYSIBLE_RECON_EXEC_TIMEOUT", "60")))
    p = _parse_posture((r.get("stdout") or "") + "\n" + (r.get("stderr") or ""))
    # "limited": the probe ran but NOT as root (e.g. an SSH host whose login user
    # isn't root) - root-only checks (shadow, sshd -T, SUID scans) read blank, so
    # the result can't be trusted as "clean". Agent hosts run as root (privileged).
    limited = bool(p) and (p.get("meta") or {}).get("privileged") == "0"
    # Surface the EOL / unsupported-OS determination as a first-class posture row
    # (os.eol = yes/no) so the per-host view both SHOWS it and can offer a
    # remediation (Fix → OS Release Upgrade). The dashboard already computes this
    # flag from the same _eol_status table; this just exposes it on the row too.
    if p and isinstance(p.get("os"), dict):
        try:
            p["os"]["eol"] = "yes" if _eol_status(p["os"].get("distro"), p["os"].get("version")) else "no"
        except Exception:
            pass
    # Hypervisor role + running-guest count parsed from the posture stream, hoisted
    # to the top level so the inventory / drill-down can badge SSH hosts (and any
    # host) as VM hosts without a separate probe.
    vh = (p.get("virt") or {}) if p else {}
    hyp = vh.get("hypervisor")
    hyp = None if hyp in (None, "", "none", "-") else hyp
    try:
        vms = int(vh.get("vms_running")) if vh.get("vms_running") not in (None, "") else None
    except (TypeError, ValueError):
        vms = None
    return {
        **base,
        "online": True if p else online,
        "ok": bool(r.get("ok")) and p is not None,
        "error": None if p else (r.get("error") or "no posture returned"),
        "posture": p,
        "flags": _posture_flags(p),
        "limited": limited,
        "hypervisor": hyp, "vms": vms,
    }


# Small in-process cache so the dashboard doesn't force a full re-sweep on every
# load. {ts, hosts}. A sweep is on-demand: the cache is served unless a caller
# passes ?refresh=1 or it is older than _POSTURE_TTL.
import threading as _posture_threading
_POSTURE_CACHE = {"ts": 0.0, "hosts": None}
_POSTURE_TTL = 300.0
# Serialize sweeps so concurrent cold dashboard loads share ONE fleet-wide sweep
# instead of each launching its own (the posture command does bounded `find /`
# scans per host - several at once is needless host-side load). Threads that
# arrive while a sweep is running block here, then return the just-filled cache.
_POSTURE_LOCK = _posture_threading.Lock()


@app.get("/api/fleet-posture")
def fleet_posture(refresh: int = 0, user: str = Depends(require_login)):
    """On-demand posture sweep across the fleet for the dashboard Compliance
    strip. Cached for a few minutes unless ?refresh=1. Read-only; tokenless
    dispatch, so visible to the auditor role and never attributed as an action."""
    import concurrent.futures
    import time as _t

    _fleet_ids = None if refresh else _fleet_ids_or_none()

    def _fresh():
        return (not refresh) and _POSTURE_CACHE["hosts"] is not None \
            and (_t.time() - _POSTURE_CACHE["ts"]) < _POSTURE_TTL \
            and _cache_covers(_POSTURE_CACHE, _fleet_ids)

    if _fresh():
        return {"hosts": _with_live_facts(_POSTURE_CACHE["hosts"]),
                "cached": True, "ts": _POSTURE_CACHE["ts"]}

    with _POSTURE_LOCK:
        # Re-check: another request may have just completed the sweep while we
        # waited for the lock, in which case serve its result instead of re-sweeping.
        if _fresh():
            return {"hosts": _with_live_facts(_POSTURE_CACHE["hosts"]),
                    "cached": True, "ts": _POSTURE_CACHE["ts"]}
        try:
            # Dashboard Compliance strip is agent-only (SSH-only hosts live in
            # Sysible Connect, not the fleet posture rollup).
            entries = dispatch.list_merged_hosts(agent_only=True)
        except Exception as e:
            raise _bad_gateway(e)
        last_seen = _agent_last_seen()
        now = _t.time()
        cmd = _posture_command()
        with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
            hosts = list(ex.map(lambda e: _probe_posture(e, cmd, last_seen, now), entries)) if entries else []
        _POSTURE_CACHE["hosts"] = hosts
        _POSTURE_CACHE["ts"] = now
        # Posture findings are slow-moving and the five-minute cache is right for
        # them. Reachability is not: a host briefly stale during one sweep was
        # reported offline, with no posture at all, for the next five minutes --
        # and the dashboard grades eligibility from THIS flag, so a host that was
        # answering again could not be acted on. Same shape as the patch sweep.
        return {"hosts": _with_live_facts(hosts), "cached": False, "ts": now}


def _prime_caches_loop():
    """Keep the fleet-health (and posture) caches warm WHILE the dashboard is in
    active use, so an interactive load is a cache hit instead of waiting on a
    sweep. Gated on recent access (the health cache's `access` stamp, set by
    fleet_health) so it goes silent — no background probing at all — once nobody
    is watching. Health refresh is nearly free now (heartbeat-served); posture
    still dispatches, so it refreshes on its own slower cadence. Best-effort:
    every error is swallowed and retried next tick. Disable with
    SYSIBLE_BACKGROUND_PRIME=0."""
    import time as _pt
    try:
        active_window = float(os.getenv("SYSIBLE_PRIME_ACTIVE_WINDOW", "300"))
    except ValueError:
        active_window = 300.0
    health_every = max(5.0, _HEALTH_TTL)
    posture_every = max(60.0, _POSTURE_TTL * 0.8)
    last_posture = 0.0
    while True:
        try:
            _pt.sleep(health_every)
            if (_pt.time() - _HEALTH_CACHE.get("access", 0.0)) > active_window:
                continue   # dashboard idle → don't probe the fleet in the background
            try:
                with _HEALTH_LOCK:
                    _fleet_health_sweep()
            except Exception:
                pass
            if (_pt.time() - last_posture) >= posture_every:
                last_posture = _pt.time()
                try:
                    fleet_posture(refresh=0, user="__prime__")
                except Exception:
                    pass
        except Exception:
            pass




# ---------------------------------------------------------------------------
# Background loops: on in the service, off in a test process.
#
# These start at import, so anything that imports this module -- a test, a
# migration script, `python -c "import webgui.server"` -- gets long-lived threads that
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

def _updates_prime_loop():
    """Keep the patch-status cache warm, whether or not anyone is watching.

    The health/posture primer above deliberately goes quiet when the dashboard
    is idle — probing a fleet nobody is looking at is waste. Patch status is the
    exception, and the reason is in the report: "when I open controller it's
    still scanning the hosts for potential updates. Why isn't it constantly
    scanning and updating?"

    Because it never did. The scan ran only on demand, so the first person to
    open the console after the TTL lapsed paid for the whole fleet sweep on
    their page load, and the numbers were never fresher than the last visit.
    An idle-gated primer cannot fix that: the gate is shut precisely while
    nobody is there to keep it open, which is the whole of the time between
    visits. So this one runs on a fixed cadence under the TTL, and the cache is
    warm when someone arrives rather than because they arrived.

    Off with SYSIBLE_UPDATES_PRIME=0; cadence via SYSIBLE_UPDATES_PRIME_EVERY.
    """
    import time as _pt
    try:
        every = float(os.getenv("SYSIBLE_UPDATES_PRIME_EVERY", "") or (_UPDATES_TTL * 0.67))
    except ValueError:
        every = _UPDATES_TTL * 0.67
    every = max(60.0, every)
    # Let the service settle and agents check in before the first sweep —
    # scanning at second zero mostly measures which agents have not yet called
    # home, and a restart would publish a fleet of "timed out" rows.
    try:
        warmup = float(os.getenv("SYSIBLE_UPDATES_PRIME_WARMUP", "45"))
    except ValueError:
        warmup = 45.0
    _pt.sleep(max(0.0, warmup))
    while True:
        try:
            if (_pt.time() - _UPDATES_CACHE["ts"]) >= every \
                    and _claim_updates_refresh():
                try:
                    with _UPDATES_LOCK:
                        _updates_sweep()
                finally:
                    _UPDATES_REFRESHING["on"] = False
        except Exception:
            pass          # best effort; the next tick tries again
        _pt.sleep(min(every, 60.0))


if _background_loops_enabled() \
        and os.getenv("SYSIBLE_BACKGROUND_PRIME", "1").lower() not in ("0", "false", "no", "off"):
    threading.Thread(target=_prime_caches_loop, name="sysible-cache-prime", daemon=True).start()


@app.get("/api/host-posture/{host_id}")
def host_posture(host_id: str, user: str = Depends(require_login)):
    """Full read-only posture for a single host (the drill-down's Refresh).
    Always re-gathers (no cache) so the operator sees current state."""
    import time as _t
    try:
        entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception as e:
        raise _bad_gateway(e)
    entry = next((e for e in entries if str(e.get("id")) == str(host_id)), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="Host not found")
    last_seen = _agent_last_seen()
    result = _probe_posture(entry, _posture_command(), last_seen, _t.time())
    # _probe_posture already derives hypervisor/vms from the live posture stream
    # (covers SSH hosts). Prefer the fast heartbeat health reading when it has a
    # value (fresher, no probe needed), but keep the posture-derived value when the
    # heartbeat doesn't carry it (older agent, or an SSH host with no agent row).
    aid = entry["id"] if entry["kind"] == "agent" else \
        (entry.get("agent_entry") or {}).get("id") if entry["kind"] == "merged" else None
    if aid:
        try:
            hr = ((api.get_fleet_health_readings() or {}).get("hosts") or {}).get(aid) or {}
            if hr.get("hyp") is not None:
                result["hypervisor"] = hr.get("hyp")
                result["vms"] = hr.get("vms")
        except Exception:
            pass
    return result


# ----------------------------------------------------------------------
# Fleet patch/update status (read-only sweep, same shape as posture)
# ----------------------------------------------------------------------
_UPDATES_CACHE = {"ts": 0.0, "hosts": None}
_UPDATES_TTL = 900.0   # patch status changes slowly; the scan is heavier
_UPDATES_LOCK = _posture_threading.Lock()
# One sweep at a time, whoever asked for it: a background refresh and a cold
# page load must never fan out to the same agents at once. The agent task loop
# is SERIAL, so a duplicate sweep does not merely waste work -- it queues behind
# the first one on every host and delays whatever an operator runs next.
_UPDATES_REFRESHING = {"on": False}
# ...and the flag itself needs a lock. Test-then-set is not atomic, so two
# operators opening the console in the same moment could both find it clear,
# both set it, and both sweep: the second would simply block on _UPDATES_LOCK
# and then fan out to every agent again. On a serial task loop that is a
# duplicate round-trip queued on every host.
_UPDATES_REFRESH_GATE = _posture_threading.Lock()


def _claim_updates_refresh() -> bool:
    """Become THE refresher, or return False because someone already is."""
    with _UPDATES_REFRESH_GATE:
        if _UPDATES_REFRESHING["on"]:
            return False
        _UPDATES_REFRESHING["on"] = True
        return True


def _updates_sweep(live: bool = False):
    """Scan every agent host for pending updates and store the result.

    Lifted out of the endpoint so the background loop runs the SAME scan rather
    than a second implementation of it. Returns (hosts, ts). Raises on an
    unreachable controller; the caller decides whether that is fatal.
    """
    import concurrent.futures
    import time as _t
    # Dashboard patch rollup is agent-only (SSH-only hosts live in
    # Sysible Connect, not the fleet updates rollup).
    entries = dispatch.list_merged_hosts(agent_only=True)
    last_seen = _agent_last_seen()
    now = _t.time()
    cmd = api.cmd_update_status(refresh=bool(live))
    # A live refresh runs `dnf makecache` / `apt-get update` / `zypper refresh`
    # first, which alone can exceed the default 60s on a slow mirror — give the
    # live path a longer poll so it returns real counts instead of "timed out".
    # The plain path was a hardcoded 60 while the live path had already been
    # raised to 180 for exactly this reason. "Fast" is a claim about cached
    # repo metadata, not a measurement: `dnf check-update` and `zypper lu`
    # routinely pass 60s on a host with a cold page cache, and a fleet where
    # most rows read "timed out waiting for agent" is worth more seconds than
    # a fleet that answers quickly and wrongly. Tunable either way.
    ptmo = int(os.getenv("SYSIBLE_UPDATE_PROBE_TIMEOUT", "180")) if live \
        else int(os.getenv("SYSIBLE_UPDATE_PROBE_TIMEOUT_FAST", "90"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
        hosts = list(ex.map(lambda e: _probe_updates(e, cmd, last_seen, now, ptmo, ptmo),
                            entries)) if entries else []
    _UPDATES_CACHE["hosts"] = hosts
    _UPDATES_CACHE["ts"] = now
    return hosts, now


def _updates_scan_running() -> bool:
    """True while a sweep is in flight, so a reply can say 'still counting'
    instead of letting an aged number look like the final answer."""
    with _UPDATES_REFRESH_GATE:
        return bool(_UPDATES_REFRESHING["on"])


def _kick_updates_refresh(live: bool = False) -> bool:
    """Refresh the patch cache behind a reply. True if this call started it.

    `live` carries the operator's choice through: a rescan asked to refresh repo
    metadata must do that in the background too, or "Refresh metadata & rescan"
    would quietly run the cheap scan instead.
    """
    if not _claim_updates_refresh():
        return False

    def work():
        try:
            with _UPDATES_LOCK:
                _updates_sweep(live=live)
        except Exception:
            pass          # next tick tries again; the stale answer still stands
        finally:
            _UPDATES_REFRESHING["on"] = False
    threading.Thread(target=work, name="sysible-updates-refresh", daemon=True).start()
    return True


# Started HERE, not beside the other loops: the first thing this thread does is
# read _UPDATES_TTL, and up there that name does not exist yet. Registering it
# at the top of the file raced the rest of the module loading.
if _background_loops_enabled() \
        and os.getenv("SYSIBLE_UPDATES_PRIME", "1").lower() not in ("0", "false", "no", "off"):
    threading.Thread(target=_updates_prime_loop, name="sysible-updates-prime", daemon=True).start()


def _parse_updates(text):
    """Parse the `SYSUPDATES|k=v|...` line from cmd_update_status, or None."""
    for line in (text or "").splitlines():
        if line.startswith("SYSUPDATES|"):
            d = {}
            for kv in line.split("|")[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k] = v

            def num(k):
                try:
                    return int(d.get(k, 0))
                except (TypeError, ValueError):
                    return 0
            return {"mgr": d.get("mgr", "unknown"), "total": num("total"),
                    "security": num("security"), "reboot": d.get("reboot") == "1"}
    return None


def _probe_updates(e, cmd, last_seen, now, poll_timeout=60, exec_timeout=None):
    base = {"id": e.get("id"), "host": e.get("label"),
            "environment": e.get("environment") or "Unassigned"}
    aid = e["id"] if e["kind"] == "agent" else (e.get("agent_entry") or {}).get("id") if e["kind"] == "merged" else None
    ls = (last_seen or {}).get(aid) if aid else None
    online = None if last_seen is None else ((bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)) if aid else None)
    if last_seen is not None and aid is not None and not online:
        return {**base, "online": False, "error": "offline", "mgr": None,
                "total": None, "security": None, "reboot": None}
    # A quarantined agent is handed no tasks, so probing it just spins to the
    # poll deadline (60s+ per host) — fail fast so one quarantined host can't
    # stall the whole patch sweep.
    if e.get("integrity_quarantined"):
        return {**base, "online": True, "error": "integrity-quarantined", "mgr": None,
                "total": None, "security": None, "reboot": None}
    pe = _tokenless_entry(e)
    # BOUNDED. This sweep used to pass no exec_timeout at all, so the agent was
    # allowed its 1800s default while the console waited 60s -- the one sweep in
    # the product that both overran most often and left its overrun running.
    r = _dispatch_one(pe, cmd, "command", None, None, None, needs_sudo=False,
                      poll_timeout=poll_timeout, exec_timeout=exec_timeout)
    u = _parse_updates((r.get("stdout") or "") + "\n" + (r.get("stderr") or ""))
    if not u:
        return {**base, "online": True if r.get("ok") else online,
                "error": r.get("error") or "no update data returned",
                "mgr": None, "total": None, "security": None, "reboot": None}
    return {**base, "online": True, "error": None, **u}


def _with_live_facts(hosts):
    """Re-read what is NOT a measurement -- `online` and `environment` -- from the
    CURRENT inventory, however old the scan is.

    The patch sweep is cached for 15 minutes because counting packages is heavy.
    Reachability is not: it is one instant inventory call. Serving it from the
    same cache meant the patch screen could say "2 offline" while the dashboard's
    Online tile -- which reads the live inventory -- said 0 of 16 offline, for up
    to a quarter of an hour. Two screens, one fleet, opposite answers, and no way
    for the operator to tell which to believe.

    Package counts are allowed to age; that is what the scan timestamp is for. A
    host's reachability is not, so it is refreshed on every return.

    A row skipped BECAUSE it was unreachable keeps that as its reason, reworded:
    the scan really did skip it, and saying "offline" about a host that is
    answering right now is the contradiction itself. It is the scan that is out
    of date, not the host that is down.

    ENVIRONMENT, for the same reason and then some. It is not a reading taken off
    the host at all -- it is a field on the host's record that a person just
    edited, and is now looking at this screen to see. Reported with two
    screenshots: Host Enrollment showed five hosts under Dev, the patch screen
    showed one, because the other four were assigned after that sweep ran and the
    sweep had frozen the value. Re-reading it costs nothing: the inventory call
    this function already makes carries it.

    Keyed by host_id AND hostname because a sweep row can be either: an agent row
    is keyed by host_id, while merge_duplicate_host_entries gives an agent+SSH row
    the LABEL as its id. A host the agent inventory does not name is left exactly
    as it was -- an SSH-only host keeps its own environment (hosts.json), and a
    failed inventory call leaves every row alone rather than repainting the fleet
    Unassigned.
    """
    try:
        agents = api.get_agents()
    except Exception:
        return hosts                      # no inventory: leave the scan's own verdict
    last_seen = {a.get("host_id"): a.get("last_seen") for a in agents}
    env_by_key = {}
    for a in agents:
        env = a.get("environment") or ""
        for k in (a.get("host_id"), a.get("hostname")):
            if k:
                env_by_key.setdefault(k, env)
    import time as _t
    now = _t.time()
    out = []
    for h in hosts:
        aid = h.get("id")
        row = h
        # The environment is refreshed on its own key: a merged row is named, not
        # id'd, so gating it on `aid in last_seen` would skip precisely those.
        # Only ever ON a row that already carries one -- never invent the field.
        if aid in env_by_key and "environment" in h:
            row = {**row, "environment": env_by_key[aid] or "Unassigned"}
        ls = (last_seen or {}).get(aid) if aid else None
        if aid is None or aid not in last_seen:
            out.append(row)               # SSH-only, or no longer enrolled
            continue
        live = bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)
        row = {**row, "online": live}
        if live and h.get("error") == "offline":
            row["error"] = "not scanned — the host was unreachable when this ran"
        out.append(row)
    return out


@app.get("/api/fleet-updates")
def fleet_updates(refresh: int = 0, live: int = 0, user: str = Depends(require_login)):
    """On-demand fleet patch-status sweep: pending updates, security updates, and
    reboot-required per host. Read-only, tokenless (auditor-visible), cached for
    ~15 min unless ?refresh=1 (the per-host scan is heavier than posture).
    ?live=1 forces a repo-metadata refresh on each host first for current counts
    (slower); it always bypasses the cache."""
    import time as _t

    _fleet_ids = None if (refresh or live) else _fleet_ids_or_none()

    def _fresh():
        return (not refresh and not live) and _UPDATES_CACHE["hosts"] is not None \
            and (_t.time() - _UPDATES_CACHE["ts"]) < _UPDATES_TTL \
            and _cache_covers(_UPDATES_CACHE, _fleet_ids)

    if _fresh():
        return {"hosts": _with_live_facts(_UPDATES_CACHE["hosts"]),
                "cached": True, "stale": False, "scanning": _updates_scan_running(),
                "ts": _UPDATES_CACHE["ts"]}

    # STALE-WHILE-REVALIDATE. Whoever opened the console used to run the sweep
    # themselves: the request fanned out to every agent and blocked, up to the
    # per-host timeout, while the tile sat on "scanning...". Reported as "when I
    # open controller it's still scanning the hosts" -- and it was, on their
    # page load, because nothing scanned in between.
    #
    # An aged scan is not an absent one. Numbers from twelve minutes ago with
    # their age shown beat a spinner that resolves in ninety seconds, so an
    # aged-but-COMPLETE scan is served at once and refreshed behind the reply.
    #
    # Only when the cache does not cover the fleet does this block: a sweep
    # missing a newly enrolled host is the bug `_cache_covers` exists to catch,
    # and a host silently absent from a patch rollup is worse than a wait.
    # AND NEITHER DOES AN EXPLICIT RESCAN. Page load has been served
    # stale-while-revalidate since "when I open controller it's still scanning
    # the hosts" -- but pressing Rescan skipped this path entirely and ran the
    # sweep on the request, so the button sat spinning for up to the per-host
    # timeout: 90 seconds, or 180 with a metadata refresh. Reported as "these
    # metadata scans are taking way too long", and the waiting was most of it.
    #
    # A rescan now starts the sweep and hands back what is already known, marked
    # stale and scanning; the console polls and the rows settle as they land.
    # The numbers are not fresher for having been waited on.
    #
    # Only with something to show: the first scan of a new installation has no
    # cache at all, and an empty table with no explanation is worse than a wait,
    # so that one case still blocks below.
    if (refresh or live) and _UPDATES_CACHE["hosts"] is not None:
        aged, aged_ts = _UPDATES_CACHE["hosts"], _UPDATES_CACHE["ts"]
        _kick_updates_refresh(live=bool(live))
        return {"hosts": _with_live_facts(aged), "cached": True,
                "stale": True, "scanning": True, "ts": aged_ts}

    if (not refresh and not live) and _UPDATES_CACHE["hosts"] is not None \
            and _cache_covers(_UPDATES_CACHE, _fleet_ids):
        # Snapshot BEFORE kicking the refresh: the refresher writes to the same
        # cache, so reading it afterwards can hand back the new scan under the
        # old scan's "stale" label. The flag has to describe what was returned.
        aged, aged_ts = _UPDATES_CACHE["hosts"], _UPDATES_CACHE["ts"]
        _kick_updates_refresh()
        return {"hosts": _with_live_facts(aged),
                "cached": True, "stale": True, "scanning": True, "ts": aged_ts}

    with _UPDATES_LOCK:
        if _fresh():
            return {"hosts": _with_live_facts(_UPDATES_CACHE["hosts"]),
                    "cached": True, "stale": False,
                    "scanning": _updates_scan_running(), "ts": _UPDATES_CACHE["ts"]}
        try:
            hosts, now = _updates_sweep(live=bool(live))
        except Exception as e:
            raise _bad_gateway(e)
        # Same path for a fresh scan: judged moments ago, so this is a no-op --
        # but one code path means the two can never drift into disagreeing.
        return {"hosts": _with_live_facts(hosts), "cached": False,
                "stale": False, "scanning": False, "ts": now}


# ----------------------------------------------------------------------
# Scheduled fleet jobs (recurring maintenance) — store in webgui/schedules.py,
# runner thread + executor here (they need the dispatch/actions machinery).
# Unattended jobs dispatch TOKENLESS (agent root, read-only override), so they
# run without an operator's stored sudo password (mirrors posture/metrics).
# ----------------------------------------------------------------------
from webgui import schedules  # noqa: E402


def _schedule_poll_timeout(action):
    """How long the scheduler waits for ONE host to finish, by action.

    THE DEFECT THIS EXISTS FOR. Every scheduled action was dispatched with no
    poll_timeout at all, so it silently took _dispatch_one's fallback -- the 60
    second INTERACTIVE request cap. "Install all updates" is a full package
    upgrade. _install_one, the path a human uses for the very same command,
    polls for up to 1800s and explains why in its own docstring: "a big upgrade
    outlasts the normal 60s request cap". The scheduler, which is how a fleet is
    actually patched, got sixty seconds.

    Reported as a Daily Patching job that read `partial` every night: 7/9
    succeeded, suse-lab-1 and suse-lab-2 "timed out waiting for agent" -- the
    two zypper hosts, the slowest package manager in the fleet, failing on the
    one scheduled action that takes minutes, while Clean package cache (01:00)
    and Trim filesystems (01:45) were green. Nothing was wrong with those hosts.
    The console stopped listening while they were still patching, and then
    called them failed for it.

    And it compounds. The agent's task loop is SERIAL (see _reconcile_timeouts
    below): the abandoned upgrade keeps running and blocks whatever is queued
    behind it on that host, so the next night's run can time out before it even
    starts. On 20/12 four hosts failed this way, on 21/12 and 22/12 two.

    Nothing here bounds host-side work -- a mutating action deliberately leaves
    exec_timeout unset so a real upgrade is never cut off half way -- so the
    thing that ends the task is the agent's own command timeout, and the console
    waits for exactly that. Same env var the interactive install reads, from the
    same place, so the two cannot drift apart again.

    REBOOT IS THE EXCEPTION and not an arbitrary one: the host has been told to
    go away, so there is nothing to wait for. Waiting the full budget would park
    the scheduler for half an hour on a machine that is already down.
    """
    if action == "reboot":
        return float(os.getenv("SYSIBLE_SCHEDULE_REBOOT_TIMEOUT", "30"))
    return float(os.getenv("SYSIBLE_FLEET_INSTALL_TIMEOUT", "1800"))


def _run_scheduled_job(job):
    """Execute one scheduled job across its targets. Returns (status, detail)."""
    import time as _t
    action = job.get("action")
    try:
        all_entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception as e:
        return "error", f"controller unreachable: {e}"
    tgt = set(job.get("targets") or [])
    # Match a stored target TOLERANTLY. A host's `id` is not stable — list_merged_hosts
    # mints it as the opaque agent host_id, the hostname/label, or the ssh name depending
    # on whether the box currently has an agent, an SSH twin, or both. So a target saved
    # at creation silently stopped matching whenever that pairing changed or the agent was
    # re-enrolled (the 'no matching target hosts' error). Match against every identity a
    # target could have been stored as: id, label, host_id, name, and the merged entry's
    # underlying agent/ssh ids.
    def _entry_ids(e):
        ids = {e.get("id"), e.get("label"), e.get("host_id"), e.get("name")}
        for sub in ("agent_entry", "ssh_entry"):
            se = e.get(sub) or {}
            ids |= {se.get("id"), se.get("host_id"), se.get("name"), se.get("label")}
        ids.discard(None)
        return ids
    entries = [e for e in all_entries if (not tgt or (_entry_ids(e) & tgt))]
    if not entries:
        return "error", ("no matching target hosts — the saved targets ("
                         + ", ".join(sorted(tgt)) + ") don't match any current host. A host may "
                         "have been re-enrolled or had its agent/SSH pairing change; edit the "
                         "schedule and reselect its targets.")
    # If SOME targets resolved but others didn't, run the ones that did and flag the rest
    # rather than silently succeeding-to-nothing.
    _unresolved = ""
    if tgt:
        matched = set()
        for e in entries:
            matched |= (_entry_ids(e) & tgt)
        missing = tgt - matched
        if missing:
            _unresolved = " (unresolved targets skipped: " + ", ".join(sorted(missing)) + ")"

    # Scans just refresh the shared caches; no per-host action result. MERGE the probed
    # hosts into the existing cache by id under the cache lock — a targeted (or
    # SSH-inclusive) scan must update only the hosts it scanned and PRESERVE the rest.
    # Wholesale-replacing with only the scanned subset made every non-targeted host
    # vanish from the fleet dashboard AND the alerts evaluator (both read these caches)
    # until the next full sweep. Only stamp whole-cache freshness (ts) when the job
    # actually covered ALL hosts, so a partial top-up doesn't suppress the periodic
    # full refresh that keeps non-scanned hosts current.
    is_full = not tgt
    if action == "patch_scan":
        last_seen = {a.get("host_id"): a.get("last_seen") for a in api.get_agents()}
        now = _t.time(); cmd = api.cmd_update_status(refresh=True)
        probed = [_probe_updates(e, cmd, last_seen, now) for e in entries]
        with _UPDATES_LOCK:
            merged = {h.get("id"): h for h in (_UPDATES_CACHE.get("hosts") or [])}
            for h in probed:
                merged[h.get("id")] = h
            _UPDATES_CACHE["hosts"] = list(merged.values())
            if is_full:
                _UPDATES_CACHE["ts"] = now
        return "ok", f"rescanned {len(entries)} host(s)" + _unresolved
    if action == "posture_scan":
        last_seen = {a.get("host_id"): a.get("last_seen") for a in api.get_agents()}
        now = _t.time(); cmd = _posture_command()
        probed = [_probe_posture(e, cmd, last_seen, now) for e in entries]
        with _POSTURE_LOCK:
            merged = {h.get("id"): h for h in (_POSTURE_CACHE.get("hosts") or [])}
            for h in probed:
                merged[h.get("id")] = h
            _POSTURE_CACHE["hosts"] = list(merged.values())
            if is_full:
                _POSTURE_CACHE["ts"] = now
        return "ok", f"rescanned {len(entries)} host(s)" + _unresolved

    arg = (job.get("arg") or "").strip()
    if action == "security_updates":
        cmd = actions.get("sec_install_updates").build({})
    elif action == "all_updates":
        cmd = actions.get("pkg_update").build({"names": ""})
    elif action == "clean_pkg_cache":
        cmd = api.cmd_clean_package_cache()
    elif action == "vacuum_journal":
        cmd = api.cmd_vacuum_journal(7)
    elif action == "fstrim":
        cmd = api.cmd_fstrim()
    elif action == "clear_failed_units":
        cmd = api.cmd_reset_failed_units()
    elif action == "sync_time":
        cmd = api.cmd_sync_time_now()
    elif action == "restart_service":
        if not arg:
            return "error", "no service name configured"
        cmd = api.cmd_service_restart(arg)
    elif action == "run_command":
        if not arg:
            return "error", "no command configured"
        cmd = arg
    elif action == "reboot":
        cmd = api.cmd_reboot_host()
    else:
        return "error", f"unknown action {action}"

    label = schedules.ACTIONS.get(action, action)
    desc = f"[scheduled by {job.get('created_by') or '?'}] {label}"
    ok = 0
    offline, failed = [], []
    wait = _schedule_poll_timeout(action)

    def _one(e):
        # Tokenless (unattended root) + needs_sudo=False: no operator/become needed.
        # The creator is named in the description so the activity log still
        # attributes the (root) run to whoever set the schedule up.
        # scheduled=True is what gets the run INTO that log: without it the
        # tokenless SSH path wrote nothing at all and the agent path wrote an
        # anonymous 'api-key' row, so a nightly fleet patch was invisible in
        # the feed and the only record was the schedule's own "last run" field.
        try:
            return _dispatch_one(e, cmd, "command", None, None, desc,
                                 needs_sudo=False, scheduled=True,
                                 poll_timeout=wait)
        except Exception as ex:             # noqa: BLE001
            return {"host": e.get("label") or e.get("id"), "ok": False,
                    "error": f"{type(ex).__name__}: {ex}", "code": None}

    # ACROSS THE FLEET AT ONCE, like every other fleet action in this console
    # (the interactive install, the trust push, Baseline's prepare).
    #
    # Not a speed-up for its own sake: it is what makes the wait above safe.
    # Serially, nine hosts at up to 1800s each could occupy the scheduler --
    # ONE daemon thread, see _scheduler_loop -- for four and a half hours, and
    # every other schedule behind it would simply not run. Concurrently the job
    # takes as long as its slowest host, which is also what an operator means by
    # "patch the fleet at 2am".
    import concurrent.futures as _fut
    with _fut.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as pool:
        results = list(pool.map(_one, entries))

    for e, r in zip(entries, results):
        if r.get("ok") or r.get("code") == 0 or (action == "reboot" and not r.get("error")):
            ok += 1
            continue
        # WHICH host, and WHY. A bare count cannot be acted on: it cannot say
        # whether the same two hosts fail every night or a different two, and it
        # cannot tell "these were switched off" from "patching is broken here".
        name = r.get("host") or e.get("label") or e.get("id") or "?"
        why = (r.get("error") or r.get("stderr") or "").strip().splitlines()
        why = why[0][:80] if why else f"exit {r.get('code')}"
        (offline if "offline" in why.lower() else failed).append(f"{name} ({why})")

    # THREE outcomes, not two. This was `"ok" if ok == len(entries) else "error"`,
    # so a nightly fleet patch with one host switched off reported exactly the
    # same red "error" as one where nothing patched at all — every morning, for
    # weeks. An operator reading that concludes the schedule is broken, and the
    # run that IS broken looks no different from the fourteen that worked.
    done = len(entries)
    if ok == done:
        status = "ok"
    elif ok:
        status = "partial"
    else:
        status = "error"

    detail = f"{ok}/{done} host(s) succeeded"
    # Offline first: it is the common, boring reason, and naming it keeps a
    # genuine failure visible instead of buried among switched-off machines.
    if offline:
        detail += f" · {len(offline)} offline: " + ", ".join(offline[:4])
        if len(offline) > 4:
            detail += f" +{len(offline) - 4}"
    if failed:
        detail += f" · {len(failed)} failed: " + ", ".join(failed[:4])
        if len(failed) > 4:
            detail += f" +{len(failed) - 4}"
    return status, detail + _unresolved


def _log_schedule_run(job, status, detail):
    """Write ONE activity row summarising a scheduled run, alongside the per-host
    rows the dispatch itself produced.

    Asked for as "I don't see the scheduled actions in the logs". The per-host
    rows say what ran where; this row says that the SCHEDULE fired and how it
    went — "Nightly patching · 9/10 host(s) succeeded · 1 offline: prod3" — which
    is the line an operator is actually looking for when they want to know
    whether last night's patching happened. Best-effort: a schedule that ran must
    never be reported as failed because the controller could not be told about it.
    """
    name = (job.get("name") or schedules.ACTIONS.get(job.get("action"), job.get("action"))
            or "schedule")
    desc = f"Scheduled: {name} · {status} · {detail}"
    try:
        _with_token(None, lambda: api.log_action("", desc, scheduled=True))
    except Exception as e:
        _log.warning("could not record scheduled run %s in the activity log: %s",
                     job.get("id"), e)


_SCHED_STARTED = False


def _run_due_jobs():
    """One pass of the scheduler: run everything that is due and record it.

    Split out of the loop below so the sequence — advance, run, record the run,
    record the ACTIVITY row — can be tested. An infinite `while True` cannot be,
    and the activity row is the part an operator reads, so leaving it untestable
    is how it would quietly stop being written again."""
    ran = 0
    for job in schedules.due_jobs():
        # Advance + persist next_run BEFORE running. If the advance can't
        # be recorded, skip the run — otherwise a persistent save failure
        # leaves next_run in the past and the job re-fires every 30s
        # (a fleet-wide dispatch storm).
        try:
            if not schedules.advance_next_run(job["id"]):
                continue
        except Exception:
            continue
        try:
            st, detail = _run_scheduled_job(job)
        except Exception as e:  # never let one job kill the loop
            st, detail = "error", str(e)
        try:
            schedules.record_run(job["id"], st, detail)
        except Exception:
            pass
        # ... and into the activity feed, which is where an operator looks to
        # find out whether last night's patching happened.
        _log_schedule_run(job, st, detail)
        ran += 1
    return ran


def _scheduler_loop():
    import time as _t
    while True:
        try:
            _run_due_jobs()
        except Exception:
            pass
        _t.sleep(30)


def _start_scheduler():
    global _SCHED_STARTED
    if _SCHED_STARTED:
        return
    _SCHED_STARTED = True
    if not _background_loops_enabled():
        return
    import threading
    threading.Thread(target=_scheduler_loop, name="sysible-scheduler", daemon=True).start()


class ScheduleRequest(BaseModel):
    name: str = ""
    action: str
    arg: str = ""
    targets: list[str] = []
    cadence: str = "daily"
    at: str = "02:00"
    weekday: int = 0
    enabled: bool = True
    tz: str = ""   # IANA zone the `at` time is in (the operator's browser tz)


# Free-form scheduled actions run an operator-supplied command / service name as
# ROOT (tokenless) on every target, which sidesteps the per-user sudo policy that
# constrains a sysadmin everywhere else. Restrict CREATING / EDITING / RUNNING
# these to superusers; the canned maintenance actions stay open to sysadmins.
_FREEFORM_SCHED_ACTIONS = {"run_command", "restart_service"}


def _guard_freeform_schedule(request: Request, *actions_):
    if any(a in _FREEFORM_SCHED_ACTIONS for a in actions_ if a):
        if request.session.get("role") != "superuser":
            raise HTTPException(
                status_code=403,
                detail="Only a superuser can schedule free-form commands "
                       "(run a command / restart a service) — they run as root on every host.")


@app.get("/api/schedules")
def schedules_list(user: str = Depends(require_operator)):
    return {"schedules": schedules.list_jobs(), "actions": schedules.ACTIONS,
            "arg_actions": schedules.ARG_ACTIONS, "cadences": list(schedules.CADENCES)}


@app.post("/api/schedules")
def schedules_create(body: ScheduleRequest, request: Request, user: str = Depends(require_operator)):
    _guard_freeform_schedule(request, body.action)
    try:
        job = schedules.create_job(body.name, body.action, body.targets, body.cadence,
                                   body.at, body.weekday, user, arg=body.arg, tz=body.tz)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return job


@app.patch("/api/schedules/{job_id}")
def schedules_update(job_id: str, body: ScheduleRequest, request: Request, user: str = Depends(require_operator)):
    # Guard both the incoming action AND the existing one, so a sysadmin can't
    # edit (or repoint) a superuser-owned free-form job either.
    _guard_freeform_schedule(request, body.action, (schedules.get_job(job_id) or {}).get("action"))
    try:
        job = schedules.update_job(job_id, name=body.name, action=body.action, arg=body.arg,
                                   targets=body.targets, cadence=body.cadence, at=body.at,
                                   weekday=body.weekday, enabled=body.enabled, tz=body.tz)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not job:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return job


@app.delete("/api/schedules/{job_id}")
def schedules_delete(job_id: str, user: str = Depends(require_operator)):
    if not schedules.delete_job(job_id):
        raise HTTPException(status_code=404, detail="Schedule not found")
    return {"deleted": True}


@app.post("/api/schedules/{job_id}/run-now")
def schedules_run_now(job_id: str, request: Request, user: str = Depends(require_operator)):
    job = schedules.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Schedule not found")
    _guard_freeform_schedule(request, job.get("action"))
    st, detail = _run_scheduled_job(job)
    schedules.record_run(job_id, st, detail)
    return {"status": st, "detail": detail}


_start_scheduler()


class InstallUpdatesRequest(BaseModel):
    targets: list[str] = []       # host ids; empty = all
    kind: str = "security"        # "security" | "all"
    # Optional one-run sudo password for password-sudo hosts, for operators who
    # don't keep one stored. Transient (RAM only), same handling as /api/fleet.
    sudo_password: str = ""
    # Optional dnf/yum resolver flags (nobest, skip-broken, allowerasing) for when an
    # "all updates" run dead-ends on a dependency conflict. Whitelisted downstream; only
    # applies to the "all" kind (security updates use the security plugin's own path).
    flags: str = ""


# In-memory registry of background install jobs -> per-host status + output, so
# the UI can show live per-host progress and command output. Bounded (last N).
_INSTALL_JOBS = {}
_INSTALL_LOCK = _posture_threading.Lock()


def _install_set(job_id, hid, status, code=None, output=None):
    with _INSTALL_LOCK:
        job = _INSTALL_JOBS.get(job_id)
        if not job:
            return
        for h in job["hosts"]:
            if h["id"] == hid:
                h["status"] = status
                if code is not None:
                    h["code"] = code
                if output is not None:
                    h["output"] = output[:20000]
                break


def _install_one(entry, cmd, token=None, become_password=None, description=None,
                 on_progress=None):
    """Run one host's install as the initiating operator (RBAC: runuser -u
    <admin> under the host's sudo policy — same privilege path as every other
    operator write action), polling the agent task up to ~30 min so the real
    command output is captured (a big upgrade outlasts the normal 60s request
    cap; the deadline matches the agent's own command timeout so a long upgrade
    isn't abandoned here while it's still applying on the host —
    SYSIBLE_FLEET_INSTALL_TIMEOUT). `token` attributes/authorizes the run and derives the run-as user;
    `become_password` is supplied to password-sudo hosts; `description` is the
    activity-feed label. Returns {ok, code, output}."""
    import time as _t
    # Fail fast on an integrity-quarantined host. The controller hands a
    # quarantined agent NO tasks (a soft lockout), so a dispatch here would queue
    # a task_id that is never picked up — and the poll loop below would then spin
    # the full 900s deadline, showing the operator a silent 15-minute spinner with
    # no output. Surface it immediately with an actionable reason instead.
    if entry.get("integrity_quarantined"):
        return {"ok": False, "code": None,
                "output": ("Host is integrity-quarantined — the controller isn't dispatching "
                           "tasks to it. Review the mismatch and Rebaseline/Resume the host "
                           "(Host Enrollment) to restore updates.")}
    try:
        out = _with_token(token, lambda: dispatch.run_on_entry(
            entry, cmd, kind="command", become_password=become_password,
            needs_sudo=True, description=description))
    except Exception as e:
        return {"ok": False, "code": None, "output": str(e)}
    if out.get("error"):
        return {"ok": False, "code": None, "output": out["error"]}
    if out.get("sync"):
        text = (out.get("stdout") or "") + (("\n" + out["stderr"]) if out.get("stderr") else "")
        return {"ok": out.get("code") == 0, "code": out.get("code"), "output": text.strip()}
    tid = out.get("task_id")
    if tid is None:
        return {"ok": False, "code": None, "output": "failed to queue task"}
    deadline = _t.time() + int(os.getenv("SYSIBLE_FLEET_INSTALL_TIMEOUT", "1800"))
    while _t.time() < deadline:
        r = dispatch.poll_entry_result(entry, tid)
        if r is not None:
            text = (r.get("stdout") or "") + (("\n" + r["stderr"]) if r.get("stderr") else "")
            return {"ok": r.get("code") == 0, "code": r.get("code"), "output": text.strip()}
        # Nothing is finished, but something may have been PRINTED. An upgrade
        # runs for minutes and used to say nothing at all until it was over, so
        # the console had a spinner and no way to tell a slow transaction from a
        # wedged one. Entirely optional: an older agent reports no progress and
        # this stays None, exactly as before.
        if on_progress is not None:
            try:
                partial = dispatch.poll_entry_progress(entry, tid)
            except Exception:
                partial = None
            if partial:
                on_progress(partial)
        _t.sleep(2.0)
    return {"ok": False, "code": None, "output": "timed out waiting for host to finish"}


@app.post("/api/fleet-updates/install")
def fleet_updates_install(body: InstallUpdatesRequest, request: Request,
                          user: str = Depends(require_operator)):
    """Kick a fleet update install in the BACKGROUND (a package upgrade can run
    for minutes — a synchronous call would just spin) and track per-host status +
    output so the UI can show live progress. Runs as the initiating operator
    (RBAC: runuser -u <admin> under the host's sudo policy), the same privilege
    path as every other operator write action. Poll /api/fleet-updates/install-status."""
    import time as _t
    import uuid
    action = "all_updates" if body.kind == "all" else "security_updates"
    cmd = (actions.get("pkg_update").build({"names": "", "flags": body.flags}) if action == "all_updates"
           else actions.get("sec_install_updates").build({}))
    install_desc = "Install all updates" if action == "all_updates" else "Install security updates"
    try:
        all_entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception as e:
        raise _bad_gateway(e)
    tgt = set(body.targets or [])
    entries = [e for e in all_entries if (not tgt or e.get("id") in tgt)]
    if not entries:
        raise HTTPException(status_code=400, detail="No matching target hosts.")

    # Capture the operator token + resolve each host's become-password NOW, at
    # request time: the install runs later on a background thread, past the
    # request's own token/scope. Become = this run's inline password (if any)
    # over the operator's stored per-host/fleet default.
    token = _session_token(request)
    become_by_id = {e.get("id"): (body.sudo_password or sudo_store.resolve(user, e.get("label", "")))
                    for e in entries}

    job_id = uuid.uuid4().hex[:12]
    hosts = [{"id": e.get("id"), "host": e.get("label"), "environment": e.get("environment") or "Unassigned",
              "status": "queued", "code": None, "output": ""} for e in entries]
    entry_by_id = {e.get("id"): e for e in entries}
    with _INSTALL_LOCK:
        # Prune to the most recent ~20 jobs.
        for old in sorted(_INSTALL_JOBS.values(), key=lambda j: j["started"])[:-19]:
            _INSTALL_JOBS.pop(old["id"], None)
        _INSTALL_JOBS[job_id] = {"id": job_id, "kind": body.kind, "started": _t.time(),
                                 "done": False, "finished": None, "hosts": hosts}

    def work():
        import concurrent.futures

        def do(h):
            _install_set(job_id, h["id"], "running")
            # While it runs, the row carries whatever the host has printed so
            # far; the final result replaces it with the whole output.
            res = _install_one(entry_by_id[h["id"]], cmd,
                               token=token, become_password=become_by_id.get(h["id"]),
                               description=install_desc,
                               on_progress=lambda text, _hid=h["id"]:
                                   _install_set(job_id, _hid, "running", output=text))
            _install_set(job_id, h["id"], "done" if res["ok"] else "failed", res["code"], res["output"])

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
                list(ex.map(do, list(hosts)))
        finally:
            with _INSTALL_LOCK:
                if job_id in _INSTALL_JOBS:
                    _INSTALL_JOBS[job_id]["done"] = True
                    _INSTALL_JOBS[job_id]["finished"] = _t.time()
            _UPDATES_CACHE["ts"] = 0   # force a fresh count sweep next poll

    import threading
    threading.Thread(target=work, name="sysible-fleet-install", daemon=True).start()
    return {"job_id": job_id, "kind": body.kind,
            "hosts": [{"id": h["id"], "host": h["host"], "environment": h["environment"],
                       "status": "queued"} for h in hosts]}


@app.get("/api/fleet-updates/install-status/{job_id}")
def fleet_updates_install_status(job_id: str, user: str = Depends(require_operator)):
    import copy
    with _INSTALL_LOCK:
        job = _INSTALL_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Install job not found (it may have expired).")
        return copy.deepcopy(job)


@app.get("/api/fleet-updates/install-jobs")
def fleet_updates_install_jobs(user: str = Depends(require_operator)):
    """The recent background install jobs, newest first.

    WHY THIS EXISTS. An install runs on the controller, not in the operator's tab,
    but the Update Hosts page held the job id only in component state — so leaving
    the page and coming back lost the progress panel while the install carried
    on running, with no way back to it. The page now asks for this on mount and
    re-attaches: to a job still in flight, and to one that finished while the
    operator was elsewhere, which is the only place a failed host's output lives.

    Summaries only. The page pulls the single job it is going to show through
    install-status, so a job's per-host command output never rides along twenty
    times over.

    Ages are computed HERE rather than handing out raw epochs for the browser to
    subtract from its own clock — the two do not have to agree, and a skewed
    workstation would otherwise decide a job that just finished was hours old.
    """
    import time as _t
    now = _t.time()
    with _INSTALL_LOCK:
        snap = [{"id": j["id"], "kind": j.get("kind"), "started": j.get("started"),
                 "finished": j.get("finished"), "done": bool(j.get("done")),
                 "statuses": [h.get("status") for h in (j.get("hosts") or [])]}
                for j in sorted(_INSTALL_JOBS.values(),
                                key=lambda j: j["started"], reverse=True)]
    jobs = []
    for j in snap:
        st = j["statuses"]
        jobs.append({
            "id": j["id"], "kind": j["kind"], "done": j["done"],
            "total": len(st),
            "complete": sum(1 for x in st if x in ("done", "failed")),
            "failed": sum(1 for x in st if x == "failed"),
            "age": max(0, int(now - (j["started"] or now))),
            "finished_ago": (None if not j["finished"]
                             else max(0, int(now - j["finished"]))),
        })
    return {"jobs": jobs}


# ----------------------------------------------------------------------
# Alerting: evaluate rules against the sweeps and notify on threshold crossings.
# ----------------------------------------------------------------------
from webgui import alerts  # noqa: E402


def _alerts_gather_hosts():
    """Merged per-host view for alert rules: online/disk/failed from a fresh
    metrics sweep (cheap), + security/reboot from the updates cache and cert-days
    from the posture cache (populated by the dashboard / scheduled scans)."""
    import concurrent.futures
    import time as _t
    entries = dispatch.list_merged_hosts(agent_only=False)
    last_seen = _agent_last_seen()
    now = _t.time()
    cmd = api.cmd_metrics_snapshot()

    def probe(e):
        aid = e["id"] if e["kind"] == "agent" else (e.get("agent_entry") or {}).get("id") if e["kind"] == "merged" else None
        ls = (last_seen or {}).get(aid) if aid else None
        online = None if last_seen is None else ((bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)) if aid else None)
        base = {"id": e.get("id"), "host": e.get("label"), "online": online,
                "disk": None, "failed": None, "mem": None, "load1": None, "oom": None}
        if last_seen is not None and aid is not None and not online:
            base["online"] = False
            return base
        pe = _tokenless_entry(e)
        r = _dispatch_one(pe, cmd, "command", None, None, None, needs_sudo=False)
        m = _parse_sysmetrics((r.get("stdout") or "") + "\n" + (r.get("stderr") or ""))
        if m:
            base.update(online=True, disk=m.get("disk"), failed=m.get("failed"),
                        mem=m.get("mem"), load1=m.get("load1"), oom=m.get("oom"))
        return base

    with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
        health = list(ex.map(probe, entries)) if entries else []
    upd = {h.get("id"): h for h in (_UPDATES_CACHE["hosts"] or [])}
    pos = {h.get("id"): h for h in (_POSTURE_CACHE["hosts"] or [])}
    for h in health:
        u = upd.get(h["id"]) or {}
        h["security"], h["reboot"], h["total"] = u.get("security"), u.get("reboot"), u.get("total")
        p = pos.get(h["id"]) or {}
        flags = p.get("flags") or {}
        for fl in ("firewall_disabled", "firewall_failed_to_start",
                   "mac_not_enforcing", "ssh_root_login", "time_unsynced"):
            h[fl] = flags.get(fl) is True
        cd = ((p.get("posture") or {}).get("cert") or {}).get("nearest_days")
        try:
            h["cert_days"] = int(cd) if cd not in (None, "") else None
        except (TypeError, ValueError):
            h["cert_days"] = None
    return health


def _eval_custom_rules(cfg, firing):
    """Run each enabled custom rule's command on every host and append firings
    where the regex matches (or is absent, per mode). Appends to `firing`."""
    import concurrent.futures
    custom = [r for r in cfg.get("custom_rules", []) if r.get("enabled") and r.get("command") and r.get("regex")]
    if not custom:
        return
    try:
        entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception:
        return
    pairs = [(r, e) for r in custom for e in entries]

    def check(pair):
        r, e = pair
        res = _dispatch_one(e, r["command"], "command", None, None, None, needs_sudo=False)
        out = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
        why = alerts.custom_match(r, out)
        if not why:
            return None
        return {"key": f"{e.get('id')}|custom:{r['id']}", "host_id": e.get("id"), "host": e.get("label"),
                "rule": r.get("name") or "custom", "message": f"{e.get('label')}: {r.get('name') or 'custom'} — {why}"}

    if pairs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(pairs))) as ex:
            firing.extend([f for f in ex.map(check, pairs) if f])


def _alerts_loop():
    import time as _t
    _t.sleep(60)   # let caches warm on startup
    while True:
        try:
            cfg = alerts.load()
            ch = cfg["channels"]
            enabled = ch["email"].get("enabled") or ch["webhook"].get("enabled")
            has_builtin = any(r.get("enabled") for r in cfg["rules"].values())
            has_custom = any(r.get("enabled") for r in cfg.get("custom_rules", []))
            if enabled and (has_builtin or has_custom):
                hosts = _alerts_gather_hosts() if has_builtin else []
                firing = alerts.evaluate_rules(cfg, hosts)
                _eval_custom_rules(cfg, firing)
                newly, resolved = alerts.diff_state(cfg, firing)
                lines = [f"NEW: {f['message']}" for f in newly] + \
                        [f"RESOLVED: {r['message']}" for r in resolved]
                if lines:
                    subj = f"[Sysible] {len(newly)} new alert(s), {len(resolved)} resolved"
                    alerts.notify(cfg, subj, "\n".join(lines))
        except Exception:
            pass
        _t.sleep(300)


_ALERTS_STARTED = False


def _start_alerts():
    global _ALERTS_STARTED
    if _ALERTS_STARTED:
        return
    _ALERTS_STARTED = True
    if not _background_loops_enabled():
        return
    import threading
    threading.Thread(target=_alerts_loop, name="sysible-alerts", daemon=True).start()


@app.get("/api/alerts")
def alerts_get(user: str = Depends(require_operator)):
    return alerts.get_config_redacted()


@app.post("/api/alerts")
def alerts_set(body: dict, request: Request, user: str = Depends(require_operator)):
    # Custom rules run an operator-supplied command as ROOT on every host each
    # eval cycle. A sysadmin may configure channels + built-in thresholds and
    # re-save custom rules UNCHANGED, but only a superuser may add / edit /
    # enable / disable a custom command rule.
    if request.session.get("role") != "superuser" and (body or {}).get("custom_rules") is not None:
        incoming = alerts.norm_custom_rules(alerts._sanitize_custom((body or {}).get("custom_rules")))
        current = alerts.norm_custom_rules(alerts.load().get("custom_rules", []))
        if incoming != current:
            raise HTTPException(
                status_code=403,
                detail="Only a superuser can define custom command rules — they run as root on every host.")
    return alerts.set_config(body or {})


@app.post("/api/alerts/test")
def alerts_test(user: str = Depends(require_operator)):
    cfg = alerts.load()
    if not (cfg["channels"]["email"].get("enabled") or cfg["channels"]["webhook"].get("enabled")):
        raise HTTPException(status_code=400, detail="Enable and save at least one channel first.")
    results = alerts.notify(cfg, "[Sysible] Test alert",
                            "This is a test alert from the Sysible controller.")
    return {"results": {k: {"ok": v[0], "detail": v[1]} for k, v in results.items()}}


_start_alerts()


@app.get("/api/environments")
def environments(user: str = Depends(require_login)):
    try:
        return {"environments": api.list_environments()}
    except Exception:
        return {"environments": []}


class EnvironmentCreate(BaseModel):
    name: str


@app.post("/api/environments")
def create_environment(body: EnvironmentCreate, request: Request, user: str = Depends(require_login_changed)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Environment name is required.")
    return _wrap(lambda: _as_admin(request, lambda: api.create_environment(name)))


@app.delete("/api/environments/{name}")
def delete_environment(name: str, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.delete_environment(name)))


# ----------------------------------------------------------------------
# Offline documentation — the bundled, self-contained HTML manual so an
# operator can save it and read it without network access. Served from the
# console (auth-gated) as a download; the left-rail "Documentation" item links
# here. The full manual and the shorter quickstart both ship at the repo root.
# ----------------------------------------------------------------------
_DOC_FILES = {
    "full": ("Sysible_Controller_Documentation.html", "Sysible_Controller_Documentation.html"),
    "quickstart": ("Sysible_Controller_Quickstart.html", "Sysible_Controller_Quickstart.html"),
}


def _doc_response(which: str, inline: bool):
    entry = _DOC_FILES.get(which)
    if not entry:
        raise HTTPException(status_code=404, detail="Unknown documentation file.")
    filename, disk_name = entry
    path = _REPO_ROOT / disk_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Documentation file is not bundled with this install.")
    # inline → renders as a webpage in the browser tab; attachment → saves a copy.
    return FileResponse(str(path), media_type="text/html", filename=filename,
                        content_disposition_type="inline" if inline else "attachment")


@app.get("/api/docs/view")
def view_docs(which: str = "full", user: str = Depends(require_login)):
    """Render the bundled offline HTML documentation as a webpage (full manual by
    default, or the quickstart with ?which=quickstart). Self-contained, so it opens
    with no network access. The left-rail 'Documentation' item opens this in a new
    tab; /api/docs/download serves the same file as a saveable copy."""
    return _doc_response(which, inline=True)


@app.get("/api/docs/download")
def download_docs(which: str = "full", user: str = Depends(require_login)):
    """Save the bundled offline HTML documentation as a file (for reading offline
    later). See /api/docs/view to read it in the browser."""
    return _doc_response(which, inline=False)


# The documents link EACH OTHER by filename: the Quickstart ends with a link to
# "Sysible_Controller_Documentation.html". Saved to disk side by side -- which is
# what the offline manual exists for -- that resolves. Served from /api/docs/view
# it resolves to /api/docs/Sysible_Controller_Documentation.html, and the SPA
# catch-all answers anything under api/ with a hard 404, so the link worked in
# exactly one of the two ways these documents are meant to be read.
#
# Rewriting the links would fix the console and break the saved copy, which is
# the case the offline manual exists for. Answering to the same names fixes both,
# and the documents stay portable files rather than something only this server
# can render.
#
# MUST be registered after /api/docs/view and /api/docs/download: Starlette
# matches in registration order, so declaring {filename} first would swallow
# both of them. The names are an allowlist taken from _DOC_FILES, so the path
# parameter cannot be walked out of the repository.
_DOC_BY_FILENAME = {served: disk for served, disk in _DOC_FILES.values()}


@app.get("/api/docs/{filename}")
def docs_by_filename(filename: str, user: str = Depends(require_login)):
    """Serve a bundled document under its own filename, so a link from one
    document to another resolves the same way served as it does saved."""
    disk_name = _DOC_BY_FILENAME.get(filename)
    if not disk_name:
        raise HTTPException(status_code=404, detail="Unknown documentation file.")
    path = _REPO_ROOT / disk_name
    if not path.exists():
        raise HTTPException(status_code=404,
                            detail="Documentation file is not bundled with this install.")
    return FileResponse(str(path), media_type="text/html", filename=filename,
                        content_disposition_type="inline")


# ----------------------------------------------------------------------
# Sysible Connect — fleet actions, check-in, SSH enrollment, host admin
# ----------------------------------------------------------------------
def _superuser_request(method, path, request: Request, **kw):
    """Call a superuser-gated controller route on behalf of the logged-in
    admin, using the token captured at login. client.api holds the API key;
    we add the admin token header the controller's require_superuser wants."""
    import requests
    token = _session_token(request)
    if not token:
        raise HTTPException(status_code=403, detail="This action requires a superuser login.")
    headers = dict(api._headers())
    headers["X-Sysible-Admin-Token"] = token
    try:
        r = api._SESSION.request(method, f"{api.BASE_URL}{path}", headers=headers,
                                 timeout=kw.pop("timeout", 30), verify=api._VERIFY, **kw)
    except Exception as e:
        raise _bad_gateway(e)
    if not r.ok:
        detail = None
        try:
            detail = r.json().get("detail")
        except Exception:
            pass
        status = r.status_code
        # NEVER mirror an upstream 401 without checking what it was ABOUT.
        #
        # To the browser, 401 means one thing: this console session is over,
        # drop it and go to the sign-in page. The controller uses 401 for that
        # too -- a rejected admin token -- but it also used to use it for a
        # MANAGED HOST refusing an SSH password. Mirroring the status verbatim
        # turned a mistyped password into a logout, reported as "when I click
        # enroll a host it logs me out of controller".
        #
        # Those routes say 400 now, but the shape of the mistake outlives any
        # one of them, so this decides on EVIDENCE rather than trust: ask the
        # controller whether the token we just sent is still good. If it is,
        # the 401 was about something else and must not end the session. If the
        # check cannot be made, keep the 401 -- that is the safer of the two
        # wrong answers.
        if status == 401:
            try:
                _with_token(token, api.whoami)
                status = 502
                detail = (detail or r.reason or "Upstream refused the request")
            except Exception:
                pass
        raise HTTPException(status_code=status, detail=detail or r.reason)
    return r.json() if r.content else {}


_FLEET_COMMANDS = {
    "reboot": (dispatch.cmd_reboot_host, "REBOOT"),
    "poweroff": (dispatch.cmd_poweroff_host, "power off"),
    "restart_agent": (dispatch.cmd_restart_agent, "restart the agent on"),
}


class FleetRequest(BaseModel):
    action: str                 # reboot | poweroff | restart_agent | script
    command: str = ""           # used when action == "script"
    targets: list[str] = []     # host ids; empty = all hosts
    # Optional sudo password to use for THIS run on password-sudo hosts, for
    # operators who don't keep one stored. Transient: used only to elevate via
    # the agent's `sudo -S` (stdin), never persisted, logged, or echoed back.
    sudo_password: str = ""


@app.post("/api/fleet")
def fleet(body: FleetRequest, request: Request, user: str = Depends(require_operator)):
    """Run a fleet action across the selected hosts (or all hosts)."""
    if body.action == "script":
        command = body.command.strip()
        if not command:
            raise HTTPException(status_code=400, detail="A script/command is required.")
    else:
        spec = _FLEET_COMMANDS.get(body.action)
        if not spec:
            raise HTTPException(status_code=400, detail=f"Unknown fleet action: {body.action}")
        command = spec[0]()

    try:
        all_entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)

    desc = {"reboot": "Reboot host", "poweroff": "Power off host",
            "restart_agent": "Restart agent", "script": "Ran fleet script"}.get(body.action, body.action)
    token = _session_token(request)
    # An explicit selection is respected as-is; an empty target list means the
    # "all hosts" shortcut, which is where a self-brick hides.
    explicit = bool(body.targets)
    targets = body.targets or list(all_entries.keys())
    results = []
    for tid in targets:
        entry = all_entries.get(tid)
        if entry is None:
            results.append({"host": tid, "ok": False, "error": "host not found",
                            "stdout": "", "stderr": "", "code": None})
            continue
        # Never let an "all hosts" reboot/power-off silently take down the
        # controller's own self-enrolled host — a power-off is unrecoverable
        # without physical/IPMI access to the control node, and a reboot drops
        # the whole control plane at once. Skipped only for the "all" shortcut;
        # if an operator explicitly selects the control node, honour it.
        if (not explicit) and body.action in ("poweroff", "reboot") and entry.get("is_controller"):
            results.append({"host": entry.get("label", tid), "ok": False,
                            "error": "skipped — this is the control node; select it explicitly if you really mean to "
                                     f"{body.action} the controller itself",
                            "stdout": "", "stderr": "", "code": None})
            continue
        # An inline password supplied for this run wins; otherwise fall back to
        # this admin's stored password (host scope over fleet default).
        become = body.sudo_password or sudo_store.resolve(user, entry.get("label", ""))
        # want_root for "script": the box this comes from says "runs as root on
        # each checked host", and the confirm dialog repeats it. Honour that by
        # elevating first, rather than running as the operator and escalating
        # only if the result happens to look like it failed — an operator's
        # script passes that test while every privileged line inside it was
        # refused, and comes back exit 0 with authoritative-looking output.
        results.append(_dispatch_one(entry, command, "command", become, token, desc,
                                     want_root=(body.action == "script")))
    return {"action": body.action, "command": command, "results": results}


class RestartUnitRequest(BaseModel):
    unit: str
    sudo_password: str = ""
    mode: str = "restart"   # "restart" | "reset-failed"


@app.post("/api/host/{host_id}/restart-unit")
def restart_unit(host_id: str, body: RestartUnitRequest, request: Request,
                 user: str = Depends(require_operator)):
    """Act on one systemd unit on one host — the one-click 'fix it' behind a
    failed unit on the dashboard. mode="restart" restarts it; mode="reset-failed"
    just clears its failed marker (for a unit that can't be made to run, e.g. a
    VMware vmblock .mount). The command is built server-side from the unit name
    (shlex-quoted), so the only input is the unit; dispatched as the operator
    (attributed/logged), so it's an ordinary write an auditor can't perform."""
    unit = (body.unit or "").strip()
    if not unit:
        raise HTTPException(status_code=400, detail="A unit name is required.")
    try:
        all_entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    entry = all_entries.get(host_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Host not found.")
    if body.mode == "reset-failed":
        command = api.cmd_reset_failed_unit(unit)
        desc = f"Clear failed state of {unit}"
    else:
        command = api.cmd_service_restart(unit)
        desc = f"Restart unit {unit}"
    become = body.sudo_password or sudo_store.resolve(user, entry.get("label", ""))
    token = _session_token(request)
    result = _dispatch_one(entry, command, "command", become, token, desc)
    return {"unit": unit, "host": entry.get("label"), "mode": body.mode, "result": result}


# REMOVED: POST /api/checkin.
#
# A fleet-wide reachability probe that no client ever called, behind
# require_operator, duplicating the Ping action the tool runner already offers
# (qsa_ping) -- and the only fleet operation in this file that ran SERIALLY. Every
# other sweep fans out over _sweep_workers(); this one looped, so sixteen hosts at
# the default task timeout could hold a request thread for minutes while the
# browser abandoned it after sixty seconds. Dead surface that would have
# misbehaved the first time anyone reached it.
#
# The capability is not lost: select hosts and run Ping from Quick System Actions.


@app.get("/api/controller-key")
def controller_key(user: str = Depends(require_login)):
    try:
        return api._request("GET", "/remote/controller-key")
    except Exception as e:
        # Redact: str(e) carries the controller's internal address/port and TLS
        # details. Log server-side, return the constant "Controller unreachable."
        raise _bad_gateway(e)


class EnrollRequest(BaseModel):
    name: str
    ip: str
    username: str
    password: str
    environment: str = ""


class HostsFilePreview(BaseModel):
    text: str


class NameList(BaseModel):
    text: str


@app.get("/api/names")
def names_get(request: Request, user: str = Depends(require_operator)):
    """The names this Controller can resolve by itself, and where from."""
    return _superuser_request("GET", "/remote/names", request, timeout=15)


class NameEntry(BaseModel):
    name: str
    address: str


@app.post("/api/names/entry")
def names_add(body: NameEntry, request: Request,
              user: str = Depends(require_operator)):
    """Add one name to the Controller's own list."""
    return _superuser_request("POST", "/remote/names/entry", request,
                              json={"name": body.name, "address": body.address},
                              timeout=20)


@app.delete("/api/names/entry")
def names_remove(name: str, request: Request,
                 user: str = Depends(require_operator)):
    """Remove one name from the Controller's own list."""
    return _superuser_request("DELETE", "/remote/names/entry", request,
                              params={"name": name}, timeout=20)


@app.get("/api/names/check")
def names_check(name: str, request: Request,
                user: str = Depends(require_operator)):
    """Ask what the Controller gets for one name, and from where."""
    return _superuser_request("GET", "/remote/names/check", request,
                              params={"name": name}, timeout=20)


@app.get("/api/names/server-hosts")
def names_server_hosts(request: Request,
                       user: str = Depends(require_operator)):
    """The server's own /etc/hosts, for the enrollment screen to read.

    THIS HOP WAS MISSING. The backend has had the route for some time --
    /remote/names/server-hosts, guarded by require_superuser, with a test
    asserting it is registered -- and the frontend client has called
    /api/names/server-hosts for just as long (api.js: `serverHosts`). Nothing
    joined them here, and the SPA catch-all answers any unknown api/ path with
    a flat 404.

    So the "Use the server's hosts file" button on Host Enrollment failed every
    time it was pressed, and the view blamed the Controller for it: the 404
    lands in the same catch as a genuinely unreadable file, so the operator was
    told the Controller "cannot read /etc/hosts" and advised to mount /etc into
    the container -- which would not have helped, because the file was never
    asked for.

    Both sides' tests passed throughout: the backend's asserted its route
    exists, the frontend's asserted the button calls the client method. Nothing
    checked that the path the client asks for is a path this BFF serves.
    """
    return _superuser_request("GET", "/remote/names/server-hosts", request,
                              timeout=20)


@app.put("/api/names")
def names_put(body: NameList, request: Request,
              user: str = Depends(require_operator)):
    """Replace that list. A lookup table for enrollment; no system file moves."""
    return _superuser_request("PUT", "/remote/names", request,
                              json={"text": body.text}, timeout=30)


@app.post("/api/hosts-file/preview")
def hosts_file_preview(body: HostsFilePreview, request: Request,
                       user: str = Depends(require_operator)):
    """Read a hosts file and report which machines in it could be enrolled.

    Reads only. The browser posts each candidate the operator ticks to
    /api/enroll-ssh, one at a time, so every check that route makes is made
    for a bulk import too.
    """
    return _superuser_request("POST", "/remote/hosts-file/preview", request,
                              json={"text": body.text}, timeout=30)


@app.post("/api/enroll-ssh")
def enroll_ssh(body: EnrollRequest, request: Request, user: str = Depends(require_operator)):
    payload = {"name": body.name, "ip": body.ip, "username": body.username,
               "password": body.password}
    if body.environment:
        payload["environment"] = body.environment
    # 120s, not the 30s default. This opens an SSH connection to another
    # machine, installs a key and enrolls an agent; 30s is a normal duration for
    # it, not a fault. Timing out HERE turned a working enrollment into a 502,
    # the gateway turned that into an HTML error page, and the console read the
    # HTML as an expired session and signed the operator out mid-enrollment.
    # The browser allows 120s for this call; the hop behind it must not give up
    # first, or the client can never see what actually happened.
    return _superuser_request("POST", "/remote/enroll-ssh", request, json=payload,
                              timeout=120)


@app.delete("/api/ssh-host/{name}")
def delete_ssh_host(name: str, request: Request,
                    user: str = Depends(require_superuser_session)):
    """Forget a standalone SSH host record (and its pinned host key). Superuser-only.
    Removes ONLY the SSH connection record — an agent enrolled for the same box is
    untouched. Fills the gap where pure-SSH hosts couldn't be deleted from anywhere."""
    return _superuser_request("DELETE", f"/remote/hosts/{name}", request)


@app.delete("/api/ssh-hosts")
def delete_all_ssh_hosts(request: Request, user: str = Depends(require_superuser_session)):
    """Forget ALL standalone SSH host records at once — the SSH phase-out cleanup.
    Superuser-only. Clears both pure-SSH connections AND the legacy "Agent + SSH"
    shadow records; agent enrollments are untouched."""
    return _superuser_request("DELETE", "/remote/hosts", request)


class HostEnvRequest(BaseModel):
    environment: str = ""


@app.post("/api/host/{host_id}/environment")
def set_host_environment(host_id: str, body: HostEnvRequest, request: Request,
                         user: str = Depends(require_login)):
    # Superuser-gated on the controller — pass the admin token via _as_admin.
    return _wrap(lambda: _as_admin(request, lambda: api.set_agent_environment(host_id, body.environment)))


@app.post("/api/host/{host_id}/revoke")
def revoke_host(host_id: str, request: Request, user: str = Depends(require_superuser_session)):
    """Hard lock-out a (possibly compromised/tampered) agent host: revoke its
    secret so it can't heartbeat/poll/report until re-enrolled. Superuser-only at
    both layers (require_superuser_session here + require_superuser on the
    controller, via the caller's token in _as_admin)."""
    return _wrap(lambda: _as_admin(request, lambda: api.revoke_agent(host_id)))


@app.post("/api/host/{host_id}/resume")
def resume_host(host_id: str, request: Request, user: str = Depends(require_superuser_session)):
    """Clear an integrity quarantine (soft lockout): rebaseline the host so it
    re-seals and dispatch resumes. Superuser-only (see revoke_host)."""
    return _wrap(lambda: _as_admin(request, lambda: api.resume_agent(host_id)))


@app.post("/api/host/{host_id}/restore")
def restore_host(host_id: str, request: Request, user: str = Depends(require_superuser_session)):
    """Undo a hard REVOCATION in place (keep the existing secret, no re-enroll) so
    a still-installed agent resumes immediately. Superuser-only (see revoke_host)."""
    return _wrap(lambda: _as_admin(request, lambda: api.restore_agent(host_id)))


@app.delete("/api/host/{host_id}")
def remove_host(host_id: str, request: Request, force: int = 0,
                user: str = Depends(require_superuser_session)):
    """Disenroll an agent host. Superuser-only: besides the controller-side
    disenroll (itself superuser-gated), this route FIRST dispatches an agent
    teardown (cmd_uninstall_agent_service) to the host. Gating the whole route on
    superuser keeps a sysadmin/auditor from triggering that teardown dispatch
    before the controller's own superuser check would reject the disenroll.

    Matches the desktop Host Enrollment "Remove"
    flow (client/host_enrollment_page.py): first ask the host's agent to tear
    down its own systemd service + files (cmd_uninstall_agent_service), then
    drop the enrollment on the controller *regardless* of whether that teardown
    succeeded. Without the teardown step the web console used to leave the agent
    running and heartbeating with no controller record behind it.

    Like the desktop, if the host is flagged password-sudo but the admin has no
    stored sudo password, abort before disenrolling (there's nothing to elevate
    the teardown with) and tell them how to proceed - rather than silently
    dropping the record and orphaning a still-running service."""
    token = _session_token(request)

    # A REVOKED or OFFLINE agent can't run its own teardown: dispatching the
    # uninstall to it would just hang out the full task timeout (the agent can't
    # poll), which is exactly what leaves a revoked/dead host "stuck" in the
    # list. For those, skip the teardown and remove the enrollment record
    # directly — the record delete is what actually clears it from the console.
    #
    # force=1 is the "just delete it" escape hatch for a ZOMBIE agent — a broken
    # build that keeps heartbeating (so it looks alive) but can't cleanly
    # uninstall itself, which would otherwise stall the graceful teardown. Force
    # skips the teardown entirely and drops the controller record now; deleting
    # the record also invalidates the agent secret, so the zombie is locked out
    # on its next heartbeat even though its process is still running. Clean it up
    # on the host with disenroll_agent.sh (or kill the service) afterwards.
    import time as _t
    try:
        ag = next((a for a in api.get_agents() if a.get("host_id") == host_id), None)
    except Exception:
        ag = None
    revoked = bool(ag and ag.get("revoked"))
    ls = ag.get("last_seen") if ag else None
    alive = bool(ls and (_t.time() - float(ls)) <= 30)

    teardown = None
    if alive and not revoked and not force:
        # Online, un-revoked host: gracefully tear the agent service down first.
        # agent_only=True: an SSH-only "host" has no Sysible agent to uninstall.
        try:
            entry = next(
                (e for e in dispatch.list_merged_hosts(agent_only=True)
                 if e.get("id") == host_id
                 or (e.get("agent_entry") or {}).get("id") == host_id),
                None,
            )
        except Exception:
            entry = None
        if entry is not None:
            agent_entry = entry.get("agent_entry") or entry
            if agent_entry.get("requires_sudo_password") and not sudo_store.resolve(
                    user, entry.get("label", "")):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"'{entry.get('label', host_id)}' is set to require a sudo password, "
                        "so tearing down its agent service needs your stored sudo password - "
                        "but none is saved. Set it from the \"Sudo Password\" button in the "
                        "header and disenroll again, or run disenroll_agent.sh on the host "
                        "directly."
                    ),
                )
            become = sudo_store.resolve(user, entry.get("label", ""))
            # Best-effort: a failed teardown must not block removing the record.
            teardown = _dispatch_one(
                agent_entry, api.cmd_uninstall_agent_service(), "command",
                become, token, "Uninstall agent service (disenroll)")

    # Force Delete also purges the bound enrollment token so a still-running zombie
    # agent can't re-enroll and resurrect the record.
    result = _wrap(lambda: _as_admin(
        request, lambda: api.disenroll_agent(host_id, purge_token=bool(force)) or {"removed": True}))
    if isinstance(result, dict):
        result["teardown"] = teardown
    return result


class SudoRequiredRequest(BaseModel):
    required: bool


@app.post("/api/host/{host_id}/sudo")
def set_host_sudo(host_id: str, body: SudoRequiredRequest, request: Request,
                  user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_sudo_password_required(host_id, body.required)))


# --- Sysible Relay (bastion / jump-box transport) — superuser only ----------
class RelayConfigBody(BaseModel):
    relay_host: str | None = None
    relay_user: str | None = None
    relay_port: str | None = None
    relay_identity: str | None = None
    route_allowlist: str | None = None
    relay_os: str | None = None


@app.get("/api/relay")
def get_relay_route(request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.get_relay_config()))


@app.post("/api/relay")
def set_relay_route(body: RelayConfigBody, request: Request,
                    user: str = Depends(require_superuser_session)):
    """Only the fields actually sent are applied, so saving one field can't blank
    the rest — an omitted key is 'leave alone', an empty string is 'clear'."""
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    return _wrap(lambda: _as_admin(request, lambda: api.set_relay_config(updates)))


@app.post("/api/host/{host_id}/backup-now")
def host_backup_now(host_id: str, request: Request,
                    user: str = Depends(require_login)):
    """Ask one host to capture its config now. Flashback's console calls this;
    the host picks the request up on its next config-backup poll."""
    return _wrap(lambda: _as_admin(request, lambda: api.request_config_capture(host_id)))


@app.post("/api/host/{host_id}/restore-point-now")
def host_restore_point_now(host_id: str, request: Request,
                           user: str = Depends(require_operator)):
    """Capture a whole-machine restore point on one host.

    OPERATOR, not merely signed in, unlike the config snapshot above: a restore
    point reads every file under the captured roots, so it is the one capture
    that can put a secret into the store on an operator's behalf.
    """
    return _wrap(lambda: _as_admin(request, lambda: api.request_restore_point(host_id)))


class BaselineApplyRequest(BaseModel):
    preview: bool = False


@app.post("/api/host/{host_id}/baseline-apply")
def host_baseline_apply(host_id: str, body: BaselineApplyRequest, request: Request,
                        user: str = Depends(require_operator)):
    """Apply this host's desired state. Sysible Baseline's console calls this.

    Baseline never talks to hosts — it holds the declaration and the rules, the
    Controller holds the channel. So the whole cycle runs here: ask Baseline
    what this host must look like, run each salt-call over the agent channel,
    hand the output back, and carry out whatever the rules fired.

    OPERATOR+, enforced here on the real human whose identity the gateway
    asserted. Baseline proves who is asking; it does not vouch for them.
    """
    return _wrap(lambda: _as_admin(request, lambda: _run_baseline_cycle(
        host_id, preview=body.preview, actor=user, request=request)))


@app.post("/api/host/{host_id}/baseline-install-salt")
def host_baseline_install_salt(host_id: str, request: Request,
                               user: str = Depends(require_operator)):
    """Put Salt on one host, for Sysible Baseline.

    Baseline evaluates a declared state with `salt-call --local` ON THE HOST,
    so Salt is a hard prerequisite of every host it manages — and until this
    existed there was no way to satisfy it from the product. A fleet without
    Salt failed every apply at once, with a message about JSON.

    BASELINE NAMES A HOST, NOT A COMMAND. The command is built here, by
    client/_api_automation.cmd_install_salt(), from this Controller's own
    package-manager cascade. Accepting a shell string from another service
    would make that service a second root on every host in the fleet.

    OPERATOR+, on the real human the gateway asserted — the same rule as
    baseline-apply. Baseline proves who is asking; it does not vouch for them.
    """
    def _go():
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
        entry = entries.get(host_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"No host {host_id!r}.")
        return _install_salt_on(entry, user, _session_token(request))

    return _wrap(lambda: _as_admin(request, _go))


def _install_salt_on(entry, user, token) -> dict:
    """Put Salt on ONE host. {"ok", "detail"}; never raises.

    One function so the single-host button and the fleet-wide prepare run
    exactly the same install — two copies would eventually be two behaviours,
    and the one that is used less would be the one that rots.
    """
    from client import api as client_api
    become = _stored_sudo(entry, user)
    blocker = _sudo_blocker(entry, user, become)
    if blocker:
        # Installing a package needs root. Refusing here, by name, beats
        # dispatching something sudo will bounce and calling the result
        # "the install produced no output".
        return {"ok": False, "detail": blocker}
    try:
        # Installing a package needs root and can take a while on a cold
        # metadata cache, so this gets a longer run budget than a state apply.
        r = _dispatch_one(entry, client_api.cmd_install_salt(), "command", become,
                          token, "Baseline: install Salt",
                          needs_sudo=True, want_root=True, exec_timeout=900,
                          poll_timeout=900)
    except Exception as e:                  # noqa: BLE001 - one host must not sink the batch
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    out = ((r.get("stdout") or "") + (r.get("stderr") or "")).strip()
    ok = (r.get("code") == 0)
    if not ok and r.get("error"):
        # The reason, not "no output" — the same fault this whole path had.
        out = (out + "\n" if out else "") + r["error"]
    return {"ok": ok, "detail": out[-2000:] or
            ("Salt installed." if ok else "The install produced no output.")}


def _current_trust_pem() -> str:
    """The trust anchor this Controller hands out, as PEM text.

    THE SAME BYTES /api/trust-certificate serves, fetched the same way. The
    alternative — reading a file off this container's disk — would be reading a
    different thing: the console is a BFF and the certificate lives with the
    backend, so a path here would be either wrong or a second source of truth
    for what the fleet is supposed to trust. Distributing anything but exactly
    what the Controller presents is how a fleet ends up trusting a certificate
    the Controller does not use.

    Returns "" when there is no certificate yet, rather than raising: that is a
    state the caller has to report, not an error.
    """
    tmpdir = Path(tempfile.mkdtemp(prefix="sysible-trust-push-"))
    dest = tmpdir / "trust.crt"
    try:
        api.download_trust_certificate(str(dest))
        return dest.read_text(encoding="utf-8", errors="replace").strip()
    except Exception as e:                  # noqa: BLE001
        _log.warning("trust-certificate fetch for distribution failed: %s", e)
        return ""
    finally:
        try:
            dest.unlink(missing_ok=True); tmpdir.rmdir()
        except Exception:
            pass


def _trust_fingerprint(pem: str) -> str:
    """The SHA-256 of the certificate being pushed, so the console can show the
    operator that what landed is what Settings says is current."""
    try:
        import base64 as _b64
        import hashlib as _hl
        body = "".join(l for l in (pem or "").splitlines()
                       if l and not l.startswith("-----"))
        der = _b64.b64decode(body, validate=False)
        d = _hl.sha256(der).hexdigest().upper()
        return ":".join(d[i:i + 2] for i in range(0, len(d), 2))
    except Exception:                       # noqa: BLE001 - a label, never a failure
        return ""


def _push_trust_to(entry, user, token, pem) -> dict:
    """Put the trust anchor on ONE host. {"ok", "detail"}; never raises."""
    from client import api as client_api
    become = _stored_sudo(entry, user)
    blocker = _sudo_blocker(entry, user, become)
    if blocker:
        return {"ok": False, "detail": blocker}
    try:
        cmd = client_api.cmd_install_trust_cert(pem)
    except ValueError as e:
        return {"ok": False, "detail": str(e)}
    try:
        r = _dispatch_one(entry, cmd, "command", become, token,
                          "Install trust certificate",
                          needs_sudo=True, want_root=True,
                          exec_timeout=120, poll_timeout=120)
    except Exception as e:                  # noqa: BLE001 - one host must not sink the batch
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}
    out = ((r.get("stdout") or "") + (r.get("stderr") or "")).strip()
    ok = (r.get("code") == 0)
    if not ok and r.get("error"):
        out = (out + "\n" if out else "") + r["error"]
    return {"ok": ok, "detail": out[-2000:] or
            ("Installed." if ok else "The install produced no output.")}


class TrustDistributeRequest(BaseModel):
    """Which hosts to push to. Empty means every host the Controller knows."""
    hosts: list[str] = []


@app.post("/api/trust-certificate/distribute")
def trust_certificate_distribute(body: TrustDistributeRequest, request: Request,
                                 user: str = Depends(require_superuser_session)):
    """Push this Controller's trust anchor to the fleet.

    Asked for as "There should be a 1 click option to push the trust cert to
    all the hosts. The hosts have a username and password stored for sudo."

    Settings' TLS section offered Download and nothing else, under its own red
    warning: "Enrolled agents pin the current certificate. After replacing it,
    download the Trust Certificate and redistribute it to every host, then
    restart the controller — otherwise agents will fail to connect until they
    have the new bundle." That is a product telling an operator to do by hand
    the one thing it is in the best position to do itself, at the exact moment
    the fleet has stopped talking to it.

    SUPERUSER, not operator. Replacing what a host trusts about this Controller
    is a step above running a command on it: get it wrong and the agent can no
    longer verify the Controller, which is also the channel you would use to
    put it right.

    Per-host results, always. "14 of 16" cannot say which two still trust the
    old certificate, and those two are the whole point.
    """
    pem = _current_trust_pem()
    if not pem:
        raise HTTPException(
            status_code=409,
            detail="This Controller has no certificate on disk yet, so there is "
                   "nothing to distribute.")

    def _go():
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
        want = [h for h in (body.hosts or []) if h]
        unknown = [h for h in want if h not in entries]
        targets = ([entries[h] for h in want if h in entries] if want
                   else list(entries.values()))
        if not targets:
            raise HTTPException(
                status_code=404,
                detail=("None of those hosts are enrolled." if want
                        else "The Controller has no hosts enrolled."))
        token = _session_token(request)
        import concurrent.futures as _fut
        results = {}
        with _fut.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futures = {pool.submit(_push_trust_to, e, user, token, pem): e
                       for e in targets}
            for fut in _fut.as_completed(futures):
                e = futures[fut]
                try:
                    results[e["id"]] = fut.result()
                except Exception as ex:     # noqa: BLE001
                    results[e["id"]] = {"ok": False,
                                        "detail": f"{type(ex).__name__}: {ex}"}
        rows = [{"host_id": e["id"], "host": e.get("label") or e["id"],
                 **results.get(e["id"], {"ok": False, "detail": "no result"})}
                for e in targets]
        rows += [{"host_id": h, "host": h, "ok": False,
                  "detail": "the Controller does not know this host"} for h in unknown]
        done = sum(1 for r in rows if r["ok"])
        return {"results": sorted(rows, key=lambda r: (r["ok"], r["host"])),
                "pushed": done, "failed": len(rows) - done, "total": len(rows),
                "fingerprint": _trust_fingerprint(pem)}

    return _wrap(lambda: _as_admin(request, _go))


class BaselinePrepareRequest(BaseModel):
    """Which hosts to prepare. Empty means every host the Controller knows."""
    hosts: list[str] = []


@app.post("/api/baseline/prepare")
def baseline_prepare(body: BaselinePrepareRequest, request: Request,
                     user: str = Depends(require_operator)):
    """Prepare hosts for Baseline: put Salt on each one.

    Asked for as "Why are these hosts not prepared for baseline" and "There
    should be an Enrollment button in baseline to get the hosts prepared", after
    a state read "9 could not run" on nine hosts for one reason: Salt was on
    none of them. Baseline evaluates every declared state with `salt-call
    --local` ON THE HOST, so Salt is a hard prerequisite of every host it
    manages — and the only cure in the product was a per-host button that
    appeared AFTER a run had already failed on that host. Nine failures and nine
    clicks to fix what is one decision.

    BASELINE NAMES HOSTS, NOT A COMMAND, exactly as the single-host route does:
    the command is built here from this Controller's own package-manager
    cascade. Accepting a shell string from another service would make that
    service a second root on every host in the fleet.

    Per-host results, always — a count of successes cannot say WHICH host still
    has no Salt, and that is the only thing worth knowing afterwards.
    """
    def _go():
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
        want = [h for h in (body.hosts or []) if h]
        unknown = [h for h in want if h not in entries]
        targets = ([entries[h] for h in want if h in entries] if want
                   else list(entries.values()))
        if not targets:
            raise HTTPException(
                status_code=404,
                detail=("None of those hosts are enrolled." if want
                        else "The Controller has no hosts enrolled."))
        token = _session_token(request)
        # In parallel, bounded: a cold package cache is minutes per host, and
        # nine of those in series is a browser request nobody will wait out.
        import concurrent.futures as _fut
        results = {}
        with _fut.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futures = {pool.submit(_install_salt_on, e, user, token): e for e in targets}
            for fut in _fut.as_completed(futures):
                e = futures[fut]
                try:
                    results[e["id"]] = fut.result()
                except Exception as ex:     # noqa: BLE001
                    results[e["id"]] = {"ok": False,
                                        "detail": f"{type(ex).__name__}: {ex}"}
        rows = [{"host_id": e["id"], "host": e.get("label") or e["id"],
                 **results.get(e["id"], {"ok": False, "detail": "no result"})}
                for e in targets]
        rows += [{"host_id": h, "host": h, "ok": False,
                  "detail": "the Controller does not know this host"} for h in unknown]
        done = sum(1 for r in rows if r["ok"])
        return {"results": sorted(rows, key=lambda r: (r["ok"], r["host"])),
                "prepared": done, "failed": len(rows) - done, "total": len(rows)}

    return _wrap(lambda: _as_admin(request, _go))


def _stored_sudo(entry, actor):
    """The acting operator's stored sudo password for this host, or None.

    NOT Baseline's, although Baseline is where the bug that produced it was
    found. Anything in this file that has to become root on a managed host
    resolves its password here — applying a state, installing Salt, and now
    pushing the trust certificate.

    Every dispatch in this file resolves one from the store — and Baseline's four
    did not. They asked for needs_sudo=True and want_root=True while passing
    become_password=None, so on any host marked "requires a sudo password"
    run_on_entry refused BEFORE anything ran. That is what "9 done · 1s" with
    every state reading "could not run" was: not a salt problem, not a host
    problem, a dispatch refused at this end for want of a password nobody had
    asked the store for.

    Never raises: a store that cannot be read must cost the password, not the run
    — the agent will then fail on the host with sudo's own message, which is a
    true account of what happened.
    """
    try:
        return sudo_store.resolve(actor or "", entry.get("label", "") or "")
    except Exception:                       # noqa: BLE001 - see above
        return None


def _sudo_blocker(entry, actor, become):
    """Why this host cannot be applied to at all, or "".

    Said HERE, in words that fit the console the operator is actually looking at:
    run_on_entry's own refusal is written for somebody already in the Controller,
    and this run was started from Baseline.

    THE LOCATION IS PART OF THE MESSAGE AND IT HAS TO BE RIGHT. The control is
    at the FOOT OF THE LEFT SIDEBAR, under the signed-in user — not in a header
    and not under Administration. Both of this repo's messages said "header",
    which sends somebody to look at the one place it is not.
    """
    if become or not entry.get("requires_sudo_password"):
        return ""
    return (f"{entry.get('label') or 'this host'} is set to require a sudo "
            f"password, and none is stored for "
            f"{actor or 'the account that started this'} on the Sysible "
            f"Controller. Open the Controller and use the \u201cSudo Password\u201d "
            f"button at the foot of the left sidebar, under your name, then apply "
            f"again.")


def _run_baseline_cycle(host_id: str, preview: bool, actor: str, request: Request):
    from backend import baseline

    entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    entry = entries.get(host_id)
    # An env: target is a whole environment, not a host.
    targets = ([e for e in entries.values()
                if (e.get("environment") or "") == host_id.split(":", 1)[1]]
               if host_id.startswith("env:") else ([entry] if entry else []))
    if not targets:
        raise HTTPException(status_code=404, detail=f"No host or environment {host_id!r}.")

    token = _session_token(request)
    applied, failed, skipped = 0, 0, 0
    notes = []
    for e in targets:
        become = _stored_sudo(e, actor)
        try:
            todo = baseline.desired(e["id"], environment=e.get("environment") or "",
                                    preview=preview)
        except baseline.BaselineUnavailable as exc:
            raise HTTPException(status_code=exc.status, detail=exc.reason)
        blocker = _sudo_blocker(e, actor, become)
        if todo and blocker:
            # Report it against EVERY declared state rather than failing the run
            # with one line at the top: Baseline shows a verdict per state, and a
            # host whose states say nothing reads as a host nobody declared
            # anything for — which is the opposite of what is wrong here.
            for item in todo:
                try:
                    baseline.report(item["run_id"], f"[controller] {blocker}",
                                    preview=preview)
                except baseline.BaselineUnavailable:
                    pass
                failed += 1
            notes.append(blocker)
            continue
        if not todo:
            # NOT compliant — nothing was ever declared for it. Saying "ok" here
            # would report an unmanaged fleet as a successful run.
            skipped += 1
            continue
        for item in todo:
            desc = (f"Baseline {'preview' if preview else 'apply'}: "
                    f"{item['state']} v{item['version']}")
            r = _dispatch_one(e, item["command"], "command", become, token, desc,
                              needs_sudo=True, want_root=True)
            out = (r.get("stdout") or "") + (r.get("stderr") or "")
            # THE REASON WE NEVER RAN IT IS NOT "no output".
            #
            # _dispatch_one has three paths that hand back empty streams with
            # the real cause in `error`: the dispatch raised, the agent channel
            # refused, or the agent never answered ("timed out waiting for
            # agent"). Only stdout and stderr were read here, so that cause was
            # dropped on the floor and Baseline was posted an empty string --
            # which it then described, accurately and uselessly, as "salt-call
            # produced no output". Reported as nine hosts "done" in one second
            # and nine states "could not run".
            #
            # A command that never started has not produced no output. It has a
            # reason, and this is the only place that still has it.
            if not out.strip() and r.get("error"):
                out = f"[controller] {r['error']}"
            try:
                res = baseline.report(item["run_id"], out, preview=preview)
            except baseline.BaselineUnavailable as exc:
                failed += 1
                notes.append(f"{e['label']}: {exc.reason}")
                continue
            if res.get("ok"):
                applied += 1
            else:
                failed += 1
                if res.get("error"):
                    notes.append(f"{e['label']}: {res['error']}")
            unknown = baseline.unknown_actions(res.get("actions") or [])
            if unknown:
                # Loudly, rather than dropped: a rule the operator believes is
                # protecting them, doing nothing, is worse than no rule.
                notes.append(f"{e['label']}: this controller cannot carry out "
                             f"{', '.join(unknown)} — update it.")
            notes.extend(_carry_out_baseline_actions(
                e, res.get("actions") or [], token, actor, item=item,
                preview=preview))

    verb = "Previewed" if preview else "Applied"
    bits = [f"{verb} on {applied} host(s)"]
    if failed:
        bits.append(f"{failed} failed")
    if skipped:
        bits.append(f"{skipped} had nothing declared")
    detail = "; ".join(bits) + ("." if not notes else ". " + " ".join(notes[:3]))
    return {"host": host_id, "preview": preview, "applied": applied,
            "failed": failed, "skipped": skipped, "detail": detail}


def _carry_out_baseline_actions(entry, actions, token, actor, item=None,
                                preview=False):
    """Do what the rules asked, and return any notes for the operator.

    Deliberately NARROW — see backend/baseline.py. `command` is a shell string
    an operator typed into a rule and it runs as root, so it goes through the
    same attributed, logged dispatch as any other operator-initiated command
    rather than a quiet side channel.

    Every member of baseline.KNOWN_ACTIONS must have a branch below. An action
    that is "known" and silently falls off the end is the exact failure
    unknown_actions() exists to prevent, except invisible: the warning does not
    fire, because the action IS known. A guard test asserts the two agree.
    """
    from backend import baseline, flashback
    notes, reapplied = [], False
    for a in actions:
        kind = (a.get("action") or "").strip().lower()
        if kind not in baseline.KNOWN_ACTIONS:
            continue
        if kind == "command" and a.get("argument"):
            # become from the store, same as the apply itself: a rule that fires
            # on a password-sudo host was being refused before it ran, and a rule
            # the operator believes is protecting them, doing nothing, is the one
            # failure this function already exists to make loud.
            _dispatch_one(entry, a["argument"], "command",
                          _stored_sudo(entry, actor), token,
                          f"Baseline rule '{a.get('rule')}': {a['argument']}"[:200],
                          needs_sudo=True, want_root=True)
        elif kind == "capture" and flashback.configured():
            # The seam with Flashback: Baseline has just put the host into a
            # declared state, so record what it actually looks like now.
            try:
                api.request_config_capture(entry["id"])
            except Exception:
                pass
        elif kind == "notify":
            # api.log_action, not a direct DB write: this BFF talks to the
            # controller over its API like everything else here, and the entry
            # is attributed to the admin whose token is already in scope.
            try:
                api.log_action(entry.get("label") or entry["id"],
                               f"Baseline rule '{a.get('rule')}': "
                               f"{a.get('why', '')}"[:400])
            except Exception:
                pass
        elif kind == "reapply":
            # Run the state once more. ONCE per host per cycle however many
            # rules ask for it, and its own actions are deliberately NOT carried
            # out — two rules that each reapply on change would otherwise take
            # turns forever on a state that never converges.
            if preview or item is None or reapplied:
                continue
            reapplied = True
            label = entry.get("label") or entry["id"]
            # A FRESH run_id from Baseline rather than reusing the one that just
            # reported: this Controller holds no salt parser, and a second
            # attempt belongs in Recent runs as its own run — which is where an
            # operator looks to find out whether it helped.
            try:
                again = [t for t in baseline.desired(
                    entry["id"], environment=entry.get("environment") or "",
                    preview=False) if t.get("state") == item["state"]]
            except baseline.BaselineUnavailable as exc:
                notes.append(f"{label}: could not reapply {item['state']} — {exc.reason}")
                continue
            if not again:
                notes.append(f"{label}: {item['state']} was unassigned between the "
                             f"run and its reapply — nothing was run.")
                continue
            t2 = again[0]
            r2 = _dispatch_one(entry, t2["command"], "command",
                               _stored_sudo(entry, actor), token,
                               f"Baseline rule '{a.get('rule')}': reapply "
                               f"{item['state']} v{t2['version']}"[:200],
                               needs_sudo=True, want_root=True)
            try:
                res2 = baseline.report(
                    t2["run_id"], (r2.get("stdout") or "") + (r2.get("stderr") or ""),
                    preview=False)
            except baseline.BaselineUnavailable as exc:
                notes.append(f"{label}: reapplied {item['state']} but could not "
                             f"record it — {exc.reason}")
                continue
            if res2.get("ok"):
                notes.append(f"{label}: reapplied {item['state']} — clean.")
            else:
                # A state that needs applying twice and still is not clean has
                # an ordering problem, and saying so is the whole point.
                notes.append(f"{label}: reapplied {item['state']} and it is "
                             f"STILL not clean"
                             + (f" ({res2['error']})" if res2.get("error") else "")
                             + ".")
            # res2's own actions are deliberately NOT carried out: two rules that
            # each reapply on change would take turns forever on a state that
            # never converges.
    return notes


@app.get("/api/environment-sudo-defaults")
def env_sudo_defaults(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_environment_sudo_defaults())


class EnvSudoDefaultRequest(BaseModel):
    name: str
    required: bool


@app.post("/api/environment-sudo-default")
def set_env_sudo_default(body: EnvSudoDefaultRequest, request: Request,
                         user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_environment_sudo_default(body.name, body.required)))


# ----------------------------------------------------------------------
# Superuser-token helper: set the admin token (captured at login) on the
# shared client.api for the duration of one controller call. The token is
# applied thread-locally (see _with_token), so concurrent requests don't
# clobber each other.
# ----------------------------------------------------------------------
def _as_admin(request: Request, fn):
    return _with_token(_session_token(request), fn)


def _wrap(fn):
    """Run a controller call and surface the outcome with the RIGHT status code.

    The client raises requests.HTTPError with the response attached, so when the
    controller itself answered (403 not-a-superuser, 400 bad input, 404 not
    found, ...) propagate THAT status/detail. Only a genuine transport failure —
    unreachable/timeout, which has no response — becomes a 502. Previously every
    controller error collapsed to 502, so a permission denial read to the
    operator as 'controller unreachable / Bad Gateway'."""
    try:
        return fn()
    except HTTPException:
        raise
    except Exception as e:
        resp = getattr(e, "response", None)
        code = getattr(resp, "status_code", None)
        if isinstance(code, int) and 400 <= code < 600:
            detail = None
            try:
                detail = resp.json().get("detail")
            except Exception:
                pass
            raise HTTPException(status_code=code, detail=detail or str(e))
        # Genuine transport failure (no controller response): redact str(e), which
        # carries the controller's internal address/port/TLS internals — log it
        # server-side and return the constant "Controller unreachable." The
        # controller-HTTP passthrough above is a real answer, not a transport leak.
        raise _bad_gateway(e)


# ----------------------------------------------------------------------
# Live Activity & Logs
# ----------------------------------------------------------------------
@app.get("/api/activity")
def activity(limit: int = 200, since_id: int = 0, source: str = "", before_id: int = 0,
             request: Request = None, user: str = Depends(require_login)):
    """The activity feed. `source` ('user' | 'api' | 'automation' | 'schedule',
    or several comma-separated) is forwarded to the controller, which applies it
    in SQL BEFORE the limit — the console used to fetch the newest 200 rows of
    everything and narrow them in the browser, which on any real fleet meant the
    sweeps filled the window and the feed looked like it only held today."""
    # /activity-log is superuser-gated on the controller — pass the admin token.
    return _wrap(lambda: _as_admin(request, lambda: {"activity": api.get_activity_log(
        limit=limit, since_id=since_id, source=source, before_id=before_id)}))


# ----------------------------------------------------------------------
# Reports — daily / monthly / yearly
# ----------------------------------------------------------------------
# Asked for as "there should be some kind of exportable daily monthly and yearly
# report on all hosts, patching, scheduled events etc".
#
# Read-only and auditor-visible, like the activity feed it is mostly built from.
# It never KICKS a sweep: a report is a read, and a monthly report that fanned
# out a patch scan to the whole fleet would be a very expensive way to look at
# last month. It reports the last sweep it has, with the sweep's age attached.
from webgui import reports as _reports  # noqa: E402


def _report_payload(request, user, period, date, tz, source):
    from fastapi import HTTPException as _HTTPException
    try:
        start, end, label = _reports.period_bounds(period, date, tz)
    except ValueError as e:
        raise _HTTPException(status_code=400, detail=str(e))

    # The fleet inventory, exactly as every other screen sees it.
    try:
        fleet = hosts(user=user).get("hosts") or []
    except Exception:                      # noqa: BLE001 - a report must still render
        fleet = []

    # The last patch sweep, from the cache. Never a fresh fan-out.
    with _UPDATES_LOCK:
        pending = list(_UPDATES_CACHE.get("hosts") or [])
        pending_ts = _UPDATES_CACHE.get("ts") or 0

    try:
        jobs = schedules.list_jobs()
    except Exception:                      # noqa: BLE001
        jobs = []

    rows = _as_admin(request, lambda: api.get_activity_between(start, end, source=source))

    version = ""
    try:
        version = (api.get_version() or {}).get("version") or ""
    except Exception:                      # noqa: BLE001 - cosmetic
        version = ""

    return _reports.build(period, start, end, label, hosts=fleet, updates=pending,
                          schedules=jobs, activity=rows, tz=tz,
                          updates_ts=pending_ts or None,
                          updates_cached=bool(pending_ts),
                          generated_by=user or "", controller_version=version)


@app.get("/api/reports")
def report(period: str = "day", date: str = "", tz: str = "", source: str = "",
           request: Request = None, user: str = Depends(require_login)):
    """One reporting period's report as JSON. `period` is day | month | year,
    `date` anchors it (YYYY-MM-DD / YYYY-MM / YYYY; omitted means the period
    containing now), and `tz` is the IANA zone the period's boundaries are
    measured in — 'today' is not the same day for the operator and for a
    container running UTC."""
    return _wrap(lambda: _report_payload(request, user, period, date, tz, source))


@app.get("/api/reports.csv")
def report_csv(period: str = "day", date: str = "", tz: str = "", source: str = "",
               request: Request = None, user: str = Depends(require_login)):
    """The same report as one CSV, every section under its own banner row."""
    data = _report_payload(request, user, period, date, tz, source)
    body = _reports.to_csv(data)
    name = _reports.filename(data, "csv")
    return Response(content=body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/activity/summary")
def activity_summary(request: Request = None, user: str = Depends(require_login)):
    """Per-source counts for the whole retained log, so the console's filter
    chips count the table rather than the page the browser happens to hold."""
    return _wrap(lambda: _as_admin(request, api.get_activity_summary))


@app.get("/api/log-forwarding")
def log_forwarding(request: Request = None,
                   user: str = Depends(require_superuser_session)):
    """Syslog offload settings and state. Superuser-only on BOTH sides: the
    controller route carries require_superuser, and this session gate stops a
    sysadmin driving it through the console's own API."""
    return _wrap(lambda: _as_admin(request, api.get_log_forwarding))


@app.post("/api/log-forwarding")
def set_log_forwarding(body: dict, request: Request = None,
                       user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_log_forwarding(body)))


@app.post("/api/log-forwarding/test")
def test_log_forwarding(body: dict, request: Request = None,
                        user: str = Depends(require_superuser_session)):
    """Send one test message to the collector in `body`, saving nothing."""
    return _wrap(lambda: _as_admin(request, lambda: api.test_log_forwarding(body)))


class LogServerPrepareRequest(BaseModel):
    """Which host to turn into a collector, and what it should listen for."""
    host: str
    protocol: str = "udp"
    port: int = 514


@app.post("/api/log-forwarding/prepare-server")
def prepare_log_server(body: LogServerPrepareRequest, request: Request,
                       user: str = Depends(require_superuser_session)):
    """Make one of the fleet's own hosts into the syslog server.

    Asked for as "Make something where I can 'prepare' a logging server".

    The offload above could already SEND -- a cursor-keeping forwarder, a Host
    field, a Test button -- and the product contained nothing that could MAKE
    the thing it sends to. So the feature as shipped assumed a SIEM somebody
    else had already built, in a console whose entire job is preparing Linux
    hosts. This is the same one-click shape as Baseline's prepare and the
    trust-certificate push: pick a host the Controller already has a sudo
    password for, and let it do the work.

    SUPERUSER, like the rest of this panel. Deciding where the audit trail is
    kept is the same decision as deciding whether it is forwarded at all, and
    this one also opens a listening port on a host.

    IT REPORTS THE HOST'S OWN WORDS. The script checks its configuration before
    restarting anything, puts the old one back if rsyslog rejects the new one,
    and ends by looking for a listening socket -- so "prepared" here means the
    host said it was, not that a command was dispatched.
    """
    from client import api as client_api
    try:
        cmd = client_api.cmd_prepare_log_server(body.protocol, body.port)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    def _go():
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
        entry = entries.get((body.host or "").strip())
        if not entry:
            raise HTTPException(
                status_code=404,
                detail="The Controller does not know a host called "
                       f"{body.host!r}.")
        become = _stored_sudo(entry, user)
        blocker = _sudo_blocker(entry, user, become)
        if blocker:
            # Installing a package and writing to /etc needs root. Said here,
            # by name, rather than dispatched for sudo to bounce.
            return {"ok": False, "detail": blocker, "host": entry.get("label")
                    or entry["id"], "host_id": entry["id"],
                    "address": entry.get("address") or "",
                    "protocol": body.protocol, "port": body.port}
        try:
            # The same budget Baseline's install gets, for the same reason: a
            # package manager on a cold metadata cache is not quick.
            r = _dispatch_one(entry, cmd, "command", become, _session_token(request),
                              "Prepare syslog server",
                              needs_sudo=True, want_root=True,
                              exec_timeout=900, poll_timeout=900)
        except Exception as e:              # noqa: BLE001
            return {"ok": False, "detail": f"{type(e).__name__}: {e}",
                    "host": entry.get("label") or entry["id"],
                    "host_id": entry["id"], "address": entry.get("address") or "",
                    "protocol": body.protocol, "port": body.port}
        out = ((r.get("stdout") or "") + (r.get("stderr") or "")).strip()
        ok = (r.get("code") == 0)
        if not ok and r.get("error"):
            out = (out + "\n" if out else "") + r["error"]
        return {"ok": ok,
                "detail": out[-4000:] or
                ("Prepared." if ok else "The prepare produced no output."),
                "host": entry.get("label") or entry["id"],
                "host_id": entry["id"],
                # What to put in the Host field above. The operator still
                # presses Save: filling the field is help, and writing the
                # setting behind their back is not.
                "address": entry.get("address") or "",
                "protocol": body.protocol, "port": body.port}

    return _wrap(lambda: _as_admin(request, _go))


@app.get("/api/controller-log")
def controller_log(lines: int = 400, request: Request = None, user: str = Depends(require_login)):
    return _wrap(lambda: _as_admin(request, lambda: api.get_controller_log(lines=lines)))


@app.get("/api/health-warnings")
def health_warnings_route(request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.health_warnings()))


# ----------------------------------------------------------------------
# Settings — administrators, password policy, controller config, license, audit
# ----------------------------------------------------------------------
@app.get("/api/admins")
def list_admins(request: Request, user: str = Depends(require_login)):
    # Superuser-gated on the controller — pass the admin token so a sysadmin
    # can't read the administrator roster.
    return _wrap(lambda: _as_admin(request, lambda: {"administrators": api.list_administrators()}))


# ---- service accounts: named, revocable API identities ---------------------
# Superuser-gated on the controller, so these pass the admin token through the
# same _as_admin path the administrator roster uses. Minting an API credential is
# granting access; a sysadmin must not be able to do it or to read the list.
@app.get("/api/service-accounts")
def list_service_accounts(request: Request, user: str = Depends(require_login)):
    return _wrap(lambda: _as_admin(request, lambda: {"accounts": api.list_service_accounts()}))


class ServiceAccountCreate(BaseModel):
    name: str
    description: str = ""


@app.post("/api/service-accounts")
def create_service_account(body: ServiceAccountCreate, request: Request,
                           user: str = Depends(require_login_changed)):
    """The response carries the one-time key. It is NOT logged here and not
    stored: the console shows it once and the operator copies it or loses it."""
    return _wrap(lambda: _as_admin(request, lambda: api.create_service_account(
        body.name, body.description)))


class ServiceAccountDisabled(BaseModel):
    disabled: bool


@app.post("/api/service-accounts/{sid}/disabled")
def set_service_account_disabled(sid: int, body: ServiceAccountDisabled, request: Request,
                                 user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_service_account_disabled(
        sid, body.disabled)))


@app.delete("/api/service-accounts/{sid}")
def delete_service_account(sid: int, request: Request,
                           user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.delete_service_account(sid)))


class AdminCreate(BaseModel):
    username: str
    password: str
    role: str = "sysadmin"


@app.post("/api/admins")
def add_admin(body: AdminCreate, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.add_administrator(
        body.username, body.password, actor=user, role=body.role)))


@app.delete("/api/admins/{username}")
def del_admin(username: str, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.remove_administrator(username, actor=user)))


class AdminPasswordReset(BaseModel):
    new_password: str


@app.post("/api/admins/{username}/password")
def reset_admin_password(username: str, body: AdminPasswordReset, request: Request,
                         user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.reset_administrator_password(
        username, body.new_password, actor=user)))


class AdminSudoConnect(BaseModel):
    allowed: bool


@app.post("/api/admins/{username}/sudo-connect")
def set_admin_sudo_connect(username: str, body: AdminSudoConnect, request: Request,
                           user: str = Depends(require_login_changed)):
    # Superuser-gated on the controller (via the admin token in _as_admin):
    # grant/revoke the account's Sysible Connect "Send sudo password" button.
    return _wrap(lambda: _as_admin(request, lambda: api.set_administrator_sudo_connect(
        username, body.allowed, actor=user)))


class AdminRole(BaseModel):
    role: str


@app.post("/api/admins/{username}/role")
def set_admin_role(username: str, body: AdminRole, request: Request,
                   user: str = Depends(require_login_changed)):
    # Superuser-gated on the controller (via the admin token in _as_admin):
    # promote/demote the account's role. The controller refuses to demote the
    # last superuser and enforces seat caps.
    return _wrap(lambda: _as_admin(request, lambda: api.set_administrator_role(
        username, body.role, actor=user)))


@app.get("/api/password-policy")
def get_policy(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_admin_password_policy())


@app.post("/api/password-policy")
def set_policy(body: dict, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_admin_password_policy(body)))


@app.get("/api/controller-config")
def get_cfg(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_controller_config())


class ControllerCfg(BaseModel):
    hostname: str = ""
    ip: str = ""
    address_mode: str = "hostname"
    port: int = 9000


@app.post("/api/controller-config")
def set_cfg(body: ControllerCfg, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_controller_config(
        body.hostname, body.ip, body.address_mode, body.port)))


@app.post("/api/controller-restart")
def controller_restart(request: Request, user: str = Depends(require_superuser_session)):
    """Restart the controller backend service (no update). Superuser-only. Only
    the backend bounces — this web console stays up, so the session survives and
    API calls just blip for a few seconds until the backend is back."""
    return _wrap(lambda: _as_admin(request, lambda: api.controller_restart()))


class DecommissionBody(BaseModel):
    confirm: str = ""


@app.post("/api/controller/decommission")
def controller_decommission_route(body: DecommissionBody, request: Request,
                                  user: str = Depends(require_superuser_session)):
    """Neutralize this controller and return the teardown command. Superuser-session
    gated; requires the confirmation phrase."""
    return _wrap(lambda: _as_admin(request, lambda: api.decommission_controller(body.confirm)))


@app.post("/api/controller-update")
def controller_update(request: Request, user: str = Depends(require_superuser_session)):
    """Trigger an in-place controller self-update (git pull + redeploy + restart).
    Superuser-only — the controller launches it as a detached transient unit and
    returns immediately, then the backend and this web console both restart."""
    return _wrap(lambda: _as_admin(request, lambda: api.controller_update()))


@app.post("/api/webgui-rebuild")
def webgui_rebuild(request: Request, user: str = Depends(require_superuser_session)):
    """Rebuild the web console front end (npm build) from the browser. Superuser-only.
    Synchronous — returns each build step's output."""
    return _wrap(lambda: _as_admin(request, lambda: api.rebuild_webgui()))


@app.get("/api/controller-update-status")
def controller_update_status(request: Request, user: str = Depends(require_superuser_session)):
    """Outcome of the most recent controller self-update, so the UI can report
    the truth (updated to X / failed: reason) rather than guessing from the
    restart. Superuser-only."""
    return _wrap(lambda: _as_admin(request, lambda: api.controller_update_status()))


@app.get("/api/controller-update-log")
def controller_update_log(lines: int = 400, request: Request = None,
                          user: str = Depends(require_superuser_session)):
    """Live output of the controller self-update (git pull → rebuild → restart),
    so the UI can show the commands running. Superuser-only."""
    return _wrap(lambda: _as_admin(request, lambda: api.controller_update_log(lines)))


@app.post("/api/update-agents")
def update_agents(request: Request, user: str = Depends(require_superuser_session)):
    """Push the controller's current agent to every managed host over the
    existing task channel. Superuser-only. Agents apply it on their next
    check-in and restart with the new code."""
    return _wrap(lambda: _as_admin(request, lambda: api.update_agents()))


@app.get("/api/update-status")
def update_status(request: Request, user: str = Depends(require_superuser_session)):
    """Is a software update available for the controller (git-behind) or agents
    (build-hash mismatch)? Superuser-only; does a live git fetch, so on demand."""
    return _wrap(lambda: _as_admin(request, lambda: api.get_update_status()))


@app.get("/api/audit-log")
def audit_log(limit: int = 200, request: Request = None, user: str = Depends(require_login)):
    # Superuser-gated on the controller — login attempts + admin changes.
    return _wrap(lambda: _as_admin(request, lambda: {"audit": api.get_admin_audit_log(limit=limit)}))


@app.get("/api/license")
def license_config(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_license_config())


class ChangeCreds(BaseModel):
    current_password: str
    new_username: str = ""
    new_password: str = ""


@app.post("/api/admin/change-credentials")
def change_credentials(body: ChangeCreds, request: Request, user: str = Depends(require_login)):
    new_user = (body.new_username or "").strip() or user
    result = _wrap(lambda: _as_admin(request, lambda: api.change_admin_credentials(
        user, body.current_password, new_user, body.new_password)))
    # Release the forced-change gate ONLY when a new password was actually set —
    # the controller clears the DB flag only inside `if body.new_password`, so a
    # username-only rename must NOT lift the session gate (that would leave the
    # temporary password in place with the gate released: DB=1, session=0).
    if body.new_password:
        request.session["must_change_password"] = False
    if new_user != user:
        request.session["user"] = new_user
    return result


@app.get("/api/local-ips")
def local_ips(user: str = Depends(require_login)):
    return _wrap(lambda: {"ips": api.get_local_ips()})


@app.get("/api/tls-info")
def tls_info(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_tls_info())


@app.get("/api/trust-certificate")
def trust_certificate(user: str = Depends(require_login)):
    tmpdir = Path(tempfile.mkdtemp(prefix="sysible-trust-"))
    dest = tmpdir / "sysible-trust.crt"
    try:
        api.download_trust_certificate(str(dest))
    except Exception as e:
        # Redact the exception (internal address / TLS internals) — log server-side,
        # return only the constant message.
        _log.warning("trust-certificate fetch failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not fetch trust cert.")

    def _cleanup():
        try:
            dest.unlink(missing_ok=True); tmpdir.rmdir()
        except Exception:
            pass
    return FileResponse(str(dest), filename="sysible-trust.crt",
                        media_type="application/x-x509-ca-cert", background=BackgroundTask(_cleanup))


@app.post("/api/tls-certificate")
async def install_certificate(request: Request, cert: UploadFile = File(...),
                              key: UploadFile = File(...), chain: UploadFile = File(None),
                              user: str = Depends(require_superuser_session)):
    tmp = Path(tempfile.mkdtemp(prefix="sysible-cert-"))
    paths = {}
    try:
        for name, up in (("cert", cert), ("key", key), ("chain", chain)):
            if up is not None:
                p = tmp / _safe_upload_name(up.filename, f"{name}.pem")
                p.write_bytes(await up.read())
                paths[name] = str(p)
        return _wrap(lambda: _as_admin(request, lambda: api.install_tls_certificate(
            paths["cert"], paths["key"], paths.get("chain"))))
    finally:
        for p in tmp.glob("*"):
            try: p.unlink()
            except Exception: pass
        try: tmp.rmdir()
        except Exception: pass


@app.get("/api/version")
def controller_version(request: Request, user: str = Depends(require_login)):
    """Which directory + commit the live controller runs, for the deployment guard
    shown in Controller Configuration."""
    return _wrap(lambda: _as_admin(request, lambda: api.get_version()))


@app.post("/api/tls-regenerate-self-signed")
def regenerate_self_signed(request: Request, user: str = Depends(require_superuser_session)):
    """Regenerate the self-signed cert for the current controller address and
    restart the backend to serve it. Superuser-only."""
    return _wrap(lambda: _as_admin(request, lambda: api.regenerate_self_signed_cert()))


class RepairTrustBody(BaseModel):
    username: str = "root"
    password: str
    hosts: list = []
    relay: str = None
    restart_agent: bool = True


@app.post("/api/repair-agent-trust")
def repair_agent_trust(body: RepairTrustBody, request: Request,
                       user: str = Depends(require_superuser_session)):
    """Re-trust every enrolled agent from one set of SSH credentials.

    Superuser-only, and the credentials are passed straight through -- nothing
    here stores them. The controller refuses the whole operation when
    cert_health reports anything that stops a TLS handshake, which is the one
    case where pushing an anchor to the entire fleet changes nothing."""
    return _wrap(lambda: _as_admin(request, lambda: api.repair_agent_trust(
        body.username, body.password, body.hosts, body.relay, body.restart_agent)))


class MigrateAgentsBody(BaseModel):
    new_url: str = ""
    host_ids: list[str] = []


@app.post("/api/migrate-agents")
def migrate_agents_route(body: MigrateAgentsBody, request: Request,
                         user: str = Depends(require_superuser_session)):
    """Re-point selected agents at a NEW controller address (same-identity,
    shared-database migration). Superuser-session gated like the other admin POSTs;
    the acting admin's token is forwarded so the controller audits it."""
    return _wrap(lambda: _as_admin(request, lambda: api.migrate_agents(body.new_url, body.host_ids)))


@app.get("/api/environmental-policy")
def get_env_policy(user: str = Depends(require_login)):
    return _wrap(lambda: api.get_environmental_policy())


@app.post("/api/environmental-policy")
def set_env_policy(body: dict, request: Request, user: str = Depends(require_login_changed)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_environmental_policy(body)))


# ----------------------------------------------------------------------
# User & Group Administration — live per-host user/group/session data
# ----------------------------------------------------------------------
class UserSyncRequest(BaseModel):
    host_id: str


@app.post("/api/users/sync")
def users_sync(body: UserSyncRequest, user: str = Depends(require_operator)):
    """Pull the live user/group/session inventory from one host (mirrors the
    desktop 'Sync Checked Hosts'). SSH hosts answer synchronously; agent hosts
    are polled here to a timeout so the browser gets one response."""
    try:
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    entry = entries.get(body.host_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="host not found")

    res = dispatch.sync_entry_users(entry)
    if res.get("error"):
        raise HTTPException(status_code=502, detail=res["error"])
    if res.get("sync"):
        return {"host": entry["label"], "data": res.get("data") or {}}

    import time as _t
    task_id = res.get("task_id")
    deadline = _t.time() + float(os.getenv("SYSIBLE_WEBGUI_TASK_TIMEOUT", "60"))
    while _t.time() < deadline:
        polled = dispatch.poll_entry_sync_result(entry, task_id)
        if polled is not None:
            if polled.get("error"):
                raise HTTPException(status_code=502, detail=polled["error"])
            return {"host": entry["label"], "data": polled.get("data") or {}}
        _t.sleep(1.0)
    raise HTTPException(status_code=504, detail="timed out waiting for the agent to report users")


# ----------------------------------------------------------------------
# Service Management — live installed/running services on one host
# ----------------------------------------------------------------------
# What the host says when it could not look. Kept beside the parser rather than
# in it, because client/_api_process_service.py is the other end of the same
# contract and the two have to be read together.
_SVC_CANNOT_ASK = ("systemctl not available", "systemctl could not list units")


def _service_names(stdout):
    """(names, problem) from a service listing.

    `problem` is the host's own sentence about why it could not look, and it is
    never both. A caller that cannot tell the two apart shows an empty picker
    for a host it never managed to ask.
    """
    names, seen, problem = [], set(), None
    for ln in (stdout or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        low = ln.lower()
        if any(low.startswith(p) for p in _SVC_CANNOT_ASK):
            problem = problem or ln
            continue
        name = ln.split()[0]
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names, problem


class ServicesListRequest(BaseModel):
    host_id: str
    running: bool = False


@app.post("/api/services/list")
def services_list(body: ServicesListRequest, request: Request, user: str = Depends(require_operator)):
    try:
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    entry = entries.get(body.host_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="host not found")
    spec = actions.get("svc_list_running" if body.running else "svc_list")
    cmd = spec.build({})
    # Listing services doesn't need elevation — don't block sudo-required hosts.
    r = _dispatch_one(entry, cmd, "command", None, _session_token(request), needs_sudo=False)
    if r.get("error") and not r.get("stdout"):
        raise HTTPException(status_code=502, detail=r["error"])
    names, problem = _service_names(r.get("stdout"))
    if problem:
        # NOT AN EMPTY LIST. This used to drop the explanation line and return
        # [], so a host that could not be asked looked exactly like a host that
        # runs nothing -- and both callers render `d.services || []` straight
        # into the picker. They both show a thrown message, so throw it.
        raise HTTPException(status_code=502, detail=f"{entry['label']}: {problem}")
    return {"host": entry["label"], "services": names}


# ----------------------------------------------------------------------
# Host Software — live installed-packages list + upload-and-install
# ----------------------------------------------------------------------
class PkgListRequest(BaseModel):
    host_id: str


@app.post("/api/packages/list")
def packages_list(body: PkgListRequest, request: Request, user: str = Depends(require_operator)):
    try:
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    entry = entries.get(body.host_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="host not found")
    from client import _api_automation
    cmd = _api_automation.cmd_list_installed_packages()
    # Listing packages doesn't need elevation — don't block sudo-required hosts.
    r = _dispatch_one(entry, cmd, "command", None, _session_token(request), needs_sudo=False)
    if r.get("error") and not r.get("stdout"):
        raise HTTPException(status_code=502, detail=r["error"])
    pkgs, seen = [], set()
    for ln in (r.get("stdout") or "").splitlines():
        ln = ln.strip()
        if not ln or "Neither dpkg" in ln:
            continue
        if ln not in seen:
            seen.add(ln); pkgs.append(ln)
    return {"host": entry["label"], "packages": pkgs}


@app.post("/api/packages/install-local")
async def packages_install_local(request: Request, file: UploadFile = File(...),
                                 targets: str = Form(""), user: str = Depends(require_operator)):
    import json as _json
    try:
        tids = _json.loads(targets) if targets else []
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Malformed target list.")
    if not isinstance(tids, list) or not tids:
        raise HTTPException(status_code=400, detail="No target hosts selected.")
    # Bound the upload the same way files_upload does: fail fast on an oversized
    # Content-Length, then cap the actual read so an authenticated operator can't OOM
    # the single-process console by POSTing an arbitrarily large package file.
    try:
        clen = int(request.headers.get("content-length") or 0)
    except (ValueError, TypeError):
        clen = 0
    if clen and clen > _MAX_SSH_UPLOAD_BYTES + 4096:  # + small multipart framing allowance
        raise HTTPException(status_code=413,
                            detail=f"Package exceeds the {_MAX_SSH_UPLOAD_BYTES}-byte upload limit.")
    data = await file.read(_MAX_SSH_UPLOAD_BYTES + 1)
    if len(data) > _MAX_SSH_UPLOAD_BYTES:
        raise HTTPException(status_code=413,
                            detail=f"Package exceeds the {_MAX_SSH_UPLOAD_BYTES}-byte upload limit.")
    tmp = Path(tempfile.mkdtemp(prefix="sysible-pkg-"))
    fname = _safe_upload_name(file.filename, "package.bin")
    local = tmp / fname
    remote = "/tmp/" + fname
    local.write_bytes(data)
    spec = actions.get("pkg_install_local")
    cmd = spec.build({"remote_path": remote})
    token = _session_token(request)
    try:
        entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    data = local.read_bytes()
    is_super = request.session.get("role") == "superuser"
    agent_limit = _api_users.AGENT_FILE_TRANSFER_LIMIT_BYTES
    results = []
    for tid in tids:
        entry = entries.get(tid)
        if entry is None:
            results.append({"host": tid, "ok": False, "error": "host not found",
                            "stdout": "", "stderr": "", "code": None})
            continue
        label = entry.get("label", tid)
        become = sudo_store.resolve(user, entry.get("label", ""))
        is_agent = entry.get("kind") in ("agent", "merged")
        # Get the package onto the host BEFORE installing it — through the AGENT
        # for agent hosts (they're outbound-only / NAT'd; SFTP to them fails,
        # which was the whole bug), or SFTP for pure-SSH hosts. SFTP uses the
        # shared controller SSH credential, so that path is superuser-only, the
        # same gate as /api/files/upload.
        try:
            if is_agent:
                if len(data) > agent_limit:
                    results.append({"host": label, "ok": False,
                                    "error": (f"Package is {len(data)} bytes; agent-managed hosts transfer files "
                                              f"inside a task, capped at {agent_limit} bytes. Stage larger packages "
                                              f"via the Webserver Portal, or install from a repo."),
                                    "stdout": "", "stderr": "", "code": None})
                    continue
                script = _api_users._build_agent_upload_script(remote, fname, data)
                up_cmd = _api_users._wrap_python_script(script)
                up = await asyncio.to_thread(
                    lambda: _dispatch_one(entry, up_cmd, "upload_file", become, token,
                                          f"Upload {fname} → {remote}"))
                if not up.get("ok"):
                    results.append({"host": label, "ok": False,
                                    "error": f"upload failed: {up.get('error') or up.get('stderr') or 'unknown error'}",
                                    "stdout": "", "stderr": "", "code": None})
                    continue
            else:
                if not is_super:
                    results.append({"host": label, "ok": False,
                                    "error": ("Uploading to a pure-SSH host uses the shared controller SSH "
                                              "credential and is limited to superusers."),
                                    "stdout": "", "stderr": "", "code": None})
                    continue
                await asyncio.to_thread(api.upload_file_ssh, tid, str(local), remote)
        except Exception as e:
            results.append({"host": label, "ok": False, "error": f"upload failed: {e}",
                            "stdout": "", "stderr": "", "code": None})
            continue
        results.append(_dispatch_one(entry, cmd, "command", become, token, f"Install local package {fname}"))
    try:
        local.unlink(missing_ok=True); tmp.rmdir()
    except Exception:
        pass
    return {"results": results}


# ----------------------------------------------------------------------
# Webserver Portal
# ----------------------------------------------------------------------
@app.get("/api/portal/status")
def portal_status(user: str = Depends(require_superuser_session)):
    return _wrap(lambda: api.get_portal_status())


@app.post("/api/portal/start")
def portal_start(request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.start_portal()))


@app.post("/api/portal/stop")
def portal_stop(request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.stop_portal()))


class PortalPort(BaseModel):
    port: int


@app.post("/api/portal/config")
def portal_cfg(body: PortalPort, request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_portal_port(body.port)))


class PortalCreds(BaseModel):
    username: str
    password: str
    current_password: str = ""


@app.post("/api/portal/credentials")
def portal_creds(body: PortalCreds, request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.set_portal_credentials(
        body.username, body.password, body.current_password)))


class PortalRemoveCreds(BaseModel):
    current_password: str = ""


@app.delete("/api/portal/credentials")
def portal_remove_creds(body: PortalRemoveCreds, request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.remove_portal_credentials(body.current_password)))


@app.get("/api/portal/login-history")
def portal_login_history(limit: int = 200, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: {"history": api.get_portal_login_history(limit)})


@app.get("/api/portal/sessions")
def portal_sessions(user: str = Depends(require_superuser_session)):
    return _wrap(lambda: {"sessions": api.get_portal_sessions()})


@app.post("/api/portal/sessions/{session_id}/revoke")
def portal_revoke_session(session_id: int, request: Request, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: _as_admin(request, lambda: api.revoke_portal_session(session_id)))


# Portal file management: files host operators uploaded, and files staged for
# them to download.
@app.get("/api/portal/uploads")
def portal_uploads(user: str = Depends(require_superuser_session)):
    return _wrap(lambda: {"files": api.list_portal_uploads()})


@app.get("/api/portal/uploads/{filename}")
def portal_upload_download(filename: str, user: str = Depends(require_superuser_session)):
    tmp = Path(tempfile.mkdtemp(prefix="sysible-pu-"))
    # Never trust the routed value for a filesystem write — strip any path
    # components so a crafted name can't escape the temp dir.
    dest = tmp / Path(filename).name
    try:
        api.download_portal_upload(filename, str(dest))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))

    def _cleanup():
        try:
            dest.unlink(missing_ok=True); tmp.rmdir()
        except Exception:
            pass
    return FileResponse(str(dest), filename=filename, media_type="application/octet-stream",
                        background=BackgroundTask(_cleanup))


@app.delete("/api/portal/uploads/{filename}")
def portal_upload_delete(filename: str, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: api.delete_portal_upload(filename) or {"deleted": True})


@app.get("/api/portal/downloads")
def portal_downloads(user: str = Depends(require_superuser_session)):
    return _wrap(lambda: {"files": api.list_portal_downloads()})


@app.post("/api/portal/downloads")
async def portal_download_stage(file: UploadFile = File(...), user: str = Depends(require_superuser_session)):
    tmp = Path(tempfile.mkdtemp(prefix="sysible-pd-"))
    p = tmp / _safe_upload_name(file.filename, "file.bin")
    try:
        p.write_bytes(await file.read())
        return _wrap(lambda: api.stage_portal_download(str(p)) or {"staged": True})
    finally:
        try:
            p.unlink(missing_ok=True); tmp.rmdir()
        except Exception:
            pass


@app.delete("/api/portal/downloads/{filename}")
def portal_download_delete(filename: str, user: str = Depends(require_superuser_session)):
    return _wrap(lambda: api.delete_portal_download(filename) or {"deleted": True})


# ----------------------------------------------------------------------
# Host Enrollment
# ----------------------------------------------------------------------
@app.get("/api/agents")
def agents(user: str = Depends(require_login)):
    # Attach an aged `online` flag using the SAME 20s-stale rule the fleet-health
    # sweep uses (fleet_health / _probe_*), so the Host Enrollment status dot —
    # which reads a.online — actually lights up and agrees with the dashboard.
    # The raw controller record only carries a never-aged status string.
    import time as _t

    def _with_online():
        now = _t.time()
        rows = api.get_agents() or []
        for a in rows:
            ls = a.get("last_seen")
            a["online"] = bool(ls and (now - ls) <= _AGENT_ONLINE_SECONDS)
        return {"agents": rows}

    return _wrap(_with_online)


@app.post("/api/enroll-token")
def enroll_token(request: Request, user: str = Depends(require_login)):
    return _wrap(lambda: _as_admin(request, lambda: api.generate_enroll_token()))


@app.post("/api/enroll-token/reissue")
def reissue_enroll_token(body: dict, request: Request,
                         user: str = Depends(require_superuser_session)):
    """Mint a host-bound reissue token to re-enroll ONE existing host after a reinstall
    that wiped its agent secret. Superuser-only: re-binding a host's identity is a
    privileged action, so this is gated the same as generating a bundle."""
    host_id = (body.get("host_id") or "").strip() if isinstance(body, dict) else ""
    return _wrap(lambda: _as_admin(request, lambda: api.reissue_enroll_token(host_id)))


@app.get("/api/enrollment-pause")
def get_enrollment_pause(request: Request, user: str = Depends(require_login)):
    """Whether new agent enrollment is paused (the runaway kill-switch)."""
    return _wrap(lambda: _as_admin(request, lambda: api.get_enrollment_pause()))


@app.post("/api/enrollment-pause")
def set_enrollment_pause(body: dict, request: Request,
                         user: str = Depends(require_superuser_session)):
    """Pause/resume all new agent enrollment (superuser). The emergency brake for a
    runaway that re-enrolls faster than it can be deleted."""
    paused = bool(body.get("paused")) if isinstance(body, dict) else False
    return _wrap(lambda: _as_admin(request, lambda: api.set_enrollment_pause(paused, actor=user)))


@app.get("/api/enroll-allowlist")
def get_enroll_allowlist(request: Request, user: str = Depends(require_login)):
    """The enrollment source-IP allowlist (empty == all sources allowed)."""
    return _wrap(lambda: _as_admin(request, lambda: api.get_enroll_allowlist()))


@app.post("/api/enroll-allowlist")
def add_enroll_allowlist(body: dict, request: Request,
                         user: str = Depends(require_superuser_session)):
    """Add an allowed source CIDR/IP to the enrollment allowlist (superuser)."""
    cidr = (body.get("cidr") or "") if isinstance(body, dict) else ""
    note = (body.get("note") or "") if isinstance(body, dict) else ""
    return _wrap(lambda: _as_admin(request, lambda: api.add_enroll_allowlist(cidr, note)))


@app.delete("/api/enroll-allowlist/{entry_id}")
def remove_enroll_allowlist(entry_id: int, request: Request,
                            user: str = Depends(require_superuser_session)):
    """Remove an enrollment-allowlist entry by id (superuser)."""
    return _wrap(lambda: _as_admin(request, lambda: api.remove_enroll_allowlist(entry_id)))


@app.post("/api/agent-bundle")
def agent_bundle(request: Request, user: str = Depends(require_superuser_session)):
    """Download the ready-to-run agent bundle (tar.gz) the desktop's Host
    Enrollment page hands out. Superuser-only: building a bundle mints a fresh
    enrollment token (create_enroll_token), so it's a privileged host-onboarding
    action, not a read. POST (not GET) so the token-minting side effect can't be
    triggered by a top-level browser navigation — SameSite=Lax would attach the
    session cookie to such a GET; the CSRF Origin/Referer guard only covers
    non-safe methods, so this must be one. Forwarded with the caller's token so the
    controller's own require_superuser gate on /controller-config/agent-bundle
    also holds."""
    tmpdir = Path(tempfile.mkdtemp(prefix="sysible-bundle-"))
    dest = tmpdir / "sysible-agent.tar.gz"
    try:
        _as_admin(request, lambda: api.download_agent_bundle(str(dest)))
    except Exception as e:
        _log.warning("agent-bundle build failed: %s", e)
        raise HTTPException(status_code=502, detail="Could not build agent bundle.")

    def _cleanup():
        try:
            dest.unlink(missing_ok=True); tmpdir.rmdir()
        except Exception:
            pass
    # no-store: the bundle is rebuilt from the CURRENT controller config on every
    # request (and mints a fresh token). Without this the browser can serve a
    # cached download, so a hostname/IP change wouldn't show up in the file the
    # admin gets. FileResponse otherwise sets ETag/Last-Modified and no cache policy.
    return FileResponse(str(dest), filename="sysible-agent.tar.gz",
                        media_type="application/gzip", background=BackgroundTask(_cleanup),
                        headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------------------
# Tool catalog + the generic dispatch engine
# ----------------------------------------------------------------------
@app.get("/api/tools")
def tools_catalog(user: str = Depends(require_login)):
    """The machine-readable action catalog the SPA renders tool forms
    from: every registered action with its params. This is the single
    source of truth shared by both ends - add an action in actions.py
    and it appears in the web UI automatically."""
    return {"tools": actions.catalog()}


class RunRequest(BaseModel):
    targets: list[str]          # host ids/labels as returned by /api/hosts
    params: dict = {}


@app.post("/api/tool/{action_name}")
def run_tool(action_name: str, body: RunRequest, request: Request, user: str = Depends(require_operator)):
    """Build the shell command for `action_name` via the shared
    cmd_* builder, then dispatch it across every selected target and
    return per-host results. Synchronous: agent tasks are polled here up
    to a timeout so the browser gets one clean response."""
    spec = actions.get(action_name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown action: {action_name}")

    # The system-critical override (allow_critical) may only ever be honoured for
    # a superuser. Strip it for anyone else so a sysadmin can't bypass the
    # builder's critical-path block by crafting the request; the builder then
    # refuses a critical path with a clear error.
    if body.params.get("allow_critical") and request.session.get("role") != "superuser":
        body.params = {**body.params, "allow_critical": False}

    try:
        command = spec.build(body.params)
    except KeyError as e:
        raise HTTPException(status_code=400, detail=f"Missing parameter: {e}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not build command: {e}")

    # Resolve target ids -> merged-host entries (so dispatch knows agent
    # vs. SSH for each).
    try:
        all_entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)

    # Human description for the activity feed (else the controller logs a
    # generic "ran a script"). Use the action label + a representative param.
    desc = spec.label
    for p in spec.params:
        v = body.params.get(p.name)
        if v and getattr(p, "type", "text") in ("text", "select", "number"):
            desc = f"{spec.label}: {v}"
            break

    token = _session_token(request)
    results = []
    ran_labels = []
    for target in body.targets:
        entry = all_entries.get(target)
        if entry is None:
            results.append({"host": target, "ok": False, "error": "host not found",
                            "stdout": "", "stderr": "", "code": None})
            continue
        # Resolve this admin's sudo password for the target (host scope wins
        # over fleet default); only used if the host is flagged sudo-required.
        become = sudo_store.resolve(user, entry.get("label", ""))
        # Per-host activity is suppressed (log=False) — one grouped summary is
        # logged after the loop ("List disks · dev1, prod1, ...").
        results.append(_dispatch_one(entry, command, spec.kind, become, token, desc,
                                     log=False))
        ran_labels.append(entry.get("label") or target)

    # One attributed summary entry for the whole run, listing the hosts it ran on.
    if ran_labels:
        shown = ", ".join(ran_labels[:6]) + (f" +{len(ran_labels) - 6} more" if len(ran_labels) > 6 else "")
        try:
            _as_admin(request, lambda: api.log_action(shown, desc))
        except Exception:
            pass

    return {"action": action_name, "command": command, "results": results}


# ----------------------------------------------------------------------
# Fleet Query — ask one read-only question across the fleet, get a table.
# Each query prints a single line `SYSQUERY <value>` (empty value = not
# present). Args are charset-validated so embedding them in the shell command
# is injection-safe. Read-only + tokenless (no operator sudo needed for these
# reads); require_operator (dispatches, so auditor-blocked).
# ----------------------------------------------------------------------
_FQ_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@:-]{0,127}\Z")
_FQ_PATH_RE = re.compile(r"^/[A-Za-z0-9 ._/@:+-]{0,255}\Z")

FLEET_QUERY_TYPES = {
    "package": {"label": "Package installed", "arg": "Package name", "example": "nginx", "group": "env", "summary": "match"},
    "service": {"label": "Service active", "arg": "Service name", "example": "sshd", "group": "env", "summary": "match"},
    "user":    {"label": "User exists", "arg": "Username", "example": "deploy", "group": "env", "summary": "match"},
    "file":    {"label": "File exists", "arg": "Path", "example": "/etc/nginx/nginx.conf", "group": "env", "summary": "match"},
    "port":    {"label": "Listening on port", "arg": "Port", "example": "443", "group": "env", "summary": "match"},
    "journal": {"label": "Journal matches (last 2000 lines)", "arg": "Pattern (regex)", "example": "error|failed|oom", "group": "env", "summary": "match"},
    "kernel":  {"label": "Kernel version", "arg": "", "example": "", "group": "env", "summary": "count"},
    "filehash": {"label": "File content — drift", "arg": "Path", "example": "/etc/ssh/sshd_config", "group": "value", "summary": "count"},
}


def _fq_matched(qtype, val):
    """Whether a host 'matches' the query (drives the M-of-N summary + green)."""
    if not val:
        return False
    if qtype == "journal":
        return val != "0"
    if qtype == "service":
        return val == "active"
    if qtype in ("kernel", "filehash"):
        return False   # descriptive, not a yes/no match
    return True         # package/user/file/port: a non-empty value = present


def _fq_command(qtype, arg):
    if qtype == "kernel":
        return "printf 'SYSQUERY %s\\n' \"$(uname -r)\""
    if qtype in ("package", "service", "user"):
        if not _FQ_NAME_RE.match(arg):
            raise ValueError(f"invalid {FLEET_QUERY_TYPES[qtype]['arg'].lower()}")
    if qtype == "package":
        return (f"v=''; if command -v dpkg-query >/dev/null 2>&1; then "
                f"v=$(dpkg-query -W -f='${{Version}}' {arg} 2>/dev/null); "
                f"elif command -v rpm >/dev/null 2>&1; then "
                f"v=$(rpm -q --qf '%{{VERSION}}-%{{RELEASE}}' {arg} 2>/dev/null); "
                f"case \"$v\" in *'is not installed'*) v='';; esac; "
                # ARCH. Without this a host with neither dpkg nor rpm answers
                # with an empty value, which _fq_matched reads as "not present"
                # -- so the console showed an em dash for nginx on both Arch
                # hosts and summed "6 of 9" on a fleet where eight had it. The
                # host answered correctly; the question was never asked.
                #
                # READ-ONLY, and that is the whole difference from the pacman
                # call this codebase deliberately refuses. `-Sy <pkg>` is a
                # partial upgrade and can leave a VM unbootable; `-Q` reads the
                # local package database and syncs, downloads and writes
                # nothing. Output is "<name> <version>", so strip to the first
                # space. cmd_list_installed_packages has asked pacman for a
                # long time -- this is the other asker catching up.
                f"elif command -v pacman >/dev/null 2>&1; then "
                f"v=$(pacman -Q {arg} 2>/dev/null); v=${{v#* }}; "
                # AND A HOST WITH NONE OF THE THREE SAYS SO. Printing an empty
                # value here would be the same lie one step further out: the
                # console reads empty as "not installed".
                f"else echo 'no dpkg, rpm or pacman on this host, so whether "
                f"{arg} is installed cannot be read' >&2; exit 0; fi; "
                f"printf 'SYSQUERY %s\\n' \"$v\"")
    if qtype == "service":
        # `systemctl is-active X || echo inactive` answers "inactive" on a host
        # with no systemd at all -- a claim about a service nothing looked for.
        # Say nothing and explain on stderr instead; probe() turns a missing
        # SYSQUERY line into value=None and the console renders that as an
        # amber "error" carrying this text, which is the honest answer.
        return (f"if command -v systemctl >/dev/null 2>&1; then "
                f"printf 'SYSQUERY %s\\n' \"$(systemctl is-active {arg} 2>/dev/null "
                f"|| echo inactive)\"; "
                f"else echo 'no systemctl on this host, so whether {arg} is "
                f"running cannot be read' >&2; fi")
    if qtype == "user":
        return (f"if id -u {arg} >/dev/null 2>&1; then printf 'SYSQUERY uid=%s\\n' "
                f"\"$(id -u {arg})\"; else printf 'SYSQUERY \\n'; fi")
    if qtype == "file":
        if not _FQ_PATH_RE.match(arg):
            raise ValueError("invalid path")
        return f"if [ -e '{arg}' ]; then printf 'SYSQUERY yes\\n'; else printf 'SYSQUERY \\n'; fi"
    if qtype == "port":
        if not re.match(r"^[0-9]{1,5}$", arg) or not (1 <= int(arg) <= 65535):
            raise ValueError("invalid port")
        # ss missing meant an empty pipeline, no match, and a host reported as
        # listening on nothing -- for every port, forever. net-tools is the
        # other half of the fleet that has one of the two, so try it before
        # giving up, and when there is neither, give up out loud.
        listening = ("awk '{{print $4}}' | grep -qE ':{arg}$'; "
                     "then printf 'SYSQUERY yes\\n'; else printf 'SYSQUERY \\n'; fi")
        return (f"if command -v ss >/dev/null 2>&1; then "
                f"if ss -Hltn 2>/dev/null | " + listening.format(arg=arg) + " "
                f"elif command -v netstat >/dev/null 2>&1; then "
                f"if netstat -ltn 2>/dev/null | " + listening.format(arg=arg) + " "
                f"else echo 'neither ss nor netstat on this host, so listening "
                f"ports cannot be read' >&2; fi")
    if qtype == "journal":
        # Pattern is single-quoted in the shell; reject a single quote so it
        # can't break out. grep -E metachars are fine inside the quotes.
        if not arg or "'" in arg or len(arg) > 200:
            raise ValueError("invalid pattern")
        # No journalctl made grep count an empty stream and the host answered
        # "0" -- a number, about a journal nothing opened, and the number an
        # operator sweeping a fleet for a fault is most relieved to see.
        return (f"if command -v journalctl >/dev/null 2>&1; then "
                f"printf 'SYSQUERY %s\\n' \"$(journalctl --no-pager -n 2000 "
                f"2>/dev/null | grep -icE '{arg}')\"; "
                f"else echo 'no journalctl on this host, so its journal cannot "
                f"be read' >&2; fi")
    if qtype == "filehash":
        if not _FQ_PATH_RE.match(arg):
            raise ValueError("invalid path")
        return (f"p='{arg}'; if [ ! -e \"$p\" ]; then printf 'SYSQUERY missing\\n'; "
                f"elif [ -d \"$p\" ]; then printf 'SYSQUERY (dir)\\n'; "
                f"elif h=$(sha256sum \"$p\" 2>/dev/null | cut -c1-12); [ -n \"$h\" ]; then "
                f"printf 'SYSQUERY %s\\n' \"$h\"; else printf 'SYSQUERY unreadable\\n'; fi")
    raise ValueError(f"unknown query type: {qtype}")


class FleetQueryRequest(BaseModel):
    qtype: str
    arg: str = ""
    targets: list[str] = []


@app.get("/api/fleet-query/types")
def fleet_query_types(user: str = Depends(require_operator)):
    return {"types": FLEET_QUERY_TYPES}


@app.post("/api/fleet-query")
def fleet_query(body: FleetQueryRequest, user: str = Depends(require_operator)):
    """Run one read-only structured query across hosts (all, or a target subset)
    and return a table: host, environment, value, present."""
    if body.qtype not in FLEET_QUERY_TYPES:
        raise HTTPException(status_code=400, detail="Unknown query type.")
    try:
        cmd = _fq_command(body.qtype, (body.arg or "").strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        all_entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)
    tgt = set(body.targets or [])
    entries = [e for e in all_entries.values() if (not tgt or e["id"] in tgt)]
    if not entries:
        raise HTTPException(status_code=400, detail="No matching target hosts.")

    # Short-circuit offline and quarantined agent hosts instead of dispatching to
    # them and spinning the poll deadline (~60s each) — one unreachable host must
    # not stall the whole query or amber-inflate the "matched" denominator.
    import time as _t
    last_seen = _agent_last_seen()
    now = _t.time()

    def probe(e):
        base = {"host": e.get("label"), "env": e.get("environment") or "Unassigned",
                "value": None, "present": False}
        aid = e["id"] if e["kind"] == "agent" else (e.get("agent_entry") or {}).get("id") if e["kind"] == "merged" else None
        ls = (last_seen or {}).get(aid) if aid else None
        if last_seen is not None and aid is not None and not (ls and (now - ls) <= _AGENT_ONLINE_SECONDS):
            return {**base, "error": "offline"}
        if e.get("integrity_quarantined"):
            return {**base, "error": "integrity-quarantined"}
        r = _dispatch_one(e, cmd, "command", None, None, None, needs_sudo=False, log=False,
                          poll_timeout=float(os.getenv("SYSIBLE_QUERY_PROBE_TIMEOUT", "20")),
                          exec_timeout=float(os.getenv("SYSIBLE_RECON_EXEC_TIMEOUT", "60")))
        val = None
        for line in (r.get("stdout") or "").splitlines():
            if line.startswith("SYSQUERY "):
                val = line[len("SYSQUERY "):].strip()
                break
        err = None if val is not None else (r.get("error") or (r.get("stderr") or "no result").strip()[:120] or "no result")
        return {"host": e.get("label"), "env": e.get("environment") or "Unassigned",
                "value": val, "present": _fq_matched(body.qtype, val), "error": err}

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=_sweep_workers(len(entries))) as ex:
        rows = list(ex.map(probe, entries))
    rows.sort(key=lambda r: (r["env"], r["host"]))
    return {"qtype": body.qtype, "arg": body.arg, "rows": rows,
            "count": len(rows), "matched": sum(1 for r in rows if r["present"])}


# ----------------------------------------------------------------------
# Per-host operator metadata (tags / owner / notes / criticality). Read is
# require_login (dashboards/host detail show it, incl. auditors); write is
# require_operator. See webgui/host_meta.py.
# ----------------------------------------------------------------------
@app.get("/api/host-meta")
def host_meta_all(user: str = Depends(require_login)):
    from webgui import host_meta
    return {"meta": host_meta.all_meta(), "criticality": list(host_meta.CRITICALITY)}


@app.post("/api/host-meta/{name}")
def host_meta_set(name: str, body: dict, user: str = Depends(require_operator)):
    from webgui import host_meta
    try:
        return host_meta.set_meta(name, tags=body.get("tags"), owner=body.get("owner"),
                                  notes=body.get("notes"), criticality=body.get("criticality"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ----------------------------------------------------------------------
# Finding suppressions — silence a specific dashboard finding on a host or a
# whole environment, with a reason + expiry policy. Viewable by any role
# (require_login); creating/removing is a write (require_operator, so an auditor
# can't). See webgui/suppressions.py. The finding<->suppression matching and the
# reboot/expiry evaluation happen in the SPA where the live posture data lives.
# ----------------------------------------------------------------------
@app.get("/api/suppressions")
def suppressions_list(user: str = Depends(require_login)):
    from webgui import suppressions
    return {"suppressions": suppressions.list_all(),
            "types": list(suppressions.TYPES),
            "snoozes": sorted(suppressions.SNOOZE_SECONDS)}


@app.post("/api/suppressions")
def suppressions_add(body: dict, user: str = Depends(require_operator)):
    from webgui import suppressions
    try:
        return suppressions.add(
            scope=body.get("scope"), target=body.get("target"), key=body.get("key"),
            stype=body.get("type"), created_by=user, reason=body.get("reason", ""),
            snooze=body.get("snooze"), boot_epoch=body.get("boot_epoch"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/suppressions/{supp_id}")
def suppressions_remove(supp_id: str, user: str = Depends(require_operator)):
    from webgui import suppressions
    return {"removed": suppressions.remove(supp_id)}


# ----------------------------------------------------------------------
# Posture policy -- which metrics this fleet is judged on. A sibling of the
# suppressions above and deliberately not a fourth suppression type: see the
# header of webgui/posture_policy.py for why the two are kept apart. Reading is
# require_login (an auditor needs to know what is not being watched, arguably
# more than anyone); changing it is require_operator.
# ----------------------------------------------------------------------
@app.get("/api/posture-policy")
def posture_policy_get(host: str = "", env: str = "",
                       user: str = Depends(require_login)):
    from webgui import posture_policy as pp
    return {
        "catalogue": [{"section": title, "metrics": [
            {"key": k, "label": lbl} for k, lbl in rows]}
            for title, _cats, rows in pp.CATALOGUE],
        "stored": pp.read(),
        "summary": pp.summary(),
        # Only meaningful when a host or env was named; harmless otherwise,
        # and it saves the console a second round trip on the host page.
        "effective": pp.effective(host=host or None, env=env or None),
        "scopes": list(pp.SCOPES),
    }


@app.put("/api/posture-policy")
def posture_policy_set(body: dict, user: str = Depends(require_operator)):
    from webgui import posture_policy as pp
    on = body.get("on")
    if on is not None and not isinstance(on, bool):
        raise HTTPException(status_code=400,
                            detail="`on` must be true, false, or null to inherit.")
    try:
        return {"effective": pp.set_metric(
            body.get("scope"), body.get("target"), body.get("key"), on)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/posture-policy/{scope}/{target}")
def posture_policy_clear(scope: str, target: str,
                         user: str = Depends(require_operator)):
    from webgui import posture_policy as pp
    try:
        return {"cleared": pp.clear_target(scope, target)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _parse_filehash(text):
    """Parse the `SYSFILEHASH|k=v|...` line from cmd_file_fingerprint, or None."""
    for line in (text or "").splitlines():
        if line.startswith("SYSFILEHASH|"):
            d = {}
            for kv in line.split("|")[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k] = v
            return d
    return None


class CompareRequest(BaseModel):
    path: str
    targets: list[str] = []


@app.post("/api/files/compare")
def files_compare(body: CompareRequest, request: Request, user: str = Depends(require_operator)):
    """Fingerprint one file across the selected hosts (read-only) and group the
    hosts by content hash, so the operator can see at a glance which hosts have a
    different version. Reads as the dispatching operator (sudo password supplied
    if a host requires it); a file the operator can't read is reported separately
    as 'unreadable'. Auditor-blocked (require_operator) since it dispatches."""
    path = (body.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="A file path is required.")
    if not body.targets:
        raise HTTPException(status_code=400, detail="Select one or more hosts to compare.")

    try:
        cmd = api.cmd_file_fingerprint(path)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bad path: {e}")
    try:
        all_entries = {e["id"]: e for e in dispatch.list_merged_hosts(agent_only=False)}
    except Exception as e:
        raise _bad_gateway(e)

    token = _session_token(request)
    versions = {}      # sha -> {sha, size, mtime, hosts:[...]}
    missing, unreadable, errors = [], [], []
    for target in body.targets:
        entry = all_entries.get(target)
        if entry is None:
            errors.append({"host": target, "error": "host not found"})
            continue
        host = entry.get("label", target)
        become = sudo_store.resolve(user, entry.get("label", ""))
        r = _dispatch_one(entry, cmd, "command", become, token, f"Compare file {path}")
        if not r.get("ok"):
            errors.append({"host": host, "error": r.get("error") or "command failed"})
            continue
        fp = _parse_filehash((r.get("stdout") or "") + "\n" + (r.get("stderr") or ""))
        if not fp:
            errors.append({"host": host, "error": "no fingerprint returned"})
            continue
        status = fp.get("status")
        if status == "missing":
            missing.append(host); continue
        if status == "dir":
            errors.append({"host": host, "error": "path is a directory"}); continue
        sha = fp.get("sha") or ""
        if not sha:
            unreadable.append(host); continue
        v = versions.setdefault(sha, {"sha": sha, "size": fp.get("size"), "mtime": fp.get("mtime"), "hosts": []})
        v["hosts"].append(host)

    vlist = sorted(versions.values(), key=lambda v: len(v["hosts"]), reverse=True)
    identical = len(vlist) <= 1 and not missing and not unreadable and not errors
    return {"path": path, "versions": vlist, "missing": missing,
            "unreadable": unreadable, "errors": errors, "identical": identical}


# How long the console waits, and how long the host is allowed to work, are ONE
# decision. They were two, and in four of five call sites the console gave up
# first: 8s of patience for 60s of granted work, 20s for 60s, 30s for 60s. The
# patch sweep -- the heaviest read-only sweep in the product -- granted the
# agent's full 1800s default and waited 60s for it.
#
# That mismatch does not just mislabel a slow host. _host_bounded below spells
# out why: the agent's task loop is SERIAL, so an abandoned probe keeps running
# and blocks every task queued behind it ON THAT HOST. The console then reports
# the next sweep as "timed out waiting for agent" too, and the one after that --
# a cascade that spreads across the fleet and does not clear, which reads to an
# operator as "the agent is timing out on almost every host".
#
# The margin covers the agent picking the task up (one poll, ~1.5s healthy),
# uploading the result, and the console's own 0.5s poll granularity.
_DISPATCH_MARGIN_S = 5.0
_DISPATCH_EXEC_FLOOR_S = 5.0


def _reconcile_timeouts(poll_timeout, exec_timeout):
    """Make the agent give up BEFORE the console stops listening.

    Returns the pair to actually use. Only touches calls that asked for a bounded
    probe: a mutating action deliberately leaves exec_timeout unset so it can run
    as long as it legitimately needs, and bounding those here would kill real work.

    Shrinks the host's budget to fit the wait rather than the reverse, because
    then the agent's own `timeout` fires first: the task ENDS, the result is a
    true statement about the host, and the serial queue is freed. Stretching the
    wait instead would leave the console correct and the queue still blocked.
    """
    if not exec_timeout:
        return poll_timeout, exec_timeout
    wait = float(poll_timeout) if poll_timeout else float(
        os.getenv("SYSIBLE_WEBGUI_TASK_TIMEOUT", "60"))
    budget = min(float(exec_timeout),
                 max(_DISPATCH_EXEC_FLOOR_S, wait - _DISPATCH_MARGIN_S))
    # When the wait is so short that even the floor does not fit, the wait is
    # what gives: a probe allowed less than the floor is not worth dispatching.
    wait = max(wait, budget + _DISPATCH_MARGIN_S)
    return wait, budget


def _host_bounded(command, secs):
    """Wrap a read-only recon command so it self-terminates on the host after
    `secs`, instead of potentially occupying the agent's SERIAL task loop for the
    full SYSIBLE_AGENT_CMD_TIMEOUT (1800s) if a probe wedges — a hung recon task
    would otherwise block every task queued behind it on that host. Uses coreutils
    `timeout` (SIGTERM, then SIGKILL 5s later) when present; on a minimal host
    without it the command runs unbounded, but the per-probe $TMO guards inside the
    posture/metrics scripts remain the primary bound there."""
    q = shlex.quote(command)
    n = int(secs)
    return (f"if command -v timeout >/dev/null 2>&1; then timeout -k 5 {n} sh -c {q}; "
            f"else sh -c {q}; fi")


def _dispatch_one(entry, command, kind, become_password=None, token=None, description=None,
                  needs_sudo=True, log=True, poll_timeout=None, exec_timeout=None,
                  want_root=False, scheduled=False):
    """Run one command on one host and return a normalized result,
    polling agent tasks to completion (bounded) so the response is
    synchronous from the browser's point of view.

    `poll_timeout` caps how long we wait for an agent to report a result
    (seconds); default is SYSIBLE_WEBGUI_TASK_TIMEOUT (60). Read-only sweeps
    like fleet-health pass a short one so a single unresponsive agent can't
    stall the whole parallel sweep for a minute.

    `exec_timeout` caps how long the command may run ON THE HOST (via
    _host_bounded), so a wedged read-only probe can't tie up the agent's serial
    task loop for the 30-min agent command timeout. Read-only sweeps pass this;
    mutating actions (which may legitimately run long) leave it unset.

    The dispatch itself runs with the admin token set (token!=None) so the
    controller can derive the run-as user (runuser -u <admin>) and attribute
    the activity feed; `description` is the human label recorded in that feed.
    The subsequent agent-result polling does not need the token, so it isn't
    held during the (bounded) poll loop.

    `scheduled` marks an unattended run the scheduler started. It has no token
    to attribute — nobody is logged in at 02:00 — so without this the controller
    recorded the run as a nameless key-only call (agent hosts) or wrote no
    activity row whatsoever (SSH hosts)."""
    label = entry["label"]
    env = entry.get("environment") or "Unassigned"
    poll_timeout, exec_timeout = _reconcile_timeouts(poll_timeout, exec_timeout)
    if exec_timeout:
        command = _host_bounded(command, exec_timeout)
    try:
        outcome = _with_token(token, lambda: dispatch.run_on_entry(
            entry, command, kind=kind, become_password=become_password, description=description,
            needs_sudo=needs_sudo, log=log, want_root=want_root, scheduled=scheduled))
    except Exception as e:
        return {"host": label, "environment": env, "ok": False, "error": str(e),
                "stdout": "", "stderr": "", "code": None}

    if outcome.get("error"):
        return {"host": label, "environment": env, "ok": False, "error": outcome["error"],
                "stdout": "", "stderr": "", "code": None}

    if outcome.get("sync"):
        return _normalize(label, outcome, env)

    # Agent task: poll until the agent reports back, or time out.
    import time
    task_id = outcome.get("task_id")
    tmo = poll_timeout if poll_timeout is not None else float(os.getenv("SYSIBLE_WEBGUI_TASK_TIMEOUT", "60"))
    deadline = time.time() + tmo
    while time.time() < deadline:
        polled = dispatch.poll_entry_result(entry, task_id)
        if polled is not None:
            return _normalize(label, polled, env)
        time.sleep(0.5)
    return {"host": label, "environment": env, "ok": False, "error": "timed out waiting for agent",
            "stdout": "", "stderr": "", "code": None}


def _normalize(label, r, env="Unassigned"):
    code = r.get("code")
    return {
        "host": label,
        "environment": env,
        "ok": (code == 0) if code is not None else (not r.get("stderr")),
        "error": r.get("error"),
        "stdout": r.get("stdout", ""),
        "stderr": r.get("stderr", ""),
        "code": code,
    }


# ----------------------------------------------------------------------
# File transfer (Sysible Connect) - browser <-> host over SSH
# ----------------------------------------------------------------------
# Two transports, chosen per host:
#   * AGENT host (agent/merged entry) - the controller usually can't reach it
#     over SSH (NAT / outbound-only agent), so transfer runs THROUGH the agent:
#     a small base64 python snippet is dispatched as a normal task (same path
#     the interactive terminal uses) and polled to completion. Bounded by
#     AGENT_FILE_TRANSFER_LIMIT_BYTES since the payload rides inside a command.
#   * pure SSH host - the standing controller-key SFTP path (no size limit).
def _transfer_entry(host_id):
    """Merged-host entry for `host_id`, or None if genuinely unknown. Used to
    pick the agent-vs-SSH transfer transport (and, for merged hosts, to resolve
    the real agent host_id, which differs from the entry id).

    A lookup FAILURE (controller unreachable) raises 503 rather than returning
    None: silently returning None would misclassify an agent host as pure-SSH,
    flipping both the transport and the superuser-only authorization gate on a
    transient hiccup."""
    try:
        entries = dispatch.list_merged_hosts(agent_only=False)
    except Exception as e:
        _log.warning("controller round-trip failed: %s", e)
        raise HTTPException(status_code=503, detail="Controller unreachable.")
    for e in entries:
        if e["id"] == host_id:
            return e
    return None


@app.post("/api/files/upload")
async def files_upload(
    host: str = Form(...),
    remote_path: str = Form(...),
    file: UploadFile = File(...),
    request: Request = None,
    user: str = Depends(require_operator),
):
    entry = _transfer_entry(host)
    is_agent = entry is not None and entry.get("kind") in ("agent", "merged")
    # Authorize BEFORE buffering the body: the pure-SSH path is superuser-only
    # (SFTP as the SSH login user). Checking here — not after read() — stops an
    # unauthorized sysadmin from making us buffer up to _MAX_SSH_UPLOAD_BYTES per
    # request just to be told 403.
    if not is_agent and request.session.get("role") != "superuser":
        raise HTTPException(
            status_code=403,
            detail=("File transfer to a pure-SSH host uses the shared controller SSH "
                    "credential and is limited to superusers. Agent-managed hosts "
                    "transfer as your own account."))
    # Cap how much we ever pull into memory. Agent hosts are hard-limited by the
    # in-task transfer size; SSH hosts get a large-but-bounded ceiling so a
    # single upload can't OOM this shared single-process BFF. Read only up to the
    # cap+1 (UploadFile is spooled, so read(n) never buffers the whole body) and
    # reject anything larger — and fail fast on an oversized Content-Length
    # before touching the body at all.
    limit = _api_users.AGENT_FILE_TRANSFER_LIMIT_BYTES if is_agent else _MAX_SSH_UPLOAD_BYTES
    try:
        clen = int(request.headers.get("content-length") or 0)
    except (ValueError, TypeError):
        clen = 0
    if clen and clen > limit + 4096:  # + small multipart framing allowance
        raise HTTPException(status_code=413, detail=f"Upload exceeds the {limit}-byte limit for this host.")
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=(f"This host is managed by its agent, so uploads ride inside a task "
                    f"and are limited to {limit} bytes." if is_agent
                    else f"Upload exceeds the {limit}-byte limit."))

    if is_agent:
        safe = _safe_upload_name(file.filename, "upload.bin")
        token = _session_token(request)
        become = sudo_store.resolve(user, entry.get("label", ""))

        def _do():
            script = _api_users._build_agent_upload_script(remote_path, safe, data)
            cmd = _api_users._wrap_python_script(script)
            return _dispatch_one(entry, cmd, kind="upload_file", become_password=become,
                                 token=token, description=f"Upload {safe} → {remote_path}")

        res = await asyncio.to_thread(_do)
        if not res.get("ok"):
            raise HTTPException(status_code=502,
                                detail=f"Upload failed: {res.get('error') or res.get('stderr') or 'unknown error'}")
        return {"host": host, "remote_path": (res.get("stdout") or remote_path).strip(),
                "filename": file.filename, "bytes": len(data)}

    # Pure-SSH host: SFTP runs as the host's SSH LOGIN user (often root) with the
    # shared controller key — it does NOT drop to the operator's own account the
    # way agent transfers, SSH exec, and the terminal do. The superuser gate for
    # this path is enforced up top, before the body is buffered.
    tmp = Path(tempfile.mkdtemp(prefix="sysible-up-")) / _safe_upload_name(file.filename, "upload.bin")
    ssh_token = _session_token(request)
    try:
        tmp.write_bytes(data)
        try:
            # Pass the admin token so the controller attributes the SFTP transfer
            # to this superuser in the activity feed (the agent path is logged via
            # _dispatch_one; this path must be too — it's the more privileged one).
            result = await asyncio.to_thread(
                lambda: _with_token(ssh_token, lambda: api.upload_file_ssh(host, str(tmp), remote_path)))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Upload failed: {e}")
        return {"host": host, "remote_path": remote_path,
                "filename": file.filename, "bytes": len(data), "result": result}
    finally:
        try:
            tmp.unlink(missing_ok=True)
            tmp.parent.rmdir()
        except Exception:
            pass


@app.get("/api/files/download")
async def files_download(host: str, path: str, request: Request,
                         user: str = Depends(require_operator)):
    entry = _transfer_entry(host)
    filename = (os.path.basename(path.rstrip("/")) or "download.bin").replace('"', "").replace("\n", "").replace("\r", "")

    if entry is not None and entry.get("kind") in ("agent", "merged"):
        token = _session_token(request)
        become = sudo_store.resolve(user, entry.get("label", ""))

        def _do():
            script = _api_users._build_agent_download_script(path)
            cmd = _api_users._wrap_python_script(script)
            return _dispatch_one(entry, cmd, kind="download_file", become_password=become,
                                 token=token, description=f"Download {path}")

        res = await asyncio.to_thread(_do)
        if not res.get("ok"):
            stderr = res.get("stderr") or ""
            # Map the agent script's known outcomes to accurate HTTP status:
            # missing file → 404, over the transfer limit → 413, timeout → 504,
            # anything else → 502. (The markers come from _build_agent_download_script
            # / _dispatch_one; a wording change there falls back to 502, never a
            # wrong 404/200.)
            if "not a file or not found" in stderr:
                code = 404
            elif "too large for agent transfer" in stderr:
                code = 413
            elif "timed out" in (res.get("error") or ""):
                code = 504
            else:
                code = 502
            raise HTTPException(status_code=code,
                                detail=f"Download failed: {stderr or res.get('error') or 'unknown error'}")
        import base64 as _b64
        try:
            raw = _b64.b64decode((res.get("stdout") or "").strip())
        except Exception:
            raise HTTPException(status_code=502, detail="Download failed: could not decode file data from agent")
        return Response(content=raw, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    # Pure-SSH host: SFTP reads as the host's SSH login user (often root) with the
    # shared controller key, not the operator's own account — superuser-only, so a
    # sysadmin can't read root-owned files here beyond their per-user rights.
    if request.session.get("role") != "superuser":
        raise HTTPException(
            status_code=403,
            detail=("File transfer to a pure-SSH host uses the shared controller SSH "
                    "credential and is limited to superusers. Agent-managed hosts "
                    "transfer as your own account."))
    tmpdir = Path(tempfile.mkdtemp(prefix="sysible-dn-"))
    dest = tmpdir / filename
    ssh_token = _session_token(request)
    try:
        # Attribute the SFTP read to this superuser in the activity feed.
        await asyncio.to_thread(
            lambda: _with_token(ssh_token, lambda: api.download_file_ssh(host, path, str(dest))))
    except Exception as e:
        try:
            dest.unlink(missing_ok=True)
            tmpdir.rmdir()
        except Exception:
            pass
        raise HTTPException(status_code=502, detail=f"Download failed: {e}")

    def _cleanup():
        try:
            dest.unlink(missing_ok=True)
            tmpdir.rmdir()
        except Exception:
            pass

    return FileResponse(str(dest), filename=filename,
                        media_type="application/octet-stream",
                        background=BackgroundTask(_cleanup))


# ----------------------------------------------------------------------
# Serve the built SPA (optional - can also be served by a reverse proxy)
# ----------------------------------------------------------------------
if _FRONTEND_DIST.exists():
    # Mount hashed assets, then fall through to index.html for client-side
    # routing on every non-/api path.
    app.mount("/assets", StaticFiles(directory=_FRONTEND_DIST / "assets"), name="assets")

    # The prefix a reverse proxy mounted this console under, if any. The SLOP
    # gateway serves it at /controller/ and STRIPS that before proxying, so this
    # app sees its own root paths and has no other way to know the browser is a
    # directory deeper. Writing it into the page as <base href> is what pins the
    # console's relative asset and API URLs to the mount point rather than to
    # whatever path the request happened to arrive on.
    #
    # The header is client-controllable whenever this app is reachable directly,
    # and it decides where the browser fetches the console's own SCRIPT from — so
    # validating it is a security boundary, not tidiness. Only a plain absolute
    # path is accepted: one leading slash (never two, which is protocol-relative
    # and reads as a host), no scheme, no backslash, no traversal, a bounded
    # character set. Anything else is ignored, which simply leaves the console
    # behaving exactly as it does at a root origin.
    _MOUNT_PREFIX_RE = re.compile(r"\A/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*\Z")

    def _mount_prefix(request: Request) -> str:
        raw = (request.headers.get("x-forwarded-prefix") or "").strip()
        if not raw or raw == "/":
            return ""
        raw = raw.rstrip("/")
        if ".." in raw or not _MOUNT_PREFIX_RE.match(raw):
            return ""
        return raw

    @app.get("/{full_path:path}")
    def spa(full_path: str, request: Request):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        # Serve real root-level static files from dist (the logo, favicon, etc.)
        # that aren't under /assets — otherwise the catch-all would hand back
        # index.html and the <img> would 404. Resolve and confine to dist so a
        # crafted path can't escape it.
        if full_path:
            candidate = (_FRONTEND_DIST / full_path).resolve()
            try:
                candidate.relative_to(_FRONTEND_DIST.resolve())
                if candidate.is_file():
                    return FileResponse(candidate)
            except ValueError:
                pass
        index = _FRONTEND_DIST / "index.html"
        if index.exists():
            prefix = _mount_prefix(request)
            if not prefix:
                # no-store HERE TOO, not only on the proxied branch below. Every
                # bundle is content-hashed, so after a rebuild the names in a
                # cached index.html no longer exist and the page renders an empty
                # #root -- a blank console. The proxied branch has carried
                # no-store for a while; reached directly on :8800 this one did
                # not, so the same update could blank one and not the other. That
                # asymmetry is exactly what happened to SLEP, whose console had
                # no such header on any path.
                return FileResponse(index, headers={"Cache-Control": "no-store"})
            # <base> must precede the first relative URL in the head, and the
            # built index.html uses relative asset paths, so it goes straight
            # after <head>. With it, "./assets/x.js" resolves to
            # "<prefix>/assets/x.js" from ANY path the proxy serves this page at,
            # not only the one with a trailing slash.
            html = index.read_text(encoding="utf-8")
            if "<base " not in html:
                html = html.replace("<head>", f'<head>\n    <base href="{prefix}/">', 1)
            return HTMLResponse(html, headers={"Cache-Control": "no-store"})
        return JSONResponse({"detail": "frontend not built"}, status_code=404)
else:
    @app.get("/")
    def root_placeholder():
        return {
            "service": "Sysible Web GUI",
            "status": "frontend not built",
            "hint": "cd webgui/frontend && npm install && npm run build",
        }
