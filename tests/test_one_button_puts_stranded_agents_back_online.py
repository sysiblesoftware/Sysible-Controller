"""Repair every agent's pinned trust anchor from one set of credentials.

ASKED FOR as "there should be a way to do this with a button click since I have
ssh credentials to all hosts. 1 button click with creds to get everything back
online", after a certificate rotation left a fleet unable to verify the
controller and the only cure on offer was copying a file onto each host by hand.

THE PRE-FLIGHT IS THE POINT, and it is why this is not just a loop. The incident
behind it had three faults stacked, and only the last explained why nothing
helped: a containerised controller issues its certificate from the container's
own hostname and bridge IP, while agents are told to dial the Docker host's
address. No trust anchor bridges that. A button that fanned out regardless would
have reported forty successes and left the fleet exactly as dead -- which is the
shape of the whole incident, where every step reported success.

THE PRE-FLIGHT ASKS cert_health, NOT ITSELF. A first draft of this route carried
its own SAN comparison, which is the drift cert_health's docstring warns about in
so many words: "a checker that computed the set a second time would be free to
drift from the thing that actually issues the cert, and then confidently clear a
cert the next regenerate would change." cert_health also checks what it cannot --
the certificate uvicorn is SERVING against the one on disk, the anchor against
the cert it anchors, and expiry.

And each host's repair ends by asking OpenSSL, ON THAT HOST, whether the anchor
now on disk actually verifies the controller. "File written, service restarted"
was reported as done several times while the fleet stayed down; it is not the
question the operator has.

Run: pytest tests/test_one_button_puts_stranded_agents_back_online.py
"""
import pytest


# ------------------------------------------------------------- the pre-flight

def _call_repair(monkeypatch, problems, roster=None):
    """Run the route with cert_health stubbed, without touching a host."""
    import backend.remote_routes as rr
    from backend import cert_health, db, tls_manager
    from backend.models.remote_models import RepairTrustRequest
    monkeypatch.setattr(tls_manager, "trust_bundle_bytes",
                        lambda: b"-----BEGIN CERTIFICATE-----\nx\n")
    monkeypatch.setattr(cert_health, "report", lambda cfg=None: {
        "problems": problems, "san_dns": ["controller"], "san_ips": ["192.168.8.247"]})
    monkeypatch.setattr(db, "list_agents",
                        lambda: roster if roster is not None
                        else [{"host_id": "h1", "hostname": "a", "ip": "10.0.0.5"}])
    monkeypatch.setattr(rr, "_repair_one",
                        lambda *a, **k: {"host": "10.0.0.5", "ok": True,
                                         "stage": "verified", "detail": "ok"})
    return rr.repair_trust(RepairTrustRequest(password="pw"))


def test_it_refuses_before_touching_a_host_when_the_cert_is_unusable(monkeypatch):
    """THE POINT. Forty successes that change nothing is the failure mode this
    whole incident had."""
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        _call_repair(monkeypatch, [
            {"code": "san_missing_address",
             "detail": "the certificate does not cover 192.168.8.247"}])
    assert e.value.status_code == 409
    assert "192.168.8.247" in e.value.detail, e.value.detail
    assert "change nothing" in e.value.detail, (
        "the refusal does not say that pushing an anchor would not help, which "
        "is the thing an operator is about to try again")
    assert "certs --fix" in e.value.detail, "the refusal does not name the fix"


def test_it_proceeds_when_cert_health_is_clean(monkeypatch):
    out = _call_repair(monkeypatch, [])
    assert out["attempted"] == 1 and out["repaired"] == 1, out
    assert out["certificate_covers"], "the result does not say what the cert covers"


def test_it_refuses_an_anchor_that_is_not_a_certificate(monkeypatch):
    from fastapi import HTTPException
    from backend import cert_health, tls_manager
    monkeypatch.setattr(tls_manager, "trust_bundle_bytes", lambda: b'{"detail":"nope"}')
    monkeypatch.setattr(cert_health, "report", lambda cfg=None: {"problems": []})
    import backend.remote_routes as rr
    from backend.models.remote_models import RepairTrustRequest
    with pytest.raises(HTTPException) as e:
        rr.repair_trust(RepairTrustRequest(password="pw"))
    assert e.value.status_code == 500 and "not a PEM" in e.value.detail


def test_it_says_so_when_there_are_no_agents(monkeypatch):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        _call_repair(monkeypatch, [], roster=[])
    assert e.value.status_code == 400 and "no enrolled agents" in e.value.detail


def test_a_revoked_agent_is_left_alone(monkeypatch):
    """A host deliberately let go must not be SSHed into by a fleet-wide button."""
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        _call_repair(monkeypatch, [], roster=[
            {"host_id": "h1", "hostname": "gone", "ip": "10.0.0.9", "revoked": 1}])
    assert e.value.status_code == 400, "a revoked agent was treated as repairable"


# --------------------------------------------------------- what runs on a host

class _FakeChannel:
    def __init__(self, rc): self._rc = rc
    def recv_exit_status(self): return self._rc


