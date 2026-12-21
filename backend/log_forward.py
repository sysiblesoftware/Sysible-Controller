"""Forward the activity log to a syslog server.

Asked for as: "I should also be able to offload those logs to a syslog server
or something".

Why a forwarder and not a handler
---------------------------------
The obvious implementation is a logging handler wired into log_activity, and it
is the wrong one. The activity log is a tamper-evident hash chain, and writing
the row is the thing that must not fail: a syslog server that is down, slow, or
refusing a TLS handshake would then either block the operator's action or lose
the row. So nothing here runs inline. A background thread reads COMMITTED rows
by id and sends them, keeping a cursor, and a send that fails leaves the cursor
where it was so the row is retried rather than dropped.

That also makes the one guarantee worth having: rows leave in id order, exactly
once per successful send, and a restart resumes from the last row the collector
actually took. (At-least-once, not exactly-once: a send that succeeded on the
wire and failed before the cursor was saved is re-sent. A duplicate audit row at
the collector is recoverable; a missing one is not.)

What it does NOT claim
----------------------
A UDP send cannot fail. There is no acknowledgement, no connection and no error
to report, so "sent" over UDP means "handed to the kernel" and nothing more.
This module says so rather than reporting a delivery it cannot observe — and the
test action says it on screen, because "Test succeeded" against a wrong address
is exactly the kind of false assurance that makes an audit trail look fine until
somebody needs it.
"""
from __future__ import annotations

import json
import os
import socket
import ssl
import threading
import time

# RFC 5424 §6.2.1. Facility 13 is "log audit", which is what this is; severity 6
# is informational, which an attributed action also is. A deployment that wants
# these in a different bucket sets `facility`.
DEFAULT_FACILITY = 13
SEVERITY_INFO = 6

PROTOCOLS = ("udp", "tcp", "tls")
FORMATS = ("rfc5424", "rfc3164")
FRAMINGS = ("octet-counted", "newline")

DEFAULT_CONFIG = {
    "enabled": False,
    "host": "",
    "port": 514,
    "protocol": "udp",
    "format": "rfc5424",
    # RFC 6587 gives TCP two framings and collectors differ, so this is a
    # setting rather than a guess: octet counting is unambiguous, newline is
    # what a collector configured for plain text expects. Unused for UDP, where
    # the datagram boundary IS the frame.
    "framing": "octet-counted",
    "app_name": "sysible-controller",
    # Which classes of caller to forward. Empty means all of them. A SIEM that
    # only wants operator actions should not have to filter out the controller's
    # own read-only sweeps at the other end.
    "sources": [],
    "verify_tls": True,
    "ca_file": "",
}

# How often the forwarder looks for new rows, and how many it sends per pass.
POLL_SECONDS = float(os.getenv("SYSIBLE_SYSLOG_POLL_SECONDS", "5") or 5)
BATCH = int(os.getenv("SYSIBLE_SYSLOG_BATCH", "500") or 500)
CONNECT_TIMEOUT = float(os.getenv("SYSIBLE_SYSLOG_TIMEOUT", "10") or 10)
# After a failure, back off rather than hammering a down collector every 5s.
BACKOFF_MAX = float(os.getenv("SYSIBLE_SYSLOG_BACKOFF_MAX", "300") or 300)


class ForwardError(RuntimeError):
    """A send that did not happen, with a reason fit to show an operator."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def normalize(cfg) -> dict:
    """A stored config coerced to known values. Unknown keys are dropped and bad
    values fall back to the default rather than being persisted and then
    surprising the forwarder at 03:00."""
    out = dict(DEFAULT_CONFIG)
    src = cfg if isinstance(cfg, dict) else {}
    out["enabled"] = bool(src.get("enabled"))
    out["host"] = str(src.get("host") or "").strip()
    try:
        port = int(src.get("port") or DEFAULT_CONFIG["port"])
    except (TypeError, ValueError):
        port = DEFAULT_CONFIG["port"]
    out["port"] = port if 1 <= port <= 65535 else DEFAULT_CONFIG["port"]
    out["protocol"] = src.get("protocol") if src.get("protocol") in PROTOCOLS else "udp"
    out["format"] = src.get("format") if src.get("format") in FORMATS else "rfc5424"
    out["framing"] = src.get("framing") if src.get("framing") in FRAMINGS else "octet-counted"
    name = str(src.get("app_name") or DEFAULT_CONFIG["app_name"]).strip()
    # RFC 5424 bounds APP-NAME at 48 printable ASCII characters with no spaces.
    name = "".join(c for c in name if 33 <= ord(c) <= 126)[:48]
    out["app_name"] = name or DEFAULT_CONFIG["app_name"]
    from backend.db import ACTIVITY_SOURCES
    out["sources"] = sorted({s for s in (src.get("sources") or []) if s in ACTIVITY_SOURCES})
    out["verify_tls"] = bool(src.get("verify_tls", True))
    out["ca_file"] = str(src.get("ca_file") or "").strip()
    try:
        fac = int(src.get("facility", DEFAULT_FACILITY))
    except (TypeError, ValueError):
        fac = DEFAULT_FACILITY
    out["facility"] = fac if 0 <= fac <= 23 else DEFAULT_FACILITY
    return out


def validate(cfg: dict):
    """Refuse a config that cannot work, naming what is wrong. Checked on SAVE
    rather than discovered by a thread nobody is watching."""
    cfg = normalize(cfg)
    if not cfg["enabled"]:
        return cfg                       # nothing has to be valid while it is off
    if not cfg["host"]:
        raise ValueError("Enter the syslog server's hostname or address.")
    if cfg["protocol"] == "udp" and cfg["ca_file"]:
        raise ValueError("A CA file only applies to a TLS connection.")
    if cfg["ca_file"] and not os.path.exists(cfg["ca_file"]):
        raise ValueError(f"No such CA file on the controller: {cfg['ca_file']}")
    if cfg["protocol"] == "tls" and not cfg["verify_tls"] and not cfg["ca_file"]:
        # Allowed, because a private collector with a self-signed certificate is
        # a real deployment — but it is said out loud, not assumed.
        pass
    return cfg


# ---------------------------------------------------------------------------
# Message construction
# ---------------------------------------------------------------------------
def _sd_escape(v: str) -> str:
    """RFC 5424 §6.3.3: inside structured data, \\ " and ] are escaped."""
    return (str(v).replace("\\", "\\\\").replace('"', '\\"').replace("]", "\\]"))


