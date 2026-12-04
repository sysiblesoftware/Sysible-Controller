"""libvirt refers non-root callers to polkit, and a dispatched command cannot answer.

REPORTED from the console's Virtual Machines tab, with every button returning
the same thing on a host whose libvirt was perfectly healthy:

    sysible-server  exit 1   error: failed to connect to the hypervisor
    error: authentication unavailable: no polkit agent available to authenticate
    action 'org.libvirt.unix.manage'

libvirt lets root, and members of the `libvirt` group, open qemu:///system
directly. Everyone else it refers to polkit -- which, in an agent's
non-interactive shell, has nothing to ask and nobody to ask it. So the tab was
dead, and what it showed was libvirt's words rather than the thing that is
actually wrong: this agent's account is not in the group.

Two things follow, and both are checked here by RUNNING the generated shell
against a fake virsh rather than by reading it:

  * where the host gives the agent passwordless sudo, use it -- that is a
    working hypervisor one `sudo -n` away
  * where it does not, say so once, in a sentence that names the fix, instead of
    letting every button fail separately with two lines of libvirt

Every command in _api_containers calls `virsh` bare, so one shell function
covers all of them. `command virsh` inside it is what stops the function
recursing into itself.

Run: pytest tests/test_a_dispatched_virsh_cannot_ask_polkit.py
"""
import os
import subprocess

import pytest

from client import _api_containers as A

POLKIT = ("error: failed to connect to the hypervisor\n"
          "error: authentication unavailable: no polkit agent available to "
          "authenticate action 'org.libvirt.unix.manage'")

ALL_COMMANDS = {
    "list_vms": A.cmd_list_vms(),
    "list_names": A.cmd_list_vm_names(),
    "action": A.cmd_vm_action("start", "web-1"),
    "action_all": A.cmd_vm_action("start", "all"),
    "delete": A.cmd_vm_delete("web-1", False),
    "info": A.cmd_vm_info("web-1"),
}


@pytest.fixture
def host(tmp_path):
    """A fake host: a virsh that may or may not be allowed to connect, and a
    sudo that may or may not be permitted. Returns run(sh, **how) -> result."""
    binp = tmp_path / "bin"
    binp.mkdir()
    log = tmp_path / "calls.log"

    def run(sh, direct_ok=True, sudo_ok=False):
        # virsh: refuses with the reported polkit error unless VIRSH_OK is set.
        (binp / "virsh").write_text(
            "#!/bin/sh\n"
            'echo "virsh $*" >> "$CALLS"\n'
            'if [ "${VIRSH_OK:-0}" = 1 ]; then\n'
            # `list --all --name` must answer with NAMES: the action and delete
            # commands read it first and skip anything not on the host, so a
            # stub that returns a table makes every VM look absent.
            '  case "$*" in\n'
            '    version*) echo "Running hypervisor: QEMU 8.2.2";;\n'
            '    *--name*) echo "web-1";;\n'
            '    list*) echo " Id   Name    State"; echo " 1    web-1   running";;\n'
            '  esac\n'
            "  exit 0\n"
            "fi\n"
            f"cat >&2 <<'E'\n{POLKIT}\nE\n"
            "exit 1\n")
        # sudo -n: permitted only when SUDO_OK, and it runs the command as root,
        # which is exactly when libvirt stops consulting polkit.
        (binp / "sudo").write_text(
            "#!/bin/sh\n"
            'echo "sudo $*" >> "$CALLS"\n'
            '[ "${SUDO_OK:-0}" = 1 ] || { echo "sudo: a password is required" >&2; exit 1; }\n'
            'while [ "$1" = "-n" ]; do shift; done\n'
            'VIRSH_OK=1; export VIRSH_OK\n'
            'exec "$@"\n')
        for f in binp.iterdir():
            os.chmod(f, 0o755)
        log.write_text("")
        env = dict(os.environ, PATH=f"{binp}:/usr/bin:/bin", CALLS=str(log),
                   VIRSH_OK="1" if direct_ok else "0",
                   SUDO_OK="1" if sudo_ok else "0")
        p = subprocess.run(["sh", "-c", sh], env=env, capture_output=True,
                           text=True, timeout=60)
        return p, log.read_text()

    return run


@pytest.mark.parametrize("name", sorted(ALL_COMMANDS))
def test_a_working_host_is_left_alone(host, name):
    """No sudo, no probe failure, nothing different from before."""
    p, calls = host(ALL_COMMANDS[name], direct_ok=True)
    assert p.returncode == 0, f"{name} failed on a healthy host:\n{p.stderr}"
    assert "sudo" not in calls, \
        f"{name} escalated on a host that did not need it:\n{calls}"


