"""A bridge must forward as soon as it is built, and the NIC it swallows must
not be left being fought over.

Both halves of this were found while diagnosing "my hypervisor isn't getting an
IP after patching", and neither was that bug. They are what the bridge builder
does on a good day.

ONE: NetworkManager's defaults are stp=yes and forward-delay=15
(NM_BRIDGE_STP_DEF, NM_BRIDGE_FORWARD_DELAY_DEF). Under kernel STP a port goes
BLOCKING -> LISTENING -> LEARNING -> FORWARDING, one forward delay for each of
the last two (br_forward_delay_timer_expired), so thirty seconds -- and the
kernel raises the BRIDGE device's carrier only in the branch that reaches
FORWARDING. A DHCP client waits on carrier. A bridge built with the defaults is
a bridge with no address for half a minute.

TWO: enslaving eth0 adds a SECOND autoconnect profile for that device. Which
one claims it is then settled by autoconnect-priority, then by which profile
last activated successfully (nm_settings_connection_cmp_autoconnect_priority) --
not by anything anyone configured.

These tests RUN the generated command against a fake nmcli that keeps a real
profile store, rather than reading the command's text, so what is asserted is
what the host would end up with.
"""
import json
import os
import pathlib
import shutil
import subprocess

import pytest

from client import _api_network as api

SHELLS = [s for s in ("sh", "dash", "bash") if shutil.which(s)]

_FAKE_NMCLI = r'''#!/usr/bin/env python3
"""Enough of nmcli to answer the bridge builder, with a profile store."""
import json, os, sys

STORE = os.environ["NM_STORE"]
CALLS = os.environ["NM_CALLS"]

with open(STORE) as fh:
    profiles = json.load(fh)
with open(CALLS, "a") as fh:
    # Empty arguments are rendered as '' rather than vanishing: a test needs to
    # tell `ipv4.gateway ""` (wrong) from no gateway argument at all (right),
    # and a plain join makes those two identical.
    fh.write(" ".join(x if x else "''" for x in sys.argv[1:]) + "\n")

a = sys.argv[1:]

def save():
    with open(STORE, "w") as fh:
        json.dump(profiles, fh)

def find(key):
    for p in profiles:
        if p["uuid"] == key or p["id"] == key:
            return p
    return None

# nmcli -t -f RUNNING general status
if a[:3] == ["-t", "-f", "RUNNING"]:
    print("running"); sys.exit(0)

# nmcli -t -f UUID,DEVICE connection show --active  -> "uuid:device"
if a[:3] == ["-t", "-f", "UUID,DEVICE"]:
    for p in profiles:
        if p.get("active"):
            print("%s:%s" % (p["uuid"], p["iface"]))
    sys.exit(0)

# nmcli -t -f UUID connection show   -> bare uuids, one per line
if a[:3] == ["-t", "-f", "UUID"] and "show" in a:
    for p in profiles:
        print(p["uuid"])
    sys.exit(0)

# nmcli -t -f <property> connection show <uuid>  -> "property:value"
# Real nmcli ESCAPES ':' in terse values as '\:', which is why the builder
# unescapes. The fake does it too, so that path is actually exercised -- an
# IPv6 address is nothing but colons.
if a[0] == "-t" and a[1] == "-f" and ("." in a[2]):
    prop, target = a[2], a[-1]
    p = find(target)
    if p is None:
        sys.exit(10)
    field = {"connection.interface-name": "iface",
             "connection.id": "id",
             "connection.autoconnect": "autoconnect"}.get(prop, prop)
    value = str(p.get(field, ""))
    print("%s:%s" % (prop, value.replace(":", "\\:")))
    sys.exit(0)

if a[:2] == ["connection", "add"]:
    rest = a[2:]
    kv = {}
    i = 0
    while i < len(rest) - 1:
        kv[rest[i]] = rest[i + 1]
        i += 2
    if os.environ.get("NM_ADD_FAILS"):
        sys.stderr.write("fake nmcli: refusing to add\n"); sys.exit(1)
    profiles.append({
        "uuid": "uuid-%d" % (len(profiles) + 1),
        "id": kv.get("con-name", ""),
        "iface": kv.get("ifname", ""),
        "autoconnect": "yes",
        "type": kv.get("type", ""),
        "master": kv.get("master", ""),
        "active": False,
        "ipv4.method": "auto",
        "ipv6.method": "auto",
        "stp": kv.get("bridge.stp", "<unset>"),
        "forward_delay": kv.get("bridge.forward-delay", "<unset>"),
    })
    save(); sys.exit(0)

if a[:2] == ["connection", "modify"]:
    if os.environ.get("NM_MODIFY_FAILS"):
        sys.stderr.write("fake nmcli: cannot modify\n"); sys.exit(1)
    if os.environ.get("NM_IP_MODIFY_FAILS") and any(x.startswith("ipv") for x in a):
        sys.stderr.write("fake nmcli: cannot set addressing\n"); sys.exit(1)
    p = find(a[2])
    if p is None:
        sys.exit(10)
    rest = a[3:]
    if len(rest) % 2:
        sys.stderr.write("fake nmcli: odd property list %r\n" % (rest,)); sys.exit(2)
    for i in range(0, len(rest), 2):
        k, v = rest[i], rest[i + 1]
        p["autoconnect" if k == "connection.autoconnect" else k] = v
    save(); sys.exit(0)

if a[:2] == ["connection", "up"]:
    p = find(a[2])
    if p is None:
        sys.stderr.write("fake nmcli: no such profile\n"); sys.exit(10)
    sys.exit(0)

sys.stderr.write("fake nmcli: unhandled %r\n" % (a,))
sys.exit(2)
'''


