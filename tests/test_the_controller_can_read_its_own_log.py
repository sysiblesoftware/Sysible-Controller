"""The Controller's log view must show logs, not an explanation of why it can't.

REPORTED: "why does controller.logs say journalctl is not available on the
host". Because it does, and it always would have. /controller-log shelled out
to `journalctl -u sysible-backend`, and the platform ships as containers built
from python:3.12-slim -- no systemd in the image, no journal to read, so
FileNotFoundError every time. The handler's own docstring asserted "the backend
runs under systemd, so it can read its own journal", which settled the question
in the wrong direction and nothing tested it.

The one view an operator opens to find out what the Controller is doing replied
with a sentence about a tool that was never going to be there.

Run: pytest apps/controller/tests/test_the_controller_can_read_its_own_log.py
"""
import logging

import pytest  # noqa: F401


def test_the_log_view_never_answers_with_a_missing_tool(controller, superuser_headers):
    """Whatever happens, the body of a log view is not the name of a program
    that is not installed. This is the report, as an assertion."""
    logging.getLogger("sysible.test").warning("hello from the controller")

    r = controller.get("/controller-log", headers=superuser_headers)
    assert r.status_code == 200, r.text
    body = r.json()["log"]
    assert "journalctl" not in body.lower(), \
        f"the log view is still explaining journalctl: {body[:200]!r}"
    assert "not available on this host" not in body.lower()


def test_without_a_journal_it_serves_the_controller_s_own_tail(controller,
                                                               superuser_headers,
                                                               monkeypatch):
    """A container has no systemd. That is the normal case for this platform,
    so it is the case that has to produce real log lines."""
    from backend import app as m
    monkeypatch.setattr(m, "_journal_tail", lambda unit, lines: "")
    logging.getLogger("sysible.test").error("a thing went wrong in the controller")

    body = controller.get("/controller-log", headers=superuser_headers).json()
    assert body["source"] == "controller"
    assert "a thing went wrong in the controller" in body["log"], \
        f"the controller's own log line is missing: {body['log'][-400:]!r}"


def test_a_systemd_host_still_gets_the_journal(controller, superuser_headers,
                                               monkeypatch):
    """The ISO and bare-metal installs DO run under systemd, and this change
    must not take their journal away from them."""
    from backend import app as m
    monkeypatch.setattr(m, "_journal_tail",
                        lambda unit, lines: f"journal line for {unit}\n")
    body = controller.get("/controller-log", headers=superuser_headers).json()
    assert body["source"] == "journal"
    assert "journal line for sysible-backend" in body["log"]


def test_the_ring_redacts_what_the_access_log_redacts(controller, superuser_headers,
                                                      monkeypatch):
    """A ring quietly keeping the secrets the log is careful not to print
    would be worse than no ring at all."""
    from backend import app as m
    monkeypatch.setattr(m, "_journal_tail", lambda unit, lines: "")
    logging.getLogger("uvicorn.access").warning(
        "GET /remote/x?agent_secret=hunter2supersecret HTTP/1.1")
    body = controller.get("/controller-log", headers=superuser_headers).json()["log"]
    assert "hunter2supersecret" not in body, "the ring stored an agent secret"
    assert "[redacted]" in body, f"nothing was redacted at all: {body[-300:]!r}"


def test_the_ring_is_bounded(controller):
    """It lives in the process for as long as the process does. Unbounded, a
    busy controller would log itself out of memory."""
    from backend import app as m
    assert m._log_ring.maxlen, "the ring has no bound"
    for i in range(m._log_ring.maxlen + 50):
        m._log_ring.append(f"line {i}")
    assert len(m._log_ring) == m._log_ring.maxlen


def test_only_a_superuser_can_read_it(controller, auditor_headers):
    """It is the Controller's own log: request paths, hostnames, failures."""
    r = controller.get("/controller-log", headers=auditor_headers)
    assert r.status_code in (401, 403), \
        f"an auditor read the controller's log: {r.status_code}"
