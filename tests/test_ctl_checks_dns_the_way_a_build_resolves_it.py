"""An update must not spend three minutes discovering the host has no DNS.

Reported from a Sysible Workstation. `sysiblectl ... update` pulled fine, then:

    30.64 WARNING: Retrying ... [Errno -3] Temporary failure in name resolution
    ...five times, 160 seconds...
    161.0 ERROR: Could not find a version that satisfies the requirement
          fastapi==0.139.0 (from versions: none)
    ERROR: Sysible SLOP gateway: the build/recreate FAILED — see the output above.

"from versions: none" is pip saying it never reached the index at all, so the
pins were never in question. The fault was DNS, and two things hid it:

  * the pre-flight that exists (_registry_ready) runs ONLY on a first bring-up,
    guarded by `_images_all_present`. `update` -- the path every installed host
    takes, every time -- had no pre-flight at all.
  * it probes auth.docker.io with curl FROM THE HOST. The build needs PyPI from
    inside a CONTAINER, and those two answers differ precisely in the case that
    bit here: /etc/resolv.conf names systemd-resolved's stub on 127.0.0.53, the
    host resolves through it happily, and the daemon -- which cannot use a
    loopback address inside a container -- substitutes a public resolver the
    network does not route.

test_ctl_checks_the_registry_before_building.py already says the principle:
"one fault produced a clear diagnosis from one command and a stack trace from
another." It did it again, in the same shape, on the other path.

Run: pytest tests/test_ctl_checks_dns_the_way_a_build_resolves_it.py
"""
import os
import re
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")
SRC = open(CTL, encoding="utf-8").read()

FUNCS = ("_probe_image", "_resolv_loopback_only", "_resolved_upstreams_json",
         "_explain_container_dns", "_build_net_ready")

STUB_RESOLV = "nameserver 127.0.0.53\noptions edns0 trust-ad\nsearch lan\n"
REAL_UPSTREAMS = "nameserver 192.168.1.1\nnameserver 192.168.1.2\nsearch lan\n"


