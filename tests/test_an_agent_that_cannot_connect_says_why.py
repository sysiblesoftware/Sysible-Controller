"""An agent that cannot connect must say so once, not loop on a traceback.

REPORTED from four freshly built VMs, none of which enrolled:

    ✗ ubuntu-1 ... agent installed, but Sysible Controller still does not list it
    ✗ rocky-1  ... (the same)   ✗ arch-1 ...   ✗ suse-1 ...
    Enrolled 0/4 into Sysible Controller.

and then, from rocky-1:

    Active: activating (auto-restart) (Result: exit-code)
    Process: 22181 ExecStart=/bin/python3 /opt/sysible-agent/agent.py
             (code=exited, status=1/FAILURE)
    sysible-agent.service: Main process exited, code=exited, status=1/FAILURE

The same failure on four distributions spanning Python 3.6 to 3.14, so not the
interpreter. main() caught requests' HTTPError and nothing else, and TWO common
failures are not HTTPError:

  * a refused/unroutable/unresolvable controller, which is RequestException;

  * A MISSING PINNED CERTIFICATE, which is not even that. The agent fails closed:
    with no /etc/sysible/controller.crt it points SESSION.verify at that path
    anyway, and requests' HTTPAdapter.cert_verify then raises a BARE OSError
    ("Could not find a suitable TLS CA certificate bundle, invalid path"). That
    call sits outside the try that turns OSError into ConnectionError, so it is
    not a RequestException and no clause saw it.

Both left main() as a traceback. With Restart=always that is a traceback every
few seconds for ever, which is why the journal had nothing legible in it.

And a bundle built when the controller had no certificate shipped WITHOUT one,
while run_agent.sh printed a comment and exited 0 -- so the installer reported
success over a service that could never register. That comment claimed the agent
"will fall back to default cert verification", which stopped being true when
pinning was made fail-closed.

Run: pytest tests/test_an_agent_that_cannot_connect_says_why.py
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
AGENT = REPO / "host_agent" / "agent.py"
sys.path.insert(0, str(REPO))


def _agent(monkeypatch, raiser, url="https://10.9.9.9:9000"):
    """Load agent.py fresh and drive main() with a register() that fails."""
    monkeypatch.setenv("SYSIBLE_CONTROLLER", url)
    spec = importlib.util.spec_from_file_location("agent_under_test", AGENT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.load_state = lambda: {}
    m.get_enroll_token = lambda: "a-token"
    m._request = raiser
    return m


def _run(monkeypatch, capsys, raiser, **kw):
    m = _agent(monkeypatch, raiser, **kw)
    with pytest.raises(SystemExit) as e:
        m.main()
    return e.value.code, capsys.readouterr().err


# ---- the missing pin, which is the one that had no handler at all -----------
def test_a_missing_pinned_certificate_is_named(monkeypatch, capsys):
    import requests  # noqa: F401

    def boom(*a, **k):
        raise OSError("Could not find a suitable TLS CA certificate bundle, "
                      "invalid path: /etc/sysible/controller.crt")

    code, err = _run(monkeypatch, capsys, boom)
    assert code == 1, "a missing cert is worth retrying — the bundle can arrive"
    assert "pinned controller certificate is missing" in err, err
    assert "Traceback" not in err


def test_the_missing_pin_says_how_to_fix_it(monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("Could not find a suitable TLS CA certificate bundle, "
                      "invalid path: /etc/sysible/controller.crt")

    _, err = _run(monkeypatch, capsys, boom)
    assert "re-download the bundle" in err.lower() or "run_agent.sh" in err, err


# ---- and the unreachable controller -----------------------------------------
@pytest.mark.parametrize("msg,expect", [
    ("Max retries exceeded (Caused by NewConnectionError('…: Connection refused'))",
     "nothing is listening"),
    ("Failed to establish a new connection: [Errno 113] No route to host",
     "no route from this host"),
    ("Failed to resolve 'controller' ([Errno -2] Name or service not known)",
     "does not resolve"),
])
def test_an_unreachable_controller_is_named(monkeypatch, capsys, msg, expect):
    """The wording is _why_unreachable's, which already existed and is already
    tested (test_agent_says_why_it_cannot_reach_the_controller.py). This asserts
    that main() REACHES it -- the first version of this change shipped a second
    _why_unreachable further down the file, which silently shadowed the real one
    and replaced every one of these sentences with a worse paraphrase. That file's
    tests caught it."""
    import requests

    def boom(*a, **k):
        raise requests.exceptions.ConnectionError(msg)

    code, err = _run(monkeypatch, capsys, boom)
    assert code == 1
    assert "could not reach the controller at https://10.9.9.9:9000" in err, err
    assert expect in err.lower(), err
    assert "Traceback" not in err


def test_only_one_definition_of_the_reason_exists():
    """A second one shadows the first and nothing says so."""
    import re
    src = AGENT.read_text(encoding="utf-8")
    assert len(re.findall(r"^def _why_unreachable", src, re.M)) == 1


def test_a_rejected_certificate_is_named(monkeypatch, capsys):
    import requests

    def boom(*a, **k):
        raise requests.exceptions.SSLError("certificate verify failed")

    _, err = _run(monkeypatch, capsys, boom)
    assert "pinned controller cert" in err, err


def test_the_message_is_one_line_not_a_traceback(monkeypatch, capsys):
    import requests

    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("x" * 2000)

    _, err = _run(monkeypatch, capsys, boom)
    lines = [l for l in err.splitlines() if l.startswith("[agent] could not reach")]
    assert len(lines) == 1, err[:400]
    assert len(lines[0]) < 400, "the whole nested repr went to the journal"


def test_an_http_refusal_still_takes_its_own_path(monkeypatch, capsys):
    """requests.exceptions.RequestException IS an OSError, so the new OSError
    clause has to hand HTTP errors on rather than swallowing them -- otherwise
    _enrollment_refused's one-line verdict and its 78 would both be lost."""
    import requests
    m = _agent(monkeypatch, None)
    seen = []

    def reg():
        seen.append(1)
        raise requests.exceptions.HTTPError("429 Too Many Requests")

    m.register = reg
    with pytest.raises(SystemExit) as e:
        m.main()
    assert e.value.code == 1 and seen, "the HTTPError path was not taken"


