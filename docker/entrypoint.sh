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
CERT_FILE="$CERT_DIR/server.crt"
KEY_FILE="$CERT_DIR/server.key"
TRUST_FILE="$CERT_DIR/trust.crt"

log() { echo "[sysible-entrypoint] $*"; }

# 1) Persistent directory layout on the volume.
mkdir -p "$CERT_DIR" "$RUN_DIR" "$PORTAL_DIR/uploads" "$PORTAL_DIR/downloads"

# 2) Self-signed TLS certificate (only if absent — never rotate a pinned cert).
#    SAN covers localhost + the container hostname, plus any public DNS/IPs the
#    operator lists in SYSIBLE_CONTROLLER_HOSTNAMES (comma-separated) so agents
#    reaching the controller by its host address pass verification. More can be
#    added later from the web console (Settings -> Regenerate certificate).
if [[ ! -f "$CERT_FILE" || ! -f "$KEY_FILE" ]]; then
  log "generating self-signed TLS certificate..."
  SAN="DNS:localhost,IP:127.0.0.1,DNS:$(hostname)"
  # container's own IP(s)
  for ip in $(hostname -i 2>/dev/null || true); do
    case "$ip" in *:*) SAN="$SAN,IP:$ip";; *.*) SAN="$SAN,IP:$ip";; esac
  done
  # OPERATOR-SUPPLIED ADDRESSES, FROM EITHER VARIABLE.
  #
  # Two env vars have always meant "the address agents actually reach this
  # controller at", read by different halves of the product:
  #
  #   SYSIBLE_CONTROLLER_HOSTNAMES  only here, for this cert's SAN
  #   SYSIBLE_CONTROLLER_ADDR       only in the backend, for what agent
  #                                 bundles advertise (agent_bundle._advertised_addr)
  #
  # Both default to empty in docker-compose.yml. Set ADDR and not HOSTNAMES --
  # the natural thing to do, since ADDR is what the console talks about -- and
  # every agent is told to dial an address this certificate does not cover. The
  # agent then fails verification forever, which reads as "the agent will not
  # check in" and cost a fleet several rounds of re-copying certs that could
  # never have worked. Reading both means setting either one is enough.
  for _src in "${SYSIBLE_CONTROLLER_HOSTNAMES:-}" "${SYSIBLE_CONTROLLER_ADDR:-}"; do
  if [[ -n "$_src" ]]; then
    IFS=',' read -ra _extra <<< "$_src"
    for h in "${_extra[@]}"; do
      h="$(echo "$h" | xargs)"; [[ -z "$h" ]] && continue
      # Strip a scheme/port if the operator pasted a URL into ADDR.
      h="${h#*://}"; h="${h%%/*}"; h="${h%%:[0-9]*}"
      [[ -z "$h" ]] && continue
      case ",$SAN," in *",IP:$h,"*|*",DNS:$h,"*) continue;; esac
      if [[ "$h" =~ ^[0-9.]+$ || "$h" == *:* ]]; then SAN="$SAN,IP:$h"; else SAN="$SAN,DNS:$h"; fi
    done
  fi
  done
  # A CONTAINER WITH NO ADVERTISED ADDRESS CANNOT SERVE ANY REMOTE AGENT, and
  # said nothing about it. The SAN is then localhost, 127.0.0.1, the container
  # hostname and a 172.x bridge address -- none of which a managed host can
  # either route to or verify. Better to say it once, loudly, at the only moment
  # anyone is reading this log.
  if [[ -z "${SYSIBLE_CONTROLLER_HOSTNAMES:-}" && -z "${SYSIBLE_CONTROLLER_ADDR:-}" ]]; then
    log "WARNING: neither SYSIBLE_CONTROLLER_ADDR nor SYSIBLE_CONTROLLER_HOSTNAMES is set."
    log "WARNING: this certificate covers only localhost and this container's own"
    log "WARNING: addresses, so NO remote agent will be able to verify it. Set"
    log "WARNING: SYSIBLE_CONTROLLER_ADDR to the address agents dial (the Docker"
    log "WARNING: host's LAN IP or DNS name), then regenerate the certificate from"
    log "WARNING: Settings -> TLS and re-trust the agents."
  fi
  log "certificate SAN: $SAN"
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "$KEY_FILE" -out "$CERT_FILE" -days 3650 \
    -subj "/CN=sysible-controller" -addext "subjectAltName=$SAN"
  chmod 600 "$KEY_FILE"; chmod 644 "$CERT_FILE"
else
  log "TLS certificate already present — leaving it in place."
fi
# trust anchor for agent pinning (self-signed leaf is its own anchor).
[[ -f "$CERT_FILE" && ! -f "$TRUST_FILE" ]] && { cp -f "$CERT_FILE" "$TRUST_FILE"; chmod 644 "$TRUST_FILE"; }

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