@pytest.fixture
def host(tmp_path):
    """A host with a fake nmcli and a real profile store."""
    binx = tmp_path / "bin"
    binx.mkdir()
    (binx / "nmcli").write_text(_FAKE_NMCLI)
    (binx / "nmcli").chmod(0o755)
    store = tmp_path / "profiles.json"
    calls = tmp_path / "calls"
    calls.write_text("")

    class H:
        root = tmp_path

        def given(self, profiles):
            """Profiles already on the host before the bridge is built."""
            store.write_text(json.dumps(profiles))

        def run(self, command, shell="sh", **env):
            if not store.exists():
                self.given([])
            script = tmp_path / "run.sh"
            script.write_text(command)
            return subprocess.run(
                [shell, str(script)], capture_output=True, text=True, timeout=120,
                env={**os.environ,
                     "PATH": f"{binx}:{os.environ['PATH']}",
                     "NM_STORE": str(store), "NM_CALLS": str(calls), **env})

        @property
        def profiles(self):
            return json.loads(store.read_text())

        def profile(self, name):
            for p in self.profiles:
                if p["id"] == name:
                    return p
            raise AssertionError(f"no profile {name!r} in {self.profiles}")

        @property
        def calls(self):
            return calls.read_text()

    return H()


# --------------------------------------------------------------------------
# One: the bridge forwards immediately
# --------------------------------------------------------------------------

def test_a_bridge_is_built_with_spanning_tree_off(host):
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["stp"] == "no", (
        "the bridge was created without turning STP off, so NetworkManager's "
        "default (stp=yes, forward-delay=15) applies and the bridge has no "
        "carrier for ~30s -- long enough for DHCP to give up")


def test_an_operator_who_asks_for_stp_gets_it(host):
    r = host.run(api.cmd_configure_bridge("br0", "eth0", stp="yes"))
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["stp"] == "yes"


def test_stp_on_is_called_out_because_it_costs_half_a_minute(host):
    r = host.run(api.cmd_configure_bridge("br0", "eth0", stp="yes"))
    assert "30 seconds" in r.stderr, (
        "turning STP on delays the bridge carrying traffic by ~30s; say so, "
        f"or the operator diagnoses it as a broken bridge. stderr={r.stderr!r}")


def test_forward_delay_is_left_alone_so_stp_can_be_turned_on_later(host):
    """`stp no` alone already means immediate forwarding -- the kernel
    short-circuits on `stp_enabled == BR_NO_STP || forward_delay == 0`. Setting
    forward-delay 0 as WELL would booby-trap the profile: NM accepts 0 only
    while STP is off (check_range(..., zero=!priv->stp)), so a later
    `bridge.stp yes` would be rejected as out of range <2-30>."""
    host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert host.profile("br0")["forward_delay"] == "<unset>", (
        "forward-delay was set explicitly; with stp already off it buys "
        "nothing and makes a later `bridge.stp yes` fail to verify")


@pytest.mark.parametrize("bad", ["maybe", "1", "on", "true", "-"])
def test_a_bridge_is_not_built_from_an_unrecognised_stp_value(bad):
    with pytest.raises(ValueError, match="Spanning Tree"):
        api.cmd_configure_bridge("br0", "eth0", stp=bad)


