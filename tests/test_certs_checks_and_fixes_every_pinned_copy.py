"""`sysiblectl certs [--fix]` — the operator-facing half of the cert audit.

The audit itself is tested in
test_a_certificate_that_cannot_authenticate_the_fleet_is_found.py; that is where
the wording and the findings live. THIS file drives the real bash with a fake
docker on PATH and asserts the things only the CLI can get wrong:

  * it fails with a non-zero status when something is broken, so a cron or a
    build step can depend on it instead of grepping output,
  * it checks the two pins that live OUTSIDE the controller container (SLEP's,
    and this host's own agent) and reports them separately,
  * `--fix` RE-PINS SLEP after rotating the cert. This is the hole the
    Regenerate button has always had: rotating a self-signed cert invalidates
    every pin by design, so fixing the controller breaks SLEP unless the same
    operation re-pins it. "Fixed one thing, broke another, reported success" is
    the failure mode this whole feature exists to end,
  * it refuses clearly when the container is absent or stopped, instead of
    printing a docker error and a traceback.
"""
import os
import functools
import re
import subprocess
import tempfile
import textwrap

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")

# Canned controller-side output. The Python tests own what these lines SAY; the
# shell only has to route them, so the fake emits the real shapes.
CLEAN = (
    "INFO\\tcertificate: self-signed, expires 2036-11-29 (3649 day(s) left)\n"
    "INFO\\t  covers: controller, localhost, 127.0.0.1, 172.16.100.135\n"
    "OK\\tthe certificate authenticates every address this controller publishes\n"
    "FINGERPRINT\\tAA:BB\n"
    "COUNT\\t0"
)
BROKEN = (
    "INFO\\tcertificate: self-signed, expires 2036-11-29 (3649 day(s) left)\n"
    "INFO\\t  covers: localhost, 127.0.0.1, 172.17.0.4\n"
    "BAD\\tagent bundles tell hosts to call 172.16.100.135, which this certificate "
    "does not cover -- every agent will install and then fail the TLS name check\n"
    "FIX\\treissue the certificate for 172.16.100.135, controller, localhost\n"
    "FINGERPRINT\\tAA:BB\n"
    "COUNT\\t1"
)

