"""A running command's output reaches the console before the command ends.

REPORTED: "I used to be able to click on the host during the updates and see in
realtime what was happening."

It could not. The row in Update Hosts has been gated on the host HAVING output
since the file was written, and underneath there was nothing to gate on: the
agent ran the command with subprocess.run, which buffers everything, and posted
it once, at the end. poll_entry_result returned None until then. So a twenty
minute package transaction showed a spinner and an un-openable row, and the
operator could not tell a slow upgrade from a wedged one.

The agent now reports what the command has printed so far, every couple of
seconds, over the same outbound channel it already uses — modelled on the PTY
stream, which had solved this exact problem for terminals.

THE THREE THINGS THAT MAKE IT SAFE, all tested before the feature itself:

  * A TAIL, NOT APPENDED CHUNKS. A report REPLACES the last one, so a command
    re-run under sudo overwrites its own probe output instead of printing
    underneath it, and a months-behind dnf transaction does not re-send
    megabytes every two seconds.

  * SAME OWNERSHIP RULE AS A RESULT. An authenticated agent may only report on
    a task queued for IT; otherwise a valid agent could write into another
    host's live output, which an operator reads to decide whether an upgrade is
    going well.

  * A STALE TAIL IS NOT LIVE OUTPUT. An agent killed mid-command never sends a
    result, and its last tail must not sit there reading as a running install an
    hour after the machine rebooted.

Run: pytest tests/test_an_install_can_be_watched_while_it_runs.py
"""
import json
import time

import pytest

from conftest import key_headers

import backend.remote_routes as rr


@pytest.fixture(autouse=True)
def _no_leftover_progress():
    rr._PROGRESS.clear()
    yield
    rr._PROGRESS.clear()


def _queue(controller, host_id, command="dnf -y upgrade"):
    r = controller.post(f"/agents/{host_id}/tasks", headers=key_headers(),
                        json={"command": command, "kind": "command"})
    assert r.status_code == 200, r.text
    return r.json()["task_id"]


# ---------------------------------------------------------------------------
# the agent -> controller half
# ---------------------------------------------------------------------------
def test_a_running_task_can_report_what_it_has_printed(controller, agent):
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    r = controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                        json={"agent_secret": secret,
                              "stdout": "Downloading Packages:\n", "stderr": ""})
    assert r.status_code == 200, r.text
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["running"] is True
    assert "Downloading Packages" in got["stdout"]


def test_a_later_report_replaces_the_earlier_one(controller, agent):
    """A TAIL. The agent sends the last N characters each time, so the newest
    report is the whole truth — appending would print a re-run twice."""
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    for text in ("Resolving dependencies\n", "Resolving dependencies\nInstalling: kernel\n"):
        controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                        json={"agent_secret": secret, "stdout": text, "stderr": ""})
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["stdout"].count("Resolving dependencies") == 1, got["stdout"]
    assert "Installing: kernel" in got["stdout"]


def test_there_is_nothing_to_read_before_anything_is_reported(controller, agent):
    host_id, _secret = agent()
    tid = _queue(controller, host_id)
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["running"] is False and got["stdout"] == ""


def test_the_result_supersedes_the_tail(controller, agent):
    """Leaving it would have the console show a truncated preview beside the
    full output it was a preview of."""
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                    json={"agent_secret": secret, "stdout": "half way\n", "stderr": ""})
    controller.post(f"/agents/{host_id}/tasks/result",
                    json={"host_id": host_id, "agent_secret": secret, "task_id": tid,
                          "result": json.dumps({"stdout": "all of it", "stderr": "",
                                                "returncode": 0})})
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["running"] is False, got


# ---------------------------------------------------------------------------
# ...and the guards
# ---------------------------------------------------------------------------
def test_one_host_cannot_write_into_anothers_live_output(controller, agent):
    """The same rule a RESULT follows. An operator reads this to decide whether
    an upgrade is going well."""
    a_id, a_secret = agent("hostA", "secretA", "A", "10.0.0.1")
    b_id, b_secret = agent("hostB", "secretB", "B", "10.0.0.2")
    tid = _queue(controller, b_id)
    r = controller.post(f"/agents/{a_id}/tasks/{tid}/progress",
                        json={"agent_secret": a_secret, "stdout": "forged", "stderr": ""})
    assert r.status_code == 404, r.text
    got = controller.get(f"/agents/{b_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["running"] is False, "another host's agent wrote into this task"


def test_progress_needs_a_valid_agent_secret(controller, agent):
    host_id, _ = agent()
    tid = _queue(controller, host_id)
    r = controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                        json={"agent_secret": "nope", "stdout": "x", "stderr": ""})
    assert r.status_code in (401, 403), r.text


