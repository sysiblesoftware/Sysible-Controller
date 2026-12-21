"""A host's page can show CPU, memory, load and disk OVER TIME again.

Reported as "I used to be able to see cpu, memory and other charts on each host
in controller. Where do I see that now?" — and the answer was nowhere. The Fleet
Performance removal took the `metric_samples` series with it, leaving
`host_health`: ONE row per host, overwritten on every heartbeat. A single
overwritten row can answer "what is memory now" and can never answer "was it
climbing all night", which is the question.

The readings themselves never stopped arriving. The agent was deliberately left
untouched by the removal and still sends every one of these scalars on its
metrics heartbeat, which is why the charts came back with NO agent change — any
byte changed in agent.py re-hashes AGENT_VERSION and flags every enrolled host
as outdated. test_agent_version.py guards that; this file is what says the
controller can serve the history without asking the agent for anything new.

Two halves, and the second is the one that bites:

  * the series is RECORDED and SERVED — heartbeat -> metric_samples ->
    /metrics/timeseries/{host_id} -> /api/host-metrics/{host_id}.

  * the series is BOUNDED. This table is rolling history, not a record. At the
    agent's 60s interval, seven days of one host is ~10,000 rows and a hundred
    hosts is a million, so compaction deletes past the window and averages the
    rest down into buckets. A chart feature that quietly grows a database
    forever is a worse bug than the missing chart it fixed.

Run: pytest tests/
"""
import sqlite3
import time

import pytest

import backend.app as app_module
import backend.db as db

from conftest import key_headers


METRICS = {"cpu": 12.5, "mem": 55, "swap": 3, "disk": 41, "load1": 0.5,
           "net_rx": 1024.0, "net_tx": 2048.0, "io_r": 1.0, "io_w": 2.0,
           "procs": 180, "cores": 4, "sysd": "running", "failed": 0}


def _rows():
    conn = sqlite3.connect(str(db.DB_PATH))
    try:
        return conn.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0]
    finally:
        conn.close()


def _fill(host_id, start, end, step, **over):
    """Samples every `step` seconds across [start, end]. Returns how many."""
    n = 0
    ts = start
    while ts <= end:
        db.insert_metric_sample(host_id, ts, {**METRICS, **over})
        ts += step
        n += 1
    return n


@pytest.fixture(autouse=True)
def _reset_compaction_gate():
    """The heartbeat only compacts once per interval, remembered in a module
    global. Left set, the first test to trigger it would silently disable it for
    every test after."""
    app_module._metrics_compacted_at = 0.0
    yield
    app_module._metrics_compacted_at = 0.0


