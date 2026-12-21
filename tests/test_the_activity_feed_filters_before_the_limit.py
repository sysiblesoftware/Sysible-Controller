"""The activity feed must narrow in SQL, not in the browser.

Reported as: "The activity and logs section doesn't have all of the logs. Also i
shouldn't have to comb through every action from the automation api. This needs
to be improved. I only see logs from today" — with a screenshot reading
"People 0 · API 0 · Automation 23 · All 23".

Nothing had been deleted and retention was half a million rows. The console
fetched the newest 200 rows of EVERYTHING and then narrowed them in the browser,
so on a fleet of any size the controller's own read-only sweeps filled that
window within hours and the few operator actions in it were all that was left to
show. The chips counted the same 200 rows, so "People 0" meant "none of the
newest 200 was a person", not "no person has ever done anything".

Three things have to hold, and each is checked here rather than assumed:
  * the filter is applied BEFORE the limit, in SQLite;
  * the counts come from the table, not from a page;
  * the feed can be paged BACKWARDS past the newest page.
"""
import backend.db as db
from conftest import key_headers


def _fill(n_automation=250, n_user=5, n_schedule=3):
    """A feed shaped like a real one: sweeps vastly outnumbering people."""
    for i in range(n_automation):
        db.log_activity("api-key", f"host{i % 7}", "Collected host posture",
                        "cat /proc/loadavg", source="automation")
    for i in range(n_user):
        db.log_activity("alice", f"host{i}", f"Restarted nginx #{i}",
                        "systemctl restart nginx", source="user")
    for i in range(n_schedule):
        db.log_activity("schedule", f"host{i}", f"Scheduled: patching #{i}",
                        "apt-get upgrade -y", source="schedule")


# ---- the filter happens in SQL, before the limit ---------------------------

def test_asking_for_people_returns_people_not_what_survives_the_newest_page():
    """The regression itself. 250 sweeps were written BEFORE the 5 operator
    actions here, so even a newest-first page of 200 would hold the people —
    which is why the test also writes sweeps AFTER them, exactly as a live
    controller does on every dashboard load."""
    _fill()
    for i in range(300):
        db.log_activity("api-key", f"host{i % 7}", "Collected host posture",
                        "cat /proc/loadavg", source="automation")

    unfiltered = db.get_activity_log(limit=200)
    people_in_page = [r for r in unfiltered if r["source"] == "user"]
    assert people_in_page == [], \
        "the fixture no longer reproduces the bug — the newest 200 rows hold people"

    rows = db.get_activity_log(limit=200, source="user")
    assert len(rows) == 5, "the filter did not reach SQLite"
    assert {r["source"] for r in rows} == {"user"}


def test_each_class_is_selectable():
    _fill()
    assert len(db.get_activity_log(limit=1000, source="user")) == 5
    assert len(db.get_activity_log(limit=1000, source="schedule")) == 3
    assert len(db.get_activity_log(limit=1000, source="automation")) == 250
    assert len(db.get_activity_log(limit=1000)) == 258


def test_several_classes_at_once():
    """A report asks for "everything a person or a schedule did"."""
    _fill()
    rows = db.get_activity_log(limit=1000, source="user,schedule")
    assert len(rows) == 8
    assert {r["source"] for r in rows} == {"user", "schedule"}


def test_an_unknown_class_matches_nothing_rather_than_everything():
    """At the DATA layer a filter that cannot be honoured must not widen: a
    caller that reached here with a name nobody recognises gets no rows, not all
    of them. (The ROUTE refuses such a name outright — see
    test_an_unknown_class_is_refused_at_the_route — so this is the in-depth
    backstop for any other caller of get_activity_log.)"""
    _fill()
    assert db.get_activity_log(limit=1000, source="wizard") == []
    assert db.get_activity_log(limit=1000, source="user,wizard") == []
    assert db.activity_between(0, 2 ** 31, source="wizard") == []


def test_an_unknown_class_is_refused_at_the_route(controller, superuser_headers):
    """"There are 258 rows of this" for a class that does not exist, and "there
    are none" for one that does, are both specific wrong answers. The route says
    which names exist instead."""
    _fill()
    r = controller.get("/activity-log?source=wizard", headers=superuser_headers)
    assert r.status_code == 400, r.text
    assert "wizard" in r.text
    assert all(n in r.text for n in ("user", "api", "automation", "schedule"))


