"""The module that writes the trust anchor and the one that ships it must agree.

REPORTED as a hypervisor's agent refusing to check in after a cert regen, with
"certificate verify failed" against its pinned copy. The pin was stale, which is
expected after a rotation -- but the reason it STAYED broken is that the bundle
had never shipped the right file on this deployment.

  tls_manager.TRUST_FILE  = SYSIBLE_CERT_DIR / "trust.crt"
  agent_bundle.TRUST_FILE = SYSIBLE_TRUST_FILE, else PROJECT_ROOT/certs/trust.crt

The container sets SYSIBLE_CERT_DIR=/data/certs (a named volume holding the DB,
certs and API key) and SYSIBLE_CERT_FILE=/data/certs/server.crt. It never set
SYSIBLE_TRUST_FILE. So tls_manager wrote /data/certs/trust.crt while agent_bundle
looked at /app/certs/trust.crt -- inside the read-only image, where nothing puts
it. _trust_cert_path() found no trust.crt, took its documented fallback, and
shipped the LEAF.

Every agent bundle built by a containerised controller therefore pinned
server.crt, which is exactly the failure trust.crt exists to prevent: the next
leaf rotation invalidates every pin in the fleet. Silent, because falling back to
the leaf is correct on a controller that genuinely has no trust.crt, and looks
identical from inside agent_bundle.

Fixed by deriving both from SYSIBLE_CERT_DIR, so no path can be set right for one
file and left wrong for the other. These tests check the agreement rather than
the two literals, because the literals are what drifted.

Run: pytest tests/test_a_containerised_controller_ships_the_right_anchor.py
"""
import importlib
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

# The container's own values, read off the Dockerfile rather than retyped, so
# this test follows a change to the image instead of pinning a stale copy.
def _dockerfile_env():
    env = {}
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        for key in ("SYSIBLE_CERT_DIR", "SYSIBLE_CERT_FILE", "SYSIBLE_TRUST_FILE",
                    "SYSIBLE_API_KEY_FILE"):
            if key + "=" in line:
                env[key] = line.split(key + "=", 1)[1].strip().rstrip("\\").strip()
    return env


def _resolve_under(env):
    """What the two modules resolve TRUST_FILE to under this environment.

    Run in a subprocess: both modules read their paths at import time, so a
    reload inside this process leaks the patched environment into every test
    that imports them afterwards."""
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "import backend.agent_bundle as ab, backend.tls_manager as tm\n"
        "print(ab.TRUST_FILE); print(tm.TRUST_FILE); print(ab.CERT_FILE)\n"
        % str(ROOT)
    )
    e = dict(os.environ)
    for k in ("SYSIBLE_CERT_DIR", "SYSIBLE_CERT_FILE", "SYSIBLE_TRUST_FILE"):
        e.pop(k, None)
    e.update(env)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       timeout=120, env=e, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    return {"bundle_trust": lines[0], "manager_trust": lines[1], "bundle_cert": lines[2]}


def test_the_dockerfile_still_relocates_the_cert_directory():
    """If this stops being true the rest of the file is checking nothing."""
    env = _dockerfile_env()
    assert env.get("SYSIBLE_CERT_DIR"), "the image no longer sets SYSIBLE_CERT_DIR"
    assert env["SYSIBLE_CERT_DIR"] != str(ROOT / "certs"), env


def test_the_bundle_and_the_manager_agree_in_the_container():
    """THE BUG. Under the image's own environment they pointed at different
    directories, and only one of them was ever written to."""
    env = {k: v for k, v in _dockerfile_env().items() if k.startswith("SYSIBLE_")}
    got = _resolve_under(env)
    assert got["bundle_trust"] == got["manager_trust"], (
        "the controller writes its trust anchor to %s and the agent bundle ships "
        "whatever is at %s -- so the bundle pins the leaf instead"
        % (got["manager_trust"], got["bundle_trust"]))


def test_the_trust_anchor_lives_beside_the_cert_it_anchors():
    """Both files belong in the same directory: that directory is the volume
    that survives a container rebuild. A trust anchor inside the image is lost
    on every rebuild even when it is written."""
    env = {k: v for k, v in _dockerfile_env().items() if k.startswith("SYSIBLE_")}
    got = _resolve_under(env)
    assert os.path.dirname(got["bundle_trust"]) == env["SYSIBLE_CERT_DIR"], got
    assert os.path.dirname(got["bundle_cert"]) == env["SYSIBLE_CERT_DIR"], got


def test_they_agree_on_a_plain_host_install_too():
    """No env at all -- the install_sysible.sh case. $BASE/certs for both."""
    got = _resolve_under({})
    assert got["bundle_trust"] == got["manager_trust"], got
    assert got["bundle_trust"].endswith("/certs/trust.crt"), got


def test_an_explicit_override_still_wins():
    """Someone who sets the per-file var deliberately keeps that behaviour."""
    got = _resolve_under({"SYSIBLE_CERT_DIR": "/data/certs",
                          "SYSIBLE_TRUST_FILE": "/elsewhere/anchor.pem"})
    assert got["bundle_trust"] == "/elsewhere/anchor.pem", got