FAKE_DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOG"
case "$1" in
  inspect)
    case "$*" in
      *State.Status*)
        case "$*" in
          *slep*) printf '%s\n' "${FAKE_SLEP_STATE:-running}" ;;
          *)      printf '%s\n' "${FAKE_CTL_STATE:-running}" ;;
        esac
        exit 0 ;;
    esac
    case "$*" in
      *slep*) [ "${FAKE_NO_SLEP:-0}" = 1 ] && exit 1 ;;
      *)      [ "${FAKE_NO_CTL:-0}"  = 1 ] && exit 1 ;;
    esac
    exit 0 ;;
  exec)
    case "$*" in
      *cert_health.render*)
        [ "${FAKE_READ_FAIL:-0}" = 1 ] && { echo 'ModuleNotFoundError: backend' >&2; exit 1; }
        printf '%b\n' "$FAKE_REPORT"; exit 0 ;;
      *cert_health.repair*)
        [ "${FAKE_FIX_FAIL:-0}" = 1 ] && { echo 'Traceback: boom' >&2; exit 1; }
        printf '%b\n' "${FAKE_FIX_OUT:-fixed\n\n172.16.100.135 controller localhost\n1}"
        exit 0 ;;
      *CERT_FILE*)
        # server.crt: the LEAF first, then the chain. The command takes the
        # first block, so this file is what proves it takes the right one.
        cat "${FAKE_SERVER_CRT:-$FAKE_NEW_PEM}"; exit 0 ;;
      *trust_bundle_bytes*)
        # trust.crt: the CA. DISTINCT from the leaf, which is the whole point --
        # while these two were the same file, pinning the wrong one looked fine.
        cat "${FAKE_CA_PEM:-$FAKE_NEW_PEM}"; exit 0 ;;
      *s_client*)
        # What the Controller is SERVING. `none` = the probe could not run.
        [ "${FAKE_SERVED_PEM:-}" = "none" ] && exit 0
        openssl x509 -noout -fingerprint -sha256 \
          -in "${FAKE_SERVED_PEM:-$FAKE_NEW_PEM}" 2>/dev/null
        exit 0 ;;
      *set_controller_tls_cert*)
        cat >> "$FAKE_REPIN_STDIN"
        [ "${FAKE_REPIN_FAIL:-0}" = 1 ] && { echo 'sqlite3.OperationalError' >&2; exit 1; }
        printf '%b\n' "${FAKE_REPIN_OUT:-repinned This host (https://172.16.100.135:9000)\ncount 1}"
        exit 0 ;;
      *cert_health.pin_verdict*)
        # Judge the PEM on stdin the way cert_health.pin_verdict does: is it the
        # served leaf, the CA that signed it, or neither. Computed rather than
        # canned, so a test cannot assert a verdict the certificates contradict.
        pin="$(mktemp)"; cat > "$pin"
        pfp="$(openssl x509 -in "$pin" -noout -fingerprint -sha256 2>/dev/null)" || pfp=""
        rm -f "$pin"
        if [ -z "$pfp" ]; then
          printf 'unreadable\tnot a readable PEM certificate\n'; exit 0
        fi
        nfp="$(openssl x509 -in "$FAKE_NEW_PEM" -noout -fingerprint -sha256 2>/dev/null)" || nfp=""
        if [ -n "$nfp" ] && [ "$pfp" = "$nfp" ]; then
          # Equal is only good enough when the leaf is SELF-SIGNED; a CA-issued
          # leaf cannot anchor itself.
          iss="$(openssl x509 -in "$FAKE_NEW_PEM" -noout -issuer 2>/dev/null | sed 's/^issuer=//')"
          sub="$(openssl x509 -in "$FAKE_NEW_PEM" -noout -subject 2>/dev/null | sed 's/^subject=//')"
          if [ "$iss" = "$sub" ]; then
            printf 'match\tpin matches the certificate the Controller serves\n'
          else
            printf 'leaf\tpins the served certificate itself, but that certificate is CA-issued and cannot anchor itself\n'
          fi
          exit 0
        fi
        if [ -n "${FAKE_CA_PEM:-}" ]; then
          cfp="$(openssl x509 -in "$FAKE_CA_PEM" -noout -fingerprint -sha256 2>/dev/null)" || cfp=""
          if [ -n "$cfp" ] && [ "$pfp" = "$cfp" ]; then
            printf 'ca\tpins the CA that issued the served certificate, so reissuing the leaf does not require re-pinning\n'
            exit 0
          fi
        fi
        printf 'stale\tneither is, nor signed, the certificate this Controller serves\n'
        exit 0 ;;
      *list_controllers*)
        printf '%b\n' "$FAKE_PINS"; exit 0 ;;
    esac
    exit 0 ;;
