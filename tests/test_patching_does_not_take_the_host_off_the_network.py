"""A scheduled patch must not leave the host without an address.

REPORTED as: "my hypervisor isn't getting an IP after patching through
controller's scheduler. I have to reboot it again to get an IP."

WHAT IT IS NOT. needrestart was the obvious suspect and it is innocent. Under
DEBIAN_FRONTEND=noninteractive it downgrades ITSELF to list-only -- from its
own source:

    $is_tty = 0   if($opt_r eq 'i' && $debian_noninteractive);
    $opt_r  = 'l' if(!$is_tty && $opt_r eq 'i');

WHAT IT IS. The packages restart themselves. Every Debian maintainer script
that ships a systemd unit calls deb-systemd-invoke on upgrade, so upgrading
network-manager, systemd, ifupdown or openvswitch restarts the network stack.
On an ordinary host that is a blip. On a hypervisor the address sits on a
bridge with the physical NIC enslaved, and a NetworkManager restart can leave
the bridge up with no carrier and no lease -- no IP until a reboot re-runs the
startup sequence. That also explains why a reboot fixes it: the on-disk config
was never wrong, only the runtime state.

The fix is policy-rc.d, which dpkg's invoke-rc.d consults and which treats
exit 101 as "action forbidden" -- install it, do not start it.

These tests RUN the generated command against fakes. Reading the shell cannot
tell you whether policy-rc.d is actually in place at the moment apt runs, or
whether it is still there afterwards, and both of those are the whole point.
"""
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from client._api_automation import cmd_update_packages  # noqa: E402

SH = shutil.which("dash") or shutil.which("sh")
pytestmark = pytest.mark.skipif(not SH, reason="no POSIX shell to run with")


@pytest.fixture
def host(tmp_path):
    """A sandbox that runs the REAL generated upgrade command.

    The fake apt-get records what policy-rc.d looked like AT THE MOMENT IT
    RAN, which is the only moment that matters -- a guard installed after the
    upgrade, or removed before it, protects nothing.
    """
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    prc = tmp_path / "policy-rc.d"
    calls = tmp_path / "calls"

    (bin_ / "apt-get").write_text(f"""#!/bin/sh
echo "apt-get $*" >> "$CALLS"
if [ "$1" = upgrade ] || [ "$2" = upgrade ] || [ "$1" = install ]; then
  if [ -x {prc} ]; then
    cp -a {prc} {prc}.captured          # the REAL guard, as written, mid-run
    {prc} nginx start >/dev/null 2>&1
    echo "policy-rc.d-says:$?" >> "$CALLS"
  else
    echo "policy-rc.d-ABSENT-during-upgrade" >> "$CALLS"
  fi
  echo "env NEEDRESTART_MODE=$NEEDRESTART_MODE" >> "$CALLS"
  echo "env DEBIAN_FRONTEND=$DEBIAN_FRONTEND" >> "$CALLS"
  [ -n "$APT_FAILS" ] && exit 1
fi
exit 0
""")
    # `ip route show default` prints nothing when ROUTE_GONE is set.
    (bin_ / "ip").write_text("""#!/bin/sh
echo "ip $*" >> "$CALLS"
[ -n "$ROUTE_GONE" ] && exit 0
echo "default via 10.0.0.1 dev br0"
""")
    (bin_ / "nmcli").write_text("""#!/bin/sh
echo "nmcli $*" >> "$CALLS"
exit 0
""")
    (bin_ / "systemctl").write_text('#!/bin/sh\necho "systemctl $*" >> "$CALLS"\nexit 0\n')
    (bin_ / "ifup").write_text('#!/bin/sh\necho "ifup $*" >> "$CALLS"\nexit 0\n')
    (bin_ / "needrestart").write_text("""#!/bin/sh
echo "needrestart $*" >> "$CALLS"
[ -z "$NR_PRESENT" ] && exit 127
echo "NEEDRESTART-SVC: NetworkManager.service"
echo "NEEDRESTART-KSTA: 3"
""")
    for t in ("apt-get", "ip", "nmcli", "systemctl", "ifup", "needrestart"):
        (bin_ / t).chmod(0o755)

    class H:
        root = tmp_path
        policy = prc
        captured = pathlib.Path(str(prc) + ".captured")   # the real guard
        marker = tmp_path / "marker"

        def run(self, names="", **env):
            script = cmd_update_packages(names)
            # Point the guard and the reboot flag at the sandbox.
            script = (script
                      .replace("/usr/sbin/policy-rc.d", str(prc))
                      .replace("/run/sysible-patching", str(tmp_path / "marker"))
                      .replace("/var/run/reboot-required.pkgs",
                               str(tmp_path / "reboot-required.pkgs"))
                      .replace("/var/run/reboot-required",
                               str(tmp_path / "reboot-required"))
                      .replace("sleep 5", "sleep 0"))
            f = tmp_path / "run.sh"
            f.write_text(script)
            calls.write_text("")
            # Only the fakes on PATH, plus coreutils for printf/sed/grep.
            p = subprocess.run(
                [SH, str(f)], capture_output=True, text=True, timeout=120,
                env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}",
                     "CALLS": str(calls),
                     **{k: str(v) for k, v in env.items()}})
            self.rc = p.returncode
            self.out = p.stdout
            self.err = p.stderr
            self.calls = calls.read_text()
            return self.calls

    return H()


