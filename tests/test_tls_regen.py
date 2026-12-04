"""
Self-signed TLS regeneration on controller-address change.

When the controller's hostname/IP changes, the self-signed cert's SAN goes stale
and agents that verify it hit a hostname mismatch. These tests lock in that the
cert is regenerated with the new SAN — and that an imported PKI cert is never
clobbered.
"""
import logging
import threading
import time

import pytest
from cryptography import x509

from backend import tls_manager
import backend.db as db
from conftest import key_headers


@pytest.fixture(autouse=True)
def _clean_restart_record():
    """tls_manager records the last restart outcome in a module global (it has
    to outlive the request that scheduled the restart). Clear it around every
    test so one test's failed restart can't make another test's cert route
    report "the restart could not be confirmed"."""
    tls_manager._LAST_RESTART = None
    yield
    tls_manager._LAST_RESTART = None


@pytest.fixture
def tmp_certs(tmp_path, monkeypatch):
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    trust = tmp_path / "trust.crt"
    monkeypatch.setattr(tls_manager, "CERT_DIR", tmp_path)
    monkeypatch.setattr(tls_manager, "CERT_FILE", cert)
    monkeypatch.setattr(tls_manager, "KEY_FILE", key)
    monkeypatch.setattr(tls_manager, "TRUST_FILE", trust)
    return cert, key, trust


def _san(cert_path):
    c = x509.load_pem_x509_certificate(cert_path.read_bytes())
    ext = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = list(ext.get_values_for_type(x509.DNSName))
    ips = [str(i) for i in ext.get_values_for_type(x509.IPAddress)]
    return dns, ips


# ---------------------------------------------------------------------------
# The primitive
# ---------------------------------------------------------------------------
def test_regenerate_covers_hostname_and_ip(tmp_certs):
    cert, key, trust = tmp_certs
    tls_manager.regenerate_self_signed(hostnames=["ctrl.corp.example", "10.5.5.5"])
    dns, ips = _san(cert)
    assert "ctrl.corp.example" in dns
    assert "10.5.5.5" in ips
    # localhost/loopback always retained so local health checks keep working.
    assert "localhost" in dns and "127.0.0.1" in ips
    # trust bundle == the self-signed leaf; key is 0600.
    assert trust.read_bytes() == cert.read_bytes()
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    assert tls_manager.current_is_self_signed() is True


def test_regenerate_classifies_numeric_as_ip_not_dns(tmp_certs):
    cert, _, _ = tmp_certs
    tls_manager.regenerate_self_signed(hostnames=["192.168.1.50"])
    dns, ips = _san(cert)
    assert "192.168.1.50" in ips and "192.168.1.50" not in dns


