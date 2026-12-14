"""Pressing Rescan returns at once and the sweep runs behind it.

Reported as "these metadata scans are taking way too long". Part of that was
real work (the probe asked the package manager twice; fixed separately) and
part was simply WAITING: the request ran the sweep inline, so the button sat
spinning for up to the per-host timeout -- 90 seconds, or 180 with a metadata
refresh -- before anything appeared.

Page load has been served stale-while-revalidate since "when I open controller
it's still scanning the hosts". Rescan skipped that path entirely, which is the
one case where somebody is definitely watching.

Now a rescan starts the sweep, hands back what is already known marked
`stale` and `scanning`, and the console polls until the numbers settle. The
counts are not fresher for having been waited on.

THE ONE CASE THAT STILL BLOCKS: the first scan of a new installation, where
there is no cache at all. An empty table with no explanation is worse than a
wait.

Run: pytest tests/test_a_rescan_does_not_hold_the_console.py
"""
import threading
import time

import pytest

import webgui.server as srv
from conftest import drain_updates_sweeps


@pytest.fixture()
def quiet(monkeypatch):
    """No real fleet, and a sweep whose duration we control."""
    srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
    monkeypatch.setattr(srv, "_with_live_facts", lambda h: h)
    monkeypatch.setattr(srv, "_fleet_ids_or_none", lambda: None)
    srv._UPDATES_CACHE["hosts"] = None
    srv._UPDATES_CACHE["ts"] = 0
    srv._UPDATES_REFRESHING["on"] = False
    assert not [t for t in threading.enumerate()
                if t.name == "sysible-updates-refresh" and t.is_alive()], \
        "a sweep was already running before this test started"
    yield
    drain_updates_sweeps()
    srv.app.dependency_overrides.pop(srv.require_login, None)
    srv._UPDATES_CACHE["hosts"] = None
    srv._UPDATES_CACHE["ts"] = 0
    srv._UPDATES_REFRESHING["on"] = False


@pytest.fixture()
def client():
    from starlette.testclient import TestClient
    return TestClient(srv.app)


def _seed(hosts, age=0):
    srv._UPDATES_CACHE["hosts"] = hosts
    srv._UPDATES_CACHE["ts"] = time.time() - age


def _slow_sweep(monkeypatch, seconds, calls):
    def sweep(live=False):
        calls.append({"live": live})
        time.sleep(seconds)
        hosts = [{"id": "h1", "host": "lab-1", "total": 7}]
        srv._UPDATES_CACHE["hosts"] = hosts
        srv._UPDATES_CACHE["ts"] = time.time()
        return hosts, srv._UPDATES_CACHE["ts"]
    monkeypatch.setattr(srv, "_updates_sweep", sweep)


def test_a_rescan_returns_before_the_sweep_finishes(quiet, client, monkeypatch):
    """THE POINT. The reply must not wait on the scan."""
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=9999)
    _slow_sweep(monkeypatch, 3.0, calls)
    t0 = time.time()
    r = client.get("/api/fleet-updates?refresh=1")
    took = time.time() - t0
    assert r.status_code == 200, r.text
    assert took < 1.5, f"the rescan blocked for {took:.1f}s"
    body = r.json()
    assert body["scanning"] is True
    assert body["stale"] is True
    assert body["hosts"][0]["total"] == 0, "it should hand back the AGED numbers"


def test_it_says_a_scan_is_running_so_the_console_can_poll(quiet, client, monkeypatch):
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=9999)
    _slow_sweep(monkeypatch, 2.0, calls)
    assert client.get("/api/fleet-updates?refresh=1").json()["scanning"] is True
    # A plain poll while it runs still says so, which is what stops the spinner
    # at the right moment rather than one request too early.
    assert client.get("/api/fleet-updates").json()["scanning"] is True