def test_reading_it_needs_the_api_key(controller, agent):
    """The agent secret authenticates WRITES. A host's own secret must not read
    back what the fleet is doing."""
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    assert controller.get(f"/agents/{host_id}/tasks/{tid}/progress").status_code in (401, 403)


def test_an_unknown_task_is_refused(controller, agent):
    host_id, secret = agent()
    r = controller.post(f"/agents/{host_id}/tasks/999999/progress",
                        json={"agent_secret": secret, "stdout": "x", "stderr": ""})
    assert r.status_code == 404, r.text


def test_a_stale_tail_stops_reading_as_live(controller, agent, monkeypatch):
    """An agent killed mid-command never sends a result. Without this its last
    tail reads as a running install for as long as the controller is up."""
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                    json={"agent_secret": secret, "stdout": "then it died\n", "stderr": ""})
    monkeypatch.setattr(rr, "_PROGRESS_TTL", 0.0)
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["running"] is False, "a dead agent's last words read as a live install"


def test_the_buffer_cannot_grow_without_bound(controller, agent, monkeypatch):
    """One entry per host during a fleet install, and nothing removes the entry
    of an agent that died without reporting."""
    host_id, secret = agent()
    monkeypatch.setattr(rr, "_PROGRESS_MAX_TASKS", 5)
    for _ in range(20):
        tid = _queue(controller, host_id)
        controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                        json={"agent_secret": secret, "stdout": "x", "stderr": ""})
    assert len(rr._PROGRESS) <= 5, len(rr._PROGRESS)


def test_both_streams_reach_the_reader(controller, agent):
    host_id, secret = agent()
    tid = _queue(controller, host_id)
    controller.post(f"/agents/{host_id}/tasks/{tid}/progress",
                    json={"agent_secret": secret, "stdout": "out", "stderr": "warn: slow mirror"})
    got = controller.get(f"/agents/{host_id}/tasks/{tid}/progress",
                         headers=key_headers()).json()
    assert got["stdout"] == "out" and "slow mirror" in got["stderr"]


# ---------------------------------------------------------------------------
# the agent half: it has to report BEFORE the command ends
# ---------------------------------------------------------------------------
# These import the real agent and run real commands. Reading the source for the
# word "Popen" would prove nothing about whether anything actually arrives
# early, which is the entire claim.
import importlib.util
import os
import sys
from pathlib import Path

_AGENT_PATH = Path(__file__).resolve().parents[1] / "host_agent" / "agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("sysible_agent_under_test", _AGENT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_output_arrives_while_the_command_is_still_running():
    """THE POINT. Three seconds of output, reported before the third second."""
    m = _agent()
    seen = []
    t0 = time.time()
    res = m._exec(
        [sys.executable, "-u", "-c",
         "import time,sys\n"
         "for i in range(6):\n"
         "    print('step', i, flush=True)\n"
         "    time.sleep(0.5)\n"],
        progress=lambda out, err: seen.append((time.time() - t0, out)))
    assert res["returncode"] == 0, res
    assert seen, "nothing was reported until the command had finished"
    first_at, first_text = seen[0]
    assert first_at < 2.5, f"the first report came at {first_at:.1f}s, near the end"
    assert "step" in first_text, first_text
    assert len(first_text) < len(res["stdout"]), \
        "the first report already held everything — that is not streaming"
    assert res["stdout"].count("step") == 6, res["stdout"]