def test_tls_info_exposes_sha256_fingerprint(tmp_certs):
    """get_tls_info surfaces a colon-hex SHA-256 fingerprint matching the DER of the
    serving cert (the value an admin reads out-of-band for TOFU verification)."""
    import hashlib
    from cryptography.hazmat.primitives import serialization
    cert, _, _ = tmp_certs
    tls_manager.regenerate_self_signed(hostnames=["ctrl.corp.example"])
    info = tls_manager.get_tls_info()
    fp = info.get("sha256_fingerprint")
    assert fp and fp == fp.upper()
    assert len(fp.split(":")) == 32          # 32 bytes, colon-separated
    leaf = tls_manager._load_cert(cert.read_bytes())
    expected = hashlib.sha256(leaf.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    assert fp.replace(":", "") == expected


# ---------------------------------------------------------------------------
# Config-change endpoint triggers regeneration
# ---------------------------------------------------------------------------
def test_config_change_flags_cert_stale_without_touching_live_cert(controller, superuser_headers, tmp_certs):
    cert, _, _ = tmp_certs
    # Seed a starting self-signed cert for a known address (IP-only config).
    tls_manager.regenerate_self_signed(ips=["192.168.1.50"])
    r = controller.post("/controller-config", headers=superuser_headers, json={
        "hostname": "", "ip": "192.168.1.60", "address_mode": "ip", "port": 9000,
    })
    assert r.status_code == 200
    body = r.json()
    # An address change must NOT rewrite the LIVE cert: uvicorn keeps serving the
    # old cert until a restart, so overwriting the served/pinned file now would
    # leave every TLS client (the console over loopback, agents pinning
    # server.crt) verifying the still-served old cert against the new one and
    # failing the handshake (the HTTPSConnectionPool bug). It just flags staleness;
    # the restart-bearing regenerate action applies the new cert.
    assert body.get("cert_regenerated") is not True
    assert body.get("cert_stale") is True and body.get("cert_note")
    _, ips = _san(cert)
    assert "192.168.1.50" in ips and "192.168.1.60" not in ips   # live cert untouched


def test_unchanged_address_does_not_regenerate(controller, superuser_headers, tmp_certs):
    tls_manager.regenerate_self_signed(ips=["192.168.1.70"])
    db.set_controller_config("", "192.168.1.70", "ip", 9000)
    r = controller.post("/controller-config", headers=superuser_headers, json={
        "hostname": "", "ip": "192.168.1.70", "address_mode": "ip", "port": 9000,
    })
    assert r.status_code == 200
    assert "cert_regenerated" not in r.json()   # address didn't change


def test_regenerate_endpoint_on_demand(controller, superuser_headers, tmp_certs, monkeypatch):
    # The on-demand button: regenerate for the CURRENT address even though the
    # config was already saved at that value (the auto-on-change path wouldn't fire).
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    cert, _, _ = tmp_certs
    tls_manager.regenerate_self_signed(ips=["192.168.1.80"])
    db.set_controller_config("", "192.168.1.90", "ip", 9000)
    r = controller.post("/controller-config/tls/regenerate-self-signed", headers=superuser_headers)
    assert r.status_code == 200 and r.json().get("restarting") is True
    _, ips = _san(cert)
    assert "192.168.1.90" in ips and "192.168.1.80" not in ips


def test_regenerate_endpoint_covers_current_nic_when_saved_ip_is_stale(
    controller, superuser_headers, tmp_certs, monkeypatch
):
    # The DHCP-lease-changed case the user hit: the saved config IP no longer
    # matches the box's live NIC, so a cert built from the saved value alone
    # omits the real address and "Regenerate" appears to do nothing. The route
    # must union the saved address with the CURRENT NIC IPs so the reissued cert
    # actually covers where the controller answers now.
    import backend.app as app_module
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "detect_local_ips", lambda: ["192.168.1.250"])
    cert, _, _ = tmp_certs
    tls_manager.regenerate_self_signed(ips=["10.0.0.1"])
    db.set_controller_config("", "192.168.1.90", "ip", 9000)   # stale saved lease
    r = controller.post("/controller-config/tls/regenerate-self-signed", headers=superuser_headers)
    assert r.status_code == 200 and r.json().get("restarting") is True
    _, ips = _san(cert)
    assert "192.168.1.90" in ips    # admin's saved address is preserved
    assert "192.168.1.250" in ips   # ...and the current NIC IP is now covered
    assert set(r.json().get("addresses", [])) >= {"192.168.1.90", "192.168.1.250"}


