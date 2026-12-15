"""Choosing which posture metrics this fleet is judged on.

ASKED FOR: "I want to be able to add or remove each of these metrics from the
dashboard to set a baseline for all the hosts or configure each host
differently."

The thing that makes this worth testing rather than obvious is that it is NOT
the suppression model that already exists beside it. A suppression says "this
finding is accepted on this host" -- the metric is still watched, the row still
renders, it just stops counting. The policy says "this estate does not judge
hosts on that metric at all". An operator who has never deployed SELinux wants
the second and would have to write one suppression per host to fake it.

Three properties carry the risk, and each has its own tests below:

  * RESOLUTION. fleet -> environment -> host, most specific wins, and a scope
    that says nothing INHERITS rather than overriding with a default. Getting
    that backwards turns "off for the fleet, on for this one box" into
    ninety-eight entries per host.

  * THE VERDICT. A metric nobody watches must not be able to make a host
    critical. If it only hides the row, the host still shows red for something
    the operator has declared out of scope, and the feature is decoration.

  * THE CATALOGUE. The sections and labels live in the SPA because that is
    where they are rendered, and the server needs the same list to validate a
    policy and to reason about verdicts. That duplication is deliberate and
    only safe while a test fails the moment the two disagree.

Run: pytest tests/
"""
import json
import os
import pathlib
import re
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))


