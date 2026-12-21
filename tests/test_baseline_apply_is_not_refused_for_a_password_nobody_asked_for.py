"""Baseline's applies were refused at this end, before anything ran.

Reported first as nine hosts "done" in one second with every state reading
"could not run / salt-call produced no output", and again as "Sysible Baseline
still doesn't seem to be working" after the MESSAGE was fixed.

The message was only ever half of it. Fixing it made the real cause visible:
all four of Baseline's dispatch sites asked for

    _dispatch_one(entry, cmd, "command", None, token, desc,
                  needs_sudo=True, want_root=True)

- needs_sudo=True, want_root=True, and become_password=None. On a host marked
"requires a sudo password", run_on_entry refuses that combination BEFORE
dispatching anything, because there is nothing for the agent's `sudo -S` to read.
Every other dispatch in webgui/server.py resolves the operator's password from
sudo_store first; these four never asked the store. So on such a host every
apply, every preview, every rule action and the install-Salt button failed
instantly, every time, and nothing on either console said why.

Two things are checked here. The password is resolved and passed, and - when
there genuinely is none stored - the host is refused by NAME, against each of
its declared states, instead of being dispatched into a refusal whose wording
sends the operator to a button in a console they are not looking at.
"""
import pytest

from webgui import server
import backend.baseline as baseline_mod


class _Job(dict):
    pass


@pytest.fixture()
def fleet(monkeypatch):
    """One host, whose sudo requirement and stored password the test decides,
    driving the real _run_baseline_cycle rather than re-implementing it."""
    state = {"hosts": [], "stored": {}, "dispatched": [], "reported": [],
             "desired": {}, "result": {"ok": True, "actions": []}}

    monkeypatch.setattr(server.dispatch, "list_merged_hosts",
                        lambda **k: list(state["hosts"]))
    monkeypatch.setattr(server.sudo_store, "resolve",
                        lambda user, label: state["stored"].get((user, label))
                        or state["stored"].get((user, "__all__")))
    monkeypatch.setattr(baseline_mod, "desired",
                        lambda host_id, environment="", preview=False:
                        list(state["desired"].get(host_id, [])))

    def _report(run_id, output, preview=False):
        state["reported"].append({"run_id": run_id, "output": output,
                                  "preview": preview})
        return dict(state["result"])

    monkeypatch.setattr(baseline_mod, "report", _report)
    monkeypatch.setattr(baseline_mod, "unknown_actions", lambda a: [])

    def _dispatch(entry, command, kind, become=None, token=None, desc=None, **kw):
        state["dispatched"].append({"host": entry.get("label"), "command": command,
                                    "become": become, "desc": desc, **kw})
        return {"host": entry.get("label"), "ok": True, "code": 0,
                "stdout": '{"local": {}}', "stderr": "", "error": None}

    monkeypatch.setattr(server, "_dispatch_one", _dispatch)
    monkeypatch.setattr(server, "_session_token", lambda request: "tok")

    class Fleet:
        # A class body does not close over the enclosing scope, so the shared
        # dict is bound in __init__ rather than as a class attribute.
        def __init__(self):
            self.state = state

        def host(self, label="web-01", requires_sudo_password=False, states=1):
            entry = {"id": label, "label": label, "kind": "agent",
                     "environment": "prod",
                     "requires_sudo_password": requires_sudo_password}
            state["hosts"].append(entry)
            state["desired"][label] = [
                {"run_id": 100 + i, "state": f"ssh-hardening-{i}", "version": 3,
                 "preview": False, "command": f"salt-call --local state.apply s{i}"}
                for i in range(states)]
            return entry

        def store(self, user, password, label="__all__"):
            state["stored"][(user, label)] = password

        def run(self, host="web-01", actor="alice", preview=False):
            return server._run_baseline_cycle(host, preview=preview, actor=actor,
                                              request=object())

    return Fleet()


# ---- the password is resolved and passed -----------------------------------

def test_a_stored_sudo_password_reaches_the_dispatch(fleet):
    fleet.host(requires_sudo_password=True)
    fleet.store("alice", "hunter2")
    out = fleet.run()
    assert out["applied"] == 1, out
    assert fleet.state["dispatched"], "nothing was dispatched"
    assert fleet.state["dispatched"][0]["become"] == "hunter2", \
        "Baseline dispatched without the operator's stored sudo password"


