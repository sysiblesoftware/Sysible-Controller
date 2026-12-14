"""Rotating the controller's certificate used to break every agent at once.

A self-signed leaf IS its own trust anchor, so trust.crt was a byte copy of
server.crt and every agent pinned the leaf. Reissuing it -- to widen a SAN, or
because it expired -- invalidated all four pins simultaneously. Not a bug in the
rotation: a property of the design.

It happened. A `certs --fix` run to add the compose service alias to the SAN
stranded a live fleet; the retrust playbook then reported `changed 0` because the
agents re-fetched what was still being SERVED, SLEP had been re-pinned to the new
cert on disk, and enrolment failed 0/4 on a mismatch the repair itself created.
The operator's summary was "in trying to fix connect you have broken controller".

So the anchor is now a local CA that outlives the leaves. These tests are about
the one property that matters: AFTER A REISSUE, AN AGENT'S EXISTING PIN STILL
WORKS. Everything else here is in service of that.

The verification is a real TLS handshake against a real socket, verifying with
the pinned anchor and nothing else -- `requests`-style, which is what the agent
does (host_agent/agent.py sets SESSION.verify to its pinned file). An assertion
about fingerprints would only restate the implementation.
"""
import contextlib
import os
import socket
import ssl
import threading

import pytest
from cryptography import x509

from backend import agent_bundle, cert_health, tls_manager

HOST_ADDR = "172.16.100.135"
CONFIG = {"address_mode": "ip", "ip": HOST_ADDR, "port": 9000}

# The real implementation, captured BEFORE any fixture runs. The `certs` fixture
# stubs refresh_local_agent_trust to `lambda: False` so no other test touches a
# real agent -- which meant the tests written to exercise that function were
# calling the stub, asserting nothing, and failing on a file the stub never
# wrote. The class at the bottom of this file uses this instead.
_REAL_REFRESH_LOCAL_AGENT_TRUST = tls_manager.refresh_local_agent_trust


@pytest.fixture
def certs(tmp_path, monkeypatch):
    """Every cert path under tmp_path. CERT_DIR alone is enough for the CA: its
    paths resolve from CERT_DIR at call time precisely so a fixture cannot miss
    them."""
    d = tmp_path / "certs"
    d.mkdir()
    for mod in (tls_manager, agent_bundle):
        monkeypatch.setattr(mod, "CERT_FILE", d / "server.crt", raising=False)
        monkeypatch.setattr(mod, "TRUST_FILE", d / "trust.crt", raising=False)
    monkeypatch.setattr(tls_manager, "CERT_DIR", d, raising=False)
    monkeypatch.setattr(tls_manager, "KEY_FILE", d / "server.key", raising=False)
    monkeypatch.setattr(tls_manager, "restart_backend", lambda *a, **k: None)
    monkeypatch.setattr(tls_manager, "refresh_local_agent_trust", lambda: False)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])
    monkeypatch.delenv("SYSIBLE_TLS_HOSTS", raising=False)
    return d


def reissue(hostnames=(), ips=(HOST_ADDR,)):
    """Reissue the way production does: with the FULL required address set.

    repair() and the Regenerate route both pass required_cert_addresses(config),
    which always includes the compose service alias and container name -- a cert
    without them fails verification for every co-located app. Calling
    reissue_server_cert with a bare IP would mint a cert the audit then correctly
    reports as uncovered, which says nothing about the CA.
    """
    names = list(hostnames) + [n for n in agent_bundle.IN_STACK_NAMES
                               if n not in hostnames]
    # Called through the OLD name on purpose. regenerate_self_signed is an alias
    # for reissue_server_cert now, and it exists in both the pre-CA and post-CA
    # code -- so the pivotal test below RUNS against the previous design and
    # fails there, instead of erroring on a missing attribute and proving
    # nothing.
    return tls_manager.regenerate_self_signed(hostnames=names, ips=list(ips))


