"""Unattended work, and the host still being there afterwards.

Two defects with one shape: something gave up on a host that was doing exactly
what it was told, and then reported the host as the problem.

  1. THE SCHEDULER WAITED SIXTY SECONDS. Every scheduled action was dispatched
     with no poll_timeout, so it took _dispatch_one's fallback -- the
     INTERACTIVE request cap. "Install all updates" is a full package upgrade;
     _install_one, the path a human uses for the identical command, polls for
     1800s and says why in its own docstring: "a big upgrade outlasts the
     normal 60s request cap". The scheduler, which is how a fleet is actually
     patched, got sixty seconds.

     Reported as a Daily Patching job reading `partial` every night -- 7/9
     succeeded, suse-lab-1 and suse-lab-2 "timed out waiting for agent", the
     two zypper hosts, while Clean package cache and fstrim at 01:00 and 01:45
     were green.

  2. THE HEARTBEAT BACKED OFF PAST LOOKING ALIVE. The agent's poll backoff is
     shared between the task fetch and the heartbeat and climbs to 60s, while
     the controller calls a host OFFLINE after 20s without a beat -- and a host
     it believes is offline is SKIPPED by the health sweep and the patch probe
     rather than probed. So a brief controller hiccup deleted a healthy host
     from every scan for up to a minute, which is what "hosts aren't scanned
     all the time" looks like from the console.

Both are about the same invariant as
test_the_console_waits_as_long_as_it_told_the_agent_to_work.py, one level up:
the agent's task loop is SERIAL, so anything abandoned mid-flight keeps running
and blocks what is queued behind it on that host.
"""
import os
import sys
import tempfile

os.environ.setdefault("SYSIBLE_API_KEY", "test-sched-wait-key")
os.environ.setdefault("SYSIBLE_DATA_DIR", tempfile.mkdtemp(prefix="sysible-schedwait-"))

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import pytest  # noqa: E402

import webgui.server as w  # noqa: E402
from host_agent import agent as ag  # noqa: E402


# ---------------------------------------------------------------------------
# 1. what the scheduler is willing to wait
# ---------------------------------------------------------------------------

FLEET = [
    {"id": "arch-lab-1", "label": "arch-lab-1", "kind": "agent", "environment": "Dev"},
    {"id": "suse-lab-1", "label": "suse-lab-1", "kind": "agent", "environment": "Dev"},
    {"id": "suse-lab-2", "label": "suse-lab-2", "kind": "agent", "environment": "Dev"},
]


@pytest.fixture()
def dispatched(monkeypatch):
    """Every dispatch a scheduled job made, with its timeouts."""
    seen = []
    answers = {}
    import threading
    lock = threading.Lock()

    def _d(entry, command, kind, become=None, token=None, desc=None, **kw):
        with lock:
            seen.append({"host": entry["label"], "desc": desc, **kw})
        a = answers.get(entry["label"])
        if callable(a):
            return a()
        return a or {"ok": True, "code": 0, "stdout": "", "stderr": "", "error": None,
                     "host": entry["label"]}

    monkeypatch.setattr(w, "_dispatch_one", _d)
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", lambda **k: list(FLEET))
    return seen, answers


def _job(action="all_updates", **extra):
    job = {"id": "j1", "name": "Daily Patching", "action": action, "arg": "",
           "targets": [], "created_by": "alice"}
    job.update(extra)
    return job


def test_a_scheduled_patch_waits_as_long_as_the_host_is_allowed_to_work(dispatched):
    """THE REPORTED BUG. Sixty seconds for a package upgrade."""
    seen, _ = dispatched
    w._run_scheduled_job(_job("all_updates"))
    assert seen, "nothing was dispatched"
    for row in seen:
        assert row["poll_timeout"] == 1800.0, (
            f"a scheduled upgrade was given {row['poll_timeout']}s of patience; "
            "60 is the interactive request cap and is what made Daily Patching "
            "read `partial` every night")


def test_the_scheduler_waits_for_exactly_what_the_interactive_install_waits_for(
        monkeypatch, dispatched):
    """ONE env var, read in both places, so the two cannot drift apart again.
    The scheduler and the Updates page run the same command on the same hosts;
    a product where one of them gives up at 60s and the other at 1800s has two
    different answers to "did this host patch"."""
    seen, _ = dispatched
    monkeypatch.setenv("SYSIBLE_FLEET_INSTALL_TIMEOUT", "777")
    w._run_scheduled_job(_job("all_updates"))
    assert seen[0]["poll_timeout"] == 777.0, seen[0]
    # and that is the same name _install_one reads
    src = (w.__file__ and open(w.__file__, encoding="utf-8").read()) or ""
    install = src[src.index("def _install_one"):]
    install = install[:install.index("\ndef ")]
    assert "SYSIBLE_FLEET_INSTALL_TIMEOUT" in install


@pytest.mark.parametrize("action", ["security_updates", "all_updates", "fstrim",
                                    "clean_pkg_cache", "vacuum_journal",
                                    "run_command", "restart_service"])
def test_no_scheduled_action_is_left_on_the_interactive_cap(action, dispatched):
    """Every one of these can outlast a minute on a real host."""
    seen, _ = dispatched
    w._run_scheduled_job(_job(action, arg="echo hi" if action in
                              ("run_command", "restart_service") else ""))
    assert seen, f"{action} dispatched nothing"
    assert seen[0]["poll_timeout"] > 60.0, (action, seen[0]["poll_timeout"])