def test_the_numbers_land_when_the_sweep_finishes(quiet, client, monkeypatch):
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=9999)
    _slow_sweep(monkeypatch, 0.4, calls)
    client.get("/api/fleet-updates?refresh=1")
    deadline = time.time() + 10
    while time.time() < deadline:
        body = client.get("/api/fleet-updates").json()
        if not body["scanning"]:
            assert body["hosts"][0]["total"] == 7, body
            return
        time.sleep(0.1)
    pytest.fail("the sweep never reported finished")


def test_a_live_rescan_refreshes_metadata_in_the_background(quiet, client, monkeypatch):
    """`live` has to survive the trip, or "Refresh metadata & rescan" would
    quietly run the cheap scan instead."""
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=9999)
    _slow_sweep(monkeypatch, 0.3, calls)
    client.get("/api/fleet-updates?live=1")
    deadline = time.time() + 10
    while time.time() < deadline and not calls:
        time.sleep(0.05)
    assert calls and calls[0]["live"] is True, calls


def test_a_rescan_of_a_cache_that_is_still_fresh_also_settles(quiet, client, monkeypatch):
    """The case `_updates_scan_running` exists for.

    The cache is minutes old, not hours, so every poll after the rescan is
    answered straight from it by the fresh path -- which never runs a sweep and
    so cannot know on its own that one is in flight. If that answer said no
    scan was running, the console would stop polling on its first tick and
    never show the numbers it had just asked for.
    """
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=60)
    _slow_sweep(monkeypatch, 0.6, calls)
    assert client.get("/api/fleet-updates?refresh=1").json()["scanning"] is True

    first = client.get("/api/fleet-updates").json()
    assert first["stale"] is False, \
        "a cache this young must take the fresh path -- otherwise this test " \
        "is quietly covering the stale path a second time"
    assert first["scanning"] is True, "the console would stop polling here"

    deadline = time.time() + 10
    while time.time() < deadline:
        body = client.get("/api/fleet-updates").json()
        if not body["scanning"]:
            assert body["hosts"][0]["total"] == 7, body
            return
        time.sleep(0.1)
    pytest.fail("the sweep never reported finished")


def test_the_very_first_scan_still_blocks(quiet, client, monkeypatch):
    """No cache at all: an empty table with no explanation is worse than a
    wait, so this one case keeps the old behaviour."""
    calls = []
    _slow_sweep(monkeypatch, 0.3, calls)
    r = client.get("/api/fleet-updates?refresh=1")
    assert r.status_code == 200
    body = r.json()
    assert body["cached"] is False and body["scanning"] is False
    assert body["hosts"][0]["total"] == 7, "it returned before scanning anything"


def test_two_rescans_do_not_start_two_sweeps(quiet, client, monkeypatch):
    """The claim gate already existed; a non-blocking rescan is what makes it
    reachable from the UI by double-clicking."""
    calls = []
    _seed([{"id": "h1", "host": "lab-1", "total": 0}], age=9999)
    _slow_sweep(monkeypatch, 1.5, calls)
    client.get("/api/fleet-updates?refresh=1")
    client.get("/api/fleet-updates?refresh=1")
    client.get("/api/fleet-updates?refresh=1")
    time.sleep(2.2)
    assert len(calls) == 1, f"{len(calls)} sweeps were started"


def test_the_console_polls_instead_of_holding_one_request():
    """The other half of it. A server that returns early is no use if the page
    still waits on a single call."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "webgui" / "frontend"
           / "src" / "views" / "Updates.jsx").read_text(encoding="utf-8")
    assert "d.scanning" in src, "the console ignores the scanning flag"
    assert "setTimeout" in src[src.index("d.scanning"):src.index("d.scanning") + 400], \
        "nothing schedules the next poll"
    assert "stopScanPoll" in src, "a poll with no cancel outlives the view"
    # `load` runs on mount, on Rescan, and after a reboot or an install
    # finishes. A second call must cancel the first chain: `settle` overwrites
    # the only ref that can stop it, so the orphan would poll forever.
    body = src[src.index("const load = useCallback"):]
    assert "stopScanPoll();" in body[:body.index("setErr(\"\");")], \
        "a second load leaves the previous poll chain running"