# ---- the bundle that could never have worked --------------------------------
def test_a_bundle_with_no_certificate_refuses_to_install():
    from backend import agent_bundle
    script = agent_bundle._run_script(include_cert=False)
    assert subprocess.run(["sh", "-n"], input=script, capture_output=True,
                          text=True).returncode == 0
    assert "carries no controller TLS certificate" in script, script[:400]
    assert "exit 1" in script


def test_a_bundle_with_a_certificate_still_installs_it():
    from backend import agent_bundle
    script = agent_bundle._run_script(include_cert=True)
    assert "cp -f ./server.crt" in script
    assert "carries no controller TLS certificate" not in script


def test_the_stale_promise_of_a_fallback_is_gone():
    """The comment said the agent "will fall back to default cert verification".
    It will not: pinning is fail-closed. A comment that describes behaviour the
    code dropped is how four dead agents got called installed."""
    # The GENERATED script, not the module source: the source now carries a
    # comment explaining that the promise was removed, and matching on that is
    # the test reading its own changelog.
    from backend import agent_bundle
    script = agent_bundle._run_script(include_cert=False)
    assert "fall back to default cert" not in script, script[:400]


# ---- the pin must authenticate the address the bundle carries ---------------
def _cert(tmp_path, san):
    """A real certificate, from openssl, with the SAN under test."""
    crt = tmp_path / "c.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(tmp_path / "k.pem"), "-out", str(crt),
                    "-days", "1", "-subj", "/CN=sysible-controller",
                    "-addext", "subjectAltName=" + san],
                   capture_output=True, check=True)
    return crt


def test_a_container_shaped_cert_does_not_cover_the_host_address(tmp_path):
    """THE REPORTED STATE, exactly:

        agents will call: ['172.16.100.135'] on port 9000
        cert bundled    : /data/certs/server.crt

    where docker/entrypoint.sh built that SAN from localhost, 127.0.0.1, the
    container hostname and the container's own bridge IP. The host's address is
    none of those, and nothing compared the two.
    """
    from backend.agent_bundle import cert_uncovered_addresses
    crt = _cert(tmp_path, "DNS:localhost,IP:127.0.0.1,IP:172.18.0.4")
    assert cert_uncovered_addresses(crt, ["172.16.100.135"]) == ["172.16.100.135"]


def test_an_address_the_cert_covers_is_not_reported(tmp_path):
    from backend.agent_bundle import cert_uncovered_addresses
    crt = _cert(tmp_path, "DNS:localhost,IP:127.0.0.1,IP:172.16.100.135")
    assert cert_uncovered_addresses(crt, ["172.16.100.135", "127.0.0.1"]) == []


