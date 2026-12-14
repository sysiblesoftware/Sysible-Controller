"""A pin that is the CA is CORRECT. The audit called it broken, forever.

REPORTED from the field, as two lines of one `sysiblectl certs --fix` run that
contradict each other:

    ==> SLEP's pinned copy
    ERROR:   Sysible Controller (https://...:9000): pinned a DIFFERENT
        certificate -- SLEP cannot talk to this Controller until it re-pins.
    ==> Fixing
      SLEP had nothing to re-pin

Both lines were telling the truth about what they measured, and the measurements
asked different questions:

  * the re-pin writes tls_manager.trust_bundle_bytes() -- THE CA ANCHOR. It
    compares what it is about to write with what is stored, finds them equal
    (an earlier run already wrote it), and correctly reports nothing to do.
  * the audit compared the fingerprint of SLEP's pin with the fingerprint of
    the LEAF the controller serves.

Under the local CA those two certificates are different objects by design: the
pin is the CA, the leaf is signed by it. Their fingerprints can never be equal,
so the audit reported every correctly migrated install as broken -- and kept
reporting it, because the remedy it named was a re-pin that writes the same
anchor back and then says there was nothing to do. An operator following the
instructions can never clear the error.

cert_health.report() check 3 had already been fixed for exactly this reason, and
its comment says so: "This used to be fingerprint equality, which was the right
test only while the anchor WAS the leaf." The two pins that live OUTSIDE the
controller -- SLEP's connection and this host's own agent -- were left on the old
test. pin_verdict() is now the one implementation of the rule, and the shell asks
it instead of comparing.

Run: pytest tests/test_a_ca_pin_is_not_a_stale_pin.py
"""
import importlib
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SYSIBLECTL = (ROOT / "deploy" / "sysiblectl").read_text()


def _mint(tmp_path, monkeypatch):
    """A real CA and a real leaf signed by it, in a throwaway directory.

    Uses the product's own minting so the certificates under test are the ones
    it actually ships, not hand-rolled stand-ins.
    """
    tls = importlib.import_module("backend.tls_manager")
    monkeypatch.setattr(tls, "CERT_DIR", tmp_path)
    monkeypatch.setattr(tls, "CERT_FILE", tmp_path / "server.crt")
    monkeypatch.setattr(tls, "KEY_FILE", tmp_path / "server.key")
    monkeypatch.setattr(tls, "TRUST_FILE", tmp_path / "trust.crt")
    tls.reissue_server_cert(hostnames=["controller"], ips=["192.168.8.247"])
    return tls


def _verdict(pem):
    return importlib.import_module("backend.cert_health").pin_verdict(pem)


# --- the reported bug ------------------------------------------------------

def test_a_pin_on_the_ca_is_not_reported_as_a_different_certificate(
        tmp_path, monkeypatch):
    _mint(tmp_path, monkeypatch)
    v = _verdict((tmp_path / "trust.crt").read_text())
    assert v["state"] == "ca", v
    assert "re-pinning" in v["detail"]


def test_the_old_equality_test_is_what_produced_the_false_alarm(
        tmp_path, monkeypatch):
    """The two fingerprints differ, so equality HAD to call this stale.

    Without this, a future change could "simplify" pin_verdict back to a
    comparison and the suite above would still pass on a leaf-anchored install.
    """
    tls = _mint(tmp_path, monkeypatch)
    ch = importlib.import_module("backend.cert_health")
    anchor = ch._leaf(tmp_path / "trust.crt")
    leaf = ch._leaf(tmp_path / "server.crt")
    assert anchor is not None and leaf is not None
    assert tls._sha256_fingerprint(anchor) != tls._sha256_fingerprint(leaf), \
        "the CA and the leaf must be different certificates for this to be a bug"
    assert _verdict((tmp_path / "trust.crt").read_text())["state"] == "ca"


# --- the states that remain correct ---------------------------------------

def test_a_legacy_pin_on_a_SELF_SIGNED_leaf_still_passes(tmp_path, monkeypatch):
    """Byte-identical self-signed pins predate the CA and must keep working.

    The certificate has to be genuinely self-signed: reissue_server_cert() now
    always mints a CA-issued leaf, and pinning THAT is the separate failure
    below.
    """
    import subprocess
    tls = importlib.import_module("backend.tls_manager")
    leaf = tmp_path / "server.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(tmp_path / "server.key"), "-out", str(leaf),
                    "-days", "1", "-subj", "/CN=controller"],
                   check=True, capture_output=True, timeout=120)
    monkeypatch.setattr(tls, "CERT_DIR", tmp_path)
    monkeypatch.setattr(tls, "CERT_FILE", leaf)
    v = _verdict(leaf.read_text())
    assert v["state"] == "match", v


