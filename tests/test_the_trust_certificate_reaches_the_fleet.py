"""Push the controller's trust anchor to every host, in one request.

    "There should be a 1 click option to push the trust cert to all the hosts.
     The hosts have a username and password stored for sudo."

Settings → TLS offered Download and nothing else, under its own red warning:
"Enrolled agents pin the current certificate. After replacing it, download the
Trust Certificate and redistribute it to every host, then restart the
controller — otherwise agents will fail to connect until they have the new
bundle." That is the product telling an operator to do by hand the one thing it
is in the best position to do itself, at the exact moment the fleet has stopped
talking to it.

Three things are guarded here.

1. WHAT IS PUSHED is exactly what the controller serves at
   /api/trust-certificate. Reading a path on this container instead would be a
   second source of truth for what the fleet is supposed to trust, and a fleet
   trusting a certificate the controller does not present is the failure this
   feature exists to end.
2. A HOST THAT CANNOT TAKE IT KEEPS WHAT IT HAS. A truncated certificate at
   /etc/sysible/controller.crt is worse than an old one: the agent can no
   longer verify the controller, so the controller cannot be used to fix it.
3. THE ANSWER IS PER HOST. "14 of 16" cannot say which two still trust the old
   certificate, and those two are the entire point.
"""
import os
import tempfile

os.environ.setdefault("SYSIBLE_API_KEY", "test-trust-key")
os.environ.setdefault("SYSIBLE_DATA_DIR", tempfile.mkdtemp(prefix="sysible-trust-"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import webgui.server as w  # noqa: E402
from client import api as client_api  # noqa: E402

_ORIGIN = {"origin": "https://testserver", "host": "testserver"}

def _a_real_certificate() -> str:
    """A GENUINE self-signed certificate, generated once for this module.

    A hand-typed PEM-shaped string would exercise the plumbing and nothing
    else: the fingerprint is computed from the DER inside the base64, so a
    body that is not really base64 makes that assertion vacuous — which is
    exactly what the first version of this file did."""
    import pathlib
    import subprocess
    d = pathlib.Path(tempfile.mkdtemp(prefix="sysible-trust-pem-"))
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem"),
                    "-days", "1", "-nodes", "-subj", "/CN=sysible-controller"],
                   check=True, capture_output=True)
    return (d / "c.pem").read_text().strip()


PEM = _a_real_certificate()

FLEET = [
    {"id": "arch-lab-1", "label": "arch-lab-1", "kind": "agent", "environment": "Dev"},
    {"id": "rocky-lab-1", "label": "rocky-lab-1", "kind": "agent", "environment": "Dev"},
    {"id": "ssh-box", "label": "ssh-box", "kind": "ssh", "environment": "Dev"},
]


@pytest.fixture()
def client(monkeypatch):
    c = TestClient(w.app, base_url="https://testserver")
    monkeypatch.setattr(w.api, "admin_login",
                        lambda u, p: {"role": "superuser", "token": "tok",
                                      "must_change_password": False, "sudo_connect": False})
    monkeypatch.setattr(w.api, "whoami", lambda: {"username": "alice", "role": "superuser"})
    assert c.post("/api/login", json={"username": "alice", "password": "pw"},
                  headers=_ORIGIN).status_code == 200
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", lambda **k: list(FLEET))
    monkeypatch.setattr(w.sudo_store, "resolve", lambda u, l: "hunter2")
    monkeypatch.setattr(w, "_current_trust_pem", lambda: PEM)
    return c


@pytest.fixture()
def dispatched(monkeypatch):
    seen = []
    answers = {}

    def _d(entry, command, kind, become=None, token=None, desc=None, **kw):
        seen.append({"host": entry["label"], "command": command, "desc": desc,
                     "become": become, **kw})
        return answers.get(entry["label"],
                           {"code": 0, "stdout": "Trust certificate installed.",
                            "stderr": "", "error": None})

    monkeypatch.setattr(w, "_dispatch_one", _d)
    monkeypatch.setattr(w, "_session_token", lambda r: "tok")
    return seen, answers


def _push(client, hosts=None):
    return client.post("/api/trust-certificate/distribute",
                       json={"hosts": hosts if hosts is not None else []},
                       headers=_ORIGIN)


