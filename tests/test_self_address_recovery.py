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