def test_without_a_callback_it_is_the_old_single_call():
    """Every other caller in the agent goes through _exec. The ordinary path
    must keep its exact shape, including on failure."""
    m = _agent()
    ok = m._exec([sys.executable, "-c", "print('hi')"])
    assert ok == {"stdout": "hi\n", "stderr": "", "returncode": 0}
    bad = m._exec([sys.executable, "-c", "import sys; sys.stderr.write('no'); sys.exit(3)"])
    assert bad["returncode"] == 3 and bad["stderr"] == "no"


def test_both_streams_are_captured_without_deadlocking():
    """Reading one pipe then the other wedges as soon as the unread one fills,
    which on a package upgrade takes seconds -- a hang with no output at all,
    strictly worse than the buffering this replaced.

    RUN ON A THREAD WITH A DEADLINE, because the failure this is about is a
    HANG. Called directly, a regression here does not fail the suite, it stops
    it, and a CI job killed after its global timeout says far less than a named
    assertion does.
    """
    import threading as _th
    m = _agent()
    box = {}

    def go():
        box["res"] = m._exec(
            [sys.executable, "-u", "-c",
             "import sys\n"
             "for i in range(3000):\n"
             "    sys.stdout.write('o' * 50 + '\\n')\n"
             "    sys.stderr.write('e' * 50 + '\\n')\n"],
            progress=lambda out, err: None)

    t = _th.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout=60)
    assert not t.is_alive(), \
        "_exec never returned — both pipes are not being drained, so a command " \
        "that fills the unread one wedges for ever"
    res = box["res"]
    # 3000 x 51 bytes per stream: well past a pipe buffer (64 KiB), and under
    # the agent's own 200 KB output cap, so a short result here would mean a
    # deadlock rather than ordinary truncation.
    assert res["returncode"] == 0, res
    assert res["stdout"].count("o" * 50) == 3000
    assert res["stderr"].count("e" * 50) == 3000


def test_a_timeout_keeps_what_was_printed():
    """The non-streaming path throws it away. On a package transaction, where
    it stopped is the whole question."""
    m = _agent()
    res = m._exec(
        [sys.executable, "-u", "-c",
         "import time\nprint('got this far', flush=True)\ntime.sleep(30)\n"],
        timeout=2, progress=lambda out, err: None)
    assert res["returncode"] == -1
    assert "got this far" in res["stdout"], res
    assert "timed out" in res["stderr"], res


def test_stdin_is_still_delivered_and_closed():
    """sudo -S reads the password from stdin. A stream that is never closed
    leaves it waiting for one that is not coming -- and the long commands are
    exactly the ones that take this path."""
    m = _agent()
    res = m._exec([sys.executable, "-u", "-c",
                   "import sys; sys.stdout.write(sys.stdin.read().upper())"],
                  input_data="hunter2", progress=lambda out, err: None)
    assert res["returncode"] == 0, res
    assert res["stdout"] == "HUNTER2", res


def test_a_failing_report_never_fails_the_command():
    """Live output is a nicety on top of a command that is running perfectly
    well without it."""
    m = _agent()

    def boom(out, err):
        raise RuntimeError("the controller went away")

    res = m._exec([sys.executable, "-u", "-c",
                   "import time; print('fine', flush=True); time.sleep(1.2)"],
                  progress=boom)
    assert res["returncode"] == 0 and "fine" in res["stdout"], res


def test_the_agent_stops_reporting_to_a_controller_that_refuses():
    """An older controller has no such route. A host posting to it every two
    seconds for the length of every upgrade would be noise forever."""
    src = _AGENT_PATH.read_text(encoding="utf-8")
    assert "alive = {\"on\": True}" in src, "nothing latches the reporting off"
    assert "alive[\"on\"] = False" in src, "a refusal never stops the next attempt"