# ---- the fleet, in one request ---------------------------------------------
def test_no_hosts_means_every_host(client, dispatched):
    seen, _ = dispatched
    r = _push(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pushed"] == 3 and body["failed"] == 0 and body["total"] == 3
    assert {d["host"] for d in seen} == {"arch-lab-1", "rocky-lab-1", "ssh-box"}


def test_named_hosts_are_the_only_ones_touched(client, dispatched):
    seen, _ = dispatched
    r = _push(client, ["arch-lab-1"])
    assert r.status_code == 200, r.text
    assert {d["host"] for d in seen} == {"arch-lab-1"}


def test_an_unknown_host_is_reported_not_dropped(client, dispatched):
    r = _push(client, ["arch-lab-1", "not-a-host"])
    assert r.status_code == 200, r.text
    rows = {x["host"]: x for x in r.json()["results"]}
    assert rows["not-a-host"]["ok"] is False
    assert "does not know this host" in rows["not-a-host"]["detail"]


def test_a_fleet_with_no_hosts_says_so(client, dispatched, monkeypatch):
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", lambda **k: [])
    assert _push(client).status_code == 404


def test_one_host_failing_does_not_sink_the_batch(client, dispatched):
    _, answers = dispatched
    answers["rocky-lab-1"] = {"code": 1, "stdout": "", "stderr": "sudo: a password is required",
                              "error": None}
    r = _push(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pushed"] == 2 and body["failed"] == 1
    rows = {x["host"]: x for x in body["results"]}
    assert rows["rocky-lab-1"]["ok"] is False
    assert "password is required" in rows["rocky-lab-1"]["detail"]
    assert rows["arch-lab-1"]["ok"] is True


def test_a_dispatch_that_raises_is_that_hosts_problem_only(client, dispatched, monkeypatch):
    def _boom(entry, *a, **k):
        if entry["label"] == "ssh-box":
            raise RuntimeError("connection reset")
        return {"code": 0, "stdout": "ok", "stderr": "", "error": None}
    monkeypatch.setattr(w, "_dispatch_one", _boom)
    body = _push(client).json()
    rows = {x["host"]: x for x in body["results"]}
    assert rows["ssh-box"]["ok"] is False and "connection reset" in rows["ssh-box"]["detail"]
    assert body["pushed"] == 2


def test_a_failure_with_no_output_still_names_its_error(client, dispatched):
    """"The install produced no output" was the whole report on a dispatch that
    failed with an error and printed nothing — which is every refused dispatch."""
    _, answers = dispatched
    answers["arch-lab-1"] = {"code": 1, "stdout": "", "stderr": "",
                             "error": "host is offline"}
    rows = {x["host"]: x for x in _push(client).json()["results"]}
    assert "host is offline" in rows["arch-lab-1"]["detail"]


# ---- what is pushed ---------------------------------------------------------
def test_the_certificate_pushed_is_the_one_the_controller_serves(client, dispatched):
    seen, _ = dispatched
    _push(client)
    for d in seen:
        assert PEM in d["command"], d["command"][:200]


def test_the_reply_carries_the_fingerprint_of_what_was_pushed(client, dispatched):
    """So the console can show that what landed is what Settings calls current,
    rather than asking the operator to take it on trust."""
    body = _push(client).json()
    assert body["fingerprint"], body
    assert body["fingerprint"].count(":") == 31, body["fingerprint"]
    assert body["fingerprint"] == w._trust_fingerprint(PEM)


def test_a_controller_with_no_certificate_refuses_rather_than_pushing_nothing(
        client, dispatched, monkeypatch):
    monkeypatch.setattr(w, "_current_trust_pem", lambda: "")
    r = _push(client)
    assert r.status_code == 409
    assert "nothing to distribute" in r.json()["detail"]


def test_the_fingerprint_matches_openssl():
    """Computed from the DER, not from the PEM text, which is what openssl
    x509 -fingerprint -sha256 reports and what Settings already shows."""
    import subprocess
    import tempfile as _tf
    import pathlib
    d = pathlib.Path(_tf.mkdtemp())
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem"),
                    "-days", "1", "-nodes", "-subj", "/CN=t"],
                   check=True, capture_output=True)
    pem = (d / "c.pem").read_text()
    out = subprocess.run(["openssl", "x509", "-in", str(d / "c.pem"), "-noout",
                          "-fingerprint", "-sha256"],
                         check=True, capture_output=True, text=True).stdout
    expected = out.split("=", 1)[1].strip()
    assert w._trust_fingerprint(pem) == expected


# ---- how it reaches the host ------------------------------------------------
def test_it_runs_as_root_with_the_stored_sudo_password(client, dispatched):
    """"The hosts have a username and password stored for sudo" — writing to
    /etc/sysible and restarting a unit both need root, and the password is the
    one already in the store for the acting operator."""
    seen, _ = dispatched
    _push(client)
    for d in seen:
        assert d["become"] == "hunter2", d
        assert d["needs_sudo"] is True and d["want_root"] is True


def test_a_host_with_no_stored_password_is_told_where_to_put_one(client, dispatched,
                                                                 monkeypatch):
    monkeypatch.setattr(w.sudo_store, "resolve", lambda u, l: None)
    monkeypatch.setattr(w.dispatch, "list_merged_hosts",
                        lambda **k: [{**FLEET[0], "requires_sudo_password": True}])
    rows = _push(client).json()["results"]
    assert rows[0]["ok"] is False
    assert "Sudo Password" in rows[0]["detail"]
    assert "foot of the left sidebar" in rows[0]["detail"]