class _FakeStream:
    def __init__(self, text=b"", rc=0):
        self._t = text
        self.channel = _FakeChannel(rc)
    def read(self): return self._t
    def write(self, _d): pass
    def flush(self): pass


class _FakeSFTP:
    def __init__(self, sink): self.sink = sink
    def file(self, path, _mode):
        sink = self.sink
        class _F:
            def __enter__(self_inner): return self_inner
            def __exit__(self_inner, *a): return False
            def write(self_inner, data): sink["written"] = data
        sink["path"] = path
        return _F()
    def chmod(self, path, mode): self.sink["mode"] = mode
    def close(self): pass


class _FakeClient:
    def __init__(self, sink, rc=0): self.sink, self.rc = sink, rc
    def open_sftp(self): return _FakeSFTP(self.sink)
    def exec_command(self, cmd, timeout=None):
        self.sink["cmd"] = cmd
        return _FakeStream(), _FakeStream(b"ok", self.rc), _FakeStream()
    def close(self): pass


def _repair(monkeypatch, username="root", rc=0, restart=True):
    import backend.remote_routes as rr
    from backend.models.remote_models import RepairTrustRequest
    sink = {}
    monkeypatch.setattr(rr, "_new_ssh_client", lambda: _FakeClient(sink, rc))
    monkeypatch.setattr(rr, "_ssh_connect", lambda *a, **k: None)
    body = RepairTrustRequest(username=username, password="pw", restart_agent=restart)
    out = rr._repair_one("10.0.0.5", body, b"-----BEGIN CERTIFICATE-----\nx\n", "1.2.3.4:9000")
    return out, sink


def test_the_anchor_is_staged_then_installed_not_written_over_the_pin(monkeypatch):
    """A half-written file at the pinned path takes the agent DOWN rather than
    fixing it, and that file is the only thing between the agent and the
    controller."""
    out, sink = _repair(monkeypatch)
    assert sink["path"].startswith("/tmp/"), sink["path"]
    assert sink["mode"] == 0o600, "the staged anchor is world-readable"
    assert "install -D -m 0644" in sink["cmd"], sink["cmd"]
    assert "/etc/sysible/controller.crt" in sink["cmd"], sink["cmd"]


def test_it_refuses_to_install_something_that_is_not_a_certificate(monkeypatch):
    """The same mistake by hand -- a failed download writing an error body over
    the anchor -- is what made one host's failure unreadable."""
    _, sink = _repair(monkeypatch)
    assert "grep -q 'BEGIN CERTIFICATE'" in sink["cmd"], sink["cmd"]
    assert sink["cmd"].index("grep -q 'BEGIN CERTIFICATE'") < sink["cmd"].index("install -D"), (
        "the certificate check runs after the install, so a bad file lands first")


def test_it_proves_the_result_on_the_wire(monkeypatch):
    """THE THING THAT WAS MISSING EVERY OTHER TIME. A file written and a service
    restarted is not evidence the agent can reach the controller."""
    _, sink = _repair(monkeypatch)
    assert "openssl s_client" in sink["cmd"], sink["cmd"]
    assert "-CAfile" in sink["cmd"] and "-verify_return_error" in sink["cmd"], (
        "the verification cannot fail the command, so it proves nothing")
    assert "1.2.3.4:9000" in sink["cmd"], "it verifies against the wrong controller"


def test_a_failed_verification_is_reported_as_a_failure(monkeypatch):
    out, _ = _repair(monkeypatch, rc=1)
    assert out["ok"] is False
    assert "exited 1" in out["detail"], out


def test_a_successful_repair_says_what_it_did(monkeypatch):
    out, _ = _repair(monkeypatch)
    assert out["ok"] is True and out["stage"] == "verified", out
    assert "verified" in out["detail"] and "restarted" in out["detail"], out


def test_not_restarting_is_honoured(monkeypatch):
    out, sink = _repair(monkeypatch, restart=False)
    assert "systemctl restart sysible-agent" not in sink["cmd"], sink["cmd"]
    assert "restarted" not in out["detail"], out


def test_a_non_root_login_elevates_without_putting_the_password_on_argv(monkeypatch):
    _, sink = _repair(monkeypatch, username="admin")
    assert sink["cmd"].startswith("sudo -S -p ''"), sink["cmd"]
    assert "pw" not in sink["cmd"], (
        "the password is on the remote command line, so it is in that host's "
        "process table and shell history")


def test_the_staged_file_is_removed_whatever_happens(monkeypatch):
    _, sink = _repair(monkeypatch, rc=1)
    assert "rm -f" in sink["cmd"], sink["cmd"]
    assert sink["cmd"].rstrip().endswith("exit $rc"), (
        "the command does not return the real exit code after cleaning up")


def test_the_pin_path_is_taken_from_the_module_that_installs_it():
    """Two modules each holding their own copy of one path is what made a
    containerised controller ship the wrong anchor. Not repeated here."""
    import backend.remote_routes as rr
    from backend.agent_bundle import _CERT_INSTALL_PATH
    assert rr._agent_pin_path() == _CERT_INSTALL_PATH
