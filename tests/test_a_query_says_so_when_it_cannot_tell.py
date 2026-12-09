"""A Fleet Query that could not ask the host must not answer for it.

Same defect as the Arch package one, three more times. The command each query
ships assumes the tool that answers it is installed, and when it is not, the
shell falls through to a DEFAULT that reads as a finding:

    service   systemctl is-active X || echo inactive   -> "inactive"
    journal   journalctl -n 2000 | grep -icE P         -> "0"
    port      ss -Hltn | awk | grep -q                 -> no match

Confirmed by running the real generated commands against a host image with
coreutils but no systemd and no iproute2: service answered "inactive", journal
answered "0", port answered nothing. All three are claims about a host that was
never asked -- and "0 occurrences of that error" is the most convincing of them.

The console already has the right channel for this. probe() sets value=None when
no SYSQUERY line comes back, and FleetQuery.jsx renders that as an amber "error"
with the stderr text on hover. So "I cannot tell" is reported by saying nothing
and writing the reason to stderr, not by inventing a vocabulary of value words.

filehash was always right -- missing / (dir) / unreadable are three distinct
answers and none of them is a lie. It is the model the others now follow, and it
is here as a regression guard.

Run: pytest tests/test_a_query_says_so_when_it_cannot_tell.py
"""
import os
import shutil
import subprocess

import pytest

from webgui import server

# The ordinary userland a Linux host has whatever its init or package manager.
# Deliberately NOT systemctl, ss, netstat, journalctl, dpkg-query, rpm, pacman.
_BASE = ("grep", "awk", "cut", "sed", "sha256sum", "id", "uname", "sort",
         "head", "tail", "cat", "tr", "wc")


def _host(tmp_path, **tools):
    """A PATH holding the base userland plus the fake tools named."""
    d = str(tmp_path)
    for t in _BASE:
        p = shutil.which(t)
        if p and not os.path.exists(os.path.join(d, t)):
            os.symlink(p, os.path.join(d, t))
    for name, body in tools.items():
        name = name.replace("_", "-")
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
    return d


def _ask(qtype, arg, path_dir):
    """(value, stderr) exactly as webgui's probe() reads them back."""
    r = subprocess.run(["/bin/sh", "-c", server._fq_command(qtype, arg)],
                       capture_output=True, text=True, env={"PATH": path_dir},
                       timeout=30)
    val = None
    for line in r.stdout.splitlines():
        if line.startswith("SYSQUERY"):
            val = line[len("SYSQUERY"):].strip()
    return val, r.stderr.strip()


# ------------------------------------------- the three that answered anyway

def test_a_host_without_systemd_is_not_reported_as_not_running(tmp_path):
    val, err = _ask("service", "nginx", _host(tmp_path))
    assert val is None, f"claimed {val!r} on a host it could not ask"
    assert "systemctl" in err, err


def test_a_host_without_journalctl_is_not_reported_as_having_no_errors(tmp_path):
    """The worst of the three: "0" is a number, and it is the number an
    operator sweeping a fleet for a fault is most relieved to see."""
    val, err = _ask("journal", "kernel panic", _host(tmp_path))
    assert val is None, f"counted {val!r} lines of a journal it never read"
    assert "journalctl" in err, err


def test_a_host_that_cannot_list_sockets_is_not_reported_as_not_listening(tmp_path):
    val, err = _ask("port", "8080", _host(tmp_path))
    assert val is None, f"claimed {val!r} without listing a single socket"
    assert "ss" in err and "netstat" in err, err


def test_a_host_with_no_package_manager_says_so(tmp_path):
    """The same shape as the Arch bug, for a host with none of the three."""
    val, err = _ask("package", "nginx", _host(tmp_path))
    assert val is None, f"claimed {val!r} without a package manager"
    assert "pacman" in err, err


# ------------------------------------------------ and still answer when asked

def test_service_still_reads_a_running_unit(tmp_path):
    d = _host(tmp_path, systemctl='echo active\n')
    assert _ask("service", "nginx", d)[0] == "active"


def test_service_still_says_inactive_when_systemd_says_so(tmp_path):
    d = _host(tmp_path, systemctl='echo inactive; exit 3\n')
    assert _ask("service", "nginx", d)[0] == "inactive"


def test_journal_still_counts(tmp_path):
    d = _host(tmp_path, journalctl='printf "a kernel panic\\nb\\nKERNEL PANIC again\\n"\n')
    assert _ask("journal", "kernel panic", d)[0] == "2"


def test_journal_still_reports_a_clean_host_as_zero(tmp_path):
    d = _host(tmp_path, journalctl='printf "all is well\\n"\n')
    assert _ask("journal", "kernel panic", d)[0] == "0"


def test_port_still_finds_a_listener(tmp_path):
    d = _host(tmp_path, ss='printf "LISTEN 0 511 0.0.0.0:8080 0.0.0.0:*\\n"\n')
    assert _ask("port", "8080", d)[0] == "yes"


def test_port_still_reports_a_quiet_port(tmp_path):
    d = _host(tmp_path, ss='printf "LISTEN 0 511 0.0.0.0:22 0.0.0.0:*\\n"\n')
    assert _ask("port", "8080", d)[0] == ""


def test_port_falls_back_to_netstat(tmp_path):
    """A host with net-tools but not iproute2 can still be answered, and would
    otherwise be reported as having nothing listening on any port at all."""
    d = _host(tmp_path, netstat='printf "tcp 0 0 0.0.0.0:8080 0.0.0.0:* LISTEN\\n"\n')
    assert _ask("port", "8080", d)[0] == "yes"


def test_ss_is_preferred_over_netstat(tmp_path):
    d = _host(tmp_path,
              ss='printf "LISTEN 0 511 0.0.0.0:8080 0.0.0.0:*\\n"\n',
              netstat='echo SHOULD-NOT-RUN >&2; exit 1\n')
    val, err = _ask("port", "8080", d)
    assert val == "yes" and "SHOULD-NOT-RUN" not in err, (val, err)


# ------------------------------------------------------- the one already right

def test_filehash_still_distinguishes_its_three_failures(tmp_path):
    d = _host(tmp_path)
    assert _ask("filehash", "/nonexistent-" + os.urandom(4).hex(), d)[0] == "missing"
    assert _ask("filehash", "/etc", d)[0] == "(dir)"


# ------------------------------------------------------------- the invariant

@pytest.mark.parametrize("qtype,arg", [
    ("package", "nginx"), ("service", "nginx"), ("port", "8080"),
    ("journal", "error"),
])
def test_no_yes_no_query_answers_a_host_it_could_not_ask(tmp_path, qtype, arg):
    """One place to add the next query type to. A new type that needs a tool
    and defaults instead of reporting fails here rather than on a fleet."""
    val, err = _ask(qtype, arg, _host(tmp_path))
    assert val is None, f"{qtype} answered {val!r} with nothing to answer from"
    assert err, f"{qtype} said nothing about why it could not answer"