esac
exit 0
"""


@functools.lru_cache(maxsize=1)
def _pems():
    """A real NEW cert and a real OLD one, written once for the whole module.

    They have to be genuine X.509: the command reads the anchor off disk and
    fingerprints it with openssl, so a placeholder string makes `want` empty and
    the verification quietly does not happen -- which is how this file passed
    before the probe existed at all.
    """
    d = tempfile.mkdtemp(prefix="certs-test-")
    out = []
    for name in ("new", "old"):
        pem = os.path.join(d, name + ".pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", os.path.join(d, name + ".key"), "-out", pem,
             "-days", "1", "-subj", "/CN=controller-" + name],
            check=True, capture_output=True, timeout=120)
        out.append(pem)

    # A REAL LOCAL CA, AND A LEAF IT SIGNS.
    #
    # Everything above is self-signed, and while that was the only shape here,
    # trust.crt and server.crt were the same bytes -- so pinning the CA where
    # the leaf was meant looked indistinguishable from pinning the leaf. That is
    # exactly the bug that shipped: `certs --fix` re-pinned SLEP with
    # trust_bundle_bytes(), SLEP compares its pin's fingerprint against the leaf
    # on the wire, and a CA fingerprint can never equal its leaf's -- so every
    # SLEP call failed, permanently, after a successful rotation.
    ca = os.path.join(d, "ca.pem")
    cakey = os.path.join(d, "ca.key")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", cakey, "-out", ca, "-days", "1",
         "-subj", "/CN=Sysible Local CA",
         "-addext", "basicConstraints=critical,CA:TRUE"],
        check=True, capture_output=True, timeout=120)
    csr = os.path.join(d, "leaf.csr")
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", os.path.join(d, "leaf.key"), "-out", csr,
         "-subj", "/CN=controller-ca-issued"],
        check=True, capture_output=True, timeout=120)
    leaf = os.path.join(d, "leaf.pem")
    subprocess.run(
        ["openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", cakey,
         "-CAcreateserial", "-out", leaf, "-days", "1"],
        check=True, capture_output=True, timeout=120)
    # server.crt as tls_manager documents it: the leaf, then the chain.
    bundle = os.path.join(d, "server.crt")
    with open(bundle, "w", encoding="utf-8") as fh:
        fh.write(open(leaf, encoding="utf-8").read())
        fh.write(open(ca, encoding="utf-8").read())
    return tuple(out) + (ca, leaf, bundle)


def _ca():
    """trust.crt — the anchor. Never what SLEP should be pinned to."""
    return _pems()[2]


def _leaf():
    """The certificate the Controller actually serves."""
    return _pems()[3]


def _server_crt():
    """server.crt: the leaf followed by the chain."""
    return _pems()[4]


# The agent section only runs when an agent is actually installed here, which
# _local_agent_here() answers via systemctl. Without this the section is skipped
# on the test machine and every assertion about it passes vacuously.
FAKE_SYSTEMCTL = r"""#!/bin/sh
case "$*" in
  *is-enabled*sysible-agent*)
    [ "${FAKE_AGENT_INSTALLED:-1}" = 1 ] || exit 1
    echo enabled; exit 0 ;;
esac
exit 0
"""


def _b64(path):
    """A pinned certificate as the shell now receives it, from a real PEM."""
    import base64
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode()


@pytest.fixture
def sandbox(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    p = bindir / "docker"
    p.write_text(FAKE_DOCKER)
    p.chmod(0o755)
    sc = bindir / "systemctl"
    sc.write_text(FAKE_SYSTEMCTL)
    sc.chmod(0o755)
    src = open(CTL, encoding="utf-8").read()
    lib = re.sub(r'^main "\$@"\s*$', "", src, flags=re.M)
    libp = tmp_path / "ctl.lib.sh"
    libp.write_text(lib)
    return {"bin": str(bindir), "lib": str(libp), "log": str(tmp_path / "docker.log"),
            "repin": str(tmp_path / "repin.stdin"), "tmp": tmp_path}


def run(sandbox, args="", **env):
    script = f'. "{sandbox["lib"]}"\ncmd_certs {args}\n'
    e = {
        # The fakes first, then the real tools bash needs (sed, tr, openssl).
        "PATH": sandbox["bin"] + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
        "FAKE_LOG": sandbox["log"],
        "FAKE_REPIN_STDIN": sandbox["repin"],
        "FAKE_REPORT": CLEAN,
        "FAKE_PINS": "",
        "FAKE_NEW_PEM": _pems()[0],
        # Default the CA/leaf pair to the self-signed cert, so every existing
        # test keeps the shape it was written for; the tests that care about a
        # local CA pass FAKE_SERVER_CRT / FAKE_CA_PEM / FAKE_NEW_PEM themselves.
        "FAKE_SERVER_CRT": _pems()[0],
        "FAKE_CA_PEM": _pems()[0],
        # Don't make every other test in this file wait out the retry loop.
        "SYSIBLE_CERT_VERIFY_TRIES": "1",
        "HOME": os.environ.get("HOME", "/root"),
        # No agent pin on this host unless a test writes one.
        "SYSIBLE_AGENT_PIN": str(sandbox["tmp"] / "no-such-pin"),
    }
    e.update({k: str(v) for k, v in env.items()})
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env=e, timeout=120)
    return r.returncode, r.stdout, r.stderr


def calls(sandbox):
    try:
        return open(sandbox["log"], encoding="utf-8").read()
    except FileNotFoundError:
        return ""


# ------------------------------------------------------------ the happy path
def test_a_consistent_platform_exits_zero_and_says_so(sandbox):
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN)
    assert rc == 0, err
    assert "consistent across the platform" in out
    assert "authenticates every address" in out


# -------------------------------------------------------------- the failure
def test_a_cert_that_cannot_authenticate_the_fleet_fails_the_command(sandbox):
    rc, out, err = run(sandbox, FAKE_REPORT=BROKEN)
    assert rc == 1, "a broken cert must be a non-zero exit, not just red text"
    both = out + err
    assert "172.16.100.135" in both
    assert "certs --fix" in both, "it must say how to fix it"


def test_it_does_not_fix_anything_unless_asked(sandbox):
    rc, out, err = run(sandbox, FAKE_REPORT=BROKEN)
    assert rc == 1
    assert "cert_health.repair" not in calls(sandbox), "the check must be read-only"


# ------------------------------------------------- the pins outside the box
def test_a_stale_slep_pin_is_found_even_when_the_controller_cert_is_fine(sandbox):
    """SLEP pins trust-on-first-use. After any rotation its copy is the old cert
    and every import and VM build through it fails verification -- while the
    controller's own cert audits perfectly clean."""
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[1])}")
    assert rc == 1, "a stale SLEP pin is a broken platform"
    both = out + err
    assert "pinned a DIFFERENT certificate" in both
    assert "Local" in both and "re-pin" in both