def _nil(v):
    """RFC 5424 writes an absent value as '-', never as an empty field."""
    s = str(v or "").strip()
    return s if s else "-"


def _printable(v: str, limit: int) -> str:
    """One line, bounded. A newline inside a syslog MSG splits one audit record
    into two at the collector, and a tab-separated multi-line command is exactly
    the kind of value this log holds."""
    s = " ".join(str(v or "").split())
    return s[:limit]


def frame(row: dict, cfg: dict, hostname: str, now=None) -> bytes:
    """One activity row as a syslog message, ready to send.

    The human-readable MSG carries who/where/what, and (RFC 5424 only) the
    structured data carries the same fields discretely so a SIEM can key on them
    without parsing prose — including the row's id and chain hash, which are what
    let the collector's copy be reconciled against the controller's own
    tamper-evident chain.
    """
    pri = cfg.get("facility", DEFAULT_FACILITY) * 8 + SEVERITY_INFO
    ts = row.get("timestamp") or (now if now is not None else time.time())
    who = _printable(row.get("username"), 64) or "(unknown)"
    host = _printable(row.get("host"), 128)
    desc = _printable(row.get("description"), 400)
    cmd = _printable(row.get("command"), 800)
    source = row.get("source") or "api"
    msg = f"{who} {source}" + (f" on {host}" if host else "") + f": {desc}"
    if cmd:
        msg += f" | {cmd}"

    if cfg.get("format") == "rfc3164":
        # BSD syslog: no structured data, no timezone, a local-time stamp whose
        # day is space-padded. Offered because plenty of collectors still only
        # speak it; it cannot carry the row id, which is why 5424 is the default.
        stamp = time.strftime("%b %e %H:%M:%S", time.localtime(float(ts)))
        return f"<{pri}>{stamp} {hostname} {cfg['app_name']}: {msg}".encode(
            "utf-8", "replace")

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(float(ts)))
    frac = f"{float(ts) % 1:.6f}"[1:]       # ".123456"
    sd = (
        f'[sysible@0 id="{_sd_escape(row.get("id") or 0)}" '
        f'source="{_sd_escape(source)}" '
        f'user="{_sd_escape(who)}" '
        f'host="{_sd_escape(host)}" '
        f'entry_hash="{_sd_escape(row.get("entry_hash") or "")}"]'
    )
    header = (f"<{pri}>1 {stamp}{frac}Z {_nil(hostname)} {cfg['app_name']} "
              f"- activity {sd} ")
    # BOM marks the MSG as UTF-8 (RFC 5424 §6.4) so a collector does not have to
    # guess the encoding of a hostname or a command.
    return header.encode("ascii", "replace") + b"\xef\xbb\xbf" + msg.encode("utf-8", "replace")


def _framed(payload: bytes, cfg: dict) -> bytes:
    if cfg.get("framing") == "newline":
        return payload + b"\n"
    return str(len(payload)).encode("ascii") + b" " + payload      # RFC 6587 §3.4.1


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
def _connect(cfg: dict):
    host, port = cfg["host"], cfg["port"]
    if cfg["protocol"] == "udp":
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(CONNECT_TIMEOUT)
        # connect() on a datagram socket binds the peer so send() can report
        # ICMP port-unreachable on the NEXT send. It is not a handshake and
        # proves nothing about the collector being there.
        s.connect((host, port))
        return s
    s = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
    if cfg["protocol"] == "tls":
        if cfg.get("verify_tls", True):
            ctx = ssl.create_default_context(cafile=(cfg.get("ca_file") or None))
        else:
            # The operator asked for this explicitly and the console says what it
            # means. Not a fallback and never reached by accident.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(s, server_hostname=host)
    return s


