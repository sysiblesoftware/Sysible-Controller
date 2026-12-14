"""A TLS certificate that cannot authenticate the address agents are told to call.

THE BUG. The cert and the address are decided in two different places and
nothing reconciled them:

    docker/entrypoint.sh      SAN = localhost, 127.0.0.1, $(hostname), the
                              container's own docker-bridge IPs
    Controller Configuration  the address baked into every agent bundle --
                              the HOST's address, never any of the above

Every surface reported health. The cert was valid and self-signed, the config
was saved, the console worked (it connects as `controller`, which IS in the
SAN), and the agent bundle downloaded without complaint. Then every remote
agent installed cleanly, failed the TLS name check against the certificate it
had been told to pin, and crash-looped for ever. It was reported as "0/4
enrolled", four times, on four distributions -- and the word "certificate"
appeared nowhere in the product, so the search went to Ansible, to SSH, to
systemd, and to the agent's own code first.

Three copies of that cert are pinned independently -- the controller's own
trust.crt (handed to every new bundle), SLEP's per-connection copy, and this
host's agent at /etc/sysible/controller.crt -- and a self-signed rotation
invalidates all three BY DESIGN. So "click Regenerate" traded one broken state
for another: it fixed the SAN and broke SLEP, whose pin was now the old cert.

These tests cover the whole path: the audit (backend/cert_health.py), the one
shared definition of what the cert must cover (so the checker and the issuer
cannot drift), and `sysiblectl certs [--fix]`, driven with a fake docker.
"""
import contextlib
import datetime
import os
import re
import shutil
import socket
import ssl
import subprocess
import textwrap
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")

from backend import agent_bundle, cert_health, tls_manager   # noqa: E402

# The real thing, from the user's own host: address_mode "ip" with the host's
# LAN address, and a cert minted inside the container that cannot cover it.
HOST_ADDR = "172.16.100.135"
CONFIG = {"address_mode": "ip", "ip": HOST_ADDR, "port": 9000}


@pytest.fixture
def certs(tmp_path, monkeypatch):
    """Point every cert path at tmp_path, and mint whatever SAN a test wants."""
    d = tmp_path / "certs"
    d.mkdir()
    for mod in (tls_manager, agent_bundle):
        monkeypatch.setattr(mod, "CERT_FILE", d / "server.crt", raising=False)
        monkeypatch.setattr(mod, "TRUST_FILE", d / "trust.crt", raising=False)
    monkeypatch.setattr(tls_manager, "CERT_DIR", d, raising=False)
    monkeypatch.setattr(tls_manager, "KEY_FILE", d / "server.key", raising=False)
    # Nothing in these tests may restart a backend or touch a real agent.
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(tls_manager, "refresh_local_agent_trust", lambda: False)
    # detect_local_ips() reads a baked-in env var; pin it so "required" is
    # predictable and no test depends on the machine it runs on.
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])
    monkeypatch.delenv("SYSIBLE_TLS_HOSTS", raising=False)
    return d


