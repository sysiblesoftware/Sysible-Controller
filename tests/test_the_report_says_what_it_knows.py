"""A daily / monthly / yearly report over hosts, patching and scheduled events.

Asked for as: "there should be some kind of exportable daily monthly and yearly
report on all hosts, patching, scheduled events etc".

The hard part is not the arithmetic, it is honesty about what the controller
actually retains. Two different kinds of record go into this report:

  * period-scoped and durable — the activity log, which since the scheduled-run
    fix holds the unattended 02:00 runs too;
  * a current snapshot — the host inventory and the last patch sweep, of which
    there are no daily snapshots at all.

A "yearly patching report" that put today's pending-update counts under last
year's heading would be read as history and acted on as history, so the two are
kept apart and the report says which is which.

These tests drive the real builder over data handed to it, so the shape of a
report is pinned without needing a fleet or a clock.
"""
import csv
import io

import pytest

from webgui import reports


# ---- period boundaries -----------------------------------------------------

def test_a_day_is_that_day_in_the_operators_zone():
    start, end, label = reports.period_bounds("day", "2026-03-15", "UTC")
    assert end - start == 86400
    assert label == "Sunday 15 March 2026"


def test_a_day_in_another_zone_is_a_different_day():
    """The container runs UTC. A report opened at 20:00 in New York must be the
    operator's day, not the container's."""
    utc, _, _ = reports.period_bounds("day", "2026-03-15", "UTC")
    ny, _, _ = reports.period_bounds("day", "2026-03-15", "America/New_York")
    assert ny - utc == 4 * 3600, "midnight in New York is not midnight in UTC"


def test_a_spring_forward_day_is_twenty_three_hours():
    """A day is not always 86400 seconds. Computing the bounds in the zone and
    converting is what makes the DST day shorter instead of shifting the
    boundary into the small hours."""
    start, end, _ = reports.period_bounds("day", "2026-03-08", "America/New_York")
    assert end - start == 23 * 3600


def test_a_month_runs_to_the_first_of_the_next():
    start, end, label = reports.period_bounds("month", "2026-02", "UTC")
    assert label == "February 2026"
    assert end - start == 28 * 86400


def test_december_rolls_into_january():
    """m % 12 + 1 arithmetic is exactly where an off-by-one lives."""
    start, end, label = reports.period_bounds("month", "2026-12", "UTC")
    assert label == "December 2026"
    assert end - start == 31 * 86400
    import datetime as dt
    assert dt.datetime.fromtimestamp(end, dt.timezone.utc).year == 2027


def test_a_leap_year_is_a_day_longer():
    _, _, label = reports.period_bounds("year", "2024", "UTC")
    s24, e24, _ = reports.period_bounds("year", "2024", "UTC")
    s25, e25, _ = reports.period_bounds("year", "2025", "UTC")
    assert (e24 - s24) - (e25 - s25) == 86400, label


def test_consecutive_periods_neither_overlap_nor_leave_a_gap():
    """Half-open bounds: a row at exactly the boundary belongs to one period."""
    _, mar_end, _ = reports.period_bounds("month", "2026-03", "UTC")
    apr_start, _, _ = reports.period_bounds("month", "2026-04", "UTC")
    assert mar_end == apr_start


def test_a_longer_date_drives_a_shorter_period():
    """One date picker for all three: a month report given 2026-03-15 is March."""
    a = reports.period_bounds("month", "2026-03-15", "UTC")
    b = reports.period_bounds("month", "2026-03", "UTC")
    assert a[:2] == b[:2]


def test_an_unreadable_date_is_refused_not_guessed():
    for bad in ("not-a-date", "2026-13", "2026-02-30"):
        with pytest.raises(ValueError):
            reports.period_bounds("day", bad, "UTC")


def test_an_unknown_period_is_refused():
    with pytest.raises(ValueError):
        reports.period_bounds("fortnight", "2026-03-15", "UTC")


def test_a_missing_timezone_database_still_produces_a_report():
    """A slim container with no tz data must report in UTC, not 500."""
    start, end, _ = reports.period_bounds("day", "2026-03-15", "Mars/Olympus_Mons")
    assert end - start == 86400


# ---- what counts as patching ----------------------------------------------

@pytest.mark.parametrize("cmd", [
    "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y",
    "dnf upgrade -y",
    "pacman -Syu --noconfirm",
    "zypper --non-interactive update",
    "unattended-upgrade -d",
])
def test_the_real_update_commands_are_recognised(cmd):
    """Keyed on what the controller's own action builders actually emit, not on
    a guess at what a package upgrade looks like."""
    assert reports.is_patching({"command": cmd, "description": ""})


def test_a_schedules_label_is_recognised_without_the_command():
    assert reports.is_patching({"command": "", "description":
                                "[scheduled by admin] Install all updates"})


def test_reading_a_log_is_not_patching():
    assert not reports.is_patching({"command": "journalctl -n 200",
                                    "description": "read the system journal"})