def _run_on_a_fake_host(pem, root):
    """Run the real script against a sandbox root, and say what happened.

    STRING-MATCHING THE SCRIPT IS NOT ENOUGH, and this test file learned that
    the hard way: an earlier version asserted that "openssl x509" appeared in
    the command and before "mv -f", which stayed true when the verification was
    disabled by changing its guard to something always false. A script that
    reads correctly and does not run is exactly the failure this has to catch,
    so it is run.
    """
    import pathlib
    import subprocess
    script = client_api.cmd_install_trust_cert(pem)
    script = script.replace("/etc/sysible", str(root / "etc/sysible"))
    # Nowhere near this machine's real trust stores.
    script = script.replace("/usr/local/share/ca-certificates", str(root / "no-deb"))
    script = script.replace("/etc/pki/ca-trust/source/anchors", str(root / "no-rpm"))
    f = root / "run.sh"
    pathlib.Path(f).write_text(script)
    return subprocess.run(["sh", str(f)], capture_output=True, text=True)


def test_a_good_certificate_is_installed(tmp_path):
    r = _run_on_a_fake_host(PEM, tmp_path)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert (tmp_path / "etc/sysible/controller.crt").read_text().strip() == PEM.strip()
    assert "Trust certificate installed" in r.stdout


def test_a_broken_certificate_never_replaces_a_working_one(tmp_path):
    """THE FAILURE THAT MATTERS. A truncated certificate at the pinned path
    takes the host off the controller — and the controller is the channel you
    would use to reach it and put it back. So the new file is written beside
    the old one, parsed, and only then moved into place."""
    assert _run_on_a_fake_host(PEM, tmp_path).returncode == 0
    good = (tmp_path / "etc/sysible/controller.crt").read_text()

    r = _run_on_a_fake_host(
        "-----BEGIN CERTIFICATE-----\nAAAAnotacertificate\n-----END CERTIFICATE-----",
        tmp_path)
    assert r.returncode != 0, "a certificate openssl cannot read was accepted"
    assert "did not arrive intact" in r.stderr, r.stderr
    assert (tmp_path / "etc/sysible/controller.crt").read_text() == good, \
        "the host lost the certificate it had"
    assert not (tmp_path / "etc/sysible/controller.crt.new").exists(), \
        "a half-written certificate was left behind"


def test_the_fingerprint_it_reports_is_the_one_it_installed(tmp_path):
    r = _run_on_a_fake_host(PEM, tmp_path)
    assert w._trust_fingerprint(PEM) in r.stdout, (r.stdout, w._trust_fingerprint(PEM))


def test_the_agent_is_restarted_so_it_picks_the_anchor_up(client, dispatched):
    seen, _ = dispatched
    _push(client)
    assert "systemctl restart sysible-agent.service" in seen[0]["command"]


def test_a_host_without_an_agent_is_not_called_a_failure(client, dispatched):
    """The anchor is worth having on a host that has no agent yet. Reporting
    "the install failed" because there was no unit to bounce would be false."""
    cmd = client_api.cmd_install_trust_cert(PEM)
    assert "No sysible-agent service" in cmd
    assert "restarted=no" in cmd


def test_the_certificate_cannot_break_out_of_its_heredoc(client):
    """It is interpolated into a shell script. A PEM cannot contain the
    terminator — but checking beats assuming for a string that is about to
    become a command on every host in the fleet."""
    with pytest.raises(ValueError):
        client_api.cmd_install_trust_cert("x\nSYSIBLE_TRUST_EOF\nrm -rf /\n")
    with pytest.raises(ValueError):
        client_api.cmd_install_trust_cert("   ")


# ---- who may do it ----------------------------------------------------------
def test_it_needs_a_session(dispatched):
    c = TestClient(w.app, base_url="https://testserver")
    r = c.post("/api/trust-certificate/distribute", json={"hosts": []}, headers=_ORIGIN)
    assert r.status_code in (401, 403), r.status_code


def test_an_operator_is_not_enough(monkeypatch, dispatched):
    """Replacing what a host trusts about this controller is a step above
    running a command on it: get it wrong and the agent can no longer verify
    the controller, which is also the channel you would use to put it right."""
    c = TestClient(w.app, base_url="https://testserver")
    monkeypatch.setattr(w.api, "admin_login",
                        lambda u, p: {"role": "operator", "token": "tok",
                                      "must_change_password": False, "sudo_connect": False})
    monkeypatch.setattr(w.api, "whoami", lambda: {"username": "bob", "role": "operator"})
    assert c.post("/api/login", json={"username": "bob", "password": "pw"},
                  headers=_ORIGIN).status_code == 200
    r = c.post("/api/trust-certificate/distribute", json={"hosts": []}, headers=_ORIGIN)
    assert r.status_code == 403, r.status_code