@contextlib.contextmanager
def serving(cert_file, key_file):
    """The controller, as far as an agent can tell: a real TLS listener."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_file), str(key_file))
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


def agent_can_verify(pinned_anchor: bytes, port: int, server_name="localhost"):
    """Exactly what an enrolled agent does: verify the served certificate
    against its pinned file, with hostname checking ON. Returns (ok, reason)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.load_verify_locations(cadata=pinned_anchor.decode())
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
            with ctx.wrap_socket(raw, server_hostname=server_name):
                return True, ""
    except ssl.SSLError as e:
        return False, str(e)
    except OSError as e:
        return False, "%s: %s" % (type(e).__name__, e)


class TestTheWholePointOfTheCA:
    def test_a_pin_taken_before_a_reissue_still_verifies_after_it(self, certs):
        """THE REGRESSION TEST FOR THE INCIDENT. Enrol, rotate, still trusted."""
        reissue(hostnames=["ctrl.example"])
        # What an agent carries away at enrolment time.
        pinned = tls_manager.trust_bundle_bytes()

        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(pinned, port)
            assert ok, "the freshly enrolled agent could not verify at all: %s" % why

        # Now do the thing that used to strand the fleet: reissue for a new
        # address, exactly as `certs --fix` and the Regenerate button do.
        reissue(hostnames=["ctrl.example", "new.example"],
                ips=[HOST_ADDR, "10.1.2.3"])
        assert tls_manager.CERT_FILE.read_bytes() != b"", "no cert was written"

        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(pinned, port)
        assert ok, ("an agent pinned BEFORE the reissue can no longer verify "
                    "after it -- the fleet is stranded again: %s" % why)

    def test_the_anchor_does_not_change_across_reissues(self, certs):
        """Why the above holds: the anchor is the CA, and the CA is not reissued."""
        reissue()
        first_anchor = tls_manager.trust_bundle_bytes()
        first_leaf = tls_manager.CERT_FILE.read_bytes()

        reissue()
        assert tls_manager.trust_bundle_bytes() == first_anchor, \
            "the anchor moved; every pin in the fleet just became wrong"
        assert tls_manager.CERT_FILE.read_bytes() != first_leaf, \
            "the leaf did not actually rotate, so this proves nothing"

    def test_the_anchor_is_the_ca_and_not_the_leaf(self, certs):
        reissue()
        anchor = tls_manager.trust_bundle_bytes()
        assert anchor == tls_manager.ca_cert_path().read_bytes()
        assert anchor != tls_manager.CERT_FILE.read_bytes(), \
            "trust.crt is a copy of the leaf again"
        ca = x509.load_pem_x509_certificate(anchor)
        bc = ca.extensions.get_extension_for_class(x509.BasicConstraints).value
        assert bc.ca is True, "the anchor is not a CA certificate"
        assert bc.path_length == 0, "it may sign leaves, not further CAs"

    def test_a_foreign_ca_cannot_verify_this_controller(self, certs):
        """The anchor has to be the RIGHT one -- a test that only ever asserts
        success would pass with verification switched off."""
        reissue()
        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            # A different CA entirely.
            other = tmp_other_ca()
            ok, why = agent_can_verify(other, port)
        assert not ok, "verification accepted a certificate from an unrelated CA"
        assert "verify failed" in why.lower() or "unknown ca" in why.lower(), why


def tmp_other_ca() -> bytes:
    from datetime import timedelta
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Unrelated CA")])
    now = tls_manager._utcnow()
    ca = (x509.CertificateBuilder()
          .subject_name(name).issuer_name(name)
          .public_key(key.public_key())
          .serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1))
          .not_valid_after(now + timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .sign(key, hashes.SHA256()))
    return ca.public_bytes(serialization.Encoding.PEM)


class TestTheNameCheckStillHappens:
    """A CA that vouches for anything would be worse than the leaf it replaced."""

    def test_an_address_outside_the_san_is_still_refused(self, certs):
        reissue()
        pinned = tls_manager.trust_bundle_bytes()
        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(pinned, port, server_name="not-in-the-san.example")
        assert not ok, "the CA vouched for a name the certificate does not carry"
        assert "hostname mismatch" in why.lower() or "doesn't match" in why.lower(), why

    def test_the_configured_address_is_in_the_san(self, certs):
        reissue()
        leaf = x509.load_pem_x509_certificate(tls_manager.CERT_FILE.read_bytes())
        san = leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        assert HOST_ADDR in {str(i) for i in san.get_values_for_type(x509.IPAddress)}