# ---------------------------------------------------------------------------
# Recorded
# ---------------------------------------------------------------------------
class TestTheHeartbeatRecordsIt:
    def test_a_heartbeat_appends_a_sample(self, controller, agent):
        host_id, secret = agent()
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret, "metrics": METRICS})
        assert r.status_code == 200, r.text
        series = db.get_metric_series(host_id)
        assert len(series) == 1
        s = series[0]
        assert s["cpu"] == 12.5 and s["mem"] == 55 and s["load1"] == 0.5
        assert s["disk"] == 41 and s["procs"] == 180

    def test_every_heartbeat_adds_to_the_series(self, controller, agent):
        """host_health keeps ONE row and overwrites it; this must not. That
        difference is the entire feature."""
        host_id, secret = agent()
        for cpu in (10, 20, 30):
            controller.post("/agents/heartbeat", json={
                "host_id": host_id, "agent_secret": secret,
                "metrics": {**METRICS, "cpu": cpu}})
            time.sleep(0.01)      # distinct timestamps; (host_id, ts) is the key
        series = db.get_metric_series(host_id)
        assert [s["cpu"] for s in series] == [10, 20, 30], \
            "the series is overwriting itself, like host_health does"
        assert len(db.get_all_host_health()) == 1

    def test_a_heartbeat_with_no_metrics_records_nothing(self, controller, agent):
        host_id, secret = agent()
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret})
        assert r.status_code == 200, r.text
        assert db.get_metric_series(host_id) == []

    def test_an_older_agent_reporting_fewer_metrics_still_records(self, controller, agent):
        """Agents in the field report different subsets. A missing metric is a
        NULL and a gap in one chart, never a refused sample or a zero — a zero
        would draw as "CPU was idle", which is a different claim from "this agent
        does not report CPU"."""
        host_id, secret = agent()
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret,
            "metrics": {"mem": 61, "load1": 1.5, "cores": 2}})
        assert r.status_code == 200, r.text
        s = db.get_metric_series(host_id)[0]
        assert s["mem"] == 61 and s["load1"] == 1.5
        assert s["cpu"] is None and s["disk"] is None and s["procs"] is None

    def test_junk_in_a_metric_is_dropped_not_stored(self):
        """These columns are averaged and plotted. One string in them poisons a
        bucket average; a bool in a CPU column charts as 1%."""
        db.insert_metric_sample("h", 1000.0, {
            "cpu": "not-a-number", "mem": None, "disk": True, "load1": "2.5",
            "swap": [1, 2], "procs": 7})
        s = db.get_metric_series("h", since=0, now=2000.0)[0]
        assert s["cpu"] is None and s["mem"] is None
        assert s["disk"] is None, "a bool was stored as a number"
        assert s["swap"] is None
        assert s["load1"] == 2.5, "a numeric string is still a number"
        assert s["procs"] == 7

    def test_a_removed_host_takes_its_history_with_it(self):
        db.create_or_update_agent("gone", "web9", "linux", "6.1", "online",
                                  time.time(), "s", "10.0.0.9")
        _fill("gone", time.time() - 600, time.time(), 60)
        _fill("stays", time.time() - 600, time.time(), 60)
        assert db.get_metric_series("gone")
        db.delete_agent("gone")
        assert db.get_metric_series("gone") == []
        assert db.get_metric_series("stays"), "it deleted the wrong host's history"

    def test_decommissioning_the_controller_clears_every_series(self):
        _fill("h1", time.time() - 600, time.time(), 60)
        assert _rows() > 0
        db.decommission_wipe()
        assert _rows() == 0, \
            "a controller that manages no hosts is still holding their readings"


