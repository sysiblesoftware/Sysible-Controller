"""API-key-gated agent bundle (GET /remote/agent-bundle): lets a trusted machine
peer (e.g. SLEP enrolling the VMs it just built) mint a one-time AGENT enrollment
bundle with only the machine API key — no human superuser login token — and with
the controller's REAL LAN address baked in (not loopback), so a remote host can
reach back. This is the agent (pull) enrollment path, distinct from the Connect
SSH-transport POST /hosts (superuser-gated)."""
import io
import zipfile

import backend.db as db
from conftest import key_headers


def _a_controller_at(monkeypatch, tmp_path, ip="10.0.0.9"):
    """Save a controller address AND pin everything the bundle route otherwise
    reads off the machine it is running on.

    Two inputs to this route came from outside the test and were never pinned, so
    what it answered depended on the box and on what had run before it:

      * bundle_addresses() self-heals a saved PRIVATE ip that is not one of this
        box's live NICs -- a dead DHCP lease -- by falling back to the detected
        NIC. 10.0.0.9 is private and is nobody's NIC, so the saved address was
        replaced by whatever the runner happened to have (192.0.2.2 in a CI
        container, a LAN address on a laptop). The assertions below then described
        the runner's network, not the route. Making the saved ip a live NIC keeps
        it verbatim -- the house pattern, see tests/test_bundle_ip_heal.py.

      * The route name-checks the bundled address against the LEAF certificate,
        backend.tls_manager.CERT_FILE, and falls back to the trust anchor only
        when that file is absent. That is certs/server.crt, which is gitignored
        and which no test writes -- it is put there by the controller itself
        (install_sysible.sh, docker/entrypoint.sh, tls_manager's bootstrap). So
        whether a leaf is on disk, and which addresses its SAN covers, depends on
        whether the app has ever been started in this checkout and on what
        address it was configured for at the time. A leftover leaf for an
        unrelated address turned this route into a 409 and no bundle was minted,
        on exactly the checkouts where somebody had run the thing.

    Pointing both cert paths at nothing puts that TLS guard out of the picture:
    it has its own tests in test_an_agent_that_cannot_connect_says_why.py, and a
    controller with no certificate yet (mid-install) is a state the route already
    supports -- it ships the bundle without a pin rather than refusing."""
    from backend import agent_bundle, tls_manager
    db.set_controller_config("", ip, "ip", 9000)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [ip])
    monkeypatch.setattr(tls_manager, "CERT_FILE", tmp_path / "no-cert-installed.crt")
    monkeypatch.setattr(agent_bundle, "_trust_cert_path", lambda: None)
    return ip


def test_agent_bundle_requires_api_key(controller):
    r = controller.get("/remote/agent-bundle")
    assert r.status_code in (401, 403)


def test_agent_bundle_works_with_api_key_only(controller, make_admin, monkeypatch, tmp_path):
    # An admin already exists, so a token-less superuser check would 401 — proving the
    # route is authorized by the API key ALONE (like /self-enroll-bundle).
    make_admin("someadmin", "superuser")
    ip = _a_controller_at(monkeypatch, tmp_path)
    r = controller.get("/remote/agent-bundle", headers=key_headers())
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = z.namelist()
    assert "agent.py" in names and "run_agent.sh" in names and "sysible_agent.env" in names
    env = z.read("sysible_agent.env").decode()
    # A reachable controller URL is baked in, and it is NOT loopback (a remote VM must
    # be able to reach back — unlike the self-enroll bundle which forces 127.0.0.1).
    # The address the admin SAVED, verbatim — not the runner's own NIC. This used
    # to be a bare "https://" prefix check, which the detected NIC also satisfied,
    # so the self-heal above could swap the address out without failing anything.
    assert f"SYSIBLE_CONTROLLER=https://{ip}:9000" in env, env
    assert "127.0.0.1" not in env and "localhost" not in env


def test_agent_bundle_mints_fresh_token_each_call(controller, make_admin, monkeypatch, tmp_path):
    make_admin("someadmin", "superuser")
    _a_controller_at(monkeypatch, tmp_path)
    envs = []
    for _ in range(2):
        r = controller.get("/remote/agent-bundle", headers=key_headers())
        assert r.status_code == 200, r.text
        z = zipfile.ZipFile(io.BytesIO(r.content))
        envs.append(z.read("sysible_agent.env").decode())
    tok = lambda e: next((l.split("=", 1)[1] for l in e.splitlines() if l.startswith("SYSIBLE_ENROLL_TOKEN=")), "")
    # Each call bakes a NEW single-use token, so one bundle can be installed per host.
    assert tok(envs[0]) and tok(envs[1]) and tok(envs[0]) != tok(envs[1])
