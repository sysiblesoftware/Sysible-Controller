"""What the Fleet Performance / Network Topology removal took, and kept.

The removal took two console views and only their exclusive plumbing. Since
then, part of that has come back and the rest has not, so this file guards the
line between them — it used to assert that ALL of it was gone, which now fails
on the part that returned.

STILL GONE, and this file is what says so:
  * the FLEET-WIDE Performance view and its /api/fleet-metrics console route.
    The charts came back per host only: an operator asks "what has THIS host been
    doing", and the dashboard's health tiles and donut already answer the
    fleet-wide version of that question.
  * the per-host SNAPSHOT drill-down — /api/host-snapshot/{id},
    /metrics/snapshot/{id}, the `host_snapshot` table and the heartbeat's
    perf-only `snapshot` field. That was top processes, per-core CPU and
    per-mount detail as one blob, and nothing has asked for it back.
  * Network Topology, which MOVED rather than returned: it is the Visualizer's
    Fleet Topology view now, not the Controller's.

CAME BACK, and is covered by test_a_host_shows_what_it_has_been_doing.py:
  * `metric_samples`, written from the heartbeat, read by
    /metrics/timeseries/{host_id} and /api/host-metrics/{host_id}.

Agents that predate the removal are still out there and still attach `snapshot`;
the controller must keep ignoring it rather than rejecting the heartbeat.
"""
import sqlite3
import time

import backend.db as db

from conftest import key_headers


def _login_override(srv):
    srv.app.dependency_overrides[srv.require_login] = lambda: "tester"


def _table_names():
    conn = sqlite3.connect(str(db.DB_PATH))
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


class TestRemovedRoutes:
    def test_bff_fleet_metrics_is_gone(self, bff):
        """The FLEET-wide series. Restoring the charts restored a per-host route
        and deliberately not this one."""
        import webgui.server as srv
        _login_override(srv)
        try:
            assert bff.get("/api/fleet-metrics").status_code == 404
            assert bff.get("/api/fleet-metrics", params={"window": 3600}).status_code == 404
        finally:
            srv.app.dependency_overrides.clear()

    def test_bff_host_snapshot_is_gone(self, bff):
        import webgui.server as srv
        _login_override(srv)
        try:
            assert bff.get("/api/host-snapshot/x").status_code == 404
        finally:
            srv.app.dependency_overrides.clear()

    def test_controller_snapshot_is_gone(self, controller):
        assert controller.get("/metrics/snapshot/x", headers=key_headers()).status_code == 404

    def test_the_fleet_wide_timeseries_route_is_still_gone(self, controller):
        """/metrics/timeseries with no host id is the removed fleet-wide
        endpoint. The restored one takes a host, so the bare path must still 404
        — if it ever answers again, something has brought the fleet-wide sweep
        back without anyone deciding to."""
        assert controller.get("/metrics/timeseries",
                              headers=key_headers()).status_code == 404
        assert controller.get("/metrics/timeseries", headers=key_headers(),
                              params={"window": 3600}).status_code == 404


class TestSurvivingHealthPath:
    def test_bff_fleet_health_still_served(self, bff, monkeypatch):
        """The dashboard's /api/fleet-health route is untouched (it shares nothing
        with the removed routes but a URL prefix). Stub the sweep so the test needs
        no live controller behind the BFF."""
        import webgui.server as srv
        _login_override(srv)
        canned = {"hosts": [], "cached": False, "ts": time.time()}
        monkeypatch.setattr(srv, "_fleet_health_sweep", lambda force_live=False: canned)
        try:
            r = bff.get("/api/fleet-health", params={"refresh": 1})
            assert r.status_code == 200, r.text
            assert "hosts" in r.json()
        finally:
            srv.app.dependency_overrides.clear()

    def test_heartbeat_metrics_still_land_in_fleet_health(self, controller, agent):
        """A heartbeat carrying `metrics` (with health signals) must still be
        persisted to host_health and served by GET /metrics/fleet-health.

        host_health is still the LATEST-reading row it always was: the restored
        charts read a table of their own, and the perf-only scalars must not have
        leaked into this one, where the dashboard would start grading on them."""
        host_id, secret = agent()
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret,
            "metrics": {"disk": 42, "mem": 55, "load1": 0.5, "cores": 4,
                        "failed": 1, "oom": 0, "uptime": 1000, "sysd": "degraded",
                        "mount": "/", "units": ["foo.service"],
                        "cpu": 12.5, "swap": 3, "net_rx": 1.0, "procs": 99},
        })
        assert r.status_code == 200, r.text
        r = controller.get("/metrics/fleet-health", headers=key_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) >= {"hosts", "now"}
        reading = body["hosts"][host_id]
        assert reading["disk"] == 42 and reading["failed"] == 1
        assert reading["sysd"] == "degraded" and reading["units"] == ["foo.service"]
        assert "cpu" not in reading and "procs" not in reading
        assert db.get_all_host_health()[host_id]["disk"] == 42

    def test_heartbeat_with_stray_snapshot_field_still_accepted(self, controller, agent):
        """Agents that predate the removal keep POSTing `snapshot`, and always
        will — the agent was deliberately left untouched by the removal, and by
        the restoration, so that no host is flagged outdated. The controller must
        ignore it (no 422), and the readings alongside it must still be stored."""
        host_id, secret = agent()
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret,
            "metrics": {"disk": 10, "mem": 20, "load1": 0.1, "cores": 2, "sysd": "running"},
            "snapshot": {"cpu": {"cores": [1, 2]}, "procs": [{"pid": 1}]},
        })
        assert r.status_code == 200, r.text
        assert db.get_all_host_health()[host_id]["disk"] == 10


class TestDatabase:
    def test_fresh_db_has_no_snapshot_table_and_host_delete_works(self):
        names = _table_names()
        assert "host_snapshot" not in names
        assert "host_health" in names
        # The series table is back; the drill-down blob is not.
        assert "metric_samples" in names
        db.create_or_update_agent("h-del", "web1", "linux", "6.1", "online",
                                  time.time(), "s", "10.0.0.1")
        assert db.agent_exists("h-del")
        db.delete_agent("h-del")            # must not raise 'no such table'
        assert not db.agent_exists("h-del")

    def test_init_db_drops_the_legacy_snapshot_table(self):
        """Upgraded databases carried a frozen host_snapshot table; init_db drops
        it (idempotently) so nothing is left orphaned."""
        conn = sqlite3.connect(str(db.DB_PATH))
        conn.execute("CREATE TABLE IF NOT EXISTS host_snapshot "
                     "(host_id TEXT PRIMARY KEY, ts REAL, data TEXT)")
        conn.commit()
        conn.close()
        assert "host_snapshot" in _table_names()
        db.init_db()
        db.init_db()                        # idempotent
        names = _table_names()
        assert "host_snapshot" not in names
        assert "agents" in names and "host_health" in names