def test_a_reboot_is_told_from_a_mention_of_one():
    assert reports.is_reboot({"command": "systemctl reboot", "description": ""})
    assert reports.is_reboot({"command": "", "description": "Reboot"})
    assert not reports.is_reboot(
        {"command": "cat /var/run/reboot-required", "description":
         "checked whether a reboot is pending"})


# ---- the report itself -----------------------------------------------------

HOSTS = [
    {"label": "web-01", "environment": "prod", "kind": "agent", "address": "10.0.0.11",
     "online": True, "last_seen": 1700000000, "os": "Ubuntu 24.04"},
    {"label": "db-01", "environment": "prod", "kind": "merged", "address": "10.0.0.12",
     "online": False, "last_seen": 1699000000},
    {"label": "lab-01", "environment": "", "kind": "ssh", "address": "10.0.0.13",
     "online": None},
]
# The patch sweep's own column names, which differ from the inventory's.
UPDATES = [
    {"id": "h-web", "host": "web-01", "total": 12, "security": 3, "reboot": True},
    {"id": "h-db", "host": "db-01", "total": None, "security": None, "reboot": None,
     "error": "offline"},
]
SCHEDULES = [
    {"id": "j1", "name": "Nightly patching", "action": "all_updates", "cadence": "daily",
     "at": "02:00", "enabled": True, "targets": ["web-01", "db-01"],
     "created_by": "alice", "last_run": 1700000000, "last_status": "partial",
     "last_detail": "1/2 host(s) succeeded"},
    {"id": "j2", "name": "Weekly trim", "action": "fstrim", "cadence": "weekly",
     "at": "03:00", "enabled": False, "targets": [], "created_by": "alice"},
]
ACTIVITY = [
    {"id": 1, "timestamp": 100, "username": "alice", "host": "web-01", "source": "user",
     "description": "Restarted nginx", "command": "systemctl restart nginx"},
    {"id": 2, "timestamp": 200, "username": "schedule", "host": "web-01",
     "source": "schedule", "description": "[scheduled by alice] Install all updates",
     "command": "apt-get update && apt-get upgrade -y"},
    {"id": 3, "timestamp": 201, "username": "schedule", "host": "db-01",
     "source": "schedule", "description": "[scheduled by alice] Install all updates",
     "command": "apt-get update && apt-get upgrade -y"},
    {"id": 4, "timestamp": 202, "username": "schedule", "host": "",
     "source": "schedule",
     "description": "Scheduled: Nightly patching · partial · 1/2 host(s) succeeded",
     "command": ""},
    {"id": 5, "timestamp": 300, "username": "api-key", "host": "web-01",
     "source": "automation", "description": "collected host posture",
     "command": "POSTURE|x"},
    {"id": 6, "timestamp": 400, "username": "schedule", "host": "",
     "source": "schedule",
     "description": "Scheduled: Deleted job · error · controller unreachable",
     "command": ""},
    {"id": 7, "timestamp": 500, "username": "alice", "host": "web-01", "source": "user",
     "description": "Reboot", "command": "systemctl reboot"},
]


@pytest.fixture(scope="module")
def rep():
    start, end, label = reports.period_bounds("month", "2026-03", "UTC")
    return reports.build("month", start, end, label, hosts=HOSTS, updates=UPDATES,
                         schedules=SCHEDULES, activity=ACTIVITY, tz="UTC",
                         now=1700000500, updates_ts=1700000400, updates_cached=True,
                         generated_by="alice", controller_version="3.0.1")


def test_the_report_says_which_numbers_are_period_scoped(rep):
    """The one thing that governs how every number in it may be read."""
    note = rep["meta"]["scope_note"].lower()
    assert "current" in note and "period" in note
    assert "no daily snapshot" in note


def test_the_fleet_section_is_labelled_as_now(rep):
    assert rep["hosts"]["as_of"], "the inventory has no as-of stamp"
    assert rep["hosts"]["total"] == 3
    assert (rep["hosts"]["online"], rep["hosts"]["offline"], rep["hosts"]["unknown"]) == (1, 1, 1)


def test_an_unprobed_host_is_not_counted_as_offline(rep):
    """An SSH-only host cannot be judged without an active probe. Counting it as
    offline would report a healthy fleet as a third down."""
    assert rep["hosts"]["unknown"] == 1


def test_every_host_appears_with_its_environment(rep):
    rows = {r["host"]: r for r in rep["hosts"]["rows"]}
    assert set(rows) == {"web-01", "db-01", "lab-01"}
    assert rows["lab-01"]["environment"] == "Unassigned"


def test_the_patch_sweeps_own_column_names_are_read(rep):
    """The sweep says host/total/security/reboot; the inventory says label. A key
    miss here reports 0 pending updates for every host, which is indistinguishable
    from a fully patched fleet."""
    assert rep["patching"]["pending_updates"] == 12
    assert rep["patching"]["pending_security_updates"] == 3
    assert rep["patching"]["hosts_awaiting_reboot"] == 1
    rows = {r["host"]: r for r in rep["patching"]["pending_rows"]}
    assert rows["web-01"]["updates"] == 12
    assert rows["db-01"]["error"] == "offline"


