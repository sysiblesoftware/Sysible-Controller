"""The controller notices its own address died, and moves onto the live one.

The failure this exists for: the host's network dropped, it came back on a
different subnet, and the controller went on advertising the dead address. The
check that should have caught it (db.get_controller_config's `ip_stale`) cannot
fire in a container, because detect_local_ips() there returns only
SYSIBLE_CONTROLLER_ADDR — baked in at create time with the old address — so the
saved IP always equals "detected".

These cover the policy, which is where the risk is. Healing onto the wrong
address strands every agent at once, so the bar for replacing one is deliberately
high, and most of this file is about refusing to move.
"""
import time

import pytest

from backend import self_address as sa


def _seen(store, addr, peers, count, first_offset, last_offset, now):
    store[addr] = {"first": now - first_offset, "last": now - last_offset,
                   "count": count, "peers": list(peers)}


def _earned(store, addr, now, last=0):
    """A candidate that clears every bar."""
    _seen(store, addr, [f"10.9.0.{i}" for i in range(sa.MIN_SOURCES)],
          sa.MIN_SIGHTINGS, sa.MIN_SPREAD + 60, last, now)


# ----------------------------------------------------------------- normalising
@pytest.mark.parametrize("raw,want", [
    ("192.168.1.40", "192.168.1.40"),
    ("192.168.1.40:9000", "192.168.1.40"),
    ("[2001:db8::5]:9000", "2001:db8::5"),
    ("2001:db8::5", "2001:db8::5"),
    ("controller.example.com", ""),      # a name is never an address here
    ("controller.example.com:9000", ""),
    ("", ""),
])
def test_only_ip_literals_are_addresses(raw, want):
    assert sa._normalise(raw) == want


def test_a_hostname_can_never_become_the_advertised_address():
    """Bundles are IP-only by design (agent_bundle): a name assumes DNS is set up
    on every managed host. Healing onto one would reintroduce exactly that."""
    store = {}
    sa.observe(store, "controller.example.com", "10.0.0.1")
    assert store == {}


@pytest.mark.parametrize("addr,ok", [
    ("192.168.1.40", True),     # LAN
    ("203.0.113.9", True),      # public / NAT front door
    ("127.0.0.1", False),       # the operator on the box itself
    ("169.254.12.3", False),    # DHCP failed — the fault we are recovering from
    ("0.0.0.0", False),
    ("224.0.0.1", False),
])
def test_what_counts_as_reachable_by_the_fleet(addr, ok):
    assert sa.is_routable_for_fleet(addr) is ok


def test_link_local_is_never_a_candidate():
    """A 169.254 address means DHCP failed. Moving onto it would turn a
    recoverable outage into an unreachable controller."""
    now = time.time()
    store = {}
    for i in range(sa.MIN_SIGHTINGS):
        sa.observe(store, "169.254.1.7", f"10.9.0.{i % 4}", now=now)
    assert store == {}


# --------------------------------------------------------------------- holding
def test_a_live_address_is_left_alone():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 3, 600, 30, now)
    v = sa.assess(store, "192.168.1.22", now=now)
    assert v["stale"] is False and v["candidate"] == ""


def test_silence_alone_does_not_move_the_address():
    """The controller may simply be idle — nobody has asked it anything. Nothing
    may be replaced until something else has demonstrably answered."""
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 9000, sa.STALE_AFTER + 60, now)
    v = sa.assess(store, "192.168.1.22", now=now)
    assert v["stale"] is True
    assert v["candidate"] == "", v["reason"]


def test_one_stray_request_cannot_move_the_address():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 9000, sa.STALE_AFTER + 60, now)
    _seen(store, "192.168.1.40", ["10.0.0.9"], 1, 0, 0, now)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == ""


def test_one_chatty_client_is_one_opinion_not_fifty():
    """A single host retrying in a loop clears MIN_SIGHTINGS on its own. Distinct
    peers are what make it evidence."""
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 9000, sa.STALE_AFTER + 60, now)
    _seen(store, "192.168.1.40", ["10.0.0.9"], sa.MIN_SIGHTINGS * 5,
          sa.MIN_SPREAD + 60, 0, now)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == ""


def test_a_brief_burst_is_not_enough():
    """Seen often, by several peers, but all inside a few seconds — that is one
    event, not a settled new address."""
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 9000, sa.STALE_AFTER + 60, now)
    _seen(store, "192.168.1.40", ["10.0.0.9", "10.0.0.10"], sa.MIN_SIGHTINGS * 3,
          sa.MIN_SPREAD - 30, 0, now)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == ""