def test_a_matching_slep_pin_is_reported_ok(sandbox):
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[0])}")
    assert rc == 0, err
    assert "pin matches" in out


def test_a_slep_with_no_pin_is_not_called_broken(sandbox):
    """No pin at all means it verifies against the public CA store — a choice,
    not a fault. Calling it a problem would make the tool cry wolf."""
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN,
                       FAKE_PINS="Local\thttps://ctl.example:9000\t")
    assert rc == 0, err
    assert "no pinned certificate" in out


def test_a_stopped_slep_is_skipped_not_reported_as_broken(sandbox):
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, FAKE_SLEP_STATE="exited",
                       FAKE_PINS=f"Local\thttps://x:9000\t{_b64(_pems()[1])}")
    assert rc == 0, err
    assert "DIFFERENT certificate" not in out + err


def test_this_hosts_own_agent_pin_is_checked(sandbox):
    """The controller drops out of its own fleet on a rotation. Nothing reported
    that: the console showed the host as simply 'not seen recently'."""
    pin = sandbox["tmp"] / "controller.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(sandbox["tmp"] / "k.pem"), "-out", str(pin),
                    "-days", "1", "-subj", "/CN=other"],
                   check=True, capture_output=True)
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, SYSIBLE_AGENT_PIN=str(pin))
    assert rc == 1
    both = out + err
    assert "own agent" in both and "DIFFERENT certificate" in both


# ------------------------------------------------------------------- --fix
def test_fix_reissues_and_then_repins_slep(sandbox):
    """The whole point. Rotating the cert and stopping there is what left SLEP
    unable to reach the controller it had just 'fixed'."""
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[0])}")
    assert rc == 0, err
    log = calls(sandbox)
    assert "cert_health.repair" in log
    assert "set_controller_tls_cert" in log, "SLEP was not re-pinned"
    sent = open(sandbox["repin"], encoding="utf-8").read()
    assert sent.strip() == open(_pems()[0], encoding="utf-8").read().strip(), \
        "SLEP was re-pinned with something other than the new certificate"
    assert "re-pinned SLEP" in out
    assert "reissued" in out


def test_fix_repins_slep_even_when_its_pin_matched_before(sandbox):
    """A pin that matched a second ago is stale the instant the cert rotates.
    'Only re-pin what was already wrong' leaves a working SLEP broken."""
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=CLEAN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[0])}",
                       FAKE_FIX_OUT="fixed\n\n172.16.100.135\n1")
    # Nothing was wrong, so there is nothing to fix and it exits early...
    assert rc == 0
    # ...but when there IS a repair, the re-pin is unconditional:
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[0])}")
    assert rc == 0, err
    assert "set_controller_tls_cert" in calls(sandbox)