class TestTheAuditUnderstandsTheCA:
    def test_a_healthy_ca_install_reports_clean(self, certs):
        reissue()
        r = cert_health.report(CONFIG)
        assert r["problems"] == [], r["problems"]
        assert r["anchor"] == "local-ca", r["anchor"]

    def test_it_does_not_mistake_the_ca_for_a_stale_anchor(self, certs):
        """The old check was fingerprint equality between anchor and leaf. Under
        a CA those differ BY DESIGN, so that check would have condemned every
        healthy migrated controller."""
        reissue()
        r = cert_health.report(CONFIG)
        assert r["trust_fingerprint"] != r["fingerprint"], "not actually a CA setup"
        assert "stale_trust" not in [p["code"] for p in r["problems"]]

    def test_an_anchor_that_signed_nothing_here_is_still_caught(self, certs):
        """The replacement check must still fail when it should: an anchor that
        neither IS nor SIGNED the served cert."""
        reissue()
        tls_manager.TRUST_FILE.write_bytes(tmp_other_ca())
        r = cert_health.report(CONFIG)
        assert "stale_trust" in [p["code"] for p in r["problems"]], r["problems"]

    def test_it_says_reissuing_is_now_safe(self, certs):
        reissue()
        text = cert_health.render(cert_health.report(CONFIG))
        assert "local CA" in text
        assert "does NOT require re-pinning" in text, \
            "the operator cannot tell whether a reissue is routine or an outage"

    def test_a_legacy_install_is_told_to_migrate(self, certs):
        """Still on a self-signed leaf: say so, and say it is one command."""
        from datetime import timedelta
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sysible-controller")])
        now = tls_manager._utcnow()
        leaf = (x509.CertificateBuilder()
                .subject_name(name).issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.SubjectAlternativeName(
                    [x509.IPAddress(__import__("ipaddress").ip_address(HOST_ADDR)),
                     x509.DNSName("localhost"),
                     x509.DNSName("controller"),
                     x509.DNSName("sysible-controller")]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                               critical=True)
                .sign(key, hashes.SHA256()))
        pem = leaf.public_bytes(serialization.Encoding.PEM)
        tls_manager.CERT_FILE.write_bytes(pem)
        tls_manager.TRUST_FILE.write_bytes(pem)          # the old world: anchor == leaf
        tls_manager.KEY_FILE.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))

        r = cert_health.report(CONFIG)
        assert r["anchor"] == "self-signed", r["anchor"]
        # A legacy install is not BROKEN -- it works until something rotates --
        # so this must not be a problem that fails the command.
        assert r["problems"] == [], \
            "a working legacy install must not exit non-zero: %s" % r["problems"]
        text = cert_health.render(r)
        assert "every reissue breaks every agent" in text
        assert "certs --fix" in text, "say what migrates it"


class TestTheCAIsNotRemintedBehindTheOperatorsBack:
    def test_ensure_local_ca_is_idempotent(self, certs):
        assert tls_manager.ensure_local_ca() is True, "it did not create one"
        first = tls_manager.ca_cert_path().read_bytes()
        assert tls_manager.ensure_local_ca() is False, "it created a second CA"
        assert tls_manager.ca_cert_path().read_bytes() == first

    def test_a_reissue_keeps_the_existing_ca(self, certs):
        tls_manager.ensure_local_ca()
        before = tls_manager.ca_cert_path().read_bytes()
        reissue()
        assert tls_manager.ca_cert_path().read_bytes() == before, \
            "reissuing replaced the CA, which is the outage this exists to prevent"

    def test_the_ca_outlives_the_leaf(self, certs):
        reissue()
        ca = x509.load_pem_x509_certificate(tls_manager.ca_cert_path().read_bytes())
        leaf = x509.load_pem_x509_certificate(tls_manager.CERT_FILE.read_bytes())
        assert ca.not_valid_after_utc > leaf.not_valid_after_utc, \
            "an anchor that expires with the leaf buys nothing"


