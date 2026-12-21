"""The report's two routes: JSON for the console, CSV for the download.

Asked for as: "there should be some kind of EXPORTABLE daily monthly and yearly
report" — so the download is not a nicety, it is the feature. These drive the
BFF with a logged-in session, so what is checked is what a browser would get:
the status, the body, and the Content-Disposition that makes it a file rather
than a page of text.

One behaviour here matters beyond the download. A report is a READ, and it must
never kick a fleet-wide patch sweep: a monthly report that fanned out to every
host would be a very expensive way to look at last month, and on a large fleet
it would take minutes. It reports the last sweep it has, with that sweep's age.
"""
import csv
import io
import os
import tempfile

os.environ.setdefault("SYSIBLE_API_KEY", "test-report-key")
os.environ.setdefault("SYSIBLE_DATA_DIR", tempfile.mkdtemp(prefix="sysible-report-"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import webgui.server as w  # noqa: E402

_ORIGIN = {"origin": "https://testserver", "host": "testserver"}

ROWS = [
    {"id": 1, "timestamp": 1772000000, "username": "alice", "host": "web-01",
     "source": "user", "description": "Restarted nginx", "command": "systemctl restart nginx"},
    {"id": 2, "timestamp": 1772000100, "username": "schedule", "host": "web-01",
     "source": "schedule", "description": "[scheduled by alice] Install all updates",
     "command": "apt-get update && apt-get upgrade -y"},
    {"id": 3, "timestamp": 1772000200, "username": "schedule", "host": "",
     "source": "schedule",
     "description": "Scheduled: Nightly patching · ok · 1/1 host(s) succeeded",
     "command": ""},
]


@pytest.fixture()
def client(monkeypatch):
    c = TestClient(w.app, base_url="https://testserver")
    monkeypatch.setattr(w.api, "admin_login",
                        lambda u, p: {"role": "superuser", "token": "tok",
                                      "must_change_password": False, "sudo_connect": False})
    monkeypatch.setattr(w.api, "whoami", lambda: {"username": "alice", "role": "superuser"})
    r = c.post("/api/login", json={"username": "alice", "password": "pw"}, headers=_ORIGIN)
    assert r.status_code == 200, r.text

    # The fleet, the schedules and the log — stubbed at the controller boundary
    # so these tests are about the ROUTES.
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", lambda **k: [
        {"id": "h-web", "label": "web-01", "kind": "agent", "address": "10.0.0.11",
         "environment": "prod"}])
    monkeypatch.setattr(w.api, "get_config_poll_times", lambda: {"hosts": {}}, raising=False)
    monkeypatch.setattr(w.api, "get_agents", lambda: [
        {"host_id": "h-web", "hostname": "web-01", "last_seen": 1772000000}])
    monkeypatch.setattr(w.schedules, "list_jobs", lambda: [
        {"id": "j1", "name": "Nightly patching", "action": "all_updates",
         "cadence": "daily", "at": "02:00", "enabled": True, "targets": ["web-01"],
         "created_by": "alice"}])
    monkeypatch.setattr(w.api, "get_activity_between",
                        lambda s, e, source=None, limit=0: list(ROWS))
    monkeypatch.setattr(w.api, "get_version", lambda: {"version": "3.0.1"})
    with w._UPDATES_LOCK:
        w._UPDATES_CACHE["hosts"] = [{"id": "h-web", "host": "web-01", "total": 7,
                                      "security": 2, "reboot": False}]
        w._UPDATES_CACHE["ts"] = 1772000300
    return c


def test_the_json_report_answers(client):
    r = client.get("/api/reports?period=day&date=2026-02-25&tz=UTC")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["meta"]["period"] == "day"
    assert body["meta"]["label"].endswith("2026")
    assert body["activity"]["total"] == 3
    assert body["patching"]["pending_updates"] == 7
    assert body["schedules"]["runs_in_period"] == 1


def test_the_report_names_who_asked_for_it(client):
    body = client.get("/api/reports?period=day&date=2026-02-25&tz=UTC").json()
    assert body["meta"]["generated_by"] == "alice"
    assert body["meta"]["controller_version"] == "3.0.1"


def test_a_report_does_not_kick_a_fleet_sweep(client, monkeypatch):
    """A read must stay a read. A monthly report that fanned a patch scan out to
    every host would take minutes and cost the fleet a round of probes."""
    kicked = []
    monkeypatch.setattr(w, "_kick_updates_refresh",
                        lambda **k: kicked.append(k), raising=False)
    monkeypatch.setattr(w, "_probe_updates",
                        lambda *a, **k: kicked.append("probe"), raising=False)
    r = client.get("/api/reports?period=year&date=2026&tz=UTC")
    assert r.status_code == 200, r.text
    assert kicked == [], f"the report started a sweep: {kicked}"
    # ...and it still reports the sweep it has, with its age.
    assert r.json()["patching"]["pending_as_of"], "no sweep age was reported"


def test_a_bad_date_is_a_four_hundred_not_a_five_hundred(client):
    r = client.get("/api/reports?period=day&date=the-fifteenth&tz=UTC")
    assert r.status_code == 400, r.text
    assert "the-fifteenth" in r.text


def test_an_unknown_period_is_refused(client):
    r = client.get("/api/reports?period=fortnight&tz=UTC")
    assert r.status_code == 400, r.text


def test_the_csv_downloads_as_a_file(client):
    r = client.get("/api/reports.csv?period=month&date=2026-02&tz=UTC")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    cd = r.headers.get("content-disposition", "")
    assert "attachment" in cd and "sysible-month-report-2026-02.csv" in cd, cd


def test_the_csv_body_is_the_report(client):
    r = client.get("/api/reports.csv?period=month&date=2026-02&tz=UTC")
    rows = list(csv.reader(io.StringIO(r.text)))
    flat = ["|".join(x) for x in rows]
    assert any("Restarted nginx" in f for f in flat)
    assert any("Nightly patching" in f for f in flat)
    assert any("web-01" in f and "7" in f for f in flat), "pending counts missing"


def test_the_report_needs_a_session():
    """Same gate as every other console read — these are audit records."""
    anon = TestClient(w.app, base_url="https://testserver")
    assert anon.get("/api/reports?period=day").status_code == 401
    assert anon.get("/api/reports.csv?period=day").status_code == 401


def test_a_period_with_no_date_is_the_one_containing_now(client):
    """No date means 'this month', in the operator's zone — not an error and not
    1970."""
    r = client.get("/api/reports?period=month&tz=UTC")
    assert r.status_code == 200, r.text
    import time
    meta = r.json()["meta"]
    assert meta["start_ts"] <= time.time() < meta["end_ts"]


def test_a_controller_blip_still_produces_a_report(client, monkeypatch):
    """The fleet inventory is one of several reads. Losing it must cost that
    section, not the whole report — an operator asking what happened last night
    is usually asking BECAUSE something is wrong."""
    def boom(**k):
        raise RuntimeError("controller unreachable")
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", boom)
    r = client.get("/api/reports?period=day&date=2026-02-25&tz=UTC")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hosts"]["total"] == 0
    assert body["activity"]["total"] == 3, "the sections that COULD be read were dropped too"