# ---------------------------------------------------------------------------
# ...and it reaches the row the operator is looking at
# ---------------------------------------------------------------------------
# The two halves above can both work and the operator still see nothing: what
# they look at is a host's row in the install panel, which reads the job's
# per-host `output`. That is what these cover.
def test_the_tail_reaches_the_host_row_while_it_runs(monkeypatch):
    import webgui.server as srv

    monkeypatch.setattr(srv.dispatch, "run_on_entry",
                        lambda *a, **k: {"task_id": 77})
    # Nothing has finished yet, three times over; then it has.
    polls = {"n": 0}

    def result(entry, tid):
        polls["n"] += 1
        if polls["n"] < 3:
            return None
        return {"stdout": "Complete!\nUpgraded: 41", "stderr": "", "code": 0}

    monkeypatch.setattr(srv.dispatch, "poll_entry_result", result)
    monkeypatch.setattr(srv.dispatch, "poll_entry_progress",
                        lambda entry, tid: f"Installing: kernel ({polls['n']}/41)")
    monkeypatch.setattr(srv._t if hasattr(srv, "_t") else time, "sleep", lambda *_: None,
                        raising=False)

    seen = []
    res = srv._install_one({"id": "h1", "label": "rocky-1"}, "dnf -y upgrade",
                           on_progress=seen.append)
    assert res["ok"] is True and "Upgraded: 41" in res["output"]
    assert seen, "the row got nothing until the install had finished"
    assert "Installing: kernel" in seen[0], seen


def test_the_final_output_replaces_the_tail(monkeypatch):
    """The tail is the last 64 KiB; the result is everything. Leaving the tail
    in place would show a truncated preview beside the full output."""
    import webgui.server as srv
    monkeypatch.setattr(srv.dispatch, "run_on_entry", lambda *a, **k: {"task_id": 78})
    polls = {"n": 0}

    def result(entry, tid):
        polls["n"] += 1
        return None if polls["n"] < 2 else {"stdout": "the whole log", "stderr": "", "code": 0}

    monkeypatch.setattr(srv.dispatch, "poll_entry_result", result)
    monkeypatch.setattr(srv.dispatch, "poll_entry_progress", lambda e, t: "a tail")
    res = srv._install_one({"id": "h1", "label": "rocky-1"}, "true", on_progress=lambda _t: None)
    assert res["output"] == "the whole log", res


def test_an_older_agent_reports_nothing_and_the_install_is_unaffected(monkeypatch):
    """A host whose agent predates this feature has no progress route to post
    to, so the controller reads none. The install must behave exactly as it
    did before — this is a nicety on top of a working command."""
    import webgui.server as srv
    monkeypatch.setattr(srv.dispatch, "run_on_entry", lambda *a, **k: {"task_id": 79})
    polls = {"n": 0}

    def result(entry, tid):
        polls["n"] += 1
        return None if polls["n"] < 2 else {"stdout": "done", "stderr": "", "code": 0}

    monkeypatch.setattr(srv.dispatch, "poll_entry_result", result)
    monkeypatch.setattr(srv.dispatch, "poll_entry_progress", lambda e, t: None)
    seen = []
    res = srv._install_one({"id": "h1", "label": "old-agent"}, "true", on_progress=seen.append)
    assert res["ok"] is True and res["output"] == "done"
    assert seen == [], "something was reported for an agent that reports nothing"


def test_a_broken_progress_read_does_not_fail_the_install(monkeypatch):
    import webgui.server as srv
    monkeypatch.setattr(srv.dispatch, "run_on_entry", lambda *a, **k: {"task_id": 80})
    polls = {"n": 0}

    def result(entry, tid):
        polls["n"] += 1
        return None if polls["n"] < 2 else {"stdout": "done", "stderr": "", "code": 0}

    def boom(entry, tid):
        raise RuntimeError("controller blipped")

    monkeypatch.setattr(srv.dispatch, "poll_entry_result", result)
    monkeypatch.setattr(srv.dispatch, "poll_entry_progress", boom)
    res = srv._install_one({"id": "h1", "label": "rocky-1"}, "true", on_progress=lambda _t: None)
    assert res["ok"] is True and res["output"] == "done"


def test_the_console_opens_a_running_host(monkeypatch):
    """A row that cannot be opened is indistinguishable from one with nothing
    to say, which is what made this look like it had stopped working."""
    src = (Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"
           / "views" / "Updates.jsx").read_text(encoding="utf-8")
    row = src[src.index("function InstallHostRow"):src.index("function InstallProgress")]
    assert 'h.status === "running"' in row, "the row still cannot tell a running host"
    assert "canOpen" in row and "hasOut || running" in row, \
        "the row opens only once there is output, so a running host stays shut"
    assert "scrollHeight" in row, "the pane does not tail — it would sit at the top"
