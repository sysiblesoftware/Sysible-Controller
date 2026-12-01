"""`sysiblectl verify` is `sysible verify`, and the command comes first.

Two CLIs on one box, one called `sysible` and one called `sysiblectl`, is a coin
toss every time: the verb you want is under whichever name you did not type.
Asked for directly -- "combine sysible commands with sysiblectl like sysible
verify" -- along with making `<command> <target>` the standard way round.

`verify` is a HOST check (network, DNS, SSH, container runtime, Ansible,
Terraform/OpenTofu, Kubernetes tooling, virtualisation, security posture,
Controller reachability, pending updates). It never takes a product, so it is
handled with the other host-level verbs -- install, uninstall, first-run --
before any target parsing, and it execs the real `sysible` rather than
reimplementing any of it. `sysible verify` keeps working under its own name.

These drive the script as a real process with a controlled PATH, because what is
being checked IS the process boundary: that it hands off to another program.
"""
import os
import re
import stat
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")


def _stub_sysible(tmp_path):
    """A `sysible` on PATH that reports how it was called."""
    d = tmp_path / "bin"
    d.mkdir()
    f = d / "sysible"
    f.write_text('#!/bin/sh\necho "SYSIBLE-CALLED: $*"\n', encoding="utf-8")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return str(d)


def _run(argv, path):
    return subprocess.run([CTL, *argv], capture_output=True, text=True, timeout=120,
                          env={"PATH": path, "HOME": os.environ.get("HOME", "/root")})


def test_verify_hands_off_to_sysible_with_its_arguments(tmp_path):
    r = _run(["verify", "--json", "--network"], _stub_sysible(tmp_path) + ":/usr/bin:/bin")
    assert "SYSIBLE-CALLED: verify --json --network" in r.stdout, (
        f"verify did not reach `sysible verify` with its flags.\n"
        f"stdout={r.stdout!r}\nstderr={r.stderr!r}"
    )


def test_verify_is_not_routed_as_a_product_command(tmp_path):
    """It must not fall into target parsing: `verify` is not a per-product verb,
    and a host check reported as 'not a product' helps nobody."""
    r = _run(["verify"], _stub_sysible(tmp_path) + ":/usr/bin:/bin")
    out = r.stdout + r.stderr
    for wrong in ("is not a product", "is not a command", "unknown or ambiguous"):
        assert wrong not in out, f"verify was routed through target parsing: {out!r}"


def test_without_sysible_it_says_which_package_ships_it(tmp_path):
    """A bare 'command not found' leaves an operator guessing. The platform can
    run on a host that has the containers and not the OS package."""
    r = _run(["verify"], "/usr/bin:/bin")
    out = r.stdout + r.stderr
    assert r.returncode != 0, "verify succeeded with no `sysible` to run"
    assert "sysible" in out and "PATH" in out, f"unhelpful failure: {out!r}"
    assert re.search(r"sysible-(server|workstation)-cli", out), (
        f"the failure does not name the package that ships it: {out!r}"
    )


def test_the_help_puts_the_command_before_the_target():
    """Asked for: `sysiblectl <action> <app>` is the standard syntax. Both orders
    still work -- the point is which one the tool teaches."""
    body = open(CTL, encoding="utf-8").read()
    m = re.search(r"\$\{BOLD\}USAGE\$\{RESET\}.*?\n\n", body, re.S)
    assert m, "no USAGE block in sysiblectl"
    usage = m.group(0)
    first = usage.index("$me <command> ${CYAN}<product|all>${RESET}")
    second = usage.index("$me ${CYAN}<product|all>${RESET} <command>")
    assert first < second, (
        "USAGE still shows <product> <command> before <command> <product>; the "
        "command-first form is the one being standardised on."
    )


def test_verify_is_documented_as_a_command():
    """An absorbed verb nobody can find has not been absorbed."""
    body = open(CTL, encoding="utf-8").read()
    assert "${CYAN}verify${RESET}" in body, \
        "verify is not listed in the COMMANDS section of the help"