def _with_anchor(report: str, kind: str) -> str:
    """Insert an ANCHOR line into a canned report.

    The separator is the TWO-CHARACTER escape \\t, not a tab: the fake docker
    emits these with `printf '%b'`, so the shell only sees a real tab after
    printf has expanded it. The first attempt at these two tests searched for a
    real tab, matched nothing, silently left the report unchanged, and both
    tests then exercised the same branch -- one of them passing for the wrong
    reason.
    """
    return report.replace("COUNT", "ANCHOR\\t" + kind + "\nCOUNT", 1)


# WHAT THE FLEET MUST DO AFTER A --fix now depends on what it was pinned to.
#
# This used to be one test asserting one unconditional sentence: "Remote agents
# still need the new certificate", printed on every run. Under the local CA that
# is FALSE for a routine reissue -- the anchor did not move -- and a warning that
# cries wolf every time is one an operator learns to skip, including on the run
# where it was true. So there are two cases now, and each is asserted.
def test_the_one_time_migration_says_every_agent_must_be_re_pinned(sandbox):
    """Moving off a self-signed leaf DOES change the anchor. Not saying so is
    how 'the fix broke my whole fleet' happens -- it did happen."""
    rc, out, err = run(sandbox, "--fix",
                       FAKE_REPORT=_with_anchor(BROKEN, "self-signed"))
    assert rc == 0, err
    both = out + err
    assert "ONE-TIME MIGRATION" in both, both[-400:]
    assert "re-pinned once more" in both
    assert "agent bundle" in both, "say how"
    assert "/etc/sysible/controller.crt" in both, "name the file, for the other way"
    assert "no longer touches the fleet" in both, \
        "an operator who is told to re-pin deserves to know it is the last time"


def test_a_routine_reissue_tells_the_operator_the_fleet_needs_nothing(sandbox):
    """The entire point of the CA. If this still said 're-pin everything', the
    migration would have bought the operator nothing but extra work."""
    rc, out, err = run(sandbox, "--fix",
                       FAKE_REPORT=_with_anchor(BROKEN, "local-ca"))
    assert rc == 0, err
    both = out + err
    assert "needs NOTHING" in both, both[-400:]
    assert "the CA did not change" in both
    assert "ONE-TIME MIGRATION" not in both
    assert "re-run the agent bundle on each host" not in both, \
        "it is still telling the fleet to re-pin after a reissue that did not move the anchor"


def test_fix_reports_a_refusal_instead_of_claiming_success(sandbox):
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                       FAKE_FIX_OUT="refused\na custom (PKI) certificate is installed\n\n0")
    assert rc == 1
    assert "PKI" in out + err
    assert "Done" not in out


def test_fix_fails_loudly_when_the_repair_itself_errors(sandbox):
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, FAKE_FIX_FAIL="1")
    assert rc == 1
    assert "repair failed" in err
    assert "Traceback: boom" in err, "the real error must be shown, not swallowed"


def test_a_failed_repin_warns_but_does_not_hide_the_successful_reissue(sandbox):
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, FAKE_REPIN_FAIL="1",
                       FAKE_PINS=f"Local\thttps://x:9000\t{_b64(_pems()[0])}")
    assert "reissued" in out
    assert "could not re-pin SLEP" in err
    assert "reconnect" in err, "it must say how to re-pin by hand"


# ------------------------------- is the new cert actually ON THE WIRE? ------
#
# The reissue writes new files and asks the backend to restart. restart_backend()
# runs in a daemon thread and swallows every failure, so "the Controller is
# restarting to serve it" was a sentence, not a check. When it silently did not
# work, this command re-pinned SLEP to the NEW cert while the Controller kept
# serving the OLD one, and then printed Done -- and a four-host enrolment failed
# 0/4 on a certificate mismatch this command had created.
def test_fix_verifies_the_cert_it_pinned_is_the_one_being_served(sandbox):
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN)
    assert rc == 0, err
    assert "verified" in out.lower(), "success must be verified, not assumed"
    assert "SERVING the new certificate" in out
    assert "s_client" in calls(sandbox), "it must actually look at the wire"


