"""`status all` should be one board, and should name the cause it can name.

Two things, both reported from a real Workstation.

ONE BOARD. On an integrated host every product resolves to SLOP's compose file,
so `status all` ran p_status four times and printed the SAME nine-container
table on each — four identical tables, with the sections that actually diagnose
the platform (apps behind the gateway, Flashback's chain, the addresses other
machines reach this one at) pushed off the top of the scrollback. The operator
asked for the `restart all` shape instead: the one-pass note, one header, one
table.

THE CAUSE IT CAN NAME. Reported as "after the update slep controller and connect
all seem to be down" — the three red dots on the portal being exactly the three
services behind the `integrated` profile. docker-compose.yml defaults their
gateway upstreams to host.docker.internal:<port> and docker-compose.integrated.yml
is the half of the switch that moves them onto the service names, so a gateway
recreated without that -f dials the host while the apps sit on the project
network. The compose file's own header predicts it. The old message blamed "its
container is not running or not listening" and told the operator to `start` an
app that was already running — and a `restart` cannot clear it either, because a
restart keeps the environment the container was created with.
"""
import os
import re
import subprocess
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")


def _src():
    return open(CTL, encoding="utf-8").read()


def _lib(tmp_path):
    lib = tmp_path / "ctl.lib.sh"
    lib.write_text(re.sub(r'^main "\$@"\s*$', "", _src(), flags=re.M), encoding="utf-8")
    return str(lib)


def _run(tmp_path, snippet, env=None):
    script = f'. "{_lib(tmp_path)}"\n' + textwrap.dedent(snippet)
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
         "HOME": os.environ.get("HOME", "/root")}
    e.update(env or {})
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       timeout=120, env=e)
    return r.stdout + r.stderr


# A docker that answers only the three inspect questions this code asks, out of
# the environment, so each arrangement of a real host can be set up exactly.
_FAKE_DOCKER = r'''#!/bin/bash
# $1=inspect $2=-f $3=<format> $4=<name>
[[ "$1" == inspect ]] || exit 0
fmt="$3"; name="$4"
case "$fmt" in
  *State.Status*)
     [[ "$name" == "sysible-slop-gateway" ]] && { echo running; exit 0; }
     [[ -n "${APP_STATE:-}" ]] || exit 1
     echo "$APP_STATE" ;;
  *Config.Env*)
     echo "SLOP_CONTROLLER_UPSTREAM=${GW_UPSTREAM:-controller:8800}"
     echo "SLOP_SLEP_UPSTREAM=${GW_UPSTREAM:-slep:8810}" ;;
  *compose.project*)
     if [[ "$name" == "sysible-slop-gateway" ]]; then echo "${GW_PROJ:-slop}"
     else echo "${APP_PROJ:-slop}"; fi ;;
esac
exit 0
'''


def _with_docker(tmp_path):
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    d = b / "docker"
    d.write_text(_FAKE_DOCKER, encoding="utf-8")
    d.chmod(0o755)
    return str(b) + ":" + os.environ.get("PATH", "/usr/bin:/bin")


# --- one board --------------------------------------------------------------

_STUBS = """
    _apps_are_in_slop() { [[ "${INTEGRATED:-1}" == 1 ]]; }
    _present() { return 0; }
    _find_checkout() { echo /tmp/x; }
    _warn_half_recreated() { return 1; }
    p_status() { echo "PASS:$1"; }
"""


def test_status_all_is_one_pass_on_an_integrated_host(tmp_path):
    out = _run(tmp_path, _STUBS + '\np_all status\n', env={"INTEGRATED": "1"})
    assert re.findall(r"^PASS:(\S+)", out, re.M) == ["slop"], (
        "status all ran more than the gateway pass on an integrated host, so the "
        f"same nine-container table is printed once per product:\n{out}")


def test_status_all_still_walks_every_product_when_they_are_separate(tmp_path):
    out = _run(tmp_path, _STUBS + '\np_all status\n', env={"INTEGRATED": "0"})
    assert re.findall(r"^PASS:(\S+)", out, re.M) == ["slop", "controller", "slep", "connect"], (
        f"a split host must still be reported app by app:\n{out}")


