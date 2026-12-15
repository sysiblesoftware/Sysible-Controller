#!/usr/bin/env bash
# Sysible Controller container entrypoint — idempotent first-run bootstrap.
#
# Everything below is safe to run on EVERY start: it only creates what is
# missing on the /data volume, so restarts and image upgrades never rotate the
# TLS cert (which agents pin) or reset the database. After bootstrap it execs
# the CMD (supervisord), which runs the backend + web console.
set -euo pipefail

DATA="${SYSIBLE_DATA_DIR:-/data}"
CERT_DIR="${SYSIBLE_CERT_DIR:-$DATA/certs}"
RUN_DIR="${SYSIBLE_RUN_DIR:-$DATA/run}"
PORTAL_DIR="${SYSIBLE_PORTAL_FILES_DIR:-$DATA/portal_files}"
# No CERT_FILE/KEY_FILE/TRUST_FILE here any more: backend/tls_manager.py owns
# those paths, and a second copy of them in shell is how the SAN drifted.

log() { echo "[sysible-entrypoint] $*"; }

# 1) Persistent directory layout on the volume.
mkdir -p "$CERT_DIR" "$RUN_DIR" "$PORTAL_DIR/uploads" "$PORTAL_DIR/downloads"

# 2) TLS identity (only if absent — never rotate a pinned cert).
#
#    Minted by Python, NOT by openssl here, so the SAN is decided in exactly one
#    place. This block used to build `subjectAltName=...` in shell while every
#    later reissue built it in Python from required_cert_addresses(). Two lists,
#    maintained separately, and they drifted: the shell one did not carry the
#    compose service alias `controller`, which is the name co-located apps dial
#    (SYSIBLE_CONNECT_CONTROLLER_URL defaults to https://controller:9000). The
#    result was
#
#      certificate verify failed: Hostname mismatch, certificate is not valid
#      for 'controller'
#
#    so Sysible Connect could not import the fleet from the controller beside
#    it, reported as hosts showing in the Controller and never in Connect. It
#    looked like an auth fault for days because every probe used `curl -k`,
#    which skips precisely the check that was failing.
#
#    bootstrap_first_cert() creates a local CA and signs the server certificate
#    with it, so trust.crt is the CA. Agents pin the CA, and reissuing the
#    server certificate later -- for a new address, or on expiry -- no longer
#    invalidates a single agent's pin. That used to be a fleet-wide outage by
#    design, and it stranded a four-host fleet.
#
#    SYSIBLE_CONTROLLER_HOSTNAMES (comma-separated) adds public DNS names or IPs
#    the controller is reached by from outside the stack. More can be added
#    later from the web console (Settings -> Regenerate certificate).
if python3 -c '
import os, sys
sys.path.insert(0, "/app")
from backend import tls_manager
extra = [h.strip() for h in os.getenv("SYSIBLE_CONTROLLER_HOSTNAMES", "").split(",") if h.strip()]
made = tls_manager.bootstrap_first_cert(extra_hosts=extra)
print("issued" if made else "present")
' > /tmp/.sysible-tls-state 2>/tmp/.sysible-tls-err; then
  if [[ "$(cat /tmp/.sysible-tls-state)" == "issued" ]]; then
    log "issued a local CA and a server certificate signed by it."
    log "  agents pin the CA, so a later reissue does not require re-pinning them."
  else
    log "TLS certificate already present — leaving it in place."
  fi
else
  log "FATAL: could not create the TLS identity:"
  sed 's/^/  /' /tmp/.sysible-tls-err >&2
  exit 1
fi
rm -f /tmp/.sysible-tls-state /tmp/.sysible-tls-err

# 3) API key (backend <-> BFF/CLI). Honors SYSIBLE_API_KEY if set; else file.
python3 -c "from backend.auth import get_or_create_api_key; get_or_create_api_key()" \
  && log "API key ready ($SYSIBLE_API_KEY_FILE)."

# 4) Stable web-console cookie-signing secret (survives restarts, so sessions
#    aren't invalidated on every bounce). Exported for the webgui process.
SECRET_FILE="$RUN_DIR/webgui.secret"
if [[ -z "${SYSIBLE_WEBGUI_SECRET:-}" ]]; then
  if [[ ! -f "$SECRET_FILE" ]]; then
    python3 -c "import secrets; print(secrets.token_hex(32))" > "$SECRET_FILE"
    chmod 600 "$SECRET_FILE"
    log "generated web-console cookie secret."
  fi
  export SYSIBLE_WEBGUI_SECRET="$(cat "$SECRET_FILE")"
fi
# TLS is on, so the session cookie must be marked Secure.
export SYSIBLE_WEBGUI_HTTPS_ONLY=1

# 5) Initialise the DB. First-run admin is created in the BROWSER: on an empty
#    database the console shows a "create your administrator" screen
#    (/admin/setup), so the operator picks their own username + password — no
#    temp password anywhere. We ONLY pre-seed here for UNATTENDED installs, when
#    SYSIBLE_ADMIN_PASSWORD is set; otherwise nothing is seeded and the browser
#    setup wizard owns first-run.
ADMIN_USER="${SYSIBLE_ADMIN_USERNAME:-admin}"
seed_out="$(python3 - "$ADMIN_USER" "${SYSIBLE_ADMIN_PASSWORD:-}" <<'PY'
import sys
try:
    from backend.db import count_administrators, add_administrator  # imports run init_db()
    from backend import portal_auth
    user = sys.argv[1]
    supplied = sys.argv[2] if len(sys.argv) > 2 else ""
    if not supplied:
        print("wizard"); sys.exit(0)   # DB is initialised; browser setup owns first-run
    if count_administrators() != 0:
        print("exists"); sys.exit(0)
    salt, h = portal_auth.hash_password(supplied)
    # Operator-chosen password => no forced change (they picked it deliberately).
    add_administrator(user, h, salt, must_change_password=0,
                      created_by="container-entrypoint", role="superuser")
    print("created")
except Exception as e:
    sys.stderr.write("admin seed error: %s\n" % e)
    print("dberror")
PY
)"
status="$(printf '%s\n' "$seed_out" | sed -n 1p)"
case "$status" in
  created) log "pre-seeded superuser '$ADMIN_USER' from SYSIBLE_ADMIN_PASSWORD (browser setup skipped)." ;;
  wizard)  log "no admin seeded — open the console to create your administrator (first-run setup)." ;;
  exists)  log "administrators already exist — not seeding." ;;
  *)       log "WARNING: DB init/seed issue (see error above); check the controller logs." ;;
esac

log "bootstrap complete — starting services (backend :${SYSIBLE_BACKEND_PORT:-9000}, web console :${SYSIBLE_WEBGUI_PORT:-8800})."
exec "$@"