def test_regenerate_endpoint_refuses_pki(controller, superuser_headers, tmp_certs, monkeypatch):
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(tls_manager, "current_is_self_signed", lambda: False)
    db.set_controller_config("x.example", "", "hostname", 9000)
    r = controller.post("/controller-config/tls/regenerate-self-signed", headers=superuser_headers)
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Restart must survive the backend's own cgroup teardown
# ---------------------------------------------------------------------------
def test_restart_backend_uses_detached_timer(monkeypatch):
    # A cert regen is useless if the restart that picks it up runs inside
    # sysible-backend's own cgroup — systemd kills the restarter along with
    # the service and it never comes back. Lock in that we schedule the
    # restart through a detached systemd-run timer instead.
    calls = []
    done = threading.Event()

    def fake_call(args, **kw):
        calls.append(list(args))
        done.set()
        return 0

    def fake_popen(*a, **k):
        calls.append(("POPEN", a, k))
        done.set()

    monkeypatch.setattr(tls_manager.subprocess, "call", fake_call)
    monkeypatch.setattr(tls_manager.subprocess, "Popen", fake_popen)

    tls_manager.restart_backend(delay_seconds=0)
    assert done.wait(timeout=5), "restart thread never fired"
    assert calls[0][0] == "systemd-run"
    assert "systemctl" in calls[0] and "restart" in calls[0]
    assert calls[0][-1] == tls_manager.SERVICE_NAME
    # systemd-run succeeded, so the in-cgroup Popen fallback must NOT run.
    assert not any(c[0] == "POPEN" for c in calls)


def test_restart_backend_falls_back_without_systemd_run(monkeypatch):
    # Hosts without systemd-run still get restarted, detached into a new
    # session so the client isn't a direct child of the dying uvicorn.
    calls = []
    done = threading.Event()

    def fake_call(args, **kw):
        raise FileNotFoundError("systemd-run missing")

    def fake_popen(args, **kw):
        calls.append((list(args), kw))
        done.set()

    monkeypatch.setattr(tls_manager.subprocess, "call", fake_call)
    monkeypatch.setattr(tls_manager.subprocess, "Popen", fake_popen)

    tls_manager.restart_backend(delay_seconds=0)
    assert done.wait(timeout=5), "fallback restart never fired"
    args, kw = calls[0]
    assert args == ["systemctl", "restart", tls_manager.SERVICE_NAME]
    assert kw.get("start_new_session") is True


def test_pki_cert_is_not_clobbered(controller, superuser_headers, tmp_certs, monkeypatch):
    # If a custom (non-self-signed) cert is installed, an address change must NOT
    # regenerate over it — only surface a note.
    monkeypatch.setattr(tls_manager, "current_is_self_signed", lambda: False)
    db.set_controller_config("", "192.168.1.100", "ip", 9000)
    r = controller.post("/controller-config", headers=superuser_headers, json={
        "hostname": "", "ip": "192.168.1.101", "address_mode": "ip", "port": 9000,
    })
    assert r.status_code == 200
    body = r.json()
    assert body.get("cert_regenerated") is not True
    assert "PKI" in (body.get("cert_note") or "")


def test_refresh_local_agent_trust_repins_and_bounces_local_agent(tmp_certs, monkeypatch):
    # A rotated self-signed cert invalidates the local self-agent's pin, dropping
    # the controller from its own fleet. refresh_local_agent_trust must repin the
    # new leaf and bounce sysible-agent WHEN a local agent exists — and no-op (no
    # write, no restart) when one doesn't.
    import subprocess
    cert, _, _ = tmp_certs
    tls_manager.regenerate_self_signed(ips=["192.168.8.228"])
    pin = cert.parent / "pin" / "controller.crt"
    monkeypatch.setattr(tls_manager, "_AGENT_PINNED_CERT", str(pin))
    restarts = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: restarts.append(a[0]) or type("P", (), {})())

    # No local agent installed -> no-op.
    monkeypatch.setattr(tls_manager.os.path, "exists", lambda p: False if p == "/opt/sysible-agent/agent.py" else True)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())
    assert tls_manager.refresh_local_agent_trust() is False
    assert not pin.exists() and not restarts

    # Local agent present -> repin + restart.
    monkeypatch.setattr(tls_manager.os.path, "exists", lambda p: True)
    assert tls_manager.refresh_local_agent_trust() is True
    assert pin.exists() and pin.read_bytes() == tls_manager.CERT_FILE.read_bytes()
    assert any("sysible-agent.service" in " ".join(c) for c in restarts)