def test_the_collapsed_pass_still_names_a_half_finished_update(tmp_path):
    """The per-app checks rode along on the duplicate passes. Losing the
    duplicates must not lose them."""
    out = _run(tmp_path, """
        _apps_are_in_slop() { return 0; }
        _discover() { return 0; }
        _compose() { echo "NAME  STATUS"; }
        _health() { return 0; }
        _slop_upstream_status() { :; }
        _flashback_status() { :; }
        _split_deployment_status() { :; }
        _addresses_status() { :; }
        _warn_half_recreated() { echo "HALF:$1"; return 0; }
        p_status slop
    """)
    for app in ("controller", "slep", "connect"):
        assert f"HALF:{app}" in out, (
            f"a half-recreated {app} goes unmentioned by the collapsed status:\n{out}")


# --- the cause it can name ----------------------------------------------------

def _explain(tmp_path, **env):
    return _run(tmp_path, '_explain_unreachable_app controller && echo NAMED || echo DECLINED\n',
                env=dict({"PATH": _with_docker(tmp_path)}, **env))


def test_a_gateway_dialling_the_host_is_named_as_the_cause(tmp_path):
    out = _explain(tmp_path, APP_STATE="running",
                   GW_UPSTREAM="host.docker.internal:8800",
                   GW_PROJ="slop", APP_PROJ="slop")
    assert "NAMED" in out, f"the one cause that fits went unnamed:\n{out}"
    assert "host.docker.internal:8800" in out, f"it does not say what is being dialled:\n{out}"
    assert "docker-compose.integrated.yml" in out, f"it does not name the missing half:\n{out}"
    assert re.search(r"restart will NOT", out), (
        f"an operator who just ran `restart all` needs telling it cannot help:\n{out}")
    assert "Nothing is wrong with the app" in out, (
        f"it must clear the app, which is what the old message wrongly blamed:\n{out}")


def test_a_standalone_app_on_the_host_is_not_blamed_on_the_overlay(tmp_path):
    """host.docker.internal is the CORRECT address for an app that is its own
    stack. Reading that as a missing overlay would invent a fault."""
    out = _explain(tmp_path, APP_STATE="running",
                   GW_UPSTREAM="host.docker.internal:8800",
                   GW_PROJ="slop", APP_PROJ="sysible-controller-standalone")
    assert "DECLINED" in out, f"a separate stack was misread as a missing overlay:\n{out}"


def test_an_app_that_really_is_down_keeps_the_general_advice(tmp_path):
    out = _explain(tmp_path, APP_STATE="exited",
                   GW_UPSTREAM="host.docker.internal:8800",
                   GW_PROJ="slop", APP_PROJ="slop")
    assert "DECLINED" in out, (
        f"a stopped container must keep the message that tells you to start it:\n{out}")


def test_a_correctly_pointed_gateway_is_not_blamed(tmp_path):
    out = _explain(tmp_path, APP_STATE="running", GW_UPSTREAM="controller:8800",
                   GW_PROJ="slop", APP_PROJ="slop")
    assert "DECLINED" in out, (
        f"the gateway is dialling the service name; the fault is elsewhere:\n{out}")


# --- and it leaves the overlay behind for whoever runs compose next ----------
#
# sysiblectl passes -f for the overlay every time, so SLOP is correct when it is
# this script doing the work. Nothing else passes it, and the updater's argv is
# literal by design — so the .env is the only place a fix can be left where the
# updater will pick it up.

def _persist(tmp_path, env_text="SYSIBLE_INTEGRATED=1\n", overlay=True):
    d = tmp_path / "slop"
    d.mkdir(exist_ok=True)
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    if overlay:
        (d / "docker-compose.integrated.yml").write_text("services: {}\n", encoding="utf-8")
    envf = d / ".env"
    envf.write_text(env_text, encoding="utf-8")
    out = _run(tmp_path, f'_persist_overlay "{envf}" "{d}"\n')
    return envf.read_text(encoding="utf-8"), out