def send_batch(rows, cfg: dict, hostname: str) -> int:
    """Send `rows` over one connection. Returns how many went out.

    Raises ForwardError naming the failure. The caller keeps its cursor on the
    LAST ROW SENT, so a batch that fails half way is resumed rather than
    restarted — a collector does not get the first half twice.
    """
    cfg = normalize(cfg)
    if not cfg["host"]:
        raise ForwardError("no syslog server is configured")
    sent = 0
    sock = None
    try:
        sock = _connect(cfg)
        for row in rows:
            payload = frame(row, cfg, hostname)
            if cfg["protocol"] == "udp":
                sock.send(payload)
            else:
                sock.sendall(_framed(payload, cfg))
            sent += 1
    except (OSError, ssl.SSLError) as e:
        raise ForwardError(f"{type(e).__name__}: {e}") from e
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return sent


def describe_delivery(cfg: dict, sent: int) -> str:
    """What a successful send actually proves. Shown to the operator verbatim."""
    cfg = normalize(cfg)
    if cfg["protocol"] == "udp":
        return (f"{sent} message(s) handed to the network over UDP. UDP has no "
                f"acknowledgement, so this does not prove the collector received "
                f"them — check {cfg['host']} to confirm.")
    return (f"{sent} message(s) accepted by {cfg['host']}:{cfg['port']} over "
            f"{cfg['protocol'].upper()}.")


# ---------------------------------------------------------------------------
# The forwarder
# ---------------------------------------------------------------------------
_started = False
_wake = threading.Event()


def wake():
    """Nudge the forwarder — used after a config change so a corrected address
    is tried at once instead of after the current backoff."""
    _wake.set()


def forward_once(hostname=None) -> dict:
    """One pass: read the rows the collector is owed and send them.

    Returns {"sent": n, "pending": bool, "error": str} and raises nothing: this
    runs on a background thread, and a thread that dies takes the whole offload
    with it silently.
    """
    from backend import db
    state = db.get_log_forwarding()
    cfg = normalize(state["config"])
    if not cfg["enabled"] or not cfg["host"]:
        return {"sent": 0, "pending": False, "error": ""}
    host = hostname or socket.gethostname()
    try:
        rows = db.activity_since(state["cursor_id"], BATCH,
                                 source=(",".join(cfg["sources"]) or None))
    except Exception as e:                      # noqa: BLE001 - a DB blip is not fatal
        return {"sent": 0, "pending": True, "error": f"could not read the log: {e}"}
    if not rows:
        return {"sent": 0, "pending": False, "error": ""}

    # Send one at a time so a failure half way through a batch still advances the
    # cursor over what DID leave. Sending the whole batch and failing at row 400
    # of 500 would otherwise re-send the first 399 on every retry, for ever, if
    # row 400 is the one the collector chokes on.
    sent, err = 0, ""
    sock = None
    try:
        sock = _connect(cfg)
        for row in rows:
            payload = frame(row, cfg, host)
            if cfg["protocol"] == "udp":
                sock.send(payload)
            else:
                sock.sendall(_framed(payload, cfg))
            sent += 1
    except (OSError, ssl.SSLError) as e:
        err = f"{type(e).__name__}: {e}"
    except Exception as e:                      # noqa: BLE001 - never kill the thread
        err = f"{type(e).__name__}: {e}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    if sent:
        try:
            db.record_forward_progress(rows[sent - 1]["id"], sent)
        except Exception as e:                  # noqa: BLE001
            # The rows went out but the cursor did not move: they will be sent
            # again. Say so rather than letting the duplicate look unexplained.
            err = (err + " | " if err else "") + f"could not save the cursor: {e}"
    if err:
        try:
            db.record_forward_error(err)
        except Exception:                       # noqa: BLE001
            pass
    return {"sent": sent, "pending": bool(err) or len(rows) == BATCH, "error": err}


def _loop():
    backoff = POLL_SECONDS
    while True:
        try:
            result = forward_once()
        except Exception:                       # noqa: BLE001 - belt and braces
            result = {"sent": 0, "pending": True, "error": "unexpected"}
        if result.get("error"):
            # A collector that is down must not be hammered every 5 seconds, and
            # a controller must not spend its night retrying. Doubling, capped.
            backoff = min(backoff * 2 if backoff else POLL_SECONDS, BACKOFF_MAX)
        elif result.get("pending"):
            backoff = 0.1                       # a full batch: keep draining
        else:
            backoff = POLL_SECONDS
        _wake.wait(timeout=max(backoff, 0.1))
        _wake.clear()


def start():
    """Start the forwarder once. Safe to call from app startup repeatedly."""
    global _started
    if _started:
        return False
    if os.getenv("SYSIBLE_DISABLE_BACKGROUND_LOOPS", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    _started = True
    threading.Thread(target=_loop, name="sysible-syslog-forward", daemon=True).start()
    return True