def test_a_blank_stp_value_means_off(host):
    host.run(api.cmd_configure_bridge("br0", "eth0", stp="  "))
    assert host.profile("br0")["stp"] == "no"


# --------------------------------------------------------------------------
# Two: nothing else may claim the enslaved NIC
# --------------------------------------------------------------------------

def test_the_profile_that_already_owns_the_nic_stops_starting_itself(host):
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    old = [p for p in host.profiles if p["uuid"] == "uuid-old"][0]
    assert old["autoconnect"] == "no", (
        "the old profile still autoconnects on eth0, so at boot it and the "
        "bridge port are both candidates and NetworkManager picks by "
        "priority-then-timestamp -- the NIC may not join the bridge at all")


def test_the_operator_is_told_which_profile_was_stood_down(host):
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    # Assert on the STAND-DOWN line, not merely on the name appearing in
    # stdout: the addressing step reports the same profile when it says whose
    # address it moved, so the bare name stopped being evidence that this
    # message named it. Mutation-tested -- blanking the name out of the
    # stand-down message passed while this looked at stdout as a whole.
    lines = [ln for ln in r.stdout.splitlines() if "also starts itself on" in ln]
    assert lines, f"no stand-down message at all: {r.stdout!r}"
    assert any("Wired connection 1" in ln for ln in lines), (
        f"disabled a profile without saying which one: {lines!r}")


def test_the_old_profile_is_kept_not_deleted(host):
    """It holds their addressing, and they may want it back if the bridge
    goes away. Reversible beats tidy."""
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert any(p["uuid"] == "uuid-old" for p in host.profiles), \
        "the pre-existing profile was deleted rather than just disabled"


def test_the_new_slave_profile_does_not_disable_itself(host):
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert host.profile("eth0-bridge-slave")["autoconnect"] == "yes", (
        "the bridge port turned its OWN autoconnect off, so the NIC will not "
        "join the bridge at boot at all")


def test_a_profile_on_another_nic_is_not_touched(host):
    host.given([{"uuid": "uuid-other", "id": "office-wifi", "iface": "wlan0",
                 "autoconnect": "yes", "type": "wifi", "master": ""}])
    host.run(api.cmd_configure_bridge("br0", "eth0"))
    other = [p for p in host.profiles if p["uuid"] == "uuid-other"][0]
    assert other["autoconnect"] == "yes", \
        "an unrelated interface's profile was disabled"


def test_a_profile_that_already_does_not_autoconnect_is_left_alone(host):
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "no", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert "uuid-old connection.autoconnect" not in host.calls, \
        "a profile that was already disabled was modified again"
    # Narrowed from `"Wired connection 1" not in stdout`: the addressing step
    # legitimately names the same profile when it reports what it inherited,
    # so the profile's NAME is no proxy for the claim. Assert the claim.
    assert "also starts itself on" not in r.stdout, \
        "claimed to stand down a profile that was not autoconnecting"


def test_every_enslaved_nic_gets_its_own_rival_stood_down(host):
    host.given([
        {"uuid": "uuid-a", "id": "wired-a", "iface": "eth0",
         "autoconnect": "yes", "type": "ethernet", "master": ""},
        {"uuid": "uuid-b", "id": "wired-b", "iface": "eth1",
         "autoconnect": "yes", "type": "ethernet", "master": ""},
    ])
    r = host.run(api.cmd_configure_bridge("br0", "eth0 eth1"))
    assert r.returncode == 0, r.stderr
    for u in ("uuid-a", "uuid-b"):
        p = [x for x in host.profiles if x["uuid"] == u][0]
        assert p["autoconnect"] == "no", f"{u} still autoconnects"


def test_a_bond_deconflicts_its_slaves_too(host):
    """cmd_configure_bonding shares the slaves helper, so it inherits this.
    A bond has the same problem for the same reason."""
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bonding("bond0", "active-backup", "eth0"))
    assert r.returncode == 0, r.stderr
    old = [p for p in host.profiles if p["uuid"] == "uuid-old"][0]
    assert old["autoconnect"] == "no", \
        "the bond left the old profile autoconnecting on its slave NIC"


def test_a_nic_that_cannot_be_stood_down_does_not_abort_the_bridge(host):
    """Half a bridge is worse than a bridge with a warning on it."""
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"), NM_MODIFY_FAILS="1")
    assert r.returncode == 0, (
        f"the whole bridge build aborted because one profile could not be "
        f"modified. stderr={r.stderr!r}")
    assert "connection up br0" in host.calls, "the bridge was never brought up"
    assert "may still race" in r.stderr, \
        "failed silently -- the operator has no idea the race is still there"