@pytest.fixture()
def pol(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSIBLE_RUN_DIR", str(tmp_path))
    import importlib
    from webgui import posture_policy
    importlib.reload(posture_policy)
    return posture_policy


# ------------------------------------------------------------- resolution

def test_every_metric_starts_switched_on(pol):
    """A console that hides things it was never told to hide is worse than a
    noisy one."""
    eff = pol.effective(host="h1", env="prod")
    assert len(eff) == len(pol.ALL_KEYS)
    assert all(v["on"] for v in eff.values())
    assert {v["from"] for v in eff.values()} == {"default"}


def test_the_fleet_setting_reaches_every_host(pol):
    pol.set_metric("fleet", None, "sec.secureboot", False)
    for host, env in (("h1", "prod"), ("h2", "lab"), ("h3", "")):
        got = pol.effective(host=host, env=env)["sec.secureboot"]
        assert got == {"on": False, "from": "fleet"}, (host, got)


def test_an_environment_overrides_the_fleet(pol):
    pol.set_metric("fleet", None, "sec.secureboot", False)
    pol.set_metric("env", "lab", "sec.secureboot", True)
    assert pol.effective(host="h1", env="lab")["sec.secureboot"]["on"] is True
    assert pol.effective(host="h1", env="prod")["sec.secureboot"]["on"] is False


def test_a_host_overrides_its_environment(pol):
    pol.set_metric("fleet", None, "ssh.password_auth", False)
    pol.set_metric("env", "lab", "ssh.password_auth", True)
    pol.set_metric("host", "jump-1", "ssh.password_auth", False)
    assert pol.effective(host="jump-1", env="lab")["ssh.password_auth"] == {
        "on": False, "from": "host"}
    assert pol.effective(host="other", env="lab")["ssh.password_auth"]["from"] == "env"


def test_clearing_inherits_rather_than_defaulting_to_on(pol):
    """The difference a checkbox cannot express. Clearing a host override must
    hand the decision back to the environment, not quietly re-enable it."""
    pol.set_metric("fleet", None, "sec.secureboot", False)
    pol.set_metric("host", "h1", "sec.secureboot", True)
    assert pol.effective(host="h1")["sec.secureboot"]["on"] is True

    pol.set_metric("host", "h1", "sec.secureboot", None)

    assert pol.effective(host="h1")["sec.secureboot"] == {"on": False, "from": "fleet"}, (
        "clearing re-enabled a metric the fleet had switched off")


def test_the_console_is_told_where_a_setting_came_from(pol):
    """"Off here" and "off everywhere" need different actions, and a checkbox
    cannot tell them apart."""
    pol.set_metric("fleet", None, "sec.secureboot", False)
    pol.set_metric("host", "h1", "sec.auditd", False)
    eff = pol.effective(host="h1", env="prod")
    assert eff["sec.secureboot"]["from"] == "fleet"
    assert eff["sec.auditd"]["from"] == "host"
    assert eff["sec.fips"]["from"] == "default"


def test_a_host_that_goes_back_to_inheriting_leaves_no_row_behind(pol):
    """Otherwise the file grows an empty object for every host anyone clicked."""
    pol.set_metric("host", "h1", "sec.auditd", False)
    pol.set_metric("host", "h1", "sec.auditd", None)
    assert pol.read()["host"] == {}


def test_a_whole_target_can_be_reset(pol):
    pol.set_metric("host", "h1", "sec.auditd", False)
    pol.set_metric("host", "h1", "sec.fips", False)
    assert pol.clear_target("host", "h1") is True
    assert pol.effective(host="h1")["sec.auditd"]["from"] == "default"
    assert pol.clear_target("host", "h1") is False


# ---------------------------------------------------------------- validation

def test_an_unknown_metric_is_refused(pol):
    """Not lenient, unlike suppressions: here the catalogue IS the contract, so
    a typo would otherwise be accepted and silently do nothing."""
    with pytest.raises(ValueError, match="unknown metric"):
        pol.set_metric("fleet", None, "ssh.permit_root_logon", False)


def test_an_unknown_scope_is_refused(pol):
    with pytest.raises(ValueError, match="scope must be"):
        pol.set_metric("galaxy", "x", "sec.fips", False)


def test_a_host_or_env_policy_needs_a_target(pol):
    for scope in ("host", "env"):
        with pytest.raises(ValueError, match="needs a target"):
            pol.set_metric(scope, "", "sec.fips", False)


def test_rubbish_on_disk_does_not_take_the_console_down(pol, tmp_path):
    (tmp_path / "webgui_posture_policy.json").write_text("{not json")
    assert all(v["on"] for v in pol.effective(host="h1").values())


def test_a_metric_that_left_the_catalogue_is_dropped_on_read(pol, tmp_path):
    """An old file from a build that had a metric this one does not must not
    resurrect it or crash the read."""
    (tmp_path / "webgui_posture_policy.json").write_text(json.dumps(
        {"fleet": {"sec.fips": False, "gone.away": False}, "env": {}, "host": {}}))
    stored = pol.read()
    assert stored["fleet"] == {"sec.fips": False}


# ------------------------------------------------------------- the verdict

def test_a_metric_nobody_watches_cannot_make_a_host_critical(pol, monkeypatch):
    """The property that makes this more than a display preference."""
    from webgui import server
    flags = {"firewall_disabled": True}
    before = server._host_critical_reasons(flags, "h1", "prod", [])
    assert before, "the test is meaningless if the host was not critical to begin with"

    pol.set_metric("fleet", None, "fw.active", False)
    after = server._host_critical_reasons(flags, "h1", "prod", [])
    assert after == [], f"a metric switched off still made the host critical: {after}"


def test_switching_it_off_for_one_host_leaves_the_others_critical(pol):
    from webgui import server
    flags = {"ssh_root_login": True}
    pol.set_metric("host", "jump-1", "ssh.permit_root_login", False)
    assert server._host_critical_reasons(flags, "jump-1", "dmz", []) == []
    assert server._host_critical_reasons(flags, "db-1", "dmz", []), (
        "switching a metric off on one host silenced it on another")


def test_half_a_signal_switched_off_still_fires(pol):
    """risky_accounts is backed by UID-0 count AND empty-password count.
    Somebody who stopped watching duplicate root accounts has not thereby said
    empty passwords are fine, and erring towards still flagging is the safe
    direction for a signal that marks a host critical."""
    from webgui import server
    flags = {"risky_accounts": True}
    pol.set_metric("fleet", None, "users.uid0_count", False)
    assert server._host_critical_reasons(flags, "h1", "prod", []), (
        "half the metrics behind a critical signal were switched off and it "
        "stopped firing")

    pol.set_metric("fleet", None, "users.empty_pw_count", False)
    assert server._host_critical_reasons(flags, "h1", "prod", []) == []


def test_a_policy_that_cannot_be_read_judges_everything(pol, monkeypatch):
    """An unreadable config must not quietly make a fleet look healthy."""
    from webgui import server, posture_policy
    def boom(*a, **k):
        raise OSError("the volume is gone")
    monkeypatch.setattr(posture_policy, "disabled_signals", boom)
    assert server._host_critical_reasons({"firewall_disabled": True}, "h1", "p", [])


def test_a_suppression_still_works_on_a_metric_that_is_watched(pol):
    """The two mechanisms are independent and must stay that way."""
    from webgui import server
    flags = {"ssh_root_login": True}
    supps = [{"key": "ssh_root_login", "scope": "host", "target": "jump-1"}]
    assert server._host_critical_reasons(flags, "jump-1", "dmz", supps) == []
    assert server._host_critical_reasons(flags, "db-1", "dmz", supps)


# -------------------------------------------------------------- the catalogue

def _spa_keys():
    src = (HERE / "webgui" / "frontend" / "src" / "views" / "HostDetail.jsx").read_text()
    blk = src[src.index("const SECTIONS = ["):]
    blk = blk[:blk.index("\n];")]
    return set(re.findall(r'"([a-z0-9_]+\.[a-z0-9_]+)":\s*"', blk))


def test_the_server_catalogue_and_the_dashboard_agree(pol):
    """The duplication this whole design rests on.

    The sections and labels live in the SPA because that is where they are
    rendered; the server needs the same list to validate a policy and to decide
    whether a disabled metric should still make a host critical. The moment one
    grows a metric the other has not heard of, a policy written against it does
    nothing and nobody is told.
    """
    spa, server_side = _spa_keys(), set(pol.ALL_KEYS)
    assert spa == server_side, (
        "the dashboard and posture_policy.py disagree about the metrics — "
        f"only in the SPA: {sorted(spa - server_side)}; "
        f"only on the server: {sorted(server_side - spa)}")


def test_every_signal_is_backed_by_metrics_that_exist(pol):
    """A signal mapped to a metric the dashboard does not have can never be
    switched off, because nobody can turn off a row that is not there. Written
    the wrong way round first -- fw.failed_to_start is in the SPA's suppression
    map but has no row of its own -- and this is what found it."""
    for signal, keys in pol.SIGNALS.items():
        assert keys, f"{signal} is backed by nothing"
        for key in keys:
            assert key in pol.ALL_KEYS, (
                f"{signal} is backed by {key}, which is not a metric on the "
                "dashboard, so no policy can ever switch it off")


def test_every_signal_the_policy_maps_is_one_the_dashboard_can_flag(pol):
    """And a signal the server never treats as critical is a policy entry that
    changes no verdict."""
    from webgui import server
    for signal in pol.SIGNALS:
        assert signal in server._CRITICAL_POSTURE_LABELS, (
            f"{signal} is not a critical signal, so the metrics behind it "
            "change nothing about any verdict")


def test_every_critical_signal_can_be_switched_off(pol):
    """The other direction: a signal that can make a host critical but has no
    metric behind it cannot be scoped out, and an operator would have no way to
    say they do not care about it."""
    from webgui import server
    missing = set(server._CRITICAL_POSTURE_LABELS) - set(pol.SIGNALS)
    assert not missing, (
        f"these can make a host critical and no metric maps to them, so no "
        f"policy can switch them off: {sorted(missing)}")