# -------------------------------------------------- the guard is really there
def test_no_service_can_be_restarted_while_the_upgrade_runs(host):
    """policy-rc.d must exist, be executable, and return 101 AT THE MOMENT apt
    runs. Exit 101 is what invoke-rc.d reads as 'action forbidden'."""
    out = host.run()
    assert "policy-rc.d-ABSENT-during-upgrade" not in out, (
        "apt upgraded with nothing stopping maintainer scripts restarting "
        "services -- the network stack can go down mid-patch:\n" + out)
    assert "policy-rc.d-says:101" in out, (
        "policy-rc.d was present but did not forbid the start (needs exit "
        "101); dpkg will restart services anyway:\n" + out)


def test_the_guard_is_gone_once_the_upgrade_finishes(host):
    """Leaving policy-rc.d behind silently stops every service starting from
    then on, which is a far worse bug than the one it fixes."""
    host.run()
    assert not host.policy.exists(), \
        "policy-rc.d was left on the host: nothing will start here again"


def test_the_guard_is_removed_even_when_the_upgrade_fails(host):
    host.run(APT_FAILS=1)
    assert not host.policy.exists(), \
        "a failed upgrade left policy-rc.d behind and bricked service startup"
    assert host.rc != 0, "a failed upgrade reported success"


def test_a_killed_patch_cannot_forbid_service_starts_forever(host, tmp_path):
    """The guard must be harmless if the patch never gets to clean up.

    A trap is not enough and this test is why. POSIX shells run a trap only
    once the foreground command returns, so a TERM arriving during a
    twenty-minute apt sits unhandled until apt finishes -- and SIGKILL cannot
    be trapped at all. The first draft relied on the trap, and killing the
    shell left policy-rc.d on the host, which forbids EVERY service start
    there from then on. That is far worse than the bug being fixed.

    So the guard is gated on a marker in /run and on that marker's age. Here
    the patch is killed as hard as possible and the leftover guard is then
    asked whether it still forbids anything.
    """
    import signal
    import time

    started = tmp_path / "apt-started"
    (host.root / "bin" / "apt-get").write_text(f"""#!/bin/sh
if [ "$1" = upgrade ] || [ "$2" = upgrade ]; then : > {started}; sleep 30; fi
exit 0
""")
    (host.root / "bin" / "apt-get").chmod(0o755)
    marker = tmp_path / "marker"

    script = (cmd_update_packages()
              .replace("/usr/sbin/policy-rc.d", str(host.policy))
              .replace("/run/sysible-patching", str(marker))
              .replace("/var/run/reboot-required", str(tmp_path / "rr")))
    f = tmp_path / "killme.sh"
    f.write_text(script)
    proc = subprocess.Popen(
        [SH, str(f)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{host.root / 'bin'}:{os.environ['PATH']}",
             "CALLS": str(tmp_path / "calls2")})
    try:
        for _ in range(200):
            if started.exists():
                break
            time.sleep(0.05)
        assert started.exists(), "the fake apt never ran"
        assert host.policy.exists(), "the guard was not in place during the upgrade"
        assert marker.exists(), "no patch-in-progress marker was written"
        proc.send_signal(signal.SIGKILL)       # the worst case: untrappable
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    # The guard may well still be on disk -- nothing can clean up after a -9.
    # What matters is that it no longer forbids anything once the marker is
    # gone, and /run is a tmpfs so a reboot alone clears it.
    if host.policy.exists():
        marker.unlink(missing_ok=True)
        r = subprocess.run([str(host.policy), "nginx", "start"],
                           capture_output=True, text=True)
        assert r.returncode == 0, (
            "a killed patch left a guard that still forbids service starts "
            f"(exit {r.returncode}); nothing will start on this host again")


def test_the_guard_only_forbids_while_a_patch_is_actually_running(host):
    """Runs the REAL guard the patch wrote, not a replica of it.

    The first version of this test hand-wrote a copy of the guard and checked
    that. It passed happily while the generator was mutated to drop the marker
    check entirely -- it was testing the test. The fake apt now keeps the live
    file as it stood mid-upgrade, and that is what gets exercised.
    """
    host.run()
    assert host.captured.exists(), "never captured the live guard"
    host.marker.write_text("")
    r = subprocess.run([str(host.captured), "nginx", "start"])
    assert r.returncode == 101, \
        "the guard did not forbid a start while a patch was in progress"
    host.marker.unlink()
    r = subprocess.run([str(host.captured), "nginx", "start"])
    assert r.returncode == 0, (
        "the guard still forbids service starts with no patch running -- if "
        "it ever outlives a killed patch, nothing starts on this host again")


