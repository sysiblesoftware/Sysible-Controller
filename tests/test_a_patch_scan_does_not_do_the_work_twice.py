"""The patch probe stopped running the package manager twice for nothing.

Reported as "these metadata scans are taking way too long".

On an RPM host the probe ran `dnf check-update` and then
`dnf --security check-update` -- two full runs, each loading and resolving every
repository. A security update IS a pending update, so the second call can only
ever return a SUBSET of what the first counted: on a host with nothing pending
it was the entire cost of the probe, paid again, to learn a zero that follows
from the first number. An up-to-date fleet is the steady state, so that was most
of the fleet, most of the time.

apt already worked this way -- one simulated upgrade, both counts read out of it
-- which is what made the RPM branch look like an oversight rather than a
choice.

NOT CHANGED: zypper still runs list-updates and list-patches separately.
zypper's patches are not a plain subset of its package updates and this is not
the place to find out the hard way.

Run: pytest tests/test_a_patch_scan_does_not_do_the_work_twice.py
"""
import re
import shutil
import subprocess

import pytest

from client import _api_dispatch as api


def _script(refresh=False):
    return api.cmd_update_status(refresh=refresh)


# ------------------------------------------------------- the shape of it

def test_the_security_pass_is_guarded_by_the_total():
    src = _script()
    dnf = src[src.index("command -v dnf"):src.index("elif command -v yum")]
    assert "--security check-update" in dnf
    assert dnf.index('[ "${total:-0}" -gt 0 ]') < dnf.index("--security check-update"), \
        "the second dnf run is still unconditional"


def test_yum_is_guarded_the_same_way():
    src = _script()
    yum = src[src.index("command -v yum"):src.index("elif command -v zypper")]
    assert yum.index('[ "${total:-0}" -gt 0 ]') < yum.index("--security check-update")


def test_apt_still_reads_both_counts_from_one_run():
    """The pattern the RPM branch now follows. If this regresses into two
    apt-get runs the whole point has been lost."""
    src = _script()
    apt = src[src.index("command -v apt-get"):src.index("elif command -v pacman")]
    assert apt.count("apt-get -s") == 1, apt


def test_zypper_is_deliberately_left_alone():
    src = _script()
    z = src[src.index("command -v zypper >/dev/null 2>&1; then mgr=zypper"):
            src.index("elif command -v apt-get")]
    assert "list-updates" in z and "list-patches" in z
    assert '[ "${total:-0}" -gt 0 ]' not in z, \
        "a subset argument was applied to zypper patches, which are not a subset"


def test_the_live_path_still_refreshes_first():
    assert "makecache" in _script(refresh=True)
    assert "makecache" not in _script(refresh=False)


# ------------------------------------------- and it still answers correctly
#
# RUN THE REAL SCRIPT. The counting is awk and shell, and a guard added around
# the wrong half would still read fine and report zero security updates on a
# host that has them.

def _run(script, fake_bin, env=None):
    import os
    e = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    e.update(env or {})
    return subprocess.run(["bash", "-c", script], capture_output=True,
                          text=True, env=e, timeout=60)


def _fake_dnf(tmp_path, check_lines, security_lines, counter):
    """A dnf that records how many times it was asked anything."""
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    (b / "dnf").write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {counter}\n'
        # %b, not %s: %s passes the argument through literally, so the \n stayed
        # a backslash-n and awk saw one very long line. (Found by the count
        # coming back as 1 for three pending packages.)
        'for a in "$@"; do [ "$a" = "--security" ] && { printf %b "'
        + security_lines.replace("\n", "\\n") + '"; exit 0; }; done\n'
        'printf %b "' + check_lines.replace("\n", "\\n") + '"\n')
    (b / "dnf").chmod(0o755)
    # Nothing else from the other branches may exist, or the elif picks them up.
    # needs-restarting is NOT stubbed: a stub that exits non-zero is read as
    # "reboot required" (`|| rr=1`), which is the script behaving correctly on a
    # broken tool and has nothing to do with what this file tests.
    for other in ("yum", "zypper", "apt-get", "pacman"):
        (b / other).write_text("#!/bin/sh\nexit 127\n")
        (b / other).chmod(0o755)
    return b


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_a_clean_host_asks_dnf_once(tmp_path):
    counter = tmp_path / "calls"
    counter.write_text("")
    b = _fake_dnf(tmp_path, "", "", counter)
    r = _run(_script(), b)
    assert "SYSUPDATES|mgr=dnf|total=0|security=0" in r.stdout, r.stdout
    calls = [c for c in counter.read_text().splitlines() if c.strip()]
    assert len(calls) == 1, f"dnf was run {len(calls)} times on a clean host: {calls}"
    assert not any("--security" in c for c in calls)


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_a_host_with_updates_still_gets_its_security_count(tmp_path):
    """The half that must not be broken by the optimisation."""
    counter = tmp_path / "calls"
    counter.write_text("")
    pending = "vim x86_64 9.0 base\ncurl x86_64 8.0 base\nzlib x86_64 1.3 base\n"
    secure = "curl x86_64 8.0 base\n"
    b = _fake_dnf(tmp_path, pending, secure, counter)
    r = _run(_script(), b)
    assert "SYSUPDATES|mgr=dnf|total=3|security=1" in r.stdout, r.stdout
    calls = [c for c in counter.read_text().splitlines() if c.strip()]
    assert any("--security" in c for c in calls), "the security count was skipped"


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
def test_the_line_is_always_emitted(tmp_path):
    """Whatever happens, the probe prints its one parseable line -- the sweep
    reads 'no update data returned' from anything else."""
    counter = tmp_path / "calls"
    counter.write_text("")
    b = _fake_dnf(tmp_path, "", "", counter)
    r = _run(_script(), b)
    assert re.search(r"^SYSUPDATES\|mgr=\S+\|total=\d+\|security=\d+\|reboot=[01]$",
                     r.stdout.strip(), re.M), r.stdout
