"""A containerised controller's certificate must cover the address agents dial.

REPORTED as "the agent still isn't working ... this has happened a few different
times". The recurrence was the clue: every fresh /data volume reproduced it.

TWO ENV VARS HAVE ALWAYS MEANT THE SAME THING, read by different halves:

    SYSIBLE_CONTROLLER_HOSTNAMES   only docker/entrypoint.sh, for the cert SAN
    SYSIBLE_CONTROLLER_ADDR        only the backend, for what agent bundles
                                   advertise (agent_bundle._advertised_addr)

Both default to empty in docker-compose.yml. So:

  * Neither set -- the SAN is localhost, 127.0.0.1, the container hostname and a
    172.x bridge address. No managed host can route to any of them, let alone
    verify them, and nothing said so.
  * ADDR set, HOSTNAMES not -- the natural thing to do, because ADDR is what the
    console and the docs talk about. Agents are then told to dial an address the
    certificate does not cover, and fail verification forever. That reads as
    "the agent will not check in", and cost a fleet several rounds of re-copying
    certificates that could never have worked whatever was copied.

The entrypoint now reads BOTH, so setting either is enough, and says plainly at
startup when neither is set.

The SAN builder is extracted from the entrypoint and RUN here rather than
pattern-matched, because what matters is the address list it produces -- and the
cert is then actually generated and verified with openssl, since a SAN string
that looks right and a certificate that accepts an IP are different claims.

Run: pytest tests/test_a_container_certificate_covers_the_address_agents_dial.py
"""
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("openssl") is None,
    reason="needs bash and openssl to run the entrypoint's own SAN logic")


def _san_block() -> str:
    """The entrypoint's SAN construction, lifted verbatim.

    Taken from the file rather than copied into this test, so it cannot drift:
    if someone rewrites the loop, this runs the rewrite."""
    src = ENTRYPOINT.read_text()
    start = src.index('SAN="DNS:localhost,IP:127.0.0.1,DNS:$(hostname)"')
    end = src.index('log "certificate SAN: $SAN"')
    body = src[start:end]
    # Drop the log lines: log() is defined earlier in the entrypoint and this
    # fragment runs standalone.
    body = "\n".join(ln for ln in body.splitlines() if not ln.strip().startswith("log "))
    body = re.sub(r"if \[\[ -z \"\$\{SYSIBLE_CONTROLLER_HOSTNAMES:-\}\".*?fi\n", "",
                  body, flags=re.S)
    return "set -euo pipefail\n" + body + '\necho "$SAN"\n'


def _san(**env) -> str:
    script = _san_block()
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       timeout=60, env={"PATH": "/usr/bin:/bin", **env})
    assert r.returncode == 0, f"{r.stderr}\n--- script ---\n{script}"
    return r.stdout.strip()


def test_setting_only_the_backend_variable_is_enough():
    """THE BUG. ADDR is the one an operator sets, and it reached the SAN of
    nothing."""
    san = _san(SYSIBLE_CONTROLLER_ADDR="192.168.8.247")
    assert "IP:192.168.8.247" in san, (
        "SYSIBLE_CONTROLLER_ADDR does not reach the certificate SAN, so every "
        f"agent told to dial that address fails verification. SAN: {san}")


def test_the_older_variable_still_works():
    san = _san(SYSIBLE_CONTROLLER_HOSTNAMES="controller.example.com")
    assert "DNS:controller.example.com" in san, san


def test_setting_both_does_not_duplicate_the_entry():
    san = _san(SYSIBLE_CONTROLLER_HOSTNAMES="192.168.8.247",
               SYSIBLE_CONTROLLER_ADDR="192.168.8.247")
    assert san.count("IP:192.168.8.247") == 1, san


def test_an_address_pasted_as_a_url_still_works():
    """ADDR is displayed next to URLs in the console, so it gets pasted as one.
    A SAN entry of 'https://192.168.8.247:9000' matches nothing."""
    san = _san(SYSIBLE_CONTROLLER_ADDR="https://192.168.8.247:9000")
    assert "IP:192.168.8.247" in san, san
    assert "https" not in san and ":9000" not in san, san


def test_with_neither_set_nothing_routable_is_claimed():
    """The honest outcome: localhost and this container only. The entrypoint
    warns in this case -- see the next test."""
    san = _san()
    assert "IP:127.0.0.1" in san and "DNS:localhost" in san, san
    assert "192.168" not in san, san


def test_the_entrypoint_warns_when_no_address_is_set():
    """A controller that cannot serve any remote agent must say so at the one
    moment somebody is reading its log."""
    src = ENTRYPOINT.read_text()
    i = src.index("SYSIBLE_CONTROLLER_HOSTNAMES:-}\" && -z \"${SYSIBLE_CONTROLLER_ADDR")
    warn = src[i:i + 900]
    assert "WARNING" in warn, "nothing warns when neither address variable is set"
    assert "SYSIBLE_CONTROLLER_ADDR" in warn, "the warning does not name the fix"


def test_the_generated_certificate_really_accepts_that_address(tmp_path):
    """A SAN string that reads correctly and a certificate that accepts an IP
    are two different claims. openssl settles it."""
    san = _san(SYSIBLE_CONTROLLER_ADDR="192.168.8.247")
    crt, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(crt), "-days", "1",
                    "-subj", "/CN=sysible-controller",
                    "-addext", "subjectAltName=" + san],
                   capture_output=True, timeout=120, check=True)
    ok = subprocess.run(["openssl", "verify", "-CAfile", str(crt),
                         "-verify_ip", "192.168.8.247", str(crt)],
                        capture_output=True, text=True, timeout=60)
    assert ok.returncode == 0, f"the cert does not accept the advertised IP: {ok.stdout}{ok.stderr}"
    bad = subprocess.run(["openssl", "verify", "-CAfile", str(crt),
                          "-verify_ip", "10.9.9.9", str(crt)],
                         capture_output=True, text=True, timeout=60)
    assert bad.returncode != 0, (
        "the cert accepts an address that is not in its SAN, so this test would "
        "pass whatever the SAN said")