def test_a_reboot_is_not_waited_on_for_half_an_hour(dispatched):
    """The host has been told to go away. Waiting the upgrade budget for it to
    answer would park the scheduler -- ONE daemon thread -- on a machine that
    is already down."""
    seen, _ = dispatched
    w._run_scheduled_job(_job("reboot"))
    assert seen[0]["poll_timeout"] <= 60.0, seen[0]


def test_the_fleet_is_patched_at_once_not_one_host_after_another(dispatched):
    """What makes the longer wait safe. Serially, nine hosts at up to 1800s
    each could hold the scheduler -- ONE daemon thread -- for four and a half
    hours, and every other schedule behind it simply would not run.

    COUNTED, not inferred from a barrier. The first version of this used a
    threading.Barrier and passed against a strictly serial loop: _one catches
    every exception so a host could wait out the barrier timeout and come back
    as an ordinary failed result, which the assertion did not look at.
    """
    seen, answers = dispatched
    import threading
    import time as _t
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}

    def _overlap():
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        _t.sleep(0.25)
        with lock:
            live["now"] -= 1
        return {"ok": True, "code": 0, "stdout": "", "stderr": "", "error": None}

    for e in FLEET:
        answers[e["label"]] = _overlap
    st, _ = w._run_scheduled_job(_job("all_updates"))
    assert st == "ok", st
    assert live["peak"] == len(FLEET), (
        f"at most {live['peak']} of {len(FLEET)} hosts were ever patched at "
        "once; the fleet is being done one after another")


def test_one_host_blowing_up_does_not_sink_the_run(dispatched, monkeypatch):
    seen, answers = dispatched

    def _boom():
        raise RuntimeError("the wheels came off")

    answers["suse-lab-1"] = _boom
    st, detail = w._run_scheduled_job(_job("all_updates"))
    assert st == "partial", (st, detail)
    assert "suse-lab-1" in detail and "wheels came off" in detail, detail
    assert "arch-lab-1" not in detail, "a host that succeeded was named as failed"


def test_each_failure_is_attributed_to_the_host_it_happened_on(dispatched):
    """Running concurrently means results arrive out of order; naming the wrong
    host is worse than a bare count, because it sends somebody to the wrong
    machine."""
    seen, answers = dispatched
    # NO "host" KEY, deliberately. _dispatch_one normally names the host in its
    # own result, which papers over a results list zipped against the wrong
    # entries -- the first version of this test passed with the two lists
    # reversed. Without it the name can only come from the entry this result
    # was paired with, which is the thing being checked.
    answers["suse-lab-2"] = {"ok": False, "code": 1, "stdout": "", "stderr": "",
                             "error": "timed out waiting for agent"}
    st, detail = w._run_scheduled_job(_job("all_updates"))
    assert st == "partial", st
    assert "suse-lab-2 (timed out waiting for agent)" in detail, detail
    assert "suse-lab-1" not in detail and "arch-lab-1" not in detail, detail


# ---------------------------------------------------------------------------
# 2. a heartbeat that still looks alive
# ---------------------------------------------------------------------------

def _online_window():
    """What the controller calls offline at, read from the controller itself."""
    return w._AGENT_ONLINE_SECONDS


def test_the_heartbeat_never_backs_off_past_looking_offline(monkeypatch):
    """THE WHOLE POINT. A host the controller believes is offline is not probed
    by the health sweep or the patch probe -- it is skipped. So a heartbeat
    delay longer than the liveness window does not slow a host down, it deletes
    it from every scan until the next beat lands."""
    window = _online_window()
    for fails in range(0, 21):
        monkeypatch.setattr(ag, "_conn_fail_count", fails)
        delay = ag._current_heartbeat_delay()
        assert delay < window, (
            f"after {fails} failed requests the next heartbeat is {delay}s away "
            f"and the controller calls a host offline at {window}s")


def test_the_heartbeat_is_never_slower_than_the_task_poll(monkeypatch):
    for fails in range(0, 21):
        monkeypatch.setattr(ag, "_conn_fail_count", fails)
        assert ag._current_heartbeat_delay() <= ag._current_poll_delay()


def test_a_healthy_agent_still_beats_at_the_normal_interval(monkeypatch):
    monkeypatch.setattr(ag, "_conn_fail_count", 0)
    assert ag._current_heartbeat_delay() == ag.POLL_INTERVAL


def test_it_still_backs_off(monkeypatch):
    """Capping is not the same as removing. An unreachable controller must not
    be hammered every 1.5s by every host in the fleet."""
    monkeypatch.setattr(ag, "_conn_fail_count", 0)
    healthy = ag._current_heartbeat_delay()
    monkeypatch.setattr(ag, "_conn_fail_count", 8)
    assert ag._current_heartbeat_delay() > healthy


def test_the_heartbeat_loop_uses_the_capped_delay():
    """The ladder being right is no use if the loop sleeps on the other one."""
    import inspect
    src = inspect.getsource(ag._heartbeat_loop)
    assert "_current_heartbeat_delay()" in src, src
    assert "time.sleep(_current_poll_delay())" not in src, (
        "the heartbeat thread is still sleeping on the task ladder")


def test_the_task_loop_keeps_the_long_backoff():
    """Backing the TASK fetch off hard is correct -- there is nothing to fetch
    from a controller that is down. Only the heartbeat is special."""
    import inspect
    src = inspect.getsource(ag)
    loop = src[src.index("        if not ran_task:"):]
    assert "time.sleep(_current_poll_delay())" in loop[:200], loop[:200]