def test_a_stale_marker_does_not_forbid_starts_forever(host):
    """If the marker survives too -- no reboot, nothing cleaned up -- age
    alone has to release the guard."""
    import time
    host.run()
    assert host.captured.exists(), "never captured the live guard"
    host.marker.write_text("")
    old = time.time() - 3 * 3600
    os.utime(host.marker, (old, old))
    r = subprocess.run([str(host.captured), "nginx", "start"])
    assert r.returncode == 0, (
        "a three-hour-old patch marker is still forbidding service starts; "
        "a host killed mid-patch never recovers without a reboot")


def test_the_marker_is_cleaned_up_when_the_patch_finishes(host):
    host.run()
    assert not host.marker.exists(), \
        "the patch-in-progress marker was left behind after a clean run"


def test_a_pre_existing_policy_rc_d_is_put_back_not_destroyed(host):
    """Some hosts legitimately ship one. Overwriting it and deleting it is
    silently changing the machine's policy."""
    host.policy.write_text("#!/bin/sh\n# the operator's own policy\nexit 0\n")
    host.policy.chmod(0o755)
    host.run()
    assert host.policy.exists(), "the host's own policy-rc.d was deleted"
    assert "the operator's own policy" in host.policy.read_text(), \
        "the host's own policy-rc.d was replaced with ours:\n" + host.policy.read_text()


def test_needrestart_is_pinned_to_list_only(host):
    """Belt and braces: a host whose needrestart.conf sets restart='a'
    restarts services itself, and that beats the noninteractive downgrade."""
    out = host.run()
    assert "env NEEDRESTART_MODE=l" in out, \
        "needrestart was not pinned to list-only:\n" + out
    assert "env DEBIAN_FRONTEND=noninteractive" in out, \
        "the upgrade lost its noninteractive frontend:\n" + out


# ------------------------------------------------- it puts the network back
def test_a_vanished_default_route_is_restored(host):
    """The agent runs this locally, so it is still alive to fix the network
    even when the address it was reached on has gone."""
    out = host.run(ROUTE_GONE=1)
    assert "nmcli networking on" in out or "systemctl restart" in out, (
        "the default route was gone after the upgrade and nothing tried to "
        "bring the network back:\n" + out)
    assert "disappeared during the upgrade" in host.err, \
        "it fixed the network silently; the operator never learns:\n" + host.err


def test_a_healthy_network_is_left_alone(host):
    """Restarting NetworkManager on a host that is fine is the very thing
    this change exists to prevent."""
    out = host.run()
    assert "nmcli networking on" not in out and "systemctl restart" not in out, (
        "the upgrade restarted networking on a host whose route was fine:\n" + out)


# --------------------------------------------------------- it says what it did
def test_services_left_on_old_code_are_named(host):
    out = host.run(NR_PRESENT=1)
    assert "needrestart" in out
    assert "still running their old code" in host.out, (
        "nothing was restarted and the console was not told which services "
        "are stale:\n" + host.out)
    assert "NetworkManager.service" in host.out


def test_a_required_reboot_is_announced(host):
    (host.root / "reboot-required").write_text("")
    (host.root / "reboot-required.pkgs").write_text("linux-image-amd64\n")
    host.run()
    assert "A REBOOT IS REQUIRED" in host.out, \
        "the host needs a reboot and the patch report did not say so:\n" + host.out
    assert "linux-image-amd64" in host.out, "it did not say what needs it"


def test_a_host_that_needs_no_reboot_does_not_claim_otherwise(host):
    host.run()
    assert "A REBOOT IS REQUIRED" not in host.out


# ------------------------------------------------------------------- hygiene
@pytest.mark.parametrize("names", ["", "nginx curl"])
def test_the_generated_command_is_valid_shell(names, tmp_path):
    """The dispatcher appends '; fi' directly after this block. A trailing
    newline there leaves a bare ';' at the start of a line and breaks EVERY
    apt upgrade on every host. That happened; this is why it cannot again."""
    f = tmp_path / "c.sh"
    f.write_text(cmd_update_packages(names))
    r = subprocess.run([SH, "-n", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, f"generated command is not valid shell:\n{r.stderr}"


def test_installing_a_new_package_still_starts_it():
    """Scope check. Suppressing restarts is right for an UPGRADE of something
    already running; a fresh install is supposed to come up."""
    from client._api_automation import cmd_install_packages
    assert "policy-rc.d" not in cmd_install_packages("nginx"), \
        "installing a new package was also stopped from starting it"