def test_a_candidate_that_has_itself_gone_quiet_is_not_used():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 99999, sa.STALE_AFTER + 60, now)
    _earned(store, "192.168.1.40", now, last=sa.STALE_AFTER + 120)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == ""


def test_nothing_happens_when_no_address_is_advertised():
    now = time.time()
    store = {}
    _earned(store, "192.168.1.40", now)
    v = sa.assess(store, "", now=now)
    assert v["stale"] is False and v["candidate"] == ""


# --------------------------------------------------------------------- moving
def test_it_moves_once_a_candidate_has_earned_it():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 99999, sa.STALE_AFTER + 60, now)
    _earned(store, "192.168.1.40", now)
    v = sa.assess(store, "192.168.1.22", now=now)
    assert v["stale"] is True
    assert v["candidate"] == "192.168.1.40", v["reason"]
    assert "192.168.1.40" in v["reason"] and "192.168.1.22" in v["reason"]


def test_an_address_never_seen_at_all_still_needs_a_real_candidate():
    """First boot after the address was typed in by hand: it has no sighting. That
    is not evidence it is dead, so the same bar applies to replacing it."""
    now = time.time()
    store = {}
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == ""
    _earned(store, "192.168.1.40", now)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == "192.168.1.40"


def test_the_busiest_qualifying_candidate_wins():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 50, 99999, sa.STALE_AFTER + 60, now)
    _earned(store, "192.168.1.40", now)
    _seen(store, "10.1.1.7", ["10.0.0.9", "10.0.0.10"], sa.MIN_SIGHTINGS * 9,
          sa.MIN_SPREAD + 600, 0, now)
    assert sa.assess(store, "192.168.1.22", now=now)["candidate"] == "10.1.1.7"


# ------------------------------------------------------------------ the tally
def test_observing_counts_sightings_and_distinct_peers():
    now = time.time()
    store = {}
    for i in range(5):
        sa.observe(store, "192.168.1.40:9000", "10.0.0.1", now=now)
    sa.observe(store, "192.168.1.40", "10.0.0.2", now=now)
    assert store["192.168.1.40"]["count"] == 6
    assert store["192.168.1.40"]["peers"] == ["10.0.0.1", "10.0.0.2"]


def test_the_tally_is_bounded():
    """A controller reached through many addresses, or scanned, must not grow this
    without limit — it is persisted on every cycle."""
    now = time.time()
    store = {}
    for i in range(sa.MAX_TRACKED + 40):
        sa.observe(store, f"10.{i // 256}.{i % 256}.5", "10.0.0.1", now=now + i)
    assert len(store) <= sa.MAX_TRACKED
    for i in range(30):
        sa.observe(store, "192.168.1.40", f"10.0.0.{i}", now=now)
    assert len(store["192.168.1.40"]["peers"]) <= 16


def test_old_sightings_are_forgotten():
    now = time.time()
    store = {}
    _seen(store, "192.168.1.22", ["10.0.0.5"], 5, 0, sa.FORGET_AFTER + 60, now)
    _seen(store, "192.168.1.40", ["10.0.0.5"], 5, 0, 10, now)
    sa.prune(store, now=now)
    assert list(store) == ["192.168.1.40"]


# ------------------------------------------------------- against the real thing
class _TLS:
    """Stands in for backend.tls_manager.

    The method names track the real module's. They used to be
    current_is_self_signed / regenerate_self_signed, and both changed with the
    local CA: a certificate the controller issues is no longer self-signed (the
    CA signs it), so the question every caller was really asking -- "is this ours
    to replace, or the operator's?" -- got its own name.

    A stand-in whose surface drifts from the real module is worse than none: it
    goes on passing while production raises AttributeError.
    """
    def __init__(self, self_signed=True, fail=False):
        # `self_signed=False` means "an operator installed a PKI certificate".
        self._ours, self._fail, self.calls = self_signed, fail, []

    def current_is_ours_to_reissue(self):
        return self._ours

    def reissue_server_cert(self, hostnames=None, ips=None, days=None):
        if self._fail:
            raise RuntimeError("no key material")
        self.calls.append({"hostnames": hostnames, "ips": ips})
        return {"ok": True}