def test_a_host_that_could_not_be_scanned_is_not_counted_as_zero(rep):
    rows = {r["host"]: r for r in rep["patching"]["pending_rows"]}
    assert rows["db-01"]["updates"] is None, "an unscanned host must not read as patched"


def test_the_pending_counts_carry_the_age_of_the_sweep(rep):
    assert rep["patching"]["pending_as_of"], "no sweep age — the counts read as live"
    assert rep["patching"]["pending_from_cache"] is True


def test_patching_actions_in_the_period_are_counted_separately(rep):
    p = rep["patching"]
    assert p["actions_in_period"] == 2
    assert p["hosts_patched_in_period"] == ["db-01", "web-01"]
    assert p["reboots_in_period"] == 1


def test_a_schedules_runs_in_the_period_are_counted(rep):
    rows = {r["schedule"]: r for r in rep["schedules"]["rows"]}
    assert rows["Nightly patching"]["runs_in_period"] == 1
    assert rows["Nightly patching"]["partial"] == 1
    assert rows["Weekly trim"]["runs_in_period"] == 0


def test_a_run_whose_schedule_was_deleted_still_appears(rep):
    """Deleting a schedule does not un-run it, and that is exactly the case an
    operator asks a report about."""
    orphans = rep["schedules"]["orphan_runs"]
    assert len(orphans) == 1
    assert "Deleted job" in orphans[0]["summary"]


def test_scheduled_work_is_listed_host_by_host_as_well(rep):
    hosts = {r["host"] for r in rep["schedules"]["dispatch_rows"]}
    assert hosts == {"web-01", "db-01"}


def test_the_activity_section_counts_by_source_and_by_actor(rep):
    a = rep["activity"]
    assert a["total"] == len(ACTIVITY)
    assert a["by_source"]["schedule"] == 4
    assert a["by_source"]["user"] == 2
    assert a["operator_actions"] == 2
    assert a["by_actor"]["schedule"] == 4


def test_an_empty_period_is_a_report_not_a_crash():
    start, end, label = reports.period_bounds("year", "2019", "UTC")
    r = reports.build("year", start, end, label)
    assert r["activity"]["total"] == 0
    assert r["hosts"]["total"] == 0
    assert r["patching"]["pending_as_of"] == ""
    assert r["schedules"]["runs_in_period"] == 0


# ---- export ----------------------------------------------------------------

def test_the_csv_holds_every_section(rep):
    body = reports.to_csv(rep)
    for banner in ("# Fleet summary (current)", "# Hosts (current)", "# Patching",
                   "# Pending updates per host (current)",
                   "# Patching actions in the period", "# Scheduled events",
                   "# Schedules", "# Activity", "# Activity in the period"):
        assert banner in body, f"the CSV has no {banner} section"


def test_the_csv_is_parseable_and_carries_the_rows(rep):
    rows = list(csv.reader(io.StringIO(reports.to_csv(rep))))
    flat = ["|".join(r) for r in rows]
    assert any("web-01" in f and "12" in f for f in flat), "the pending counts are not in the CSV"
    assert any("Nightly patching" in f for f in flat)
    assert any("Restarted nginx" in f for f in flat)


def test_the_csv_says_when_a_section_is_empty():
    start, end, label = reports.period_bounds("day", "2019-01-01", "UTC")
    body = reports.to_csv(reports.build("day", start, end, label))
    assert "(nothing recorded)" in body


def test_the_csv_carries_the_scope_note(rep):
    """It is the sentence that stops the current-state columns being read as
    history, and a CSV is exactly where that context gets lost."""
    assert "no daily snapshot" in reports.to_csv(rep)


def test_the_download_name_says_what_the_file_is(rep):
    assert reports.filename(rep, "csv") == "sysible-month-report-2026-03.csv"
    s, e, l = reports.period_bounds("day", "2026-03-15", "UTC")
    assert reports.filename(reports.build("day", s, e, l), "csv") \
        == "sysible-day-report-2026-03-15.csv"
    s, e, l = reports.period_bounds("year", "2026", "UTC")
    assert reports.filename(reports.build("year", s, e, l), "json") \
        == "sysible-year-report-2026.json"


def test_the_controllers_own_reboot_command_counts(reboot_cmd=None):
    """Keyed on what cmd_reboot_host actually emits, not on the word 'reboot'."""
    from client import _api_dispatch
    assert reports.is_reboot({"command": _api_dispatch.cmd_reboot_host(),
                              "description": "Reboot"})


def test_a_posture_sweep_is_not_three_hundred_reboots():
    """The sweep runs `cat /var/run/reboot-required` on every host on every
    dashboard load. Matching the word counted each of those as a reboot."""
    assert not reports.is_reboot({"command": "cat /var/run/reboot-required 2>/dev/null",
                                 "description": "collected host posture"})
    assert not reports.is_reboot({"command": "POSTURE|reboot_required=1",
                                  "description": "collected host posture"})