# ---------------------------------------------------------------------------
# Bounded
# ---------------------------------------------------------------------------
class TestTheSeriesIsBounded:
    def test_nothing_older_than_the_window_survives(self, monkeypatch):
        monkeypatch.setenv("SYSIBLE_METRICS_WINDOW", "3600")
        now = 1_700_000_000.0
        _fill("h", now - 4 * 3600, now, 300)
        db.compact_metric_samples(now)
        series = db.get_metric_series("h", since=0, now=now)
        assert series, "it deleted everything, not just what was past the window"
        assert now - series[0]["ts"] <= 3600 + 1, \
            "a reading older than the retention window survived compaction"

    def test_a_week_of_one_host_stays_in_the_low_thousands(self, monkeypatch):
        """The size check, in the units that matter. Seven days at the agent's
        60s interval is 10,080 raw rows per host; downsampling has to bring that
        down by most of an order of magnitude or a hundred-host fleet is a
        million-row table built out of readings nobody reads at that zoom."""
        monkeypatch.setenv("SYSIBLE_METRICS_WINDOW", str(7 * 24 * 3600))
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", str(6 * 3600))
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        raw = _fill("h", now - 7 * 24 * 3600, now, 60)
        assert raw > 10000
        db.compact_metric_samples(now)
        assert _rows() < raw / 5, f"downsampling left {_rows()} of {raw} rows"
        assert _rows() > 500, "it collapsed the week into almost nothing"

    def test_the_recent_end_keeps_every_reading(self, monkeypatch):
        """Spikes are hunted at the recent end, and that end must be exactly what
        the agent reported — no averaging, no rounding."""
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", "3600")
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        for i, cpu in enumerate((5, 90, 6, 7)):
            db.insert_metric_sample("h", now - 600 + i * 60, {**METRICS, "cpu": cpu})
        db.compact_metric_samples(now)
        got = [s["cpu"] for s in db.get_metric_series("h", since=0, now=now)]
        assert got == [5, 90, 6, 7], \
            "a reading inside the full-resolution window was averaged away"

    def test_older_readings_are_averaged_into_buckets(self, monkeypatch):
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", "3600")
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        # Fifteen readings of 20% CPU inside ONE 900s bucket, two hours back.
        # Started ON a bucket boundary: 15 readings a minute apart span 14
        # minutes, so starting anywhere else straddles two buckets and this
        # would be testing the arithmetic of the fixture, not the downsampler.
        base = ((now - 2 * 3600) // 900) * 900
        for i in range(15):
            db.insert_metric_sample("h", base + i * 60, {**METRICS, "cpu": 20, "mem": 50})
        db.compact_metric_samples(now)
        series = db.get_metric_series("h", since=0, now=now)
        assert len(series) == 1, f"15 readings became {len(series)}, not one bucket"
        assert series[0]["cpu"] == 20 and series[0]["mem"] == 50
        assert series[0]["ts"] % 900 == 0, "the bucket is not stamped at its start"

    def test_a_bucket_average_is_the_average(self, monkeypatch):
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", "3600")
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        base = (now - 2 * 3600) // 900 * 900 + 10
        for cpu, mem in ((10, 40), (20, 50), (60, 61)):
            db.insert_metric_sample("h", base, {**METRICS, "cpu": cpu, "mem": mem})
            base += 60
        db.compact_metric_samples(now)
        s = db.get_metric_series("h", since=0, now=now)[0]
        assert s["cpu"] == 30.0
        # Percentages are whole numbers, so the average is rounded back to one
        # rather than served as 50.333333333333336.
        assert s["mem"] == 50

    def test_a_metric_nobody_reported_stays_empty_through_a_bucket(self, monkeypatch):
        """Averaging NULLs must not invent a zero: "this agent never reported
        swap" and "swap was 0%" are different facts, and only one of them should
        draw a line along the bottom of a chart."""
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", "3600")
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        base = now - 2 * 3600
        for i in range(5):
            db.insert_metric_sample("h", base + i * 60, {"cpu": 20})
        db.compact_metric_samples(now)
        s = db.get_metric_series("h", since=0, now=now)[0]
        assert s["cpu"] == 20
        assert s["swap"] is None and s["disk"] is None

    def test_compacting_twice_changes_nothing(self, monkeypatch):
        """It runs every few minutes forever. A pass that rewrites rows it has
        already collapsed is tens of thousands of identical writes a minute on a
        real fleet, and one that deletes a row it just created is a table that
        never settles."""
        monkeypatch.setenv("SYSIBLE_METRICS_WINDOW", str(7 * 24 * 3600))
        monkeypatch.setenv("SYSIBLE_METRICS_FINE_WINDOW", str(6 * 3600))
        monkeypatch.setenv("SYSIBLE_METRICS_BUCKET", "900")
        now = 1_700_000_000.0
        _fill("h", now - 7 * 24 * 3600, now, 60)
        db.compact_metric_samples(now)
        settled = db.get_metric_series("h", since=0, now=now)
        assert db.compact_metric_samples(now) == (0, 0), \
            "a second pass still had work to do, so the first did not settle"
        assert db.get_metric_series("h", since=0, now=now) == settled

    def test_the_heartbeat_compacts_at_most_once_per_interval(self, controller, agent,
                                                              monkeypatch):
        """Every metrics heartbeat of every host comes through this path, and the
        compaction is a whole-table pass. Without the gate a hundred-host fleet
        runs it a hundred times a minute to delete the same nothing."""
        host_id, secret = agent()
        calls = []
        monkeypatch.setattr(app_module, "compact_metric_samples",
                            lambda now=None: calls.append(now) or (0, 0))
        for _ in range(5):
            controller.post("/agents/heartbeat", json={
                "host_id": host_id, "agent_secret": secret, "metrics": METRICS})
        assert len(calls) == 1, f"compacted {len(calls)} times across 5 heartbeats"

    def test_a_failing_compaction_never_fails_the_heartbeat(self, controller, agent,
                                                            monkeypatch):
        """A host that cannot heartbeat goes offline in the console. Nothing about
        tidying a chart table is worth that."""
        host_id, secret = agent()

        def boom(now=None):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(app_module, "compact_metric_samples", boom)
        r = controller.post("/agents/heartbeat", json={
            "host_id": host_id, "agent_secret": secret, "metrics": METRICS})
        assert r.status_code == 200, r.text
        assert db.get_metric_series(host_id), "the sample was lost with the compaction"


# ---------------------------------------------------------------------------
# Surviving a restart, and surviving an upgrade
# ---------------------------------------------------------------------------
class TestTheTableSurvivesInitDb:
    def test_restarting_the_controller_does_not_wipe_the_history(self):
        """init_db runs on EVERY start. The removal migration dropped this table
        unconditionally, and bringing it back by pasting a DROP above the CREATE
        would have kept doing that — a week of charts emptied by a restart, with
        nothing to show for it but an empty panel nobody could explain."""
        _fill("h", time.time() - 600, time.time(), 60)
        before = len(db.get_metric_series("h"))
        assert before > 1
        db.init_db()
        db.init_db()
        assert len(db.get_metric_series("h")) == before, \
            "init_db threw away the readings it had already stored"

    def test_a_database_from_before_the_removal_is_rebuilt_not_trusted(self):
        """An upgraded controller can carry the PRE-REMOVAL table under this
        name, in a shape this code no longer knows — it was dropped three months
        ago and its definition went with it. Writing into it on faith is how a
        missing column or absent primary key becomes a failed insert, or every
        sample silently duplicated. It is rebuilt instead, which costs nothing:
        every row in it was rolling history and the oldest is months stale."""
        conn = sqlite3.connect(str(db.DB_PATH))
        conn.execute("DROP TABLE IF EXISTS metric_samples")
        conn.execute("CREATE TABLE metric_samples (host_id TEXT, ts REAL)")
        conn.execute("INSERT INTO metric_samples VALUES ('old-host', 1.0)")
        conn.commit()
        conn.close()

        db.init_db()
        db.init_db()                        # idempotent

        conn = sqlite3.connect(str(db.DB_PATH))
        try:
            info = conn.execute("PRAGMA table_info(metric_samples)").fetchall()
        finally:
            conn.close()
        cols = {r[1] for r in info}
        assert set(db.METRIC_FIELDS) <= cols, \
            f"the legacy table was kept as it was: {sorted(cols)}"
        assert {r[1] for r in info if r[5]} == {"host_id", "ts"}, \
            "the rebuilt table has no (host_id, ts) key, so samples can duplicate"
        # And it is usable, which is the thing the old shape could not promise.
        db.insert_metric_sample("new-host", time.time(), METRICS)
        assert db.get_metric_series("new-host")


# ---------------------------------------------------------------------------
# Served
# ---------------------------------------------------------------------------
class TestTheControllerServesIt:
    def test_the_route_returns_the_series_oldest_first(self, controller, agent):
        host_id, _ = agent()
        now = time.time()
        for i, cpu in enumerate((11, 22, 33)):
            db.insert_metric_sample(host_id, now - 300 + i * 60, {**METRICS, "cpu": cpu})
        r = controller.get(f"/metrics/timeseries/{host_id}", headers=key_headers())
        assert r.status_code == 200, r.text
        body = r.json()
        assert [s["cpu"] for s in body["samples"]] == [11, 22, 33]
        assert body["host_id"] == host_id
        assert {"cpu", "mem", "load1", "disk"} <= set(body["fields"])

    def test_the_route_says_what_resolution_it_is_serving(self, controller, agent):
        """A chart drawn from averaged buckets has flattened its spikes. The
        response has to carry enough for the console to say so, or the flattening
        is silent and the chart is quietly lying about a two-minute saturation."""
        host_id, _ = agent()
        r = controller.get(f"/metrics/timeseries/{host_id}", headers=key_headers())
        body = r.json()
        for k in ("now", "window_s", "retention_s", "fine_s", "bucket_s"):
            assert body.get(k), f"the response does not state {k}"
        assert body["fine_s"] < body["retention_s"]

    def test_a_window_longer_than_retention_is_clamped_not_refused(self, controller, agent):
        """A bookmarked link asking for a month gets the week that exists."""
        host_id, _ = agent()
        r = controller.get(f"/metrics/timeseries/{host_id}", headers=key_headers(),
                           params={"window": 365 * 24 * 3600})
        assert r.status_code == 200, r.text
        assert r.json()["window_s"] == r.json()["retention_s"]

    def test_a_shorter_window_narrows_the_series(self, controller, agent):
        host_id, _ = agent()
        now = time.time()
        db.insert_metric_sample(host_id, now - 7200, METRICS)
        db.insert_metric_sample(host_id, now - 60, METRICS)
        r = controller.get(f"/metrics/timeseries/{host_id}", headers=key_headers(),
                           params={"window": 3600})
        assert len(r.json()["samples"]) == 1

    def test_a_host_with_no_history_is_an_empty_series_not_an_error(self, controller, agent):
        host_id, _ = agent()
        r = controller.get(f"/metrics/timeseries/{host_id}", headers=key_headers())
        assert r.status_code == 200, r.text
        assert r.json()["samples"] == []

    def test_the_route_needs_the_api_key(self, controller, agent):
        host_id, _ = agent()
        assert controller.get(f"/metrics/timeseries/{host_id}").status_code in (401, 403)

    def test_one_host_never_sees_another_host_history(self, controller, agent):
        a_id, _ = agent("host-a", "sa")
        b_id, _ = agent("host-b", "sb")
        now = time.time()
        db.insert_metric_sample(a_id, now - 60, {**METRICS, "cpu": 11})
        db.insert_metric_sample(b_id, now - 60, {**METRICS, "cpu": 99})
        body = controller.get(f"/metrics/timeseries/{a_id}", headers=key_headers()).json()
        assert [s["cpu"] for s in body["samples"]] == [11]


def _wire_to_controller(srv, monkeypatch):
    """Let the BFF reach the controller's real route without an HTTPS hop.

    The BFF's upstream is `client.api`, which dials the controller over TLS; in a
    test process there is no controller and no certificate, so every call through
    it is a 502 and these would be testing the error path. Calling the route
    function directly keeps everything else real — the BFF's host resolution, the
    route's clamping, and the actual rows in the actual table."""
    monkeypatch.setattr(srv.api, "get_metrics_timeseries",
                        lambda host_id, window=0:
                            app_module.get_host_timeseries_route(host_id, window))


class TestTheConsoleServesIt:
    def test_the_bff_serves_one_agent_host_series(self, bff, agent, monkeypatch):
        import webgui.server as srv
        host_id, _ = agent()
        now = time.time()
        db.insert_metric_sample(host_id, now - 60, {**METRICS, "cpu": 42})
        srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
        _wire_to_controller(srv, monkeypatch)
        monkeypatch.setattr(srv.dispatch, "list_merged_hosts",
                            lambda **kw: [{"id": host_id, "kind": "agent", "name": "web1"}])
        try:
            r = bff.get(f"/api/host-metrics/{host_id}")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["agent"] is True
            assert [s["cpu"] for s in body["samples"]] == [42]
        finally:
            srv.app.dependency_overrides.clear()

    def test_a_merged_host_is_charted_through_its_agent(self, bff, agent, monkeypatch):
        """The host page is opened with whatever id the host list carries. For a
        machine known both over SSH and by agent that is the MERGED id, which has
        no history of its own — the readings are under the agent's id."""
        import webgui.server as srv
        host_id, _ = agent()
        db.insert_metric_sample(host_id, time.time() - 60, {**METRICS, "cpu": 7})
        srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
        _wire_to_controller(srv, monkeypatch)
        monkeypatch.setattr(srv.dispatch, "list_merged_hosts", lambda **kw: [
            {"id": "merged-1", "kind": "merged", "name": "web1",
             "agent_entry": {"id": host_id}}])
        try:
            body = bff.get("/api/host-metrics/merged-1").json()
            assert body["agent"] is True
            assert [s["cpu"] for s in body["samples"]] == [7]
        finally:
            srv.app.dependency_overrides.clear()

    def test_an_ssh_host_says_it_has_no_agent_rather_than_drawing_nothing(self, bff, monkeypatch):
        """An SSH host runs no agent, so nothing heartbeats readings in. That is a
        different fact from "this host has recorded nothing yet", and the console
        renders a different sentence for each: one is waiting, the other never
        will be."""
        import webgui.server as srv
        srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
        monkeypatch.setattr(srv.dispatch, "list_merged_hosts",
                            lambda **kw: [{"id": "ssh1", "kind": "ssh", "name": "ssh1"}])
        try:
            r = bff.get("/api/host-metrics/ssh1")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["agent"] is False
            assert body["samples"] == []
        finally:
            srv.app.dependency_overrides.clear()

    def test_an_unknown_host_is_a_404(self, bff, monkeypatch):
        import webgui.server as srv
        srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
        monkeypatch.setattr(srv.dispatch, "list_merged_hosts", lambda **kw: [])
        try:
            assert bff.get("/api/host-metrics/nope").status_code == 404
        finally:
            srv.app.dependency_overrides.clear()

    def test_the_bff_route_needs_a_session(self, bff, monkeypatch):
        import webgui.server as srv
        monkeypatch.setattr(srv.dispatch, "list_merged_hosts",
                            lambda **kw: [{"id": "h", "kind": "agent"}])
        assert bff.get("/api/host-metrics/h").status_code in (401, 403)