@pytest.mark.parametrize("name", sorted(ALL_COMMANDS))
def test_passwordless_sudo_is_used_when_the_host_allows_it(host, name):
    p, calls = host(ALL_COMMANDS[name], direct_ok=False, sudo_ok=True)
    assert "sudo" in calls, f"{name} never tried sudo:\n{calls}"
    assert p.returncode == 0, (
        f"{name} failed although sudo was available:\n{p.stdout}\n{p.stderr}")
    assert "polkit" not in p.stderr.lower(), \
        f"the polkit error still reached the operator:\n{p.stderr}"


@pytest.mark.parametrize("name", sorted(ALL_COMMANDS))
def test_without_sudo_it_says_what_is_wrong(host, name):
    """And it must say what is TRUE of this host, not a stock sentence.

    The first version of this message told everyone their account "is not root
    and not in the libvirt group". The agent on the reported host runs as ROOT,
    so for the person who reported it that sentence was simply false -- and a
    confidently wrong explanation is worse than libvirt's own, which at least
    does not claim to know why.

    Root being refused means something different and has a different fix: the
    socket is normally root:libvirt 0770 with auth_unix_rw none, so root never
    reaches polkit at all. Reaching it means libvirtd is set to AUTHENTICATE
    unix connections rather than authorise them by permission.
    """
    p, _ = host(ALL_COMMANDS[name], direct_ok=False, sudo_ok=False)
    assert p.returncode != 0, f"{name} reported success with no hypervisor"
    err = p.stderr.lower()
    if os.geteuid() == 0:
        assert "running as root" in err, (
            f"{name} tells a root agent its account is not root:\n{p.stderr}")
        assert "auth_unix_rw" in err, \
            f"{name} does not name the setting that explains it:\n{p.stderr}"
        assert "not in the libvirt group" not in err, \
            f"{name} still asserts something false of a root agent:\n{p.stderr}"
    else:
        assert "libvirt group" in err, (
            f"{name} does not name the fix:\n{p.stderr}")
        assert "usermod -ag libvirt" in err, \
            f"{name} does not give the command:\n{p.stderr}"


def test_a_non_root_agent_gets_the_group_advice(host, tmp_path):
    """The other branch of the message, exercised rather than assumed.

    Driven with a fake `id` instead of real privilege-dropping: the branch is
    the logic under test, and setpriv in a container is its own adventure. The
    root branch is covered for real, by the suite running as root."""
    import subprocess as sp
    binp = tmp_path / "idbin"
    binp.mkdir()
    (binp / "virsh").write_text("#!/bin/sh\ncat >&2 <<'E'\n" + POLKIT + "\nE\nexit 1\n")
    (binp / "id").write_text(
        '#!/bin/sh\ncase "$1" in -u) echo 4242;; -un) echo sysible;; *) echo 4242;; esac\n')
    for f in binp.iterdir():
        os.chmod(f, 0o755)
    r = sp.run(["sh", "-c", ALL_COMMANDS["list_vms"]], capture_output=True, text=True,
               timeout=60, env={**os.environ, "PATH": f"{binp}:/usr/bin:/bin"})
    assert r.returncode != 0, r.stdout
    err = r.stderr.lower()
    assert "runs as 'sysible'" in err, \
        f"the message does not name the account it found:\n{r.stderr}"
    assert "usermod -ag libvirt sysible" in err, \
        f"it does not give the command for THIS account:\n{r.stderr}"
    assert "running as root" not in err, \
        f"a non-root agent is being told it is root:\n{r.stderr}"


def test_the_explanation_is_given_once_not_per_vm(host):
    """The 'all' loop runs a step per domain. One cause must not print once per
    machine -- that is how a single misconfiguration became a wall of red."""
    p, _ = host(ALL_COMMANDS["action_all"], direct_ok=False, sudo_ok=False)
    # Counted on the phrase that appears ONCE in the sentence; "libvirt group"
    # itself occurs twice in it (the diagnosis and the remedy).
    # A phrase common to BOTH branches of the message -- the root one does not
    # mention usermod, because for a root agent that is not the fix.
    assert p.stderr.lower().count("referred the connection to polkit") == 1, p.stderr


def test_the_probe_does_not_recurse(host):
    """`virsh` is redefined as a shell function; without `command virsh` inside
    it the function would call itself until the shell gave up."""
    p, calls = host(ALL_COMMANDS["list_vms"], direct_ok=True)
    assert p.returncode == 0
    assert calls.count("virsh") < 10, \
        f"the wrapper looks to be recursing:\n{calls}"


def test_it_is_posix_sh():
    """/bin/sh is dash on Debian; a bashism fails on the host, not in CI."""
    import shutil
    if not shutil.which("dash"):
        pytest.skip("dash not available to check with")
    for name, sh in ALL_COMMANDS.items():
        p = subprocess.run(["dash", "-n"], input=sh, capture_output=True, text=True)
        assert p.returncode == 0, f"{name} is not POSIX sh: {p.stderr}"