# --------------------------------------------------------------------------
# Three: the bridge keeps the address the NIC was using
# --------------------------------------------------------------------------

def _static_eth0(**extra):
    p = {"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
         "autoconnect": "yes", "type": "ethernet", "master": "", "active": True,
         "ipv4.method": "manual", "ipv4.addresses": "192.168.1.10/24",
         "ipv4.gateway": "192.168.1.1", "ipv4.dns": "192.168.1.1,9.9.9.9",
         "ipv6.method": "auto"}
    p.update(extra)
    return [p]


def test_a_static_address_moves_onto_the_bridge(host):
    """`nmcli connection add type bridge` leaves ipv4.method at `auto`. Enslave
    the NIC holding 192.168.1.10 and the host comes up asking for a lease that
    nothing answers -- the reported symptom, from a different cause."""
    host.given(_static_eth0())
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    br = host.profile("br0")
    assert br["ipv4.method"] == "manual", (
        "the bridge was left on DHCP while the NIC it swallowed had a static "
        "address -- this host loses its address at the next boot")
    assert br["ipv4.addresses"] == "192.168.1.10/24"


def test_the_gateway_and_dns_come_with_it(host):
    """An address with no gateway is a host that is up and unreachable."""
    host.given(_static_eth0())
    host.run(api.cmd_configure_bridge("br0", "eth0"))
    br = host.profile("br0")
    assert br["ipv4.gateway"] == "192.168.1.1", "the default route was left behind"
    assert br["ipv4.dns"] == "192.168.1.1,9.9.9.9", "DNS was left behind"


def test_the_operator_is_told_the_address_moved(host):
    host.given(_static_eth0())
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert "192.168.1.10/24" in r.stdout, \
        f"moved the host's address without saying so: {r.stdout!r}"


def test_a_dhcp_host_is_left_on_dhcp(host):
    host.given(_static_eth0(**{"ipv4.method": "auto", "ipv4.addresses": "",
                               "ipv4.gateway": "", "ipv4.dns": ""}))
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["ipv4.method"] == "auto", \
        "a DHCP host was pinned to a static address"


def test_an_empty_gateway_is_not_passed_as_a_blank(host):
    """`ipv4.gateway ""` is not the same as not setting it."""
    host.given(_static_eth0(**{"ipv4.gateway": "", "ipv4.dns": ""}))
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert host.profile("br0").get("ipv4.gateway", "") == "", r.stdout
    assert "ipv4.gateway ''" not in host.calls, (
        "passed an empty gateway rather than omitting it; nmcli would store a "
        f"blank default route. calls={host.calls!r}")


def test_a_static_ipv6_address_moves_too_colons_and_all(host):
    """IPv6 is the reason the builder unescapes terse output at all: nmcli
    escapes ':' in values as '\\:', and an IPv6 address is nothing but colons.
    The fake nmcli escapes the same way, so this exercises that path."""
    host.given(_static_eth0(**{"ipv6.method": "manual",
                               "ipv6.addresses": "fd00::10/64",
                               "ipv6.gateway": "fd00::1"}))
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    br = host.profile("br0")
    assert br["ipv6.addresses"] == "fd00::10/64", (
        f"the IPv6 address came through mangled: {br.get('ipv6.addresses')!r} -- "
        "terse output escapes its colons and they have to be put back")
    assert br["ipv6.gateway"] == "fd00::1"


# --- the failure modes, which are the point of doing this first -------------

def test_a_host_is_never_silently_dropped_onto_dhcp(host):
    """If the address cannot be applied, STOP. The ordering is the safety
    property: this runs before any slave profile exists, so aborting leaves the
    NIC with its old profile and the host still reachable."""
    host.given(_static_eth0())
    r = host.run(api.cmd_configure_bridge("br0", "eth0"), NM_IP_MODIFY_FAILS="1")
    assert r.returncode != 0, (
        "the address could not be moved and the command carried on anyway; "
        "the host would come up on DHCP with no address")
    assert "connection add type ethernet" not in host.calls, (
        "the NIC was enslaved even though the bridge had no address -- abort "
        "BEFORE touching the NIC or the host goes away")
    assert "connection up br0" not in host.calls, \
        "brought the bridge up with no address on it"


def test_an_unreadable_static_address_stops_the_build(host):
    host.given(_static_eth0(**{"ipv4.addresses": ""}))
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode != 0, \
        "a profile claiming manual addressing with no address read as fine"
    assert "lose its address" in r.stderr, r.stderr
    assert "connection add type ethernet" not in host.calls, \
        "enslaved the NIC anyway"