class TestWhatTheLocalAgentGetsPinnedTo:
    """refresh_local_agent_trust() used to copy the LEAF to the agent's pin.

    That was correct only while the anchor WAS the leaf. The first test here is
    the reason it had to change: a CA-issued leaf CANNOT anchor itself, so
    pinning it does not merely become stale later -- it fails immediately.
    """

    def test_pinning_a_ca_issued_leaf_does_not_work_at_all(self, certs):
        """The failure mode the old code would have produced on the controller's
        own agent, the first time anyone migrated."""
        reissue()
        # THE LEAF ALONE, cut out of the served file rather than taken as the
        # whole of it. CERT_FILE is now leaf+CA ("fullchain"), so uvicorn hands
        # connecting clients a path they can build -- reading the file whole
        # would hand this test the CA as well and prove the opposite of what it
        # says. The claim is unchanged: a CA-issued LEAF cannot anchor itself.
        _blocks = tls_manager.CERT_FILE.read_bytes().split(b"-----END CERTIFICATE-----")
        leaf_as_anchor = _blocks[0] + b"-----END CERTIFICATE-----\n"
        assert leaf_as_anchor.count(b"BEGIN CERTIFICATE") == 1, leaf_as_anchor[:80]
        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(leaf_as_anchor, port)
        assert not ok, ("pinning the leaf appeared to work, so this test proves "
                        "nothing about why the anchor is written instead")
        assert "local issuer" in why.lower() or "verify failed" in why.lower(), why

    def test_the_anchor_is_what_gets_written(self, certs, tmp_path, monkeypatch):
        reissue()
        pin = tmp_path / "etc-sysible" / "controller.crt"
        monkeypatch.setattr(tls_manager, "_AGENT_PINNED_CERT", str(pin))
        monkeypatch.setattr(tls_manager, "_local_agent_installed", lambda: True)
        monkeypatch.setattr(tls_manager, "_bounce_local_agent", lambda: None,
                            raising=False)

        assert _REAL_REFRESH_LOCAL_AGENT_TRUST() is True
        assert pin.read_bytes() == tls_manager.trust_bundle_bytes()
        assert pin.read_bytes() == tls_manager.ca_cert_path().read_bytes()
        assert pin.read_bytes() != tls_manager.CERT_FILE.read_bytes(), \
            "it wrote the leaf again, which cannot anchor itself"

        # And what it wrote actually works, which is the only thing that matters.
        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(pin.read_bytes(), port)
        assert ok, "the controller's own agent still cannot verify it: %s" % why

    def test_it_survives_a_reissue_without_being_rewritten(self, certs, tmp_path,
                                                           monkeypatch):
        """The anchor does not move, so what the local agent holds stays valid
        across reissues -- the same property the remote fleet gets."""
        reissue()
        pin = tmp_path / "etc-sysible" / "controller.crt"
        monkeypatch.setattr(tls_manager, "_AGENT_PINNED_CERT", str(pin))
        monkeypatch.setattr(tls_manager, "_local_agent_installed", lambda: True)
        monkeypatch.setattr(tls_manager, "_bounce_local_agent", lambda: None,
                            raising=False)
        _REAL_REFRESH_LOCAL_AGENT_TRUST()
        held = pin.read_bytes()

        reissue(hostnames=["later.example"])
        with serving(tls_manager.CERT_FILE, tls_manager.KEY_FILE) as port:
            ok, why = agent_can_verify(held, port)
        assert ok, ("the local agent's pin went stale across a reissue, which is "
                    "exactly what the CA is for: %s" % why)