def test_a_host_scoped_password_wins_over_the_fleet_default(fleet):
    fleet.host(label="prod-1", requires_sudo_password=True)
    fleet.store("alice", "fleet-wide")
    fleet.store("alice", "just-this-one", label="prod-1")
    fleet.run(host="prod-1")
    assert fleet.state["dispatched"][0]["become"] == "just-this-one"


def test_a_host_that_needs_no_password_is_still_dispatched(fleet):
    """The fix must not start REQUIRING a password where none is needed — most
    hosts are NOPASSWD and were working."""
    fleet.host(requires_sudo_password=False)
    out = fleet.run()
    assert out["applied"] == 1, out
    assert fleet.state["dispatched"][0]["become"] is None


def test_every_declared_state_is_applied_with_the_password(fleet):
    fleet.host(requires_sudo_password=True, states=3)
    fleet.store("alice", "hunter2")
    out = fleet.run()
    assert out["applied"] == 3
    assert [d["become"] for d in fleet.state["dispatched"]] == ["hunter2"] * 3


# ---- and when there is none, it says so, by name ---------------------------

def test_a_missing_password_refuses_by_name_instead_of_dispatching(fleet):
    fleet.host(label="web-01", requires_sudo_password=True, states=2)
    out = fleet.run()
    assert fleet.state["dispatched"] == [], \
        "it dispatched a command sudo was always going to refuse"
    assert out["failed"] == 2 and out["applied"] == 0, out


def test_the_refusal_is_recorded_against_every_state_not_just_the_run(fleet):
    """Baseline shows a verdict per state. A host whose states say nothing reads
    as a host nobody declared anything for, which is the opposite of the
    problem."""
    fleet.host(label="web-01", requires_sudo_password=True, states=2)
    fleet.run()
    assert len(fleet.state["reported"]) == 2
    for r in fleet.state["reported"]:
        assert r["output"].startswith("[controller] "), r["output"]
        assert "web-01" in r["output"]
        assert "sudo password" in r["output"]


def test_the_reason_names_the_account_and_where_to_fix_it(fleet):
    fleet.host(label="web-01", requires_sudo_password=True)
    out = fleet.run(actor="alice")
    assert "alice" in out["detail"], out["detail"]
    assert "Controller" in out["detail"], out["detail"]


def test_a_host_with_nothing_declared_is_not_reported_as_a_sudo_problem(fleet):
    """'Nothing declared' and 'could not run' are different answers, and the
    sudo check must not turn the first into the second."""
    fleet.host(label="web-01", requires_sudo_password=True)
    fleet.state["desired"]["web-01"] = []
    out = fleet.run()
    assert out == {"host": "web-01", "preview": False, "applied": 0,
                   "failed": 0, "skipped": 1, "detail":
                   "Applied on 0 host(s); 1 had nothing declared."}
    assert fleet.state["reported"] == []


def test_a_preview_is_blocked_the_same_way(fleet):
    """A preview runs salt-call --test, which still needs root."""
    fleet.host(label="web-01", requires_sudo_password=True)
    out = fleet.run(preview=True)
    assert out["failed"] == 1
    assert fleet.state["reported"][0]["preview"] is True


# ---- install Salt --------------------------------------------------------

def test_installing_salt_refuses_by_name_rather_than_blaming_the_output(monkeypatch):
    """It dispatched a root package install with no password and then described
    the refusal as "The install produced no output"."""
    calls = []
    entry = {"id": "web-01", "label": "web-01", "kind": "agent",
             "requires_sudo_password": True}
    monkeypatch.setattr(server.dispatch, "list_merged_hosts", lambda **k: [entry])
    monkeypatch.setattr(server.sudo_store, "resolve", lambda u, l: None)
    monkeypatch.setattr(server, "_dispatch_one",
                        lambda *a, **k: calls.append(a) or {"code": 0, "stdout": ""})
    monkeypatch.setattr(server, "_session_token", lambda r: "tok")
    monkeypatch.setattr(server, "_as_admin", lambda request, fn: fn())
    monkeypatch.setattr(server, "_wrap", lambda fn: fn())

    out = server.host_baseline_install_salt("web-01", request=object(), user="alice")
    assert out["ok"] is False
    assert "sudo password" in out["detail"] and "web-01" in out["detail"]
    assert calls == [], "it dispatched the install anyway"