def _wait_for(predicate, timeout=5.0):
    """Poll until predicate returns something truthy (the restart runs on a
    background thread, so there is nothing to join on)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = predicate()
        if got:
            return got
        time.sleep(0.01)
    return None


def test_restart_backend_logs_when_every_path_fails(monkeypatch, caplog):
    """A restart with NO working path must be loud, not silent.

    The incident this guards: a cert was reissued, every pin was updated to the
    new one, the restart silently did not happen, the controller kept serving
    the OLD cert, and a four-host enrolment failed 0/4 on a certificate
    mismatch the "fix" had created. Every branch of _do_restart swallowed its
    failure (`rc` ignored, `except OSError: pass`), so nothing was logged and
    no caller could tell the restart had not happened.
    """
    # Every path fails: supervisorctl AND systemd-run return non-zero (so this
    # holds whether or not the container branch runs), and the last-ditch
    # in-cgroup systemctl can't even be spawned.
    monkeypatch.setattr(tls_manager.subprocess, "call", lambda args, **kw: 7)

    def no_systemctl(args, **kw):
        raise OSError("systemctl: command not found")

    monkeypatch.setattr(tls_manager.subprocess, "Popen", no_systemctl)

    with caplog.at_level(logging.DEBUG, logger="sysible.tls"):
        tls_manager.restart_backend(delay_seconds=0)
        errors = _wait_for(
            lambda: [r for r in caplog.records if r.levelno >= logging.ERROR]
        )
        assert errors, (
            "a restart whose every path failed was SILENT — nothing logged at "
            "ERROR, so the controller goes on serving the old cert with no trace"
        )
        text = "\n".join(r.getMessage() for r in caplog.records)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]

    # Each failed path says which it was and why (rc, or the exception).
    assert warnings, "no per-path WARNING for the failed restart attempts"
    assert any("systemd-run" in r.getMessage() for r in warnings)
    assert "7" in text, "the non-zero return code is not in the log"
    assert "systemctl: command not found" in text, "the exception is not in the log"
    # The overall ERROR names the service that did not come back.
    assert any(tls_manager.SERVICE_NAME in r.getMessage() for r in errors)


def test_restart_outcome_is_readable_by_callers(monkeypatch):
    """The failure has to be readable, not just greppable: a caller that
    reissued a cert needs to be able to say "the restart could not be
    confirmed" instead of reporting a flat success."""
    monkeypatch.setattr(tls_manager.subprocess, "call", lambda args, **kw: 7)
    monkeypatch.setattr(
        tls_manager.subprocess, "Popen",
        lambda args, **kw: (_ for _ in ()).throw(OSError("nope")),
    )

    # Scheduling is recorded synchronously, before the thread has run, so the
    # route never has to block on an asynchronous restart to learn anything.
    rec = tls_manager.restart_backend(delay_seconds=0)
    assert rec and rec.get("state") == "scheduled"

    failed = _wait_for(
        lambda: (tls_manager.last_restart_status() or {}).get("state") == "failed"
    )
    assert failed, "the failed restart left no readable outcome behind"
    status = tls_manager.last_restart_status()
    assert status.get("detail"), "no reason recorded for the failed restart"
    assert status.get("at"), "no timestamp recorded for the failed restart"
    # A live process whose last restart is recorded as failed is proof the
    # restart did not happen — a successful one would have killed us.
    assert tls_manager.restart_unconfirmed() is True


def test_regenerate_route_admits_an_unconfirmed_restart(
    controller, superuser_headers, tmp_certs, monkeypatch
):
    """Reissuing a cert when the previous restart is known to have failed must
    not report a flat success — that is exactly how the old cert kept being
    served while the console said everything was fine."""
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(tls_manager, "restart_unconfirmed", lambda: True)
    tls_manager.regenerate_self_signed(ips=["192.168.1.80"])
    db.set_controller_config("", "192.168.1.90", "ip", 9000)

    r = controller.post(
        "/controller-config/tls/regenerate-self-signed", headers=superuser_headers
    )
    assert r.status_code == 200
    body = r.json()
    assert body.get("restart_confirmed") is False
    assert "could not be confirmed" in (body.get("message") or "").lower()