def test_a_nic_with_no_profile_at_all_leaves_the_bridge_on_dhcp(host):
    """Nothing is active and nothing names the device, so the device is not
    carrying an address and there is nothing to inherit. Say so, carry on."""
    host.given([])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert "left on DHCP" in r.stderr, r.stderr
    assert host.profile("br0")["ipv4.method"] == "auto"


def test_an_inactive_profile_naming_the_nic_is_still_used(host):
    """Fallback path: nothing is up on eth0, but a profile names it."""
    host.given(_static_eth0(active=False))
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["ipv4.addresses"] == "192.168.1.10/24", \
        "ignored the only profile that configures this NIC"


def test_the_address_is_read_before_the_nic_is_touched(host):
    """Ordering, asserted directly rather than inferred. Everything that could
    disturb the NIC must come after the addressing is settled."""
    host.given(_static_eth0())
    r = host.run(api.cmd_configure_bridge("br0", "eth0"))
    assert r.returncode == 0, r.stderr
    calls = host.calls.splitlines()
    first_ip = next(i for i, c in enumerate(calls) if "ipv4.method manual" in c)
    first_touch = next(i for i, c in enumerate(calls)
                       if "add type ethernet" in c or "connection up" in c)
    assert first_ip < first_touch, (
        "the NIC was touched before the bridge had its address; if the address "
        f"step then fails the host is already gone. calls={calls}")


def test_the_address_moves_for_a_bond_as_well(host):
    host.given(_static_eth0())
    r = host.run(api.cmd_configure_bonding("bond0", "active-backup", "eth0"))
    assert r.returncode == 0, r.stderr
    # Bonds do not go through the bridge builder, so this records what is and
    # is not true today rather than asserting the bond inherits anything.
    assert host.profile("bond0")["ipv4.method"] == "auto", (
        "cmd_configure_bonding has grown address inheritance -- good, but this "
        "test pinned that it had none; update it deliberately")


# --------------------------------------------------------------------------
# The console's wiring, not just the builder
# --------------------------------------------------------------------------

def _bridge_action():
    from webgui import actions
    a = actions.get("net_bridge")
    assert a is not None, "the net_bridge action is gone from the registry"
    return a


def test_the_console_offers_the_stp_choice(host):
    """Everything above calls the builder directly, which is why this exists:
    the form can grow a field that the build lambda never passes on, and then
    choosing "yes" in the console silently does nothing. Mutation-tested --
    dropping `stp` from the lambda passed every other test in this file."""
    names = [prm.name for prm in _bridge_action().params]
    assert "stp" in names, f"no STP field on the form; params are {names}"


@pytest.mark.parametrize("choice,expected", [("no", "no"), ("yes", "yes")])
def test_the_choice_made_in_the_console_reaches_the_host(host, choice, expected):
    cmd = _bridge_action().build(
        {"bridge_name": "br0", "slave_ifaces": "eth0", "stp": choice})
    r = host.run(cmd)
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["stp"] == expected, (
        f"the console asked for stp={choice} and the host got "
        f"{host.profile('br0')['stp']!r}")


def test_the_console_defaults_the_bridge_to_stp_off(host):
    """A form submitted without touching the field must still be safe."""
    cmd = _bridge_action().build({"bridge_name": "br0", "slave_ifaces": "eth0"})
    r = host.run(cmd)
    assert r.returncode == 0, r.stderr
    assert host.profile("br0")["stp"] == "no"


# --------------------------------------------------------------------------
# Shape
# --------------------------------------------------------------------------

@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("stp", ["no", "yes"])
def test_the_generated_command_is_valid_shell(shell, stp):
    cmd = api.cmd_configure_bridge("br0", "eth0 eth1", stp=stp)
    r = subprocess.run([shell, "-n"], input=cmd, text=True, capture_output=True)
    assert r.returncode == 0, f"{shell} -n: {r.stderr}"


@pytest.mark.parametrize("shell", SHELLS)
def test_it_still_runs_under_every_shell(shell, host):
    host.given([{"uuid": "uuid-old", "id": "Wired connection 1", "iface": "eth0",
                 "autoconnect": "yes", "type": "ethernet", "master": ""}])
    r = host.run(api.cmd_configure_bridge("br0", "eth0"), shell=shell)
    assert r.returncode == 0, f"{shell}: {r.stderr}"
