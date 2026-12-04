"""Assigning a host to an environment must show up on every screen at once.

Reported, with two screenshots side by side: Host Enrollment listed arch-1,
rocky-1, suse-1, sysible-server and ubuntu-1 all under "Dev" -- the operator had
just put them there -- while the patch screen, at the same moment, showed Dev
holding sysible-server alone and the other four under UNASSIGNED.

Both read the same fleet. The difference was WHEN. Counting packages is heavy, so
the sweep is cached for fifteen minutes -- and the row's ENVIRONMENT was cached
with it. sysible-server was in Dev when that sweep ran; the other four were moved
afterwards, so the cache kept saying what was true at scan time. The operator's
assignment was never lost; it simply could not reach the screen.

This is the same fault `_with_live_facts` already existed to fix for
reachability, and the same argument applies with more force: an environment is
not a MEASUREMENT of the host at all. It is a field on its record, changed by a
person, who is then looking at the screen to see it take effect. Package counts
may age. What the operator just typed may not.

Checked here for the two keyings a sweep row can have -- an agent row keyed by
host_id, a merged (agent + SSH) row keyed by hostname -- and for the cases where
refreshing must NOT happen: an SSH-only row the agent inventory knows nothing
about, and a controller call that failed, which must never be read as "every host
just became unassigned".
"""
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
SRC = (REPO / "webgui" / "server.py").read_text(encoding="utf-8")


@pytest.fixture
def srv():
    from webgui import server
    return server


def _agents(monkeypatch, srv, rows):
    """Pin the live inventory: [(host_id, hostname, environment)]."""
    import time
    now = time.time()
    monkeypatch.setattr(srv.api, "get_agents",
                        lambda: [{"host_id": hid, "hostname": name,
                                  "environment": env, "last_seen": now - 2}
                                 for hid, name, env in rows])


def test_the_environment_the_operator_just_set_is_the_one_shown(srv, monkeypatch):
    """The exact report: assigned to Dev, still displayed as Unassigned."""
    _agents(monkeypatch, srv, [("h-arch", "arch-1", "Dev")])
    stale = [{"id": "h-arch", "host": "arch-1", "environment": "Unassigned",
              "online": True, "error": None}]
    row = srv._with_live_facts(stale)[0]
    assert row["environment"] == "Dev", (
        "the host was assigned to Dev and the patch screen still groups it under "
        f"{row['environment']!r} -- the operator's assignment cannot reach the screen")


def test_a_merged_host_is_refreshed_too(srv, monkeypatch):
    """A host enrolled BOTH ways is keyed by hostname, not host_id: merge_duplicate_
    host_entries sets the merged entry's id to the label. Keying the refresh on
    host_id alone would quietly skip exactly the hosts that are hardest to notice."""
    _agents(monkeypatch, srv, [("h-rocky", "rocky-1", "Dev")])
    row = srv._with_live_facts(
        [{"id": "rocky-1", "host": "rocky-1", "environment": "", "online": True}])[0]
    assert row["environment"] == "Dev", \
        "an agent+SSH host keeps its stale environment because its row is keyed by name"


def test_moving_a_host_out_of_an_environment_also_shows(srv, monkeypatch):
    """The reverse must work or the screen is merely stale in the other direction."""
    _agents(monkeypatch, srv, [("h1", "box", "")])
    row = srv._with_live_facts(
        [{"id": "h1", "host": "box", "environment": "Dev", "online": True}])[0]
    assert row["environment"] == "Unassigned", \
        "a host taken out of Dev still reads as Dev"


def test_a_host_the_agent_inventory_does_not_know_is_left_alone(srv, monkeypatch):
    """An SSH-only host's environment lives in hosts.json, not the agent table.
    Not finding it here means 'not mine to answer', never 'it has none'."""
    _agents(monkeypatch, srv, [("h1", "box", "Dev")])
    row = srv._with_live_facts(
        [{"id": "ssh-only-1", "host": "ssh-only-1", "environment": "Prod",
          "online": True}])[0]
    assert row["environment"] == "Prod", \
        "an SSH-only host's environment was overwritten by the agent inventory"


def test_a_failed_inventory_call_does_not_unassign_the_whole_fleet(srv, monkeypatch):
    """The _agent_last_seen lesson, restated: NONE IS NOT AN EMPTY FLEET. One
    failed controller call must not repaint every row as Unassigned -- and for a
    sweep cached fifteen minutes, that wrong answer would then be served for
    fifteen minutes."""
    def boom():
        raise RuntimeError("controller restarting")
    monkeypatch.setattr(srv.api, "get_agents", boom)
    given = [{"id": "h1", "host": "box", "environment": "Dev", "online": True}]
    assert srv._with_live_facts(given) == given, \
        "a blip in the controller call blanked every host's environment"


def test_a_row_that_carries_no_environment_is_not_given_a_spurious_one(srv, monkeypatch):
    """Not every cached row has the key -- only the three sweeps do. A row without
    one must not acquire it, or an unrelated payload grows a field its reader does
    not expect."""
    _agents(monkeypatch, srv, [("h1", "box", "Dev")])
    row = srv._with_live_facts([{"id": "h1", "host": "box", "online": True}])[0]
    assert "environment" not in row, \
        "the freshener invented an environment field on a row that never had one"


# ---------------------------------------------------------------- source guards
def _returns_in(name):
    """Every `return {...}` of the named function, as source text."""
    m = re.search(r"\ndef " + re.escape(name) + r"\(.*?(?=\n@app\.|\ndef |\Z)", SRC, re.S)
    assert m, f"{name} is gone -- this guard needs rewriting, not deleting"
    return re.findall(r"return \{[^}]*\"hosts\"[^}]*\}", m.group(0), re.S)


@pytest.mark.parametrize("endpoint", ["fleet_updates", "fleet_posture", "fleet_health"])
def test_every_cached_sweep_serves_live_host_facts(endpoint):
    """THE FIX APPLIED EVERYWHERE, not just where it was reported.

    Three endpoints serve rows out of a sweep cache. Updates was the one the
    operator hit (a 900s TTL, plus stale-while-revalidate that serves an aged
    scan indefinitely while the ids still match). Posture caches for 300s.
    Health caches for 15s and did not go through the freshener AT ALL, so it
    carried the stale-reachability fault this helper was written to fix as well.
    A fix that lands on one of three screens is how the screens came to disagree
    in the first place."""
    returns = _returns_in(endpoint)
    assert returns, f"{endpoint} returns no host list -- guard needs rewriting"
    missing = [r for r in returns if "_with_live_facts" not in r]
    assert not missing, (
        f"{endpoint} has {len(missing)} of {len(returns)} return paths serving cached "
        f"rows straight out of the cache:\n" + "\n".join(missing))


def test_the_cache_coverage_test_is_still_only_about_membership():
    """Why this bug could not be fixed by invalidating the cache instead.

    `_cache_covers` asks whether the cached sweep covers the hosts enrolled NOW,
    by id. That is the right question for 'is a newly enrolled host missing' and
    the wrong one for 'did someone edit a host's record' -- an edit changes no
    ids, so no amount of coverage checking would notice it. Re-reading the field
    on the way out is the fix; this pins the reason."""
    m = re.search(r"\ndef _cache_covers\(.*?(?=\n\n\n|\ndef )", SRC, re.S)
    assert m, "_cache_covers is gone -- re-derive whether the freshener is still needed"
    assert "environment" not in m.group(0), (
        "_cache_covers has grown an environment check -- invalidating a 15-minute "
        "package scan because a label changed throws away work for a field that "
        "can simply be re-read")