def mint_foreign(hostnames=("ctrl.corp.example",)):
    """Install a certificate issued by SOMEONE ELSE'S CA.

    What an admin's imported PKI certificate actually is, and what the refusals
    below are for. The previous versions of those tests monkeypatched
    current_is_self_signed() to return False, which meant they exercised the
    stub and never the predicate -- so a predicate that answered "yes, mine" for
    a real PKI cert would have passed them while clobbering the admin's
    certificate in production.

    Self-signed would NOT do here: a self-signed leaf is legacy-ours by
    definition. It has to be signed by a foreign CA.
    """
    from datetime import timedelta
    from cryptography import x509 as _x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = tls_manager._utcnow()
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = _x509.Name([_x509.NameAttribute(NameOID.COMMON_NAME, "Corp Issuing CA")])
    ca = (_x509.CertificateBuilder()
          .subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key())
          .serial_number(_x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1))
          .not_valid_after(now + timedelta(days=3650))
          .add_extension(_x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .sign(ca_key, hashes.SHA256()))

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (_x509.CertificateBuilder()
            .subject_name(_x509.Name([
                _x509.NameAttribute(NameOID.COMMON_NAME, "controller.corp.example")]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(_x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(_x509.SubjectAlternativeName(
                [_x509.DNSName(h) for h in hostnames]), critical=False)
            .add_extension(_x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(ca_key, hashes.SHA256()))

    tls_manager.CERT_FILE.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    tls_manager.KEY_FILE.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    # trust.crt is the issuing CA, which is what an admin would install.
    tls_manager.TRUST_FILE.write_bytes(ca.public_bytes(serialization.Encoding.PEM))


def mint(hostnames=(), ips=(), in_stack=True):
    """Mint a cert with the given SAN.

    in_stack defaults True because EVERY cert this controller issues must now
    cover the compose service alias and container name -- a cert without them
    fails verification for every co-located app, which is the whole of
    tests/test_the_cert_covers_the_name_the_stack_dials.py. A test that wants a
    deficient cert says so with in_stack=False.
    """
    names = list(hostnames)
    if in_stack:
        names += [n for n in agent_bundle.IN_STACK_NAMES if n not in names]
    tls_manager.regenerate_self_signed(hostnames=names, ips=list(ips))


# --------------------------------------------------------------- the audit
def test_the_address_agents_are_told_to_call_must_be_in_the_certificate(certs):
    """The exact production failure: a container-minted SAN and a host address."""
    mint(hostnames=["4bd0f2b1c3aa"], ips=["172.17.0.4"])
    r = cert_health.report(CONFIG)
    codes = [p["code"] for p in r["problems"]]
    assert "bundle_uncovered" in codes, r["problems"]
    detail = next(p["detail"] for p in r["problems"] if p["code"] == "bundle_uncovered")
    # It must NAME the address. "TLS error" is what the operator already had.
    assert HOST_ADDR in detail
    assert "install" in detail and "TLS name check" in detail


def test_a_certificate_that_covers_the_address_is_reported_clean(certs):
    mint(ips=[HOST_ADDR])
    r = cert_health.report(CONFIG)
    assert r["problems"] == [], r["problems"]
    assert r["installed"] is True
    assert HOST_ADDR in r["san_ips"]


def test_a_legacy_hostname_config_is_checked_by_the_ip_a_bundle_really_carries(certs):
    """Bundles are IP-ONLY by design -- baking in a hostname assumes DNS on every
    managed host, which is what strands agents after a rename. A legacy
    "hostname" config is migrated to its stored IP, so the IP is what the cert
    has to cover; checking the hostname instead would clear a broken cert."""
    cfg = {"address_mode": "hostname", "hostname": "ctl.example.test",
           "ip": HOST_ADDR, "port": 9000}
    assert agent_bundle.bundle_addresses(cfg) == [HOST_ADDR]
    mint(hostnames=["ctl.example.test"])          # covers the NAME, not the IP
    codes = [p["code"] for p in cert_health.report(cfg)["problems"]]
    assert "bundle_uncovered" in codes, codes
    mint(ips=[HOST_ADDR])
    assert cert_health.report(cfg)["problems"] == []


def test_no_certificate_at_all_is_said_plainly(certs):
    r = cert_health.report(CONFIG)
    assert r["installed"] is False
    assert [p["code"] for p in r["problems"]] == ["no_cert"]
    # And the renderer must not pretend the rest of the report is meaningful.
    lines = cert_health.render(r).splitlines()
    assert lines[0].startswith("BAD\t")
    assert lines[-1] == "COUNT\t1"


def test_a_trust_anchor_that_no_longer_matches_the_served_cert_is_found(certs):
    """Both files parse perfectly; new agents pin a cert that is no longer served."""
    mint(ips=[HOST_ADDR])
    served = (certs / "server.crt").read_bytes()
    mint(ips=[HOST_ADDR])                      # rotate, then put the OLD one back
    (certs / "trust.crt").write_bytes(served)   # as the anchor agents are handed
    codes = [p["code"] for p in cert_health.report(CONFIG)["problems"]]
    assert "stale_trust" in codes, codes


# ------------------------------------------- what is actually ON THE WIRE ---
#
# Every check above compares files to each other. uvicorn loads its certificate
# once, at start, so a reissue whose restart silently did not happen leaves the
# disk and the wire disagreeing -- and restart_backend() runs in a daemon thread
# and swallows every failure, so it CAN silently not happen. That is not a
# hypothetical: the audit said "consistent across the platform" while a four-host
# fleet could not enrol, because the agents were still being handed the old cert
# off the wire and SLEP had been re-pinned to the new one off the disk.
@contextlib.contextmanager
def serving(cert, key):
    """A real TLS listener presenting `cert`, so the probe has something to read.

    A real handshake on purpose. Stubbing served_fingerprint() would test the
    stub: the thing that was broken is whether anything looks at the wire at all.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(0.2)
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except (socket.timeout, TimeoutError, OSError):
                continue
            try:
                with ctx.wrap_socket(conn, server_side=True) as tls:
                    # Hold it open briefly: closing the instant the server's
                    # flight is out can reset the client mid-handshake.
                    tls.settimeout(0.5)
                    with contextlib.suppress(OSError, ssl.SSLError):
                        tls.recv(1)
            except (OSError, ssl.SSLError):
                pass

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        yield srv.getsockname()[1]
    finally:
        stop.set()
        t.join(timeout=3)
        srv.close()


def test_the_certificate_being_served_is_compared_with_the_one_on_disk(certs, monkeypatch):
    mint(ips=[HOST_ADDR])
    with serving(certs / "server.crt", certs / "server.key") as port:
        monkeypatch.setenv("SYSIBLE_BACKEND_PORT", str(port))
        r = cert_health.report(CONFIG)
    assert r["served_fingerprint"] == r["fingerprint"], \
        "the probe must read the cert actually presented on the wire"
    assert r["problems"] == [], r["problems"]
    assert "on the wire" in cert_health.render(r)


def test_a_controller_that_has_not_restarted_since_the_reissue_is_found(certs, monkeypatch):
    """The exact state `certs --fix` could leave behind, and report as success."""
    mint(ips=[HOST_ADDR])                       # the OLD cert...
    old_crt = certs / "old.crt"
    old_key = certs / "old.key"
    shutil.copy(certs / "server.crt", old_crt)
    shutil.copy(certs / "server.key", old_key)
    mint(ips=[HOST_ADDR])                       # ...reissued on disk
    with serving(old_crt, old_key) as port:     # ...but still served
        monkeypatch.setenv("SYSIBLE_BACKEND_PORT", str(port))
        r = cert_health.report(CONFIG)
    codes = [p["code"] for p in r["problems"]]
    assert "stale_server" in codes, r["problems"]
    detail = next(p["detail"] for p in r["problems"] if p["code"] == "stale_server")
    assert "RESTART" in detail, "it must say what actually fixes it"
    assert "do not reissue again" in detail, \
        "another reissue rotates the cert a second time and strands the fleet further"


def test_a_stale_server_is_not_offered_the_reissue_button(certs, monkeypatch):
    # --fix reissues. Reissuing is the one thing that makes this worse: the pins
    # that are currently correct for the served cert all become wrong too.
    assert "stale_server" in cert_health.UNFIXABLE
    mint(ips=[HOST_ADDR])
    old_crt, old_key = certs / "old.crt", certs / "old.key"
    shutil.copy(certs / "server.crt", old_crt)
    shutil.copy(certs / "server.key", old_key)
    mint(ips=[HOST_ADDR])
    with serving(old_crt, old_key) as port:
        monkeypatch.setenv("SYSIBLE_BACKEND_PORT", str(port))
        text = cert_health.render(cert_health.report(CONFIG))
    assert "\nFIX\t" not in text, "it must not offer to reissue:\n" + text
    assert "\nCOUNT\t0" not in text, "but it is still a non-zero exit"
    assert "still SERVING an older certificate" in text


def test_a_probe_that_cannot_run_is_not_a_finding(certs, monkeypatch):
    """Unknown is not the same as broken, and must not fail a healthy platform."""
    with socket.socket() as free:               # a port with nothing on it
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    mint(ips=[HOST_ADDR])
    monkeypatch.setenv("SYSIBLE_BACKEND_PORT", str(port))
    r = cert_health.report(CONFIG)
    assert r["served_fingerprint"] == ""
    assert r["problems"] == [], "a probe that could not run is not a fault"
    assert "could not be read" in cert_health.render(r), \
        "but silence must not read as 'the wire was checked and agrees'"


def test_a_plain_http_port_does_not_crash_the_audit(certs, monkeypatch):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        mint(ips=[HOST_ADDR])
        monkeypatch.setenv("SYSIBLE_BACKEND_PORT", str(srv.getsockname()[1]))
        r = cert_health.report(CONFIG)          # must not raise
    finally:
        srv.close()
    assert r["served_fingerprint"] == ""
    assert r["problems"] == []


def test_an_expired_certificate_is_a_problem_and_an_expiring_one_is_a_warning(certs):
    mint(ips=[HOST_ADDR])
    leaf = cert_health._leaf(certs / "server.crt")
    assert leaf is not None

    class _Expired:
        def __getattr__(self, n):
            return getattr(leaf, n)

    # Rather than fake a cert, drive the boundary through _cert_metadata.
    real = tls_manager._cert_metadata

    def meta(l, chain_length=0, _days=[-1]):
        d = dict(real(l, chain_length))
        d["days_remaining"] = _days[0]
        d["is_expired"] = _days[0] < 0
        d["not_valid_after"] = "2020-01-01T00:00:00+00:00"
        return d

    tls_manager._cert_metadata = meta
    try:
        assert "expired" in [p["code"] for p in cert_health.report(CONFIG)["problems"]]
        # 10 days left: a warning, and it must NOT count as a failure -- an
        # operator paged at 03:00 for a cert valid for another week stops
        # reading this tool.
        meta.__defaults__[1][0] = 10
        r = cert_health.report(CONFIG)
        assert [p["code"] for p in r["problems"]] == ["expiring"]
        assert cert_health.render(r).splitlines()[-1] == "COUNT\t0"
        assert "WARN\t" in cert_health.render(r)
    finally:
        tls_manager._cert_metadata = real


def test_an_unreadable_certificate_does_not_become_a_false_finding(certs):
    """A check that cannot run must not report a problem it cannot see."""
    (certs / "server.crt").write_text("-----BEGIN CERTIFICATE-----\nnope\n")
    r = cert_health.report(CONFIG)
    assert [p["code"] for p in r["problems"]] == ["no_cert"]


# ------------------------------------------- one definition of "must cover"
def test_the_required_addresses_are_the_saved_one_the_nics_and_the_tls_hosts(certs, monkeypatch):
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: ["10.0.0.9"])
    monkeypatch.setenv("SYSIBLE_TLS_HOSTS", "controller, localhost ,")
    got = agent_bundle.required_cert_addresses(CONFIG)
    assert got[0] == HOST_ADDR, "the admin's SAVED address must lead: %r" % got
    assert "10.0.0.9" in got, "a new DHCP lease is why 'Regenerate' looked like a no-op"
    assert "controller" in got, "in-cluster callers reach it by service name"
    assert got.count("localhost") == 1 and "" not in got


def test_the_checker_and_the_regenerate_route_read_the_same_definition():
    """Two copies of this union would let the checker clear a cert that the next
    regenerate changes. The route must CALL the shared function, not re-derive."""
    src = open(os.path.join(os.path.dirname(HERE), "backend", "app.py"),
               encoding="utf-8").read()
    route = src[src.index("def regenerate_self_signed_route"):]
    route = route[:route.index("\ndef ", 1)]
    assert "required_cert_addresses(" in route
    # and it must not have grown its own union again
    assert "detect_local_ips()" not in route
    assert "SYSIBLE_TLS_HOSTS" not in route


# --------------------------------------------------------------- the repair
def test_the_repair_makes_the_report_clean(certs):
    mint(hostnames=["4bd0f2b1c3aa"], ips=["172.17.0.4"])
    assert cert_health.report(CONFIG)["problems"]
    out = cert_health.repair(CONFIG)
    assert out["fixed"] is True, out
    assert HOST_ADDR in out["addresses"]
    assert cert_health.report(CONFIG)["problems"] == []


def test_the_repair_restarts_the_backend_so_the_new_cert_is_actually_served(certs, monkeypatch):
    """Files on disk are not what uvicorn is serving. Writing them and stopping
    there is how a 'fix' leaves the old cert in front of every connection."""
    calls = []
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: calls.append(1))
    mint(hostnames=["4bd0f2b1c3aa"])
    cert_health.repair(CONFIG)
    assert calls, "repair() must restart the backend"


def test_the_repair_refuses_to_replace_a_ca_issued_certificate(certs):
    """Regenerating over a PKI cert is a downgrade wearing a fix's clothes.

    A REAL foreign-CA certificate, not a stubbed predicate: the predicate is the
    thing that has to get this right.
    """
    mint_foreign()
    before = (certs / "server.crt").read_bytes()
    assert tls_manager.current_is_ours_to_reissue() is False, \
        "a foreign CA's certificate was judged ours to overwrite"
    out = cert_health.repair(CONFIG)
    assert out["fixed"] is False and out["reason"] == "pki"
    assert "CA" in out["detail"] or "PKI" in out["detail"]
    assert (certs / "server.crt").read_bytes() == before, "it overwrote a real cert"


def test_the_repair_refuses_when_there_is_no_address_to_cover(certs):
    mint(ips=[HOST_ADDR])
    out = cert_health.repair({"address_mode": "ip", "ip": "", "port": 9000})
    assert out["fixed"] is False and out["reason"] == "no_address"
    assert "Controller Configuration" in out["detail"]


def test_a_ca_issued_certificate_is_still_CHECKED(certs):
    """Refusing to reissue it is not a reason to stop reporting that it is wrong."""
    mint_foreign(hostnames=["4bd0f2b1c3aa"])
    rendered = cert_health.render(cert_health.report(CONFIG))
    assert "BAD\t" in rendered
    assert "your CA" in rendered and HOST_ADDR in rendered
    assert "FIX\t" not in rendered, "must not offer --fix for a cert it will not touch"


# -------------------------------------------------------------- the wording
def test_the_report_says_the_word_certificate_and_names_the_address(certs):
    """The whole reason this went unfound: no component said 'certificate'."""
    mint(hostnames=["4bd0f2b1c3aa"], ips=["172.17.0.4"])
    rendered = cert_health.render(cert_health.report(CONFIG))
    assert "certificate" in rendered.lower()
    assert HOST_ADDR in rendered
    assert "\t" in rendered and rendered.splitlines()[-1].startswith("COUNT\t")
    assert int(rendered.splitlines()[-1].split("\t")[1]) >= 1