def _harness(tmp_path, *, container_resolves, host_resolves, images=True,
             resolv=None, resolved=None, env=None):
    """Run the REAL bash functions with a docker and getent of our choosing."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "docker").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = image ]; then\n'
        + ('  echo "python:3.12-slim"\n  echo "alpine:3"\n' if images else "")
        + "  exit 0\nfi\n"
        'if [ "$1" = run ]; then exit %d; fi\nexit 0\n' % (0 if container_resolves else 1))
    (bindir / "getent").write_text("#!/bin/sh\nexit %d\n" % (0 if host_resolves else 2))
    for b in ("docker", "getent"):
        (bindir / b).chmod(0o755)

    parts = []
    for m in re.finditer(r'^_(BUILD_PROBE_HOST|RESOLV_CONF|RESOLVED_CONF)=.*$', SRC, re.M):
        parts.append(m.group(0))
    assert len(parts) == 3, f"the three overridable settings are not all there: {parts}"
    for name in FUNCS:
        body = re.search(rf"^{name}\(\) \{{.*?^\}}", SRC, re.S | re.M)
        assert body, f"{name} is not in the CLI at all"
        parts.append(body.group(0))

    script = tmp_path / "probe.sh"
    script.write_text(
        'RED=""; YELLOW=""; RESET=""\n'
        '_warn() { printf "%s\\n" "$*" >&2; }\n'
        '_err()  { printf "ERROR: %s\\n" "$*" >&2; }\n'
        + "\n".join(parts) + "\n"
        '_build_net_ready && echo PROCEED || echo REFUSED\n')

    e = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    if resolv is not None:
        (tmp_path / "rc").write_text(resolv)
        e["SYSIBLE_RESOLV_CONF"] = str(tmp_path / "rc")
    else:
        e["SYSIBLE_RESOLV_CONF"] = str(tmp_path / "absent-rc")
    if resolved is not None:
        (tmp_path / "rsd").write_text(resolved)
        e["SYSIBLE_RESOLVED_CONF"] = str(tmp_path / "rsd")
    else:
        e["SYSIBLE_RESOLVED_CONF"] = str(tmp_path / "absent-rsd")
    e.update(env or {})
    p = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=e)
    return p.stdout.strip().splitlines()[-1], p.stderr


# ------------------------------------------------------------ the pre-flight

def test_a_container_that_resolves_lets_the_build_run(tmp_path):
    verdict, _ = _harness(tmp_path, container_resolves=True, host_resolves=True)
    assert verdict == "PROCEED"


def test_a_container_that_cannot_resolve_stops_the_build(tmp_path):
    verdict, err = _harness(tmp_path, container_resolves=False, host_resolves=True)
    assert verdict == "REFUSED"
    assert "CONTAINER" in err


def test_the_probe_runs_in_a_container_not_on_the_host(tmp_path):
    """The whole point. A host-side probe answers the wrong question, which is
    why the existing curl check passed while the build died."""
    body = re.search(r"^_build_net_ready\(\) \{.*?^\}", SRC, re.S | re.M).group(0)
    assert "docker run" in body, "the probe does not enter a container"
    assert body.index("docker run") < body.index("getent hosts"), \
        "the host is asked before the container, so a host-only fault reads as a daemon fault"


def test_a_host_with_no_dns_at_all_is_not_blamed_on_the_daemon(tmp_path):
    """Neither resolves: that is a plain network fault and must not send the
    operator editing daemon.json."""
    verdict, err = _harness(tmp_path, container_resolves=False, host_resolves=False)
    assert verdict == "REFUSED"
    assert "This host cannot resolve" in err
    assert "daemon.json" not in err, "sent to the wrong fix"


def test_the_existing_skip_switch_still_skips(tmp_path):
    """One escape hatch, not a second one to learn."""
    verdict, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                            env={"SYSIBLE_SKIP_REGISTRY_CHECK": "1"})
    assert verdict == "PROCEED"
    assert err.strip() == ""


def test_nothing_to_probe_with_lets_the_build_speak(tmp_path):
    """No image on the box means no probe. Refusing here would break the
    airgapped first-run case the registry check already carves out."""
    verdict, _ = _harness(tmp_path, container_resolves=False, host_resolves=True,
                          images=False)
    assert verdict == "PROCEED"


def test_the_probe_image_is_one_already_here(tmp_path):
    """A probe that pulls cannot report on a host that cannot pull."""
    body = re.search(r"^_probe_image\(\) \{.*?^\}", SRC, re.S | re.M).group(0)
    assert "docker image ls" in body and "pull" not in body
    assert "<none>" in body, "an untagged image is not runnable by name"


# ------------------------------------------------------ the diagnosis itself

def test_the_stub_resolver_is_recognised_with_its_real_file(tmp_path):
    """A real systemd-resolved resolv.conf carries `search` and `options`. The
    first version of this check asked whether ANY non-comment, non-127 line
    existed, so every genuine stub file read as 'has a real resolver' and the
    paragraph was skipped exactly where it applied."""
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                      resolv=STUB_RESOLV)
    assert "only a loopback resolver" in err, \
        "the stub was not recognised in a file that also has search/options"


@pytest.mark.parametrize("resolv", [
    "nameserver 192.168.1.1\nsearch lan\n",
    "# generated\nnameserver 127.0.0.53\nnameserver 192.168.1.1\n",
    "search lan\noptions edns0\n",
])
def test_a_host_with_a_real_resolver_is_not_called_loopback_only(tmp_path, resolv):
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                      resolv=resolv)
    assert "only a loopback resolver" not in err


def test_the_real_upstreams_are_offered_as_the_fix(tmp_path):
    """systemd-resolved knows them and the daemon cannot read it, so put them
    in the command the operator is about to run."""
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                      resolv=STUB_RESOLV, resolved=REAL_UPSTREAMS)
    assert '{"dns": ["192.168.1.1", "192.168.1.2"]}' in err, \
        f"the upstreams were not substituted into the fix:\n{err}"
    assert "systemctl restart docker" in err, "the new setting would not take effect"


def test_without_systemd_resolved_the_advice_is_still_actionable(tmp_path):
    """Not every host runs it. The shape of the fix is the same; only the
    values are unknown, and it must not print an empty JSON array."""
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                      resolv=STUB_RESOLV)
    assert "daemon.json" in err
    assert '"dns": []' not in err, "an empty resolver list is not advice"


def test_it_does_not_tell_the_operator_to_edit_resolv_conf(tmp_path):
    """systemd-resolved rewrites that file by rename. The CLI already says so
    for the git case; the same must hold here."""
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True,
                      resolv=STUB_RESOLV, resolved=REAL_UPSTREAMS)
    assert not re.search(r"(edit|add|set).{0,30}/etc/resolv\.conf", err, re.I), \
        "sent to edit a generated file"


def test_the_operator_is_given_the_probe_to_repeat(tmp_path):
    _, err = _harness(tmp_path, container_resolves=False, host_resolves=True)
    assert "docker run --rm" in err and "getent hosts" in err


# ----------------------------------------------- and it is wired to the build

def test_the_update_path_runs_the_pre_flight_before_building():
    """The gap this closes. `update` went straight to `up -d --build`."""
    m = re.search(r"if ! _build_net_ready.*?_compose up -d --build", SRC, re.S)
    assert m, "the update's build is not guarded by the pre-flight"
    assert m.group(0).count("_compose up -d --build") == 1
    assert len(m.group(0)) < 800, \
        "the check is far from the build it guards; something may run in between"
    assert "return 1" in m.group(0), "a failed pre-flight does not stop the build"


def test_the_pre_flight_probes_what_a_build_actually_fetches():
    """Docker Hub is not the only thing a build needs -- this one died on PyPI."""
    m = re.search(r'^_BUILD_PROBE_HOST=.*$', SRC, re.M)
    assert m and "pypi.org" in m.group(0)