def test_a_controller_still_serving_the_old_cert_is_a_failure(sandbox):
    old = _pems()[1]
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, FAKE_SERVED_PEM=old)
    both = out + err
    assert rc == 1, "pinning SLEP to a cert nobody serves is not success"
    assert "STILL SERVING THE OLD CERTIFICATE" in both
    assert "docker restart" in both, "it must say how to recover"
    assert "Done." not in both, "it must not also claim to be finished"


def test_the_wire_is_checked_even_when_there_is_no_slep(sandbox):
    # Regression: the new anchor was read inside the SLEP branch, so a stack
    # without SLEP skipped the read -- and with it the one check that matters
    # whether or not SLEP exists.
    old = _pems()[1]
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                       FAKE_NO_SLEP="1", FAKE_SERVED_PEM=old)
    assert rc == 1, "a stale cert is stale with or without SLEP installed"
    assert "STILL SERVING THE OLD CERTIFICATE" in out + err


def test_a_probe_that_cannot_run_is_not_reported_as_verified(sandbox):
    # No openssl in the image, docker exec refused, whatever. That is not
    # evidence the cert is wrong, so it must not fail the command -- but it must
    # not be dressed up as a verified success either.
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, FAKE_SERVED_PEM="none")
    both = out + err
    assert rc == 0, err
    assert "could not verify" in both
    assert "SERVING the new certificate" not in both
    assert "s_client" in both, "it must say how to check by hand"


def test_the_retry_budget_is_twenty_seconds_by_default(sandbox):
    # The tests run with one attempt. An operator gets a real restart's worth of
    # grace, or the verification would fail every honest fix.
    src = open(CTL, encoding="utf-8").read()
    assert "SYSIBLE_CERT_VERIFY_TRIES:-20" in src


# --------------------------------------------------------- refusing clearly
def test_an_absent_controller_container_is_explained_not_a_docker_error(sandbox):
    rc, out, err = run(sandbox, FAKE_NO_CTL="1")
    assert rc == 1
    assert "no Controller container" in err
    assert "controller start" in err


def test_a_stopped_controller_is_explained(sandbox):
    rc, out, err = run(sandbox, FAKE_CTL_STATE="exited")
    assert rc == 1
    assert "exited" in err and "running" in err
    assert "cert_health.render" not in calls(sandbox)


def test_a_container_that_cannot_run_the_audit_shows_the_real_error(sandbox):
    rc, out, err = run(sandbox, FAKE_READ_FAIL="1")
    assert rc == 1
    assert "ModuleNotFoundError" in err, "the cause must not be swallowed"


def test_an_unknown_option_is_refused(sandbox):
    rc, out, err = run(sandbox, "--force")
    assert rc == 1
    assert "--fix" in err


def test_help_explains_fix_without_touching_anything(sandbox):
    rc, out, err = run(sandbox, "--help")
    assert rc == 0, err
    assert "--fix" in out and "self-signed" in out.lower()
    assert calls(sandbox) == "", "--help must not call docker"


# ------------------------------------------- a CA pin is not a stale pin
@functools.lru_cache(maxsize=1)
def _ca_and_leaf():
    """A real CA and a real leaf signed by it.

    The pin and the served certificate are then DIFFERENT certificates that
    nonetheless verify -- the state every migrated install is in, and the state
    the audit used to call broken.
    """
    d = tempfile.mkdtemp(prefix="certs-ca-")
    ca, cak = os.path.join(d, "ca.crt"), os.path.join(d, "ca.key")
    leaf, leafk = os.path.join(d, "leaf.crt"), os.path.join(d, "leaf.key")
    csr = os.path.join(d, "leaf.csr")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", cak, "-out", ca, "-days", "1",
                    "-subj", "/CN=Sysible Controller Local CA"],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", leafk, "-out", csr, "-subj", "/CN=controller"],
                   check=True, capture_output=True, timeout=120)
    subprocess.run(["openssl", "x509", "-req", "-in", csr, "-CA", ca,
                    "-CAkey", cak, "-out", leaf, "-days", "1"],
                   check=True, capture_output=True, timeout=120)
    return ca, leaf