def test_healing_writes_the_new_address_and_reissues_the_certificate():
    from backend import db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)
    tls = _TLS()

    out = sa.heal(db, tls, db.get_controller_config(), "192.168.1.40")

    assert out["healed"] is True
    assert db.get_controller_config()["ip"] == "192.168.1.40"
    assert tls.calls == [{"hostnames": ["localhost"], "ips": ["192.168.1.40"]}]


def test_a_failed_reissue_leaves_the_address_alone():
    """Advertising an address the certificate does not name is worse than the dead
    one: every agent then fails the TLS check instead of just dialling nowhere."""
    from backend import db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)

    out = sa.heal(db, _TLS(fail=True), db.get_controller_config(), "192.168.1.40")

    assert out["healed"] is False
    assert db.get_controller_config()["ip"] == "192.168.1.22"
    assert "could not reissue TLS" in out["note"]


def test_an_operator_installed_certificate_is_never_silently_replaced():
    from backend import db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)
    tls = _TLS(self_signed=False)

    out = sa.heal(db, tls, db.get_controller_config(), "192.168.1.40")

    assert out["healed"] is True
    assert tls.calls == [], "it reissued a certificate the operator installed"
    assert "reissue it for 192.168.1.40" in out["note"]


def test_the_tally_survives_a_restart():
    from backend import db
    db.init_db()
    store = {}
    sa.observe(store, "192.168.1.40", "10.0.0.1")
    sa.save(db, store)
    assert sa.load(db)["192.168.1.40"]["count"] == 1


def test_the_console_is_told_what_the_fleet_is_reaching_us_at(controller, superuser_headers):
    """A request through the API is itself a sighting, and the config endpoint
    reports it — so an operator can see the drift before anything moves."""
    from backend import app as app_mod
    app_mod._addr_sightings.clear()

    controller.get("/controller-config", headers={**superuser_headers,
                                                  "Host": "192.168.1.40:9000",
                                                  "X-Forwarded-For": "10.0.0.9"})
    body = controller.get("/controller-config", headers={**superuser_headers,
                                                         "Host": "192.168.1.40:9000",
                                                         "X-Forwarded-For": "10.0.0.9"}).json()

    seen = {o["address"] for o in body["observed_addresses"]}
    assert "192.168.1.40" in seen, body["observed_addresses"]
    assert body["address_repair"] is None


def test_the_stand_in_matches_the_real_tls_module():
    """A stand-in that drifts from the real module is worse than no stand-in.

    heal() calls two things on whatever `tls` it is handed. When those were
    renamed for the local CA (current_is_self_signed -> current_is_ours_to_reissue,
    regenerate_self_signed -> reissue_server_cert) this class still answered the
    OLD names, so every test here went on passing while production raised
    AttributeError on the real module. Found by the full suite, not by these.
    """
    from backend import tls_manager
    for name in ("current_is_ours_to_reissue", "reissue_server_cert"):
        assert hasattr(_TLS, name), "the stand-in is missing %s" % name
        assert hasattr(tls_manager, name), \
            "%s is gone from tls_manager; heal() will raise on the real module" % name


def test_the_note_does_not_call_the_new_certificate_self_signed():
    """It is signed by the local CA, and the fleet's pins survive it. Calling it
    self-signed would send the operator off to re-pin four hosts for nothing."""
    from backend import db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)
    out = sa.heal(db, _TLS(), db.get_controller_config(), "192.168.1.40")
    assert out["healed"] is True
    assert "reissued for 192.168.1.40" in out["note"], out["note"]
    assert "self-signed" not in out["note"].lower(), out["note"]


# ------------------------------------------- one pass of the watch, both ways
def _pass(monkeypatch, *, self_repair, tls=None):
    """Run ONE pass of the address watch against a real db and a stand-in tls."""
    from backend import app as app_mod, db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)
    monkeypatch.setattr(app_mod, "_ADDR_SELF_REPAIR", self_repair)
    # ONE stand-in, patched over the real module: the pass reaches tls_manager
    # by import, not by argument, so this is the only way in -- and both calls
    # have to land on the same object or `calls` records half of them.
    tls = tls or _TLS()
    monkeypatch.setattr("backend.tls_manager.current_is_ours_to_reissue",
                        tls.current_is_ours_to_reissue, raising=False)
    monkeypatch.setattr("backend.tls_manager.reissue_server_cert",
                        tls.reissue_server_cert, raising=False)
    app_mod._addr_sightings.clear()
    app_mod._addr_last_heal.clear()
    _earned(app_mod._addr_sightings, "192.168.1.40", time.time())
    app_mod._address_watch_pass()
    return dict(app_mod._addr_last_heal)