def test_installing_salt_passes_the_password_when_there_is_one(monkeypatch):
    seen = {}
    entry = {"id": "web-01", "label": "web-01", "kind": "agent",
             "requires_sudo_password": True}
    monkeypatch.setattr(server.dispatch, "list_merged_hosts", lambda **k: [entry])
    monkeypatch.setattr(server.sudo_store, "resolve", lambda u, l: "hunter2")

    def _d(entry_, cmd, kind, become=None, token=None, desc=None, **kw):
        seen["become"] = become
        return {"code": 0, "stdout": "installed"}

    monkeypatch.setattr(server, "_dispatch_one", _d)
    monkeypatch.setattr(server, "_session_token", lambda r: "tok")
    monkeypatch.setattr(server, "_as_admin", lambda request, fn: fn())
    monkeypatch.setattr(server, "_wrap", lambda fn: fn())

    out = server.host_baseline_install_salt("web-01", request=object(), user="alice")
    assert out["ok"] is True
    assert seen["become"] == "hunter2"


# ---- a rule that fires ----------------------------------------------------

def test_a_rule_action_carries_the_password_too(fleet):
    """A rule the operator believes is protecting them, doing nothing, is the
    failure _carry_out_baseline_actions already exists to make loud."""
    fleet.host(label="web-01", requires_sudo_password=True)
    fleet.store("alice", "hunter2")
    fleet.state["result"] = {"ok": True, "actions":
                             [{"action": "command", "argument": "systemctl restart sshd",
                               "rule": "ssh must be running"}]}
    fleet.run()
    cmds = {d["command"]: d["become"] for d in fleet.state["dispatched"]}
    assert "systemctl restart sshd" in cmds, cmds
    assert cmds["systemctl restart sshd"] == "hunter2"


# ---- the store itself must never cost the run -----------------------------

def test_an_unreadable_password_store_does_not_stop_the_run(fleet, monkeypatch):
    """A check that cannot run must not become a refusal. If the store cannot be
    read the agent will fail on the host with sudo's own message, which is a true
    account; refusing here would invent a cause."""
    def boom(*a, **k):
        raise RuntimeError("the sudo store is unreadable")
    monkeypatch.setattr(server.sudo_store, "resolve", boom)
    fleet.host(requires_sudo_password=False)
    out = fleet.run()
    assert out["applied"] == 1, out


# ---- and when the dispatch could not be queued, say why -------------------
# The other instant-failure path, and the same fault: queue_command_on_hosts
# caught EVERY exception per host and returned a bare None, so run_on_entry
# reported "failed to queue task" whether the account was refused, the token had
# expired, the host was gone or the controller was unreachable. Baseline shows
# that string verbatim as a host's "could not run" note, so six words that say
# nothing is what an operator was left with.

def test_a_refused_dispatch_reports_the_refusal_not_failed_to_queue(monkeypatch):
    from client import _api_dispatch as d

    def _boom(host_ids, command, **kw):
        errors = kw.get("errors")
        if errors is not None:
            errors[host_ids[0]] = "HTTPError: 403 Auditor accounts are read-only."
        return {host_ids[0]: None}

    monkeypatch.setattr(d, "queue_command_on_hosts", _boom)
    out = d.run_on_entry({"id": "h1", "label": "web-01", "kind": "agent"}, "true")
    assert out["sync"] is False and out["task_id"] is None
    assert "Auditor accounts are read-only" in out["error"], out["error"]
    assert out["error"] != "failed to queue task"


def test_the_old_wording_is_still_the_last_resort(monkeypatch):
    """A caller that reports no reason at all must still get a message, not None."""
    from client import _api_dispatch as d
    monkeypatch.setattr(d, "queue_command_on_hosts",
                        lambda host_ids, command, **kw: {host_ids[0]: None})
    out = d.run_on_entry({"id": "h1", "label": "web-01", "kind": "agent"}, "true")
    assert out["error"] == "failed to queue task"


def test_the_queue_records_why_each_host_failed(monkeypatch):
    """One bad host in a batch must not cost the reason for the others."""
    import requests
    from client import _api_users as u

    def _req(method, path, **kw):
        if "/agents/bad/" in path:
            raise requests.exceptions.HTTPError("404 host not found")
        return {"task_id": 7}

    monkeypatch.setattr(u, "_request", _req)
    errors = {}
    ids = u.queue_command_on_hosts(["good", "bad"], "true", errors=errors)
    assert ids == {"good": 7, "bad": None}
    assert "404" in errors["bad"] and "good" not in errors


def test_a_queue_that_answers_without_a_task_id_still_says_something(monkeypatch):
    from client import _api_users as u
    monkeypatch.setattr(u, "_request", lambda *a, **k: {})
    errors = {}
    assert u.queue_command_on_hosts(["h1"], "true", errors=errors) == {"h1": None}
    assert errors["h1"], "a task-less reply left no reason at all"