def test_a_slep_pinned_to_the_ca_is_not_called_stale(sandbox):
    """THE REPORTED BUG, end to end through the real bash.

    `--fix` said "SLEP had nothing to re-pin" in the same run whose audit said
    SLEP had "pinned a DIFFERENT certificate". Both were true of what they
    measured: the re-pin writes the CA anchor and found it already stored, while
    the audit compared that anchor's fingerprint with the leaf's. Under a CA
    those differ by design, so the audit could never be satisfied and the
    remedy it named could never change anything.
    """
    ca, leaf = _ca_and_leaf()
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, FAKE_NEW_PEM=leaf,
                       FAKE_CA_PEM=ca,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(ca)}")
    both = out + err
    assert "pinned a DIFFERENT certificate" not in both, both
    assert rc == 0, both
    assert "consistent across the platform" in out


def test_the_controllers_own_agent_pinned_to_the_ca_is_not_called_stale(sandbox):
    ca, leaf = _ca_and_leaf()
    pin = sandbox["tmp"] / "controller.crt"
    pin.write_bytes(open(ca, "rb").read())
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, FAKE_NEW_PEM=leaf,
                       FAKE_CA_PEM=ca, SYSIBLE_AGENT_PIN=str(pin))
    both = out + err
    assert "DIFFERENT certificate" not in both, both
    assert rc == 0, both


def test_a_leftover_pin_file_with_no_agent_is_not_a_failure(sandbox):
    """Installing the anchor by hand leaves a pin on a host with no agent.

    That is how the reported run came to say "this host has dropped out of its
    own fleet" about a box with no sysible-agent.service at all.
    """
    pin = sandbox["tmp"] / "controller.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(sandbox["tmp"] / "k2.pem"), "-out", str(pin),
                    "-days", "1", "-subj", "/CN=unrelated"],
                   check=True, capture_output=True, timeout=120)
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, SYSIBLE_AGENT_PIN=str(pin),
                       FAKE_AGENT_INSTALLED="0")
    both = out + err
    assert rc == 0, both
    assert "dropped out of its own" not in both
    assert "no agent is installed on this host" in out


def test_an_unreadable_pin_does_not_abort_the_rest_of_the_audit(sandbox):
    """`set -euo pipefail` plus a decode in mid-pipeline killed the whole run.

    One unreadable value in SLEP's database would have taken the verdict, the
    agent section and the summary with it, silently.
    """
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN,
                       FAKE_PINS="Local\thttps://x:9000\tnot-base64-at-all!!")
    both = out + err
    assert "not a readable certificate" in both, both
    assert "Certificate problems found" in both, \
        "the audit must still reach its verdict"


def test_a_slep_pinned_to_a_ca_issued_leaf_is_reported_broken(sandbox):
    """The dangerous direction: a pin that CANNOT connect, certified healthy.

    Fingerprint equality called this a match, because the pin really is the
    served certificate. It still fails every handshake -- a CA-issued leaf
    cannot anchor itself -- so "the pin IS the leaf" is only acceptable while
    the leaf is self-signed.
    """
    ca, leaf = _ca_and_leaf()
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, FAKE_NEW_PEM=leaf,
                       FAKE_CA_PEM=ca,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(leaf)}")
    both = out + err
    assert rc == 1, both
    assert "cannot anchor itself" in both, both


def test_the_hosts_own_agent_pinned_to_a_ca_issued_leaf_is_reported_broken(sandbox):
    ca, leaf = _ca_and_leaf()
    pin = sandbox["tmp"] / "controller.crt"
    pin.write_bytes(open(leaf, "rb").read())
    rc, out, err = run(sandbox, FAKE_REPORT=CLEAN, FAKE_NEW_PEM=leaf,
                       FAKE_CA_PEM=ca, SYSIBLE_AGENT_PIN=str(pin))
    both = out + err
    assert rc == 1, both
    assert "cannot anchor itself" in both, both


