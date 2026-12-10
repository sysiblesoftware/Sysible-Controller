"""An empty service picker must mean "no services", not "I never asked".

Two faults, one symptom.

1. cmd_list_services ended with

       systemctl list-unit-files ... | awk | sed | sort || echo 'systemctl not available'

   and `||` tests the exit status of the PIPELINE, which is sort's. sort
   succeeds on empty input, so the fallback could never run: a host with no
   systemd printed NOTHING. (cmd_list_running_services has no pipeline, so its
   own `||` did fire -- but it fired for every failure and blamed a missing
   systemctl for all of them, including a systemctl that is installed and
   cannot reach the bus.)

2. /api/services/list dropped any line starting with "systemctl not" and
   returned whatever was left, so even when the sentence did arrive it was
   discarded. Both callers do `setServices(d.services || [])`, so the console
   rendered an empty picker: identical to a host that genuinely runs nothing.

Found while auditing the Fleet Query defects, which are the same shape -- a host
that could not be asked being answered for anyway.

The commands are RUN here against a fake systemctl on a sealed PATH. A test that
matched on the command's text would have called the broken `||` correct.

Run: pytest tests/test_the_service_picker_says_why_it_is_empty.py
"""
import os
import shutil
import subprocess

import pytest

from client import _api_process_service as ps
from webgui import server

_BASE = ("awk", "sed", "sort", "grep", "cat", "head", "tr")


def _host(tmp_path, systemctl=None):
    d = str(tmp_path)
    for t in _BASE:
        p = shutil.which(t)
        if p and not os.path.exists(os.path.join(d, t)):
            os.symlink(p, os.path.join(d, t))
    if systemctl is not None:
        q = os.path.join(d, "systemctl")
        with open(q, "w") as f:
            f.write("#!/bin/sh\n" + systemctl)
        os.chmod(q, 0o755)
    return d


def _run(cmd, path_dir):
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                       env={"PATH": path_dir}, timeout=30)
    return r.stdout


BUILDERS = {"installed": ps.cmd_list_services, "running": ps.cmd_list_running_services}


@pytest.mark.parametrize("which", sorted(BUILDERS))
def test_a_host_without_systemd_says_so_instead_of_listing_nothing(tmp_path, which):
    out = _run(BUILDERS[which](), _host(tmp_path))
    names, problem = server._service_names(out)
    assert names == [], names
    assert problem and "not available" in problem, (out, problem)


@pytest.mark.parametrize("which", sorted(BUILDERS))
def test_a_systemctl_that_cannot_reach_the_bus_is_not_blamed_on_being_missing(tmp_path, which):
    """A container with systemd installed but no bus. "systemctl not available"
    sends the operator to install a package that is already there."""
    d = _host(tmp_path, systemctl='echo "Failed to connect to bus: No such file" >&2; exit 1\n')
    out = _run(BUILDERS[which](), d)
    names, problem = server._service_names(out)
    assert names == []
    assert problem and "could not list units" in problem, (out, problem)
    assert "Failed to connect to bus" in problem, problem


def test_the_installed_list_still_strips_and_sorts(tmp_path):
    d = _host(tmp_path, systemctl='printf "sshd.service enabled\\nnginx.service enabled\\n"\n')
    names, problem = server._service_names(_run(ps.cmd_list_services(), d))
    assert names == ["nginx", "sshd"], names
    assert problem is None


def test_the_running_list_still_names_what_is_running(tmp_path):
    d = _host(tmp_path, systemctl='printf "nginx.service loaded active running A web server\\n"\n')
    names, problem = server._service_names(_run(ps.cmd_list_running_services(), d))
    assert names == ["nginx.service"], names
    assert problem is None


# ------------------------------------------------------------- the parser

def test_a_real_listing_is_never_mistaken_for_a_problem():
    names, problem = server._service_names("sshd\nnginx\nsshd\n")
    assert names == ["sshd", "nginx"] and problem is None


def test_an_explanation_is_kept_rather_than_filtered_out():
    """The old route dropped exactly this line and returned [] -- the lie."""
    names, problem = server._service_names("systemctl not available on this host")
    assert names == [] and problem == "systemctl not available on this host"


def test_nothing_at_all_stays_nothing_at_all():
    """A host that answers with silence is not given a sentence it never said."""
    assert server._service_names("") == ([], None)


# ------------------------------------------------------------- the route

def _call_route(monkeypatch, stdout):
    """Drive the real route body with one host that answers `stdout`."""
    entry = {"id": "h1", "label": "arch-lab-1", "kind": "agent"}
    monkeypatch.setattr(server.dispatch, "list_merged_hosts", lambda **k: [entry])
    monkeypatch.setattr(server, "_session_token", lambda r: None)
    monkeypatch.setattr(server, "_dispatch_one",
                        lambda *a, **k: {"stdout": stdout, "error": None})
    body = server.ServicesListRequest(host_id="h1", running=False)
    return server.services_list(body, None, user="tester")


def test_the_route_returns_the_services_a_host_listed(monkeypatch):
    assert _call_route(monkeypatch, "sshd\nnginx\n")["services"] == ["sshd", "nginx"]


def test_the_route_raises_the_problem_instead_of_returning_it_empty(monkeypatch):
    """Both callers render `d.services || []`, so a 200 with an empty list is
    indistinguishable from a host that runs nothing. They both show a thrown
    message, so the route has to throw -- and this calls the route rather than
    reading it, because the first version of this test matched on its SOURCE and
    passed happily with the explanation thrown away one line later."""
    with pytest.raises(server.HTTPException) as e:
        _call_route(monkeypatch, "systemctl not available on this host")
    assert e.value.status_code == 502
    assert "systemctl not available" in e.value.detail
    assert "arch-lab-1" in e.value.detail, e.value.detail


def test_a_host_that_genuinely_runs_nothing_is_not_an_error(monkeypatch):
    assert _call_route(monkeypatch, "")["services"] == []
