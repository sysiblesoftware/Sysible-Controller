"""The agent has to name the file that is actually the trust anchor.

REPORTED from a hypervisor whose agent would not check in, restarting every five
seconds. Its own diagnosis was right about the cause and wrong about the cure:

    [agent] cannot reach the controller (https://192.168.8.247:9000): TLS
    verification failed against the pinned controller cert at
    /etc/sysible/controller.crt - the controller's certificate has changed, or
    does not cover this address. Re-copy certs/server.crt from the controller to
    that path.

certs/server.crt is the LEAF the controller serves. backend/tls_manager.py keeps
a second file for this purpose and says so in its module docstring: trust.crt is
"what gets copied out to clients/agents for pinning". The two differ exactly when
it matters -- on a controller using a local CA, trust.crt IS the CA, and
tls_manager writes it that way (self-signed: "trust bundle IS the leaf"; CA:
trust.crt = the issuing cert).

So following the agent's advice pinned the leaf. That works until the next leaf
rotation and then strands every agent again -- which is the precise failure the
local CA was introduced to end. The advice undid the fix.

backend/agent_bundle.py already had it right: _trust_cert_path() ships trust.crt
and falls back to server.crt only for a controller that predates it, installing
the result at /etc/sysible/controller.crt. A bundle-installed agent was always
correct; only an operator following the error message by hand was led wrong.

Run: pytest tests/test_the_agent_says_which_cert_to_copy.py
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
AGENT = ROOT / "host_agent" / "agent.py"
BUNDLE = ROOT / "backend" / "agent_bundle.py"


def _tls_hint():
    """The hint text inside _CONN_HINTS, not the comment block above it.

    The phrase "certificate verify failed" appears first in the long comment
    explaining why these hints exist, so a plain str.index landed there and this
    test read the commentary instead of the message -- passing or failing on the
    wrong text either way."""
    src = AGENT.read_text()
    table = src[src.index("_CONN_HINTS = ("):]
    i = table.index("certificate verify failed")
    return table[i:i + 600]


def test_the_tls_failure_hint_names_the_trust_anchor():
    """THE REPORT. The one sentence an operator acts on."""
    hint = _tls_hint()
    assert "trust.crt" in hint, (
        "the TLS-failure hint does not mention trust.crt, so it is still telling "
        "operators to pin the leaf:\n" + hint[:400])


def test_the_hint_still_offers_the_fallback_for_an_older_controller():
    """trust.crt did not always exist. A controller that predates it has only
    server.crt, and the message must not send that operator looking for a file
    their controller has never had."""
    hint = _tls_hint()
    assert "server.crt" in hint, (
        "the hint names only trust.crt, with nothing for a controller old enough "
        "not to have it")


def test_nothing_in_the_agent_tells_you_to_copy_the_leaf_on_its_own():
    """THE CLASS. Four places named server.crt -- the env-var reference, the
    block explaining what to pin, the no-cert-at-all message and the hint. Any
    one of them left alone would have kept sending people to the leaf."""
    offenders = []
    for n, line in enumerate(AGENT.read_text().splitlines(), 1):
        if "server.crt" not in line:
            continue
        # Legitimate only where trust.crt is named in the same breath, as the
        # fallback for a controller that has no trust.crt.
        window = "\n".join(AGENT.read_text().splitlines()[max(0, n - 6):n + 5])
        if "trust.crt" not in window:
            offenders.append(f"agent.py:{n}: {line.strip()[:110]}")
    assert not offenders, (
        "these name certs/server.crt as the thing to pin, with no mention of "
        "trust.crt nearby:\n  " + "\n  ".join(offenders))


def test_the_bundle_and_the_agent_agree_on_what_gets_pinned():
    """The bundle was always right; the agent's prose was not. If they ever
    disagree again, a hand-installed agent and a bundle-installed one end up
    pinning different files on the same fleet."""
    bundle = BUNDLE.read_text()
    assert "trust.crt" in bundle, "the bundle no longer ships trust.crt"
    i = bundle.index("def _trust_cert_path")
    body = bundle[i:i + 900]
    assert "TRUST_FILE" in body and "CERT_FILE" in body, (
        "_trust_cert_path no longer prefers the trust anchor with a leaf fallback")


def test_the_pinned_path_is_the_one_the_bundle_installs_to():
    """A correct file copied to the wrong path fixes nothing. The agent reads
    SYSIBLE_CA_CERT and the bundle writes SYSIBLE_CA_CERT=<its install path>;
    both must land on /etc/sysible/controller.crt."""
    agent = AGENT.read_text()
    m = re.search(r'_CA_CERT_FILE\s*=\s*os\.getenv\(\s*"SYSIBLE_CA_CERT",\s*"([^"]+)"', agent)
    assert m, "the agent no longer defaults SYSIBLE_CA_CERT"
    assert m.group(1) == "/etc/sysible/controller.crt", m.group(1)
    bundle = BUNDLE.read_text()
    assert '_CERT_INSTALL_PATH = f"{_CERT_INSTALL_DIR}/controller.crt"' in bundle, (
        "the bundle installs the trust anchor somewhere other than controller.crt")


# --- the pinned file has to BE a certificate, not merely exist ---------------

def test_the_agent_checks_the_pinned_file_is_a_certificate():
    """Existence was the only test, and a file that exists is not a trust
    anchor. A failed download writes the server's error body to the path -- so
    {"detail":"Missing or invalid API key"} was handed to OpenSSL as a CA, and
    the operator got a TLS error about the controller's certificate for a
    problem entirely on their own disk."""
    src = AGENT.read_text()
    assert "_looks_like_pem_cert" in src, (
        "nothing checks the pinned file's contents; os.path.exists is not enough")
    assert "BEGIN CERTIFICATE" in src, (
        "the check does not look for a PEM certificate header")


def test_a_pinned_file_that_is_not_a_cert_is_recognised():
    """Run the real predicate, rather than trusting that it reads correctly."""
    import importlib.util
    import tempfile
    src = AGENT.read_text()
    i = src.index("def _looks_like_pem_cert")
    j = src.index("\nif (CONTROLLER", i)
    ns = {}
    exec(compile(src[i:j], "agent_fragment", "exec"), ns)
    looks = ns["_looks_like_pem_cert"]
    with tempfile.TemporaryDirectory() as d:
        import os as _os
        good = _os.path.join(d, "good.crt")
        with open(good, "w") as fh:
            fh.write("-----BEGIN CERTIFICATE-----\nMIIB...\n-----END CERTIFICATE-----\n")
        bad = _os.path.join(d, "bad.crt")
        with open(bad, "w") as fh:
            fh.write('{"detail":"Missing or invalid API key"}')
        empty = _os.path.join(d, "empty.crt")
        open(empty, "w").close()
        assert looks(good) is True, "a real PEM cert was rejected"
        assert looks(bad) is False, "a JSON error body was accepted as a cert"
        assert looks(empty) is False, "an empty file was accepted as a cert"
        assert looks(_os.path.join(d, "nope.crt")) is False, "a missing file was accepted"


def test_the_message_tells_you_to_check_before_installing():
    """The command that caused this installed the file without looking at it.
    The message has to break that habit, not just report the symptom."""
    src = AGENT.read_text()
    i = src.index("is not a PEM ")
    msg = src[i:i + 700]
    assert "openssl x509" in msg, (
        "the message does not show how to check a cert before installing it")
    assert "trust.crt" in msg, "the message does not say which file to copy"