# ----------------------------------------------------------- under a local CA
#
# Everything above runs with a self-signed certificate, where trust.crt and
# server.crt are the same bytes. That is the shape in which this bug is
# INVISIBLE, and it is the only shape this file had. Under a local CA they are
# two different certificates, and which one gets pinned is the whole question.
#
# What shipped: `certs --fix` fetched trust_bundle_bytes() -- the CA -- and
# re-pinned SLEP with it. SLEP pins by SHA-256 of the certificate it is handed
# and compares that against the leaf on the wire (controller_import._fingerprint
# -> urllib3 assert_fingerprint). A CA's fingerprint is never its leaf's, so a
# successful rotation left SLEP permanently unable to reach the Controller:
#
#   Fingerprints did not match. Expected "808cb948..." got "383d816d..."
#
# and the operator's reasonable question, "How is this even possible? The certs
# were already fixed." The certs WERE fixed. Fixing them is what broke SLEP.

def _ca_env():
    """A stack whose Controller serves a CA-ISSUED leaf, as it does now."""
    return {"FAKE_NEW_PEM": _leaf(),          # what is on the wire
            "FAKE_SERVER_CRT": _server_crt(),  # leaf + chain, as on disk
            "FAKE_CA_PEM": _ca()}              # trust.crt — the anchor


def test_slep_is_repinned_to_the_leaf_not_the_ca(sandbox):
    """The certificate SLEP is given must be the one the Controller SERVES."""
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                       FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[1])}",
                       **_ca_env())
    assert rc == 0, err
    sent = open(sandbox["repin"], encoding="utf-8").read().strip()
    leaf = open(_leaf(), encoding="utf-8").read().strip()
    ca = open(_ca(), encoding="utf-8").read().strip()
    assert sent != ca, (
        "SLEP was re-pinned with the CA. It fingerprints what it is given and "
        "compares that to the leaf on the wire, so this breaks every SLEP call "
        "permanently — the rotation does not leave it stale, it leaves it dead")
    assert sent == leaf, "SLEP must be pinned to the certificate being served"


def test_the_chain_is_not_pinned_along_with_the_leaf(sandbox):
    """server.crt is leaf + chain; only the first block is the served cert."""
    rc, _out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN,
                        FAKE_PINS=f"Local\thttps://172.16.100.135:9000\t{_b64(_pems()[1])}",
                        **_ca_env())
    assert rc == 0, err
    sent = open(sandbox["repin"], encoding="utf-8").read()
    assert sent.count("-----BEGIN CERTIFICATE-----") == 1, (
        "the whole chain was pinned; SLEP fingerprints the FIRST block, so "
        "anything after it is dead weight at best and the wrong cert at worst")


def test_a_correct_rotation_under_a_ca_is_not_called_a_failure(sandbox):
    """The second victim of the same line.

    `want` is compared against the fingerprint ON THE WIRE, which is the leaf.
    Reading the CA made that comparison impossible to satisfy, so a rotation
    that worked perfectly reported "STILL SERVING THE OLD CERTIFICATE" and
    exited 1 — every time, under every local CA.
    """
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, **_ca_env())
    both = out + err
    assert "STILL SERVING THE OLD CERTIFICATE" not in both, (
        "a correct rotation was reported as a failure: the fingerprint it "
        "checks the wire against is the CA's, which the wire can never present")
    assert rc == 0, err
    assert "SERVING the new certificate" in out


def test_a_genuinely_stale_wire_is_still_caught_under_a_ca(sandbox):
    """And the check must still WORK — not merely stop crying wolf."""
    env = _ca_env()
    env["FAKE_SERVED_PEM"] = _pems()[1]          # the Controller never restarted
    rc, out, err = run(sandbox, "--fix", FAKE_REPORT=BROKEN, **env)
    assert rc == 1, "a Controller serving the old certificate is still a failure"
    assert "STILL SERVING THE OLD CERTIFICATE" in out + err
