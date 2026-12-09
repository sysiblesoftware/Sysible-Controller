"""Fleet Query says a package is absent on Arch whatever is installed.

Reported from a fleet of nine: "Package installed: nginx" came back "6 of 9
hosts match", with both Arch hosts showing an em dash -- the same thing the
column shows for a host that genuinely does not have it. Nothing on the page
distinguished "not installed" from "this console cannot tell".

The command it runs tries dpkg-query, then rpm, then gives up:

    v=''; if command -v dpkg-query ...; elif command -v rpm ...; fi
    printf 'SYSQUERY %s\n' "$v"

Arch has neither, so `v` stays empty, and _fq_match reads an empty value as
"not present". The host answers correctly and the question was never asked.

The controller already knows how to do this. cmd_list_installed_packages --
the Installed Packages picker, in client/_api_automation.py -- has had a
pacman branch for as long as it has had an rpm one. One of the two places that
ask a host about its packages learned about Arch and the other did not, which
is why this is a test about BOTH of them agreeing rather than about one regex.

NOT the decision that was overruled earlier. That was `pacman -Sy <pkg>` in the
hypervisor provisioner: a partial upgrade, which can leave a VM unbootable, and
the refusal to do it is deliberate and documented. `pacman -Q` reads the local
package database. It syncs nothing, downloads nothing and writes nothing.

Every case here RUNS the generated shell against fake package managers on a
sealed PATH, because the failure was a branch that did not exist -- which any
test that matched on the command's text would have been happy to assert about
forever.

Run: pytest tests/test_a_package_is_found_on_arch_too.py
"""
import os
import subprocess

import pytest

from webgui import server


def _tool(d, name, body):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(p, 0o755)


def _run(cmd, path_dir):
    """Run the generated command with ONLY path_dir on PATH, so the host's real
    dpkg/rpm/pacman cannot answer for the one under test."""
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                       env={"PATH": path_dir}, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _answer(out):
    """What the console reads back out of the agent's stdout."""
    for ln in out.splitlines():
        if ln.startswith("SYSQUERY"):
            return ln[len("SYSQUERY"):].strip()
    raise AssertionError(f"no SYSQUERY line in {out!r}")


# -------------------------------------------------- the host that was wrong

def test_arch_reports_the_version_it_has(tmp_path):
    d = str(tmp_path)
    _tool(d, "pacman", 'case "$2" in nginx) echo "nginx 1.26.2-1";; '
                       '*) echo "error: package not found" >&2; exit 1;; esac\n')
    out = _run(server._fq_command("package", "nginx"), d)
    assert _answer(out) == "1.26.2-1", out


def test_arch_still_says_nothing_for_a_package_it_does_not_have(tmp_path):
    """The em dash has to keep meaning "not installed" -- a branch that reported
    a version for everything would be worse than the one that reported none."""
    d = str(tmp_path)
    _tool(d, "pacman", 'echo "error: package not found" >&2; exit 1\n')
    out = _run(server._fq_command("package", "nginx"), d)
    assert _answer(out) == "", out


def test_an_arch_answer_counts_as_a_match():
    """_fq_matched is what turns the value into "6 of 9". A version that does not
    count is the same bug one layer up."""
    assert server._fq_matched("package", "1.26.2-1") is True
    assert server._fq_matched("package", "") is False


# ------------------------------------------- the hosts that were already right

def test_debian_is_unchanged(tmp_path):
    d = str(tmp_path)
    _tool(d, "dpkg-query", 'printf "1.24.0-2ubuntu7.21"\n')
    _tool(d, "pacman", 'echo SHOULD-NOT-RUN\n')
    out = _run(server._fq_command("package", "nginx"), d)
    assert _answer(out) == "1.24.0-2ubuntu7.21", out


def test_rpm_is_unchanged(tmp_path):
    d = str(tmp_path)
    _tool(d, "rpm", 'printf "1.20.1-32.el9_9.2.rocky.0.1"\n')
    _tool(d, "pacman", 'echo SHOULD-NOT-RUN\n')
    out = _run(server._fq_command("package", "nginx"), d)
    assert _answer(out) == "1.20.1-32.el9_9.2.rocky.0.1", out


def test_rpms_not_installed_sentence_is_still_swallowed(tmp_path):
    """rpm -q prints "package nginx is not installed" on STDOUT and exits 1, so
    without the existing `case` the console would show that sentence as a
    version. Kept here because the new branch sits right beside it."""
    d = str(tmp_path)
    _tool(d, "rpm", 'echo "package nginx is not installed"; exit 1\n')
    out = _run(server._fq_command("package", "nginx"), d)
    assert _answer(out) == "", out


def test_a_host_with_no_package_manager_at_all_reports_that(tmp_path):
    """This asserted an EMPTY VALUE when it was first written, which is the same
    lie the Arch branch above fixes, one host further out: the console reads an
    empty value as "not installed". A host with none of the three now prints no
    SYSQUERY line and says why on stderr -- see
    tests/test_a_query_says_so_when_it_cannot_tell.py, which does that for every
    query type that needs a tool to answer."""
    cmd = server._fq_command("package", "nginx")
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                       env={"PATH": str(tmp_path)}, timeout=30)
    assert "SYSQUERY" not in r.stdout, r.stdout
    assert "pacman" in r.stderr, r.stderr


# ------------------------------------------------------------ the two askers

def test_every_way_of_asking_a_host_knows_the_same_package_managers():
    """The actual defect. THREE of the four askers already knew about Arch:
    cmd_list_installed_packages has a pacman branch, and cmd_package_status and
    cmd_query_package get one from _pkgmgr_dispatch. Fleet Query was the one
    that hand-rolled its own chain of package managers, so it was the one left
    behind -- which is the argument for this being a test about all of them
    rather than about one regex."""
    from client import _api_automation
    askers = {
        "the installed-packages list": _api_automation.cmd_list_installed_packages(),
        "the per-host installed/absent tally": _api_automation.cmd_package_status("nginx"),
        "Fleet Query": server._fq_command("package", "nginx"),
    }
    for who, cmd in askers.items():
        for tool in ("dpkg", "rpm", "pacman"):
            assert tool in cmd, f"{who} cannot ask a {tool} host"


@pytest.mark.parametrize("name", ["ngi;nx", "ng inx", "../nginx", "$(id)", "a`id`"])
def test_a_package_name_that_could_escape_is_refused(name):
    """The name is interpolated into a shell command, so this guard matters as
    much as the branch above -- and a new branch is a new place to forget it."""
    with pytest.raises(ValueError):
        server._fq_command("package", name)