def test_pinning_a_CA_ISSUED_leaf_is_not_a_match(tmp_path, monkeypatch):
    """The dangerous direction of this bug: broken, but certified healthy.

    The pin IS the served certificate, so fingerprint equality said "match".
    It still fails every handshake, because a CA-issued leaf cannot anchor
    itself -- measured in test_the_console_can_reach_its_own_backend.py. The
    Controller's own console was configured exactly this way.
    """
    _mint(tmp_path, monkeypatch)
    v = _verdict((tmp_path / "server.crt").read_text())
    assert v["state"] == "leaf", v
    assert "cannot anchor itself" in v["detail"]


def test_a_pin_from_a_different_controller_is_still_stale(
        tmp_path, monkeypatch):
    """The check must not have become a rubber stamp."""
    _mint(tmp_path / "ours", monkeypatch)
    ours = (tmp_path / "ours" / "trust.crt").read_text()
    other = tmp_path / "theirs"
    # A second, unrelated CA. Minted after ours so CERT_DIR points at it; the
    # verdict below is asked while CERT_DIR is "theirs", so "ours" is foreign.
    _mint(other, monkeypatch)
    v = _verdict(ours)
    assert v["state"] == "stale", v


@pytest.mark.parametrize("pem,state", [
    ("", "empty"),
    ("   \n", "empty"),
    ("-----BEGIN CERTIFICATE-----\nnot base64\n-----END CERTIFICATE-----\n",
     "unreadable"),
    ("<!DOCTYPE html><html>401 Unauthorized</html>", "unreadable"),
])
def test_a_pin_that_is_not_a_certificate_says_so(pem, state, tmp_path,
                                                 monkeypatch):
    _mint(tmp_path, monkeypatch)
    assert _verdict(pem)["state"] == state


def test_a_signature_is_checked_not_just_the_issuer_name(tmp_path, monkeypatch):
    """A cert naming our CA as issuer but signed by someone else is stale.

    is_signed_by_local_ca() states the rule: the issuer name says who CLAIMS to
    have signed it, which anyone can write.
    """
    ch = importlib.import_module("backend.cert_health")
    tls = _mint(tmp_path / "a", monkeypatch)
    leaf = ch._leaf(tmp_path / "a" / "server.crt")
    anchor = ch._leaf(tmp_path / "a" / "trust.crt")
    assert ch._vouches_for(anchor, leaf) is True
    # Same subject name, different key: a forged issuer claim.
    _mint(tmp_path / "b", monkeypatch)
    impostor = ch._leaf(tmp_path / "b" / "trust.crt")
    assert impostor.subject == anchor.subject, \
        "both CAs use CA_SUBJECT_CN, so this really is a name collision"
    assert ch._vouches_for(impostor, leaf) is False, \
        "a matching issuer NAME must not be accepted as a signature"
    assert tls is not None


# --- the shell must ask, not compare --------------------------------------

@pytest.mark.parametrize("gone", [
    '"$pfp" == "$fp"',
    '"$afp" == "$fp"',
])
def test_the_audit_no_longer_compares_a_pin_to_the_served_leaf(gone):
    assert gone not in SYSIBLECTL, (
        "sysiblectl is comparing a pin's fingerprint with the served leaf's "
        "again; that is the reported bug. Ask cert_health.pin_verdict().")


@pytest.mark.parametrize("needed", [
    "_PIN_VERDICT_PY",
    "cert_health.pin_verdict",
    "_pin_verdict ",
])
def test_the_audit_asks_cert_health_for_the_verdict(needed):
    assert needed in SYSIBLECTL


def test_a_leftover_pin_file_is_not_a_crashlooping_agent():
    """A readable /etc/sysible/controller.crt does not mean an agent is here.

    Installing the trust anchor by hand leaves one behind on a host that never
    ran an agent -- which is how the reported run came to claim "this host has
    dropped out of its own fleet" about a box with no sysible-agent.service at
    all. The section now gates on the same test tls_manager uses.
    """
    assert "_local_agent_here" in SYSIBLECTL
    assert "/opt/sysible-agent/agent.py" in SYSIBLECTL
    body = SYSIBLECTL.split('_hdr "This host\'s own agent"', 1)[1][:1200]
    assert "_local_agent_here" in body, \
        "the agent section must check an agent is installed before judging it"


def test_a_verdict_that_cannot_be_obtained_is_not_a_finding():
    """The rule _cert_fp_file already follows: a check that cannot run is silent."""
    body = SYSIBLECTL.split("_SLEP_PINS_PY\" 2>/dev/null", 1)[1][:1400]
    assert "could not be checked" in body
    # the error branch must be reached only for an explicit 'stale' verdict
    assert "stale)" in body
