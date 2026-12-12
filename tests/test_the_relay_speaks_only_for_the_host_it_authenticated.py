"""The Controller must tell Flashback which host it AUTHENTICATED, not which host
the agent says it is.

The capture relay routes verify the agent against the host_id in the PATH and then
forwarded the point id from the BODY with no owner attached, so one host could
write to, seal or fail another's restore point (see
flashback/tests/test_a_host_can_only_write_its_own_restore_point.py for what that
buys an attacker).

Binding the point to a host only helps if the host that reaches Flashback is the
authenticated one. Forwarding `body["host_id"]` would re-open the hole exactly, in
a way that still looks like a fix -- so that is what these assert against. Each
drives the real route function with verify_agent stubbed and the Flashback client
replaced by a recorder.

Run: pytest tests/test_the_relay_speaks_only_for_the_host_it_authenticated.py
"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from backend import app as capp  # noqa: E402
from backend import flashback as fb  # noqa: E402

AUTHED = "web-01"          # the host whose secret was presented
CLAIMED = "web-02"         # the host it would rather be


@pytest.fixture()
def sent(monkeypatch):
    """Record what the relay hands the Flashback client."""
    calls = []

    def recorder(name):
        def f(*a, **kw):
            calls.append({"fn": name, "args": a, "kwargs": kw})
            return {}
        return f

    for name in ("rp_manifest", "rp_blobs", "rp_seal", "rp_fail"):
        monkeypatch.setattr(fb, name, recorder(name))
    monkeypatch.setattr(capp, "verify_agent", lambda host_id, secret: None)
    return calls


# The body an attacker controls: a point belonging to someone else, and a
# host_id naming someone else.
def _body(**extra):
    b = {"point_id": 7, "host_id": CLAIMED, "agent_secret": "s"}
    b.update(extra)
    return b


CASES = [
    ("manifest", lambda: capp.agent_rp_manifest(AUTHED, _body(entries=[], drop=[]), "s")),
    ("blobs",    lambda: capp.agent_rp_blobs(AUTHED, _body(blobs=[]), "s")),
    ("seal",     lambda: capp.agent_rp_seal(AUTHED, _body(), "s")),
    ("fail",     lambda: capp.agent_rp_fail(AUTHED, _body(reason="x"), "s")),
]


@pytest.mark.parametrize("name,call", CASES, ids=[c[0] for c in CASES])
def test_the_authenticated_host_is_the_one_forwarded(sent, name, call):
    call()
    assert len(sent) == 1, sent
    got = sent[0]["kwargs"].get("host_id")
    assert got == AUTHED, (
        f"{name} forwarded {got!r}; the agent asked to be {CLAIMED!r} and was "
        f"authenticated as {AUTHED!r}")


@pytest.mark.parametrize("name,call", CASES, ids=[c[0] for c in CASES])
def test_the_host_is_sent_at_all(sent, name, call):
    """Guard the guard: a relay that sends no host at all would make every store
    call fail closed, which is safe but would also make the test above pass by
    comparing None to None if it were written less carefully."""
    call()
    assert "host_id" in sent[0]["kwargs"], f"{name} sent no host_id: {sent[0]}"
    assert sent[0]["kwargs"]["host_id"], f"{name} sent an empty host_id"


def test_the_point_id_still_comes_from_the_body(sent):
    """It has to -- the agent is the only one that knows which point it opened.
    That is exactly why the OWNER has to come from somewhere else."""
    capp.agent_rp_seal(AUTHED, _body(point_id=42), "s")
    assert sent[0]["args"][0] == 42, sent[0]