def test_a_pass_that_moves_the_address_records_it_for_the_console(monkeypatch):
    out = _pass(monkeypatch, self_repair=True)
    assert out.get("healed") is True, out
    assert out.get("old") == "192.168.1.22" and out.get("new") == "192.168.1.40", out
    assert out.get("reason"), "nothing says why it moved: %r" % (out,)
    assert out.get("at"), "no timestamp on the move: %r" % (out,)


def test_self_repair_off_still_tells_the_console_what_it_saw(monkeypatch):
    """Switching the repair off switches off the REPAIR, not the reporting.

    `SYSIBLE_ADDRESS_SELF_REPAIR=0` is for a controller deliberately advertised
    at an address it is never dialled on. The operator who set it still needs to
    know when the fleet moved -- otherwise the one setting that says "leave my
    address alone" also makes a real drift invisible.
    """
    from backend import db
    out = _pass(monkeypatch, self_repair=False)

    assert out.get("healed") is False, out
    assert out.get("new") == "192.168.1.40", out
    assert db.get_controller_config()["ip"] == "192.168.1.22", \
        "self-repair is off and the address moved anyway"


def test_self_repair_off_says_why_and_not_just_that_it_is_off(monkeypatch):
    """The console prints this verbatim. "Your configured address is wrong",
    with no evidence behind it, is an assertion an operator cannot check -- and
    the evidence was being written to the service log only."""
    out = _pass(monkeypatch, self_repair=False)
    assert out.get("reason"), (
        "the drift was reported with no reason; the evidence for it only "
        "reached the service log: %r" % (out,))
    assert out.get("note") == "self-repair is off", out


def test_a_pass_in_all_mode_leaves_everything_alone(monkeypatch):
    from backend import app as app_mod, db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "all", 9000)
    monkeypatch.setattr(app_mod, "_ADDR_SELF_REPAIR", True)
    app_mod._addr_sightings.clear(); app_mod._addr_last_heal.clear()
    _earned(app_mod._addr_sightings, "192.168.1.40", time.time())

    app_mod._address_watch_pass()

    assert app_mod._addr_last_heal == {}, (
        "'all' mode re-resolves on every bundle; nothing should be moved or "
        "reported: %r" % (app_mod._addr_last_heal,))


def test_a_failed_reissue_is_marked_as_blocked_not_merely_unhealed(monkeypatch):
    """"Tried and could not" and "did not try" both come back healed=False.

    The console renders them differently -- one is a controller now advertising
    an address the fleet cannot reach it at, the other is an operator's
    deliberate setting -- so it needs something to tell them apart that is not
    the prose of the note.
    """
    from backend import db
    db.init_db()
    db.set_controller_config("", "192.168.1.22", "ip", 9000)

    out = sa.heal(db, _TLS(fail=True), db.get_controller_config(), "192.168.1.40")

    assert out["healed"] is False
    assert out.get("blocked") is True, (
        "a failed reissue is indistinguishable from self-repair being off: %r" % (out,))
    assert db.get_controller_config()["ip"] == "192.168.1.22"


def test_self_repair_off_is_not_marked_as_blocked(monkeypatch):
    out = _pass(monkeypatch, self_repair=False)
    assert not out.get("blocked"), (
        "self-repair being off is a setting, not a failure; marking it blocked "
        "would put a stuck-controller warning on a healthy one: %r" % (out,))


# ------------------------------------- stranded: dead address, no replacement
def _stranded_pass(monkeypatch, *, advertised="192.168.8.135", agents=3,
                   sightings=None):
    """A pass where the advertised address is silent and nothing has earned it.

    `sightings` is what the fleet HAS been reaching, if anything -- by default
    nothing at all, which is what a fleet pinned to one dead literal IP looks
    like from inside the controller.
    """
    from backend import app as app_mod, db
    db.init_db()
    db.set_controller_config("", advertised, "ip", 9000)
    monkeypatch.setattr(app_mod, "_ADDR_SELF_REPAIR", True)
    monkeypatch.setattr(db, "list_agents",
                        lambda: [{"host_id": f"h{i}", "revoked": False}
                                 for i in range(agents)])
    app_mod._addr_sightings.clear()
    app_mod._addr_last_heal.clear()
    for addr, peer in (sightings or []):
        sa.observe(app_mod._addr_sightings, addr, peer)
    app_mod._address_watch_pass()
    return dict(app_mod._addr_last_heal)