class TestHalfACAIsNotAMissingCA:
    """If ca.crt survives but its key does not, minting a new CA would overwrite
    the certificate the whole fleet is pinned to -- silently, with no reissue to
    blame. That is the stranding event this entire design exists to prevent."""

    def test_it_refuses_rather_than_minting_over_the_fleets_anchor(self, certs):
        reissue()
        anchor_before = tls_manager.ca_cert_path().read_bytes()
        tls_manager.ca_key_path().unlink()

        with pytest.raises(RuntimeError) as ei:
            tls_manager.ensure_local_ca()
        msg = str(ei.value)
        assert "cannot be read" in msg
        assert "break every agent" in msg, "say what the consequence would be"
        assert str(tls_manager.ca_key_path()) in msg, "name the file to restore"
        assert "re-pinned" in msg, "and the deliberate way out"
        assert tls_manager.ca_cert_path().read_bytes() == anchor_before, \
            "it overwrote the anchor anyway"

    def test_a_reissue_refuses_too_rather_than_half_succeeding(self, certs):
        reissue()
        served_before = tls_manager.CERT_FILE.read_bytes()
        tls_manager.ca_key_path().unlink()
        with pytest.raises(RuntimeError):
            reissue()
        assert tls_manager.CERT_FILE.read_bytes() == served_before, \
            "it replaced the served certificate without a CA to sign it"

    def test_an_unreadable_ca_key_is_treated_the_same_as_a_missing_one(self, certs):
        reissue()
        tls_manager.ca_key_path().write_bytes(b"this is not a private key\n")
        with pytest.raises(RuntimeError):
            tls_manager.ensure_local_ca()

    def test_the_repair_reports_it_instead_of_raising(self, certs):
        """`certs --fix` shells into the container; an uncaught RuntimeError
        reaches the operator as a traceback rather than as the explanation."""
        reissue()
        tls_manager.ca_key_path().unlink()
        out = cert_health.repair(CONFIG)
        assert out["fixed"] is False
        assert out["reason"] == "ca_unusable"
        assert "break every agent" in out["detail"]

    def test_it_is_not_offered_as_something_fix_can_repair(self, certs):
        assert "ca_unusable" in cert_health.UNFIXABLE, \
            "--fix would be offered for a state it cannot repair"

    def test_a_missing_key_does_not_make_our_own_cert_look_foreign(self, certs):
        """Verifying a signature needs the CA's PUBLIC key. Loading the private
        one conflated "can we sign" with "did we sign", so a lost ca.key made the
        controller report its own certificate as an operator's PKI cert and
        refuse with a reason that was both wrong and unactionable."""
        reissue()
        tls_manager.ca_key_path().unlink()
        from cryptography import x509 as _x509
        leaf = _x509.load_pem_x509_certificate(tls_manager.CERT_FILE.read_bytes())
        assert tls_manager.is_signed_by_local_ca(leaf) is True
        assert tls_manager.current_is_ours_to_reissue() is True
        assert tls_manager.anchor_kind() == "local-ca"


class TestTheBundleGateStillRefusesAnUncoveredAddress:
    """The enrolment gate in remote_routes read the TRUST ANCHOR's SAN.

    Correct while the anchor was the leaf. Under the CA the anchor is the CA
    certificate, which has no SAN -- and cert_uncovered_addresses returns [] for
    a certificate it cannot read a SAN from, on purpose ("a check that cannot run
    must not become a refusal"). So the gate did not fail closed and refuse
    everything; it silently stopped checking. The 0/4 enrolment it was written to
    prevent would have returned with the guard apparently still there.
    """

    def test_an_address_the_leaf_does_not_cover_is_still_caught(self, certs):
        from backend.agent_bundle import cert_uncovered_addresses
        # A cert that covers the in-stack names and localhost, but NOT the
        # address a bundle would tell agents to call.
        reissue(ips=["10.0.0.9"])
        missing = cert_uncovered_addresses(tls_manager.CERT_FILE, [HOST_ADDR])
        assert missing == [HOST_ADDR], \
            "the leaf check no longer notices an uncovered bundle address"

    def test_the_anchor_would_not_have_noticed(self, certs):
        """Why the gate had to move. Not a claim about the CA -- a claim about
        what reading the anchor's SAN can tell you, which is nothing."""
        from backend.agent_bundle import cert_uncovered_addresses
        reissue(ips=["10.0.0.9"])
        assert cert_uncovered_addresses(tls_manager.TRUST_FILE, [HOST_ADDR]) == [], \
            "the CA grew a SAN; this test's premise is wrong"

    def test_a_covered_address_is_not_refused(self, certs):
        from backend.agent_bundle import cert_uncovered_addresses
        reissue()
        assert cert_uncovered_addresses(tls_manager.CERT_FILE, [HOST_ADDR]) == []