def test_the_limit_still_bounds_a_filtered_read():
    _fill(n_automation=10, n_user=50)
    assert len(db.get_activity_log(limit=7, source="user")) == 7


# ---- paging backwards ------------------------------------------------------

def test_before_id_reaches_past_the_newest_page():
    _fill(n_automation=0, n_user=25)
    first = db.get_activity_log(limit=10, source="user")
    assert len(first) == 10
    oldest = min(r["id"] for r in first)
    second = db.get_activity_log(limit=10, source="user", before_id=oldest)
    assert len(second) == 10
    assert max(r["id"] for r in second) < oldest, "the second page overlaps the first"
    third = db.get_activity_log(limit=10, source="user",
                                before_id=min(r["id"] for r in second))
    assert len(third) == 5, "the last page should be short, not empty or full"


def test_the_incremental_poll_still_wins_over_before_id():
    """since_id is the live poll and must not be quietly overridden by a stale
    before_id left in a query string."""
    _fill(n_automation=0, n_user=4)
    rows = db.get_activity_log(limit=10, source="user")
    cursor = min(r["id"] for r in rows)
    got = db.get_activity_log(limit=10, source="user", since_id=cursor, before_id=cursor)
    assert [r["id"] for r in got] == sorted((r["id"] for r in rows if r["id"] > cursor),
                                            reverse=True)


# ---- the counts are of the table ------------------------------------------

def test_the_counts_come_from_the_log_not_from_a_page():
    _fill()
    s = db.count_activity_sources()
    assert s["counts"]["user"] == 5
    assert s["counts"]["schedule"] == 3
    assert s["counts"]["automation"] == 250
    assert s["total"] == 258
    assert s["oldest_id"] and s["newest_id"] > s["oldest_id"]
    assert s["oldest_ts"] and s["newest_ts"] >= s["oldest_ts"]


def test_an_empty_log_counts_zero_rather_than_failing():
    s = db.count_activity_sources()
    assert s["total"] == 0
    assert s["counts"]["user"] == 0
    assert s["oldest_ts"] is None


def test_rows_written_before_the_column_existed_count_as_api():
    """An un-migrated row has source NULL. It was a key-only dispatch, which is
    what 'api' means, and it must not vanish from every chip."""
    db.log_activity("api-key", "host1", "Something old", "echo 1")
    import sqlite3
    conn = db._connect()
    conn.execute("UPDATE activity_log SET source = NULL")
    conn.commit()
    conn.close()
    assert db.count_activity_sources()["counts"]["api"] == 1
    assert len(db.get_activity_log(limit=10, source="api")) == 1


# ---- the route carries it through -----------------------------------------

def test_the_route_filters_and_pages(controller, superuser_headers):
    _fill()
    r = controller.get("/activity-log?limit=200&source=user", headers=superuser_headers)
    assert r.status_code == 200, r.text
    entries = r.json()["entries"]
    assert len(entries) == 5 and {e["source"] for e in entries} == {"user"}

    oldest = min(e["id"] for e in entries)
    r2 = controller.get(f"/activity-log?limit=200&source=user&before_id={oldest}",
                        headers=superuser_headers)
    assert r2.json()["entries"] == [], "nothing is older than the oldest operator row"


def test_the_summary_route_answers(controller, superuser_headers):
    _fill()
    r = controller.get("/activity-log/summary", headers=superuser_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["counts"]["user"] == 5
    assert body["total"] == 258


def test_the_summary_route_is_not_open_to_a_key_holder(controller, make_admin):
    """It reports how much the audit log holds, so it carries the same gate as the
    log itself. make_admin is needed because require_activity_viewer deliberately
    opens up while NO administrator exists (first-run bootstrap) — without an
    admin on the books this would pass for the wrong reason."""
    make_admin("super", "superuser")
    r = controller.get("/activity-log/summary", headers=key_headers())
    assert r.status_code in (401, 403)
    # ...and the feed itself, for comparison: one gate, not two.
    assert controller.get("/activity-log", headers=key_headers()).status_code in (401, 403)


def test_an_auditor_may_read_the_summary(controller, auditor_headers):
    _fill(n_automation=1, n_user=1, n_schedule=0)
    r = controller.get("/activity-log/summary", headers=auditor_headers)
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2