def test_a_hostname_is_matched_against_the_dns_names(tmp_path):
    from backend.agent_bundle import cert_uncovered_addresses
    crt = _cert(tmp_path, "DNS:localhost,DNS:ctrl.corp.example")
    assert cert_uncovered_addresses(crt, ["ctrl.corp.example"]) == []
    assert cert_uncovered_addresses(crt, ["other.corp.example"]) == ["other.corp.example"]


def test_a_wildcard_covers_its_subdomains(tmp_path):
    from backend.agent_bundle import cert_uncovered_addresses
    crt = _cert(tmp_path, "DNS:*.corp.example")
    assert cert_uncovered_addresses(crt, ["ctrl.corp.example"]) == []


def test_a_certificate_that_cannot_be_read_is_not_a_refusal(tmp_path):
    """A check that cannot run must not become a refusal: that would turn an
    unreadable file into "you cannot enrol anything", which is worse than the
    problem it guards."""
    from backend.agent_bundle import cert_uncovered_addresses
    assert cert_uncovered_addresses(tmp_path / "missing.crt", ["1.2.3.4"]) == []
    bad = tmp_path / "bad.crt"
    bad.write_text("not a certificate")
    assert cert_uncovered_addresses(bad, ["1.2.3.4"]) == []


def test_the_route_refuses_a_bundle_its_pin_cannot_authenticate(
        controller, tmp_path, monkeypatch):
    """Through the route, not by reading it. The first version of this test only
    asserted that the symbol appeared in the function body -- which it still does
    in the import line, so replacing the call with `[]` passed. Mutation testing
    said so."""
    from conftest import key_headers
    import backend.db as db
    from backend import agent_bundle
    from backend import tls_manager as _tls

    crt = _cert(tmp_path, "DNS:localhost,IP:127.0.0.1,IP:172.18.0.4")
    db.set_controller_config("", "172.16.100.135", "ip", 9000)
    monkeypatch.setattr(agent_bundle, "_trust_cert_path", lambda: crt)
    # THE ROUTE NAME-CHECKS THE LEAF, not the anchor (remote_routes.py: it reads
    # tls_manager.CERT_FILE and only falls back to _trust_cert_path() when that
    # file does not exist). Patching the anchor alone left the route reading
    # whatever leaf happened to be in certs/ -- a gitignored directory that no
    # test writes and the controller itself does, so its presence and its SAN
    # depend on whether the app was ever started in this checkout. Both are
    # pinned, so the certificate under test is this test's own whichever of the
    # two the route decides to read.
    monkeypatch.setattr(_tls, "CERT_FILE", crt)
    # bundle_addresses SELF-HEALS a private address that is not a live NIC here,
    # so without this the route is asked about a detected test IP and the guard
    # under test is never the thing being measured.
    monkeypatch.setattr(agent_bundle, "bundle_addresses", lambda c: ["172.16.100.135"])
    r = controller.get("/remote/agent-bundle", headers=key_headers())
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "172.16.100.135" in detail, detail
    assert "Regenerate" in detail, "the refusal does not say how to fix it"


def test_the_route_still_mints_when_the_pin_covers_the_address(
        controller, tmp_path, monkeypatch):
    """The guard must not refuse a controller that is correctly configured."""
    from conftest import key_headers
    import backend.db as db
    from backend import agent_bundle
    from backend import tls_manager as _tls

    crt = _cert(tmp_path, "DNS:localhost,IP:127.0.0.1,IP:172.16.100.135")
    db.set_controller_config("", "172.16.100.135", "ip", 9000)
    monkeypatch.setattr(agent_bundle, "_trust_cert_path", lambda: crt)
    # THE ROUTE NAME-CHECKS THE LEAF, not the anchor (remote_routes.py: it reads
    # tls_manager.CERT_FILE and only falls back to _trust_cert_path() when that
    # file does not exist). Patching the anchor alone left the route reading
    # whatever leaf happened to be in certs/ -- a gitignored directory that no
    # test writes and the controller itself does, so its presence and its SAN
    # depend on whether the app was ever started in this checkout. Both are
    # pinned, so the certificate under test is this test's own whichever of the
    # two the route decides to read.
    monkeypatch.setattr(_tls, "CERT_FILE", crt)
    monkeypatch.setattr(agent_bundle, "bundle_addresses", lambda c: ["172.16.100.135"])
    r = controller.get("/remote/agent-bundle", headers=key_headers())
    assert r.status_code == 200, r.text
