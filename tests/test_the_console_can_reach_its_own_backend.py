"""The console pinned the LEAF as its CA bundle, and the CA migration broke it.

REPORTED as every page of the Controller console rendering correctly while
every panel on it said "Controller unreachable." and agent health read "status
unavailable".

The console is a BFF: the browser talks to it, and it talks to the backend on
:9000 over HTTPS, verifying with client.api._VERIFY -- which is SYSIBLE_CA_CERT.
The image shipped:

    Dockerfile:  SYSIBLE_CA_CERT=/data/certs/server.crt

That is the LEAF, and pinning it worked only while the leaf was self-signed and
therefore its own trust anchor. `certs --fix` migrated this install onto a local
CA, the leaf stopped being self-signed, and A CA-ISSUED LEAF CANNOT ANCHOR
ITSELF: OpenSSL looks for its issuer, does not find it in the bundle, and fails
every handshake with "unable to get local issuer certificate".

So the migration that fixed the fleet broke the console, in one container, at
the moment of the restart that made the new certificate live.

This is the third component to make the same mistake. agent_bundle shipped
server.crt as the agents' anchor; the agent's own enrollment hint named
server.crt; refresh_local_agent_trust() carries a paragraph warning that pinning
a CA-issued leaf "does not work at all" -- written while fixing the agent, and
not applied to the client. The first test below is the one that makes it
concrete: it stands up a real TLS server and tries both bundles, so the claim
is a measurement rather than a belief.

Run: pytest tests/test_the_console_can_reach_its_own_backend.py
"""
import http.server
import importlib
import os
import pathlib
import ssl
import subprocess
import threading

import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
API_SRC = (ROOT / "client" / "api.py").read_text()


@pytest.fixture(scope="module")
def ca_and_leaf(tmp_path_factory):
    """A real CA and a real leaf signed by it, as tls_manager now produces."""
    d = tmp_path_factory.mktemp("pki")
    ca, cak = d / "ca.crt", d / "ca.key"
    leaf, leafk, csr = d / "server.crt", d / "server.key", d / "leaf.csr"
    ext = d / "ext.cnf"
    ext.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(cak), "-out", str(ca), "-days", "1",
                    "-subj", "/CN=Sysible Controller Local CA"],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(leafk), "-out", str(csr),
                    "-subj", "/CN=localhost"],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca),
                    "-CAkey", str(cak), "-out", str(leaf), "-days", "1",
                    "-extfile", str(ext)],
                   check=True, capture_output=True, timeout=120)
    # trust.crt is the anchor; on this install that is the CA.
    (d / "trust.crt").write_bytes(ca.read_bytes())
    return d