def test_a_dead_address_with_no_candidate_is_recorded_anyway(monkeypatch):
    """The hole this closes.

    assess() only names a candidate an address has EARNED -- MIN_SIGHTINGS from
    MIN_SOURCES peers over MIN_SPREAD. When the whole fleet is pinned to one
    literal IP and the controller's host reboots onto a different lease, nothing
    reaches the controller at all, so no candidate can ever be earned and the
    pass returned here having recorded nothing. The console then showed an empty
    panel in the exact situation it was written to describe.
    """
    out = _stranded_pass(monkeypatch)

    assert out.get("stranded") is True, (
        "the advertised address is reaching nobody and nothing was recorded for "
        "the console: %r" % (out,))
    assert out.get("old") == "192.168.8.135", out
    assert out.get("healed") is False and not out.get("new"), (
        "nothing moved and there is nothing to move to: %r" % (out,))
    assert out.get("reason"), "no evidence recorded: %r" % (out,)


def test_a_stranded_report_says_how_much_of_the_fleet_is_on_it(monkeypatch):
    out = _stranded_pass(monkeypatch, agents=12)
    assert out.get("enrolled") == 12, (
        "the console cannot say how many hosts this strands: %r" % (out,))


def test_a_controller_with_no_agents_yet_is_not_stranded(monkeypatch):
    """Silence from nobody is not evidence of anything.

    A controller waiting for its first enrollment has never told a single host
    to dial it, so its address not being reached says nothing at all. A standing
    warning from the moment of install is how a real one gets ignored.
    """
    out = _stranded_pass(monkeypatch, agents=0)
    assert out == {}, (
        "a fresh controller with no agents is being warned about: %r" % (out,))


def test_a_live_address_is_never_reported_as_stranded(monkeypatch):
    """The advertised address being reached is the whole no-op case."""
    from backend import app as app_mod
    now = time.time()
    out = _stranded_pass(monkeypatch, sightings=[])
    assert out.get("stranded") is True       # baseline: silent

    # Now let it be reached, and run another pass.
    app_mod._addr_last_heal.clear()
    sa.observe(app_mod._addr_sightings, "192.168.8.135", "10.0.0.7", now=now)
    app_mod._address_watch_pass()
    assert app_mod._addr_last_heal == {}, (
        "the address is being reached and the console is still being told it is "
        "stranded: %r" % (app_mod._addr_last_heal,))


def test_the_warning_clears_once_the_address_is_reached_again(monkeypatch):
    """A stranded report is a CURRENT condition, not history.

    A completed move stays on the panel -- the operator still has agents to
    repoint afterwards. "Nothing is reaching you" must not: once the fleet is
    back, a warning saying it is not is worse than no warning at all.
    """
    from backend import app as app_mod
    _stranded_pass(monkeypatch)
    assert app_mod._addr_last_heal.get("stranded") is True

    sa.observe(app_mod._addr_sightings, "192.168.8.135", "10.0.0.7",
               now=time.time())
    app_mod._address_watch_pass()

    assert app_mod._addr_last_heal == {}, (
        "the fleet is back and the panel still says nothing is reaching us: %r"
        % (app_mod._addr_last_heal,))


def test_a_completed_move_is_not_cleared_by_a_later_healthy_pass(monkeypatch):
    """The other half of the rule above, and the one easy to break with it.

    After a move the new address IS being reached, so every later pass takes the
    not-stale branch. If that branch cleared the record, the "we moved you, your
    agents still dial the old address" notice would last one minute -- and the
    whole point of it is that it is read later.
    """
    from backend import app as app_mod
    out = _pass(monkeypatch, self_repair=True)
    assert out.get("healed") is True

    moved_to = out["new"]
    sa.observe(app_mod._addr_sightings, moved_to, "10.0.0.7", now=time.time())
    app_mod._address_watch_pass()

    assert app_mod._addr_last_heal.get("healed") is True, (
        "the record of the move was wiped by a healthy pass: %r"
        % (app_mod._addr_last_heal,))


def test_a_standing_stranded_report_does_not_keep_resetting_its_clock(monkeypatch):
    """The timestamp should say when the fleet went quiet, not when the watch
    last ran. A clock that reads "a moment ago" every minute tells an operator
    nothing about how long this has been true."""
    from backend import app as app_mod
    first = _stranded_pass(monkeypatch)
    app_mod._address_watch_pass()
    assert dict(app_mod._addr_last_heal)["at"] == first["at"], (
        "the stranded timestamp moved on a pass that found nothing new")