def test_the_overlay_is_written_into_the_env(tmp_path):
    env, _ = _persist(tmp_path)
    assert "COMPOSE_FILE=docker-compose.yml:docker-compose.integrated.yml" in env, (
        f"nothing is left behind, so the next updater run breaks it again:\n{env}")


def test_it_is_not_written_when_the_checkout_has_no_overlay(tmp_path):
    """A COMPOSE_FILE naming a missing file fails EVERY compose command in the
    directory, including the ones used to recover."""
    env, _ = _persist(tmp_path, overlay=False)
    assert "COMPOSE_FILE" not in env, f"wrote a COMPOSE_FILE naming a missing file:\n{env}"


def test_an_existing_setting_is_left_alone(tmp_path):
    env, _ = _persist(tmp_path, "SYSIBLE_INTEGRATED=1\nCOMPOSE_FILE=mine.yml\n")
    assert env.count("COMPOSE_FILE=") == 1, f"appended a second COMPOSE_FILE:\n{env}"
    assert "COMPOSE_FILE=mine.yml" in env


def test_it_says_so_on_stderr_and_never_on_stdout(tmp_path):
    """_integrated_args' STDOUT *is* the compose argument list. A note printed
    there is passed to docker as an argument."""
    d = tmp_path / "slop2"
    d.mkdir()
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (d / "docker-compose.integrated.yml").write_text("services: {}\n", encoding="utf-8")
    (d / ".env").write_text("SYSIBLE_INTEGRATED=1\n", encoding="utf-8")
    script = f'. "{_lib(tmp_path)}"\n_persist_overlay "{d}/.env" "{d}"\n'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": os.environ.get("HOME", "/root")})
    assert r.stdout == "", (
        f"stdout is the compose argument list and this put {r.stdout!r} in it")
    assert "COMPOSE_FILE" in r.stderr, f"it writes the file but says nothing:\n{r.stderr}"


def test_the_argument_list_still_carries_both_halves(tmp_path):
    """The write must not displace what this function is actually for."""
    d = tmp_path / "slop3"
    d.mkdir()
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (d / "docker-compose.integrated.yml").write_text("services: {}\n", encoding="utf-8")
    (d / ".env").write_text("SYSIBLE_INTEGRATED=1\n", encoding="utf-8")
    script = (f'. "{_lib(tmp_path)}"\n'
              f'mapfile -t a < <(_integrated_args "{d}/docker-compose.yml")\n'
              f'printf "%s\\n" "${{a[@]}}"\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": os.environ.get("HOME", "/root")})
    args = [x for x in r.stdout.splitlines() if x]
    assert args == ["-f", f"{d}/docker-compose.integrated.yml", "--profile", "integrated"], (
        f"the compose arguments changed shape: {args!r}\n{r.stderr}")
    # And the wiring: _integrated_args is the one place that knows this host is
    # integrated AND where the overlay is, so it is the place that leaves it behind.
    assert "COMPOSE_FILE=docker-compose.yml:docker-compose.integrated.yml" in \
        (d / ".env").read_text(encoding="utf-8"), (
            "_integrated_args does not persist the overlay, so only this script "
            "ever points the gateway at the apps")


def test_a_one_off_override_is_not_made_permanent(tmp_path):
    """`SYSIBLE_INTEGRATED=1 sysiblectl ...` is a deliberate one-off. Writing
    COMPOSE_FILE from it would point a genuinely split host's gateway at service
    names that do not exist — the outage this guards against, caused by it."""
    d = tmp_path / "split"
    d.mkdir()
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (d / "docker-compose.integrated.yml").write_text("services: {}\n", encoding="utf-8")
    (d / ".env").write_text("SYSIBLE_INTEGRATED=0\n", encoding="utf-8")
    _run(tmp_path, f'_persist_overlay "{d}/.env" "{d}"\n',
         env={"SYSIBLE_INTEGRATED": "1"})
    assert "COMPOSE_FILE" not in (d / ".env").read_text(encoding="utf-8"), (
        "a split host's .env was given the integrated overlay from a one-off "
        "environment variable")