@pytest.fixture(scope="module")
def backend(ca_and_leaf):
    """A TLS server presenting the leaf only, exactly as uvicorn does."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(ca_and_leaf / "server.crt"),
                        str(ca_and_leaf / "server.key"))
    srv = http.server.HTTPServer(("127.0.0.1", 0),
                                 http.server.SimpleHTTPRequestHandler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "https://localhost:%d/" % srv.server_address[1]
    srv.shutdown()


# --- the measurement -------------------------------------------------------

def test_pinning_the_leaf_cannot_verify_a_ca_issued_certificate(
        backend, ca_and_leaf):
    """THE REPORTED OUTAGE, as a handshake rather than an argument."""
    with pytest.raises(requests.exceptions.SSLError) as exc:
        requests.get(backend, verify=str(ca_and_leaf / "server.crt"), timeout=10)
    assert "unable to get local issuer certificate" in str(exc.value)


def test_pinning_the_trust_anchor_verifies_it(backend, ca_and_leaf):
    r = requests.get(backend, verify=str(ca_and_leaf / "trust.crt"), timeout=10)
    assert r.status_code == 200


# --- the two places that chose the wrong file ------------------------------

def test_the_image_pins_the_anchor_not_the_leaf():
    line = [l for l in DOCKERFILE.splitlines() if "SYSIBLE_CA_CERT=" in l]
    assert len(line) == 1, line
    assert "trust.crt" in line[0], (
        "SYSIBLE_CA_CERT must be the trust anchor; pinning server.crt makes "
        "every console round-trip fail the moment the leaf is CA-issued: " + line[0])


def test_the_client_default_prefers_the_anchor(tmp_path, monkeypatch):
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "server.crt").write_text("leaf")
    (certs / "trust.crt").write_text("anchor")
    monkeypatch.setenv("SYSIBLE_CERT_DIR", str(certs))
    monkeypatch.delenv("SYSIBLE_CA_CERT", raising=False)
    api = importlib.reload(importlib.import_module("client.api"))
    assert api._default_ca_cert().endswith("trust.crt")


def test_the_client_default_falls_back_when_there_is_no_anchor(
        tmp_path, monkeypatch):
    """An install old enough to predate trust.crt must keep working."""
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "server.crt").write_text("leaf")
    monkeypatch.setenv("SYSIBLE_CERT_DIR", str(certs))
    monkeypatch.delenv("SYSIBLE_CA_CERT", raising=False)
    api = importlib.reload(importlib.import_module("client.api"))
    assert api._default_ca_cert().endswith("server.crt")


def test_the_client_still_fails_closed_with_no_pin_at_all():
    """Falling back to the public CA store would drop pinning silently."""
    assert "_ALLOW_SYSTEM_CA" in API_SRC
    assert "FAIL CLOSED" in API_SRC


# --- the audit must see it --------------------------------------------------

def test_the_audit_reports_a_console_pinned_to_the_leaf(tmp_path, monkeypatch,
                                                        ca_and_leaf):
    tls = importlib.import_module("backend.tls_manager")
    ch = importlib.import_module("backend.cert_health")
    monkeypatch.setattr(tls, "CERT_DIR", ca_and_leaf)
    monkeypatch.setattr(tls, "CERT_FILE", ca_and_leaf / "server.crt")
    monkeypatch.setenv("SYSIBLE_CA_CERT", str(ca_and_leaf / "server.crt"))
    data = ch.report(config={})
    codes = {p["code"] for p in data["problems"]}
    assert "client_pin" in codes, data["problems"]
    detail = [p["detail"] for p in data["problems"] if p["code"] == "client_pin"][0]
    assert "Controller unreachable" in detail
    assert "trust.crt" in detail


def test_the_audit_is_satisfied_by_a_console_pinned_to_the_anchor(
        tmp_path, monkeypatch, ca_and_leaf):
    tls = importlib.import_module("backend.tls_manager")
    ch = importlib.import_module("backend.cert_health")
    monkeypatch.setattr(tls, "CERT_DIR", ca_and_leaf)
    monkeypatch.setattr(tls, "CERT_FILE", ca_and_leaf / "server.crt")
    monkeypatch.setenv("SYSIBLE_CA_CERT", str(ca_and_leaf / "trust.crt"))
    data = ch.report(config={})
    codes = {p["code"] for p in data["problems"]}
    assert "client_pin" not in codes, data["problems"]


def test_a_missing_console_pin_is_reported_not_ignored(monkeypatch, ca_and_leaf):
    """The client fails closed, so a missing file is a total outage, silently."""
    tls = importlib.import_module("backend.tls_manager")
    ch = importlib.import_module("backend.cert_health")
    monkeypatch.setattr(tls, "CERT_DIR", ca_and_leaf)
    monkeypatch.setattr(tls, "CERT_FILE", ca_and_leaf / "server.crt")
    monkeypatch.setenv("SYSIBLE_CA_CERT", str(ca_and_leaf / "nope.crt"))
    codes = {p["code"] for p in ch.report(config={})["problems"]}
    assert "client_pin" in codes


def test_reissuing_is_not_offered_as_the_remedy():
    """A wrong path is not repaired by rotating the certificate again."""
    ch = importlib.import_module("backend.cert_health")
    assert "client_pin" in ch.UNFIXABLE
