"""
Self-signed TLS regeneration on controller-address change.

When the controller's hostname/IP changes, the self-signed cert's SAN goes stale
and agents that verify it hit a hostname mismatch. These tests lock in that the
cert is regenerated with the new SAN — and that an imported PKI cert is never
clobbered.
"""
import threading

import pytest
from cryptography import x509

from backend import tls_manager
import backend.db as db
from conftest import key_headers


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
    # THE TRUST BUNDLE IS THE CA, NOT THE LEAF. This assertion used to read
    # `trust.read_bytes() == cert.read_bytes()`, which pinned the defect: while
    # the anchor WAS the leaf, every reissue invalidated every agent's pin at
    # once, and widening a SAN was a fleet-wide outage.
    assert trust.read_bytes() != cert.read_bytes(), \
        "the anchor is the leaf again -- reissuing would strand every agent"
    assert trust.read_bytes() == tls_manager.ca_cert_path().read_bytes()
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    assert oct(tls_manager.ca_key_path().stat().st_mode & 0o777) == "0o600", \
        "the CA key signs this controller's identity; it is not world-readable"
    # Not self-signed any more -- the CA signed it -- but still OURS to reissue,
    # which is the question every caller was really asking.
    assert tls_manager.current_is_self_signed() is False
    assert tls_manager.current_is_ours_to_reissue() is True
    from cryptography import x509 as _x509
    assert tls_manager.is_signed_by_local_ca(
        _x509.load_pem_x509_certificate(cert.read_bytes())), \
        "the served cert is not actually signed by the local CA"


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
    # Patched on agent_bundle, not on backend.app: this union is now
    # agent_bundle.required_cert_addresses(), shared with `sysiblectl certs` so
    # the checker and the issuer cannot drift about what the cert must cover.
    # backend.app still imports detect_local_ips for other routes, so patching
    # it there silently stopped reaching this one.
    import backend.agent_bundle as ab
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(ab, "detect_local_ips", lambda: ["192.168.1.250"])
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
    monkeypatch.setattr(tls_manager, "current_is_ours_to_reissue", lambda: False)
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
    monkeypatch.setattr(tls_manager, "current_is_ours_to_reissue", lambda: False)
    db.set_controller_config("", "192.168.1.100", "ip", 9000)
    r = controller.post("/controller-config", headers=superuser_headers, json={
        "hostname": "", "ip": "192.168.1.101", "address_mode": "ip", "port": 9000,
    })
    assert r.status_code == 200
    body = r.json()
    assert body.get("cert_regenerated") is not True
    assert "PKI" in (body.get("cert_note") or "")


def test_refresh_local_agent_trust_repins_and_bounces_local_agent(tmp_certs, monkeypatch):
    """Reissuing used to drop the controller out of its own fleet; this repins
    the local self-agent in place. It must no-op when no agent is installed.

    IT WRITES THE TRUST ANCHOR, NOT THE LEAF. This used to assert
    `pin == CERT_FILE`, which was right only while the anchor WAS the leaf.
    Pinning a CA-issued leaf does not work at all -- the leaf is not self-signed
    and cannot anchor itself, so OpenSSL looks for an issuer it has not got --
    which would have recreated the very outage this function prevents, on the
    controller's own agent, the first time anyone migrated.

    It also patches tls_manager's own helpers rather than os.path.exists. The
    previous version replaced the GLOBAL os.path.exists with `lambda p: True`,
    which is not confined to the function under test: for the duration of this
    test every existence check anywhere in the process answered yes.
    """
    cert, _, _ = tmp_certs
    tls_manager.reissue_server_cert(ips=["192.168.8.228"])
    pin = cert.parent / "pin" / "controller.crt"
    monkeypatch.setattr(tls_manager, "_AGENT_PINNED_CERT", str(pin))
    restarts = []
    monkeypatch.setattr(tls_manager, "_bounce_local_agent",
                        lambda: restarts.append("sysible-agent.service"))

    # No local agent installed -> no write, no restart.
    monkeypatch.setattr(tls_manager, "_local_agent_installed", lambda: False)
    assert tls_manager.refresh_local_agent_trust() is False
    assert not pin.exists() and not restarts

    # Local agent present -> repin with the ANCHOR + restart.
    monkeypatch.setattr(tls_manager, "_local_agent_installed", lambda: True)
    assert tls_manager.refresh_local_agent_trust() is True
    assert pin.exists()
    assert pin.read_bytes() == tls_manager.trust_bundle_bytes()
    assert pin.read_bytes() == tls_manager.ca_cert_path().read_bytes()
    assert pin.read_bytes() != tls_manager.CERT_FILE.read_bytes(), \
        "it wrote the leaf, which cannot anchor itself"
    assert restarts == ["sysible-agent.service"]
