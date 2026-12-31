"""NETWORK MANAGEMENT dual-host command builders - split out of
client/api.py to keep individual file sizes manageable. Imported via
`from client._api_network import *` at the bottom of client/api.py.

Two different families of action live here:
  - Diagnostics/monitoring (ping, traceroute, DNS lookups, socket
    inspection, packet capture) only ever read state, so they're built
    straight on standard Linux tools every distro already ships.
  - Everything that actually *changes* a host's network configuration
    (addressing, DHCP/static, DNS, gateway, routing, hostname,
    bonding/teaming/VLANs/bridges, MTU) is standardized on nmcli
    (NetworkManager's CLI) as the one cross-distro backend. A host
    that genuinely isn't running NetworkManager gets a clear, specific
    error instead of a command that silently no-ops - see
    _require_nmcli_fragment().
"""
import json
import re
import shlex


from client._validators import validate_int_range as _validate_int_range


def _require_nmcli_fragment() -> str:
    """Shell fragment that exits with a clear stderr message instead
    of a bare "command not found" if either nmcli itself isn't
    installed, or NetworkManager is installed but not actually
    running. The message is distro-aware: on a host running wicked
    (the SUSE/SLES default) it says so explicitly, since installing
    NetworkManager isn't the only option there."""
    return (
        "if ! command -v nmcli >/dev/null 2>&1; then "
        "if command -v wicked >/dev/null 2>&1 || systemctl is-active --quiet wicked 2>/dev/null; then "
        "echo 'This host uses wicked (the SUSE/SLES default), not NetworkManager, so "
        "the nmcli-based network *configuration* actions do not apply here. Diagnostics "
        "and the read-only views (Show IP Config, List Devices/Connections) still work. "
        "To use these configuration actions, install and enable NetworkManager "
        "(zypper in NetworkManager && systemctl enable --now NetworkManager) - note that "
        "switching the active stack can disrupt connectivity, so do it at the console.' >&2; exit 1; "
        "elif command -v netplan >/dev/null 2>&1; then "
        "echo 'This host uses netplan (the Ubuntu Server default). Configure Static IP "
        "and Configure DHCP support netplan directly - use those actions. The granular "
        "actions (Set DNS / Gateway / MTU / Route on their own) still need NetworkManager "
        "here; install it (apt-get install -y network-manager && systemctl enable --now "
        "NetworkManager) if you need them, noting that switching the active renderer can "
        "disrupt connectivity.' >&2; exit 1; "
        "else "
        "echo 'NetworkManager (nmcli) is not installed on this host - network "
        "configuration here is standardized on NetworkManager, so install/enable "
        "it on this host first.' >&2; exit 1; fi; fi; "
        "if ! nmcli -t -f RUNNING general status 2>/dev/null | grep -q '^running$'; then "
        "echo 'NetworkManager is installed on this host but is not running "
        "(check: systemctl status NetworkManager) - start and enable it before "
        "configuring networking here.' >&2; exit 1; fi; "
    )


def _net_read_fragment(nmcli_inner: str, ip_inner: str) -> str:
    """Read-only network views work on any stack: use nmcli when it's
    actually running (NetworkManager hosts), otherwise fall back to
    iproute2's `ip`, which every modern Linux host (incl. wicked-based
    SUSE) ships. This keeps Show IP Config / List Devices / List
    Connections useful even where configuration is managed by wicked."""
    return (
        "if command -v nmcli >/dev/null 2>&1 && "
        "nmcli -t -f RUNNING general status 2>/dev/null | grep -q '^running$'; then "
        f"{nmcli_inner}; "
        "elif command -v ip >/dev/null 2>&1; then "
        f"{ip_inner}; "
        "else echo 'No network inspection tool found (nmcli/ip).' >&2; exit 1; fi"
    )


_SAFE_IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}\Z")


def _validate_iface(name: str, label: str = "Interface name") -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError(f"{label} is required.")
    if not _SAFE_IFACE_RE.match(name):
        raise ValueError(
            f"{label} may only contain letters, numbers, dots, dashes, and "
            "underscores, and must be 15 characters or fewer (the Linux "
            "interface name limit)."
        )
    return name


def _validate_connection_name(name: str) -> str:
    """nmcli connection *profile* names are admin-chosen labels - this
    only rejects blank input rather than restricting the character
    set."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Connection name is required (use Show Connections to find it).")
    if name.startswith("-"):
        # A leading dash would be parsed by nmcli as an OPTION, not the connection
        # operand (defense-in-depth — nmcli has no exec option here, so it was never
        # RCE; this keeps the identifier validators consistent).
        raise ValueError("Invalid connection name: cannot begin with '-'.")
    return name


# IPv4/IPv6 charset-limited validators. These embed into a netplan YAML file and
# nmcli args, so restricting to [0-9A-Fa-f:.] (plus /prefix for CIDR) both
# catches typos and prevents YAML/shell breakout - netplan generate then
# validates the actual semantics.
_CIDR_RE = re.compile(r"^[0-9A-Fa-f:.]+/\d{1,3}\Z")
_IP_RE = re.compile(r"^[0-9A-Fa-f:.]+\Z")


def _validate_cidr(value: str, label: str = "IP address") -> str:
    value = (value or "").strip()
    if not _CIDR_RE.match(value):
        raise ValueError(f"{label} must be in CIDR form, e.g. 192.168.1.50/24.")
    return value


def _validate_ip(value: str, label: str = "Address") -> str:
    value = (value or "").strip()
    if not _IP_RE.match(value):
        raise ValueError(f"{label} must be an IPv4 or IPv6 address.")
    return value


def _validate_dns_list(value: str) -> list:
    parts = [p for p in (value or "").replace(",", " ").split() if p]
    if not parts:
        raise ValueError("At least one DNS server is required (space-separated for more than one).")
    for p in parts:
        if not _IP_RE.match(p):
            raise ValueError(f"'{p}' is not a valid DNS server IP address.")
    return parts


# On a netplan host the config field names an INTERFACE (ens3), not an nmcli
# profile. This runtime guard keeps the value safe to use as a filename and a
# YAML key, and tells the operator what to enter if they typed a profile name.
_NETPLAN_IFACE_GUARD = (
    "case \"$IFACE\" in ''|*[!A-Za-z0-9_.-]*) "
    "echo 'On a netplan host (e.g. Ubuntu Server), enter the INTERFACE name "
    "(e.g. ens3 - see List Devices), not an nmcli profile name.' >&2; exit 1;; esac; "
    # Charset-valid is not enough: on the netplan path IFACE is a real device name
    # (ethernets: <IFACE>:), whereas the same field is an nmcli PROFILE name on the
    # NM path. netplan generate/apply do NOT error on a config that matches no NIC,
    # so a wrong-but-valid name (an nmcli profile label, or a device that only
    # exists on another host) would silently configure nothing. Require the device
    # to exist before writing.
    'if [ ! -e "/sys/class/net/$IFACE" ] && ! ip link show "$IFACE" >/dev/null 2>&1; then '
    "echo \"Network interface '$IFACE' does not exist on this host - enter the "
    "interface name shown by List Devices (e.g. ens3), not an nmcli profile.\" >&2; "
    "exit 1; fi; "
)


def _netplan_apply_fragment(iface_var: str = "IFACE") -> str:
    """Validate the freshly-written /etc/netplan file and apply it, rolling back
    to the timestamped backup (or removing the file) if netplan rejects it, so a
    bad config can't be left in place to break the next boot."""
    return (
        "if netplan generate 2>&1; then netplan apply 2>&1 "
        f"&& printf 'Applied via netplan on %s.\\n' \"${iface_var}\"; "
        "else echo 'netplan rejected the configuration (see message above); rolling back.' >&2; "
        "b=$(ls -1t \"$f\".bak.* 2>/dev/null | head -n1); "
        "if [ -n \"$b\" ]; then mv \"$b\" \"$f\"; else rm -f \"$f\"; fi; "
        "netplan generate 2>/dev/null; exit 1; fi"
    )


_SAFE_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _validate_hostname(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("Hostname is required.")
    if len(name) > 253 or not _SAFE_HOSTNAME_RE.match(name):
        raise ValueError("That doesn't look like a valid hostname.")
    return name



def _ifaces_list(text: str, label: str = "Interface(s)") -> list:
    names = (text or "").split()
    if not names:
        raise ValueError(f"{label} is required (space-separated for more than one).")
    return [_validate_iface(n, label) for n in names]


# --- diagnostics / monitoring (universal tools) -------------------------

def cmd_ping(target: str, count=4) -> str:
    target = (target or "").strip()
    if not target:
        raise ValueError("Target host or IP is required.")
    if target.startswith("-"):
        raise ValueError("Target must not start with '-'.")
    count = _validate_int_range(count, 1, 20, "Ping count")
    q = shlex.quote(target)
    return f"ping -c {count} -W 2 {q} 2>&1"


def cmd_traceroute(target: str) -> str:
    target = (target or "").strip()
    if not target:
        raise ValueError("Target host or IP is required.")
    if target.startswith("-"):
        raise ValueError("Target must not start with '-'.")
    q = shlex.quote(target)
    return (
        "if command -v traceroute >/dev/null 2>&1; then "
        f"traceroute -m 15 -w 2 {q} 2>&1; "
        "elif command -v tracepath >/dev/null 2>&1; then "
        f"tracepath {q} 2>&1; "
        "else echo 'Neither traceroute nor tracepath found on this host.' >&2; exit 1; fi"
    )


def cmd_dns_lookup(name: str, server: str = "") -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("A hostname to resolve is required.")
    if name.startswith("-"):
        raise ValueError("Hostname must not start with '-'.")
    q_name = shlex.quote(name)
    server = (server or "").strip()
    if server.startswith("-"):
        raise ValueError("DNS server must not start with '-'.")
    q_server = shlex.quote(server) if server else ""

    return (
        f"if command -v dig >/dev/null 2>&1; then dig {q_name} {('@' + q_server) if server else ''} 2>&1; "
        f"elif command -v host >/dev/null 2>&1; then host {q_name} {q_server} 2>&1; "
        f"elif command -v nslookup >/dev/null 2>&1; then nslookup {q_name} {q_server} 2>&1; "
        f"else getent hosts {q_name} 2>&1 || echo 'No DNS lookup tool (dig/host/nslookup/getent) found on this host.'; fi"
    )


def cmd_monitor_ports() -> str:
    """All active sockets - listening AND established - TCP+UDP."""
    return (
        "if command -v ss >/dev/null 2>&1; then ss -tunap 2>&1; "
        "elif command -v netstat >/dev/null 2>&1; then netstat -tunap 2>&1; "
        "else echo 'Neither ss nor netstat found on this host.' >&2; exit 1; fi"
    )


def cmd_listening_services() -> str:
    """Just the LISTEN-state sockets - the more direct answer to "what
    services are exposed on this host"."""
    return (
        "if command -v ss >/dev/null 2>&1; then ss -tulpn 2>&1; "
        "elif command -v netstat >/dev/null 2>&1; then netstat -tulpn 2>&1; "
        "else echo 'Neither ss nor netstat found on this host.' >&2; exit 1; fi"
    )


def cmd_tcpdump_capture(iface: str = "", count=50, timeout_s=10, filter_expr: str = "") -> str:
    """Text-mode capture, capped on both packet count and wall-clock
    time so a checked fleet of hosts can't be left tcpdump-ing
    indefinitely."""
    iface_value = (iface or "").strip()
    iface_part = f"-i {shlex.quote(_validate_iface(iface_value))}" if iface_value else "-i any"
    count = _validate_int_range(count, 1, 500, "Packet count")
    timeout_s = _validate_int_range(timeout_s, 1, 60, "Timeout (seconds)")
    filter_value = (filter_expr or "").strip()
    q_filter = shlex.quote(filter_value) if filter_value else ""
    return (
        "if ! command -v tcpdump >/dev/null 2>&1; then "
        "echo 'tcpdump is not installed on this host.' >&2; exit 1; fi; "
        f"timeout {timeout_s} tcpdump {iface_part} -nn -c {count} {q_filter} 2>&1"
    )


# --- addressing / DHCP / MTU (nmcli) -------------------------------------

def cmd_list_connections() -> str:
    # On wicked there are no NM "connection profiles"; the closest read-only
    # answer is the set of interfaces (which the config UI targets by name).
    return _net_read_fragment("nmcli connection show 2>&1", "ip -br link show 2>&1")


def cmd_list_devices() -> str:
    return _net_read_fragment("nmcli device status 2>&1", "ip -br addr show 2>&1")


def cmd_show_ip_config(iface: str = "") -> str:
    iface_value = (iface or "").strip()
    if iface_value:
        q = shlex.quote(_validate_iface(iface_value))
        return _net_read_fragment(f"nmcli device show {q} 2>&1", f"ip addr show {q} 2>&1")
    return _net_read_fragment("nmcli device show 2>&1", "ip addr show 2>&1")


def cmd_configure_static_ip(connection: str, ip_cidr: str, gateway: str = "", dns: str = "") -> str:
    """Covers both "Configure IP addresses" and "Configure static
    networking". Uses nmcli where NetworkManager is running; on a netplan host
    (Ubuntu Server default) it instead writes a Sysible-owned per-interface
    /etc/netplan file and applies it - a static IP address+gateway+DNS is a
    self-contained interface config, so writing the whole file is deterministic
    and safe (netplan generate validates it; a rejected config is rolled back)."""
    conn = _validate_connection_name(connection)
    ip_cidr = _validate_cidr(ip_cidr, "IP address")
    gateway = (gateway or "").strip()
    gw = _validate_ip(gateway, "Gateway") if gateway else ""
    dns = (dns or "").strip()
    dns_parts = _validate_dns_list(dns) if dns else []
    q_conn = shlex.quote(conn)
    q_ip = shlex.quote(ip_cidr)

    # Address family drives which nmcli/netplan keys are emitted. The validators
    # accept IPv6, so the exec path must too (gateway/DNS must match the family).
    is_v6 = ":" in ip_cidr
    if gw and ((":" in gw) != is_v6):
        raise ValueError("Gateway must be the same address family (IPv4/IPv6) as the IP address.")
    if dns_parts and any((":" in d) != is_v6 for d in dns_parts):
        raise ValueError("DNS servers must be the same address family (IPv4/IPv6) as the IP address.")
    fam = "ipv6" if is_v6 else "ipv4"
    route_dest = "::/0" if is_v6 else "0.0.0.0/0"
    dhcp_key = "dhcp6" if is_v6 else "dhcp4"

    # --- nmcli path ---
    extra = ""
    if gw:
        extra += f" {fam}.gateway {shlex.quote(gw)}"
    if dns_parts:
        extra += f" {fam}.dns {shlex.quote(','.join(dns_parts))}"
    nmcli = (
        f"nmcli connection modify {q_conn} {fam}.method manual {fam}.addresses {q_ip}{extra} "
        f"&& nmcli connection up {q_conn} 2>&1"
    )

    # --- netplan path (values are IP-charset validated, so YAML-safe) ---
    np = (
        f"IFACE={q_conn}; {_NETPLAN_IFACE_GUARD}"
        "f=\"/etc/netplan/90-sysible-$IFACE.yaml\"; "
        "[ -e \"$f\" ] && cp \"$f\" \"$f.bak.$(date +%s)\" 2>/dev/null; umask 077; "
        f"printf 'network:\\n  version: 2\\n  ethernets:\\n    %s:\\n      {dhcp_key}: false\\n' \"$IFACE\" > \"$f\"; "
        f"printf '      addresses: [%s]\\n' {q_ip} >> \"$f\"; "
    )
    if gw:
        # Explicit default-route CIDR (0.0.0.0/0 or ::/0), not the `to: default`
        # alias: that alias only landed in netplan ~0.103, so on Ubuntu 18.04 and
        # un-SRU'd 20.04 (netplan.io 0.99) `netplan generate` rejects `to: default`.
        np += f"printf '      routes:\\n        - to: {route_dest}\\n          via: %s\\n' {shlex.quote(gw)} >> \"$f\"; "
    if dns_parts:
        np += f"printf '      nameservers:\\n        addresses: [%s]\\n' {shlex.quote(', '.join(dns_parts))} >> \"$f\"; "
    # netplan MERGES all /etc/netplan/*.yaml per interface and CONCATENATES the
    # address/route lists, so a static IP for this interface in another file (e.g.
    # the installer's 00-installer-config.yaml) would persist ALONGSIDE the one we
    # just wrote. Warn about any such peer file (same guard as the DHCP path).
    np += (
        'for _nf in /etc/netplan/*.yaml; do [ "$_nf" = "$f" ] && continue; '
        '[ -e "$_nf" ] || continue; '
        'if grep -qE "^[[:space:]]*${IFACE}:" "$_nf" 2>/dev/null && '
        'grep -qE "addresses:|gateway4:|routes:" "$_nf" 2>/dev/null; then '
        'echo "WARNING: $_nf also configures $IFACE with a static address/route. '
        'netplan appends address lists across files, so that config will persist '
        'alongside the new address - remove the addresses/routes/gateway4 lines for '
        '$IFACE from $_nf (or delete that file) so only the requested address remains." >&2; fi; done; '
    )
    np += _netplan_apply_fragment()

    return (
        "if command -v nmcli >/dev/null 2>&1 && "
        "nmcli -t -f RUNNING general status 2>/dev/null | grep -q '^running$'; then "
        f"{nmcli}; "
        f"elif command -v netplan >/dev/null 2>&1; then {np}; "
        f"else {_require_nmcli_fragment()}fi"
    )


def cmd_configure_dhcp(connection: str) -> str:
    conn = _validate_connection_name(connection)
    q_conn = shlex.quote(conn)
    nmcli = (
        f'nmcli connection modify {q_conn} ipv4.method auto ipv4.addresses "" ipv4.gateway "" '
        f'ipv4.dns "" ipv4.ignore-auto-dns no ipv4.routes "" ipv4.ignore-auto-routes no '
        f"&& nmcli connection up {q_conn} 2>&1"
    )
    np = (
        f"IFACE={q_conn}; {_NETPLAN_IFACE_GUARD}"
        "f=\"/etc/netplan/90-sysible-$IFACE.yaml\"; "
        "[ -e \"$f\" ] && cp \"$f\" \"$f.bak.$(date +%s)\" 2>/dev/null; umask 077; "
        "printf 'network:\\n  version: 2\\n  ethernets:\\n    %s:\\n      dhcp4: true\\n' \"$IFACE\" > \"$f\"; "
        # netplan MERGES all /etc/netplan/*.yaml per interface, and for the
        # `addresses`/`routes` LISTS it CONCATENATES rather than overrides - so a
        # static IP defined for this interface in another file (e.g. the installer's
        # 00-installer-config.yaml) survives even though our file sets dhcp4: true,
        # leaving the NIC with the old static address AND DHCP. There is no way to
        # clear a list from a higher-priority file (an empty list appends nothing),
        # so detect any other netplan file that still carries a static config for
        # this interface and tell the operator to remove it - silently "succeeding"
        # here would leave the switch to DHCP half-done.
        'for _nf in /etc/netplan/*.yaml; do [ "$_nf" = "$f" ] && continue; '
        '[ -e "$_nf" ] || continue; '
        'if grep -qE "^[[:space:]]*${IFACE}:" "$_nf" 2>/dev/null && '
        'grep -qE "addresses:|gateway4:|routes:" "$_nf" 2>/dev/null; then '
        'echo "WARNING: $_nf also configures $IFACE with a static address/route. '
        'netplan appends address lists across files, so that static IP will persist '
        'alongside DHCP - remove the addresses/routes/gateway4 lines for $IFACE from '
        '$_nf (or delete that file) for DHCP-only." >&2; fi; done; '
        + _netplan_apply_fragment()
    )
    return (
        "if command -v nmcli >/dev/null 2>&1 && "
        "nmcli -t -f RUNNING general status 2>/dev/null | grep -q '^running$'; then "
        f"{nmcli}; "
        f"elif command -v netplan >/dev/null 2>&1; then {np}; "
        f"else {_require_nmcli_fragment()}fi"
    )


def cmd_set_mtu(connection: str, mtu) -> str:
    conn = _validate_connection_name(connection)
    mtu = _validate_int_range(mtu, 68, 9000, "MTU")
    q_conn = shlex.quote(conn)
    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection modify {q_conn} 802-3-ethernet.mtu {mtu} "
        f"&& nmcli connection up {q_conn} 2>&1"
    )


# --- DNS / hostname -------------------------------------------------------

def cmd_set_dns(connection: str, dns_servers: str) -> str:
    conn = _validate_connection_name(connection)
    dns_servers = (dns_servers or "").strip()
    if not dns_servers:
        raise ValueError("At least one DNS server is required (space-separated for more than one).")
    q_conn = shlex.quote(conn)
    q_dns = shlex.quote(dns_servers)
    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection modify {q_conn} ipv4.dns {q_dns} ipv4.ignore-auto-dns yes "
        f"&& nmcli connection up {q_conn} 2>&1"
    )


def cmd_show_hostname() -> str:
    return "hostnamectl status 2>/dev/null || hostname 2>&1"


def cmd_set_hostname(new_hostname: str) -> str:
    name = _validate_hostname(new_hostname)
    q = shlex.quote(name)
    return (
        "if command -v hostnamectl >/dev/null 2>&1; then hostnamectl set-hostname "
        f"{q} 2>&1; else hostname {q} && echo {q} > /etc/hostname; fi"
    )


# --- gateway / routing ------------------------------------------------------

def cmd_set_gateway(connection: str, gateway: str) -> str:
    conn = _validate_connection_name(connection)
    gateway = _validate_ip((gateway or "").strip(), "Gateway")
    q_conn = shlex.quote(conn)
    q_gw = shlex.quote(gateway)
    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection modify {q_conn} ipv4.gateway {q_gw} "
        f"&& nmcli connection up {q_conn} 2>&1"
    )


def cmd_show_routes() -> str:
    """Plain `ip route` - deliberately NOT behind the nmcli guard,
    since the routing table itself is kernel state any Linux host has
    regardless of which tool manages its network config."""
    return (
        "if command -v ip >/dev/null 2>&1; then ip route show 2>&1; "
        "else netstat -rn 2>&1; fi"
    )


def cmd_add_static_route(connection: str, destination_cidr: str, via_gateway: str) -> str:
    conn = _validate_connection_name(connection)
    destination_cidr = _validate_cidr((destination_cidr or "").strip(), "Destination network")
    via_gateway = _validate_ip((via_gateway or "").strip(), "Via gateway")
    q_conn = shlex.quote(conn)
    q_route = shlex.quote(f"{destination_cidr} {via_gateway}")
    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection modify {q_conn} +ipv4.routes {q_route} "
        f"&& nmcli connection up {q_conn} 2>&1"
    )


# --- bonding / teaming / VLANs / bridges ------------------------------------

def _nmcli_inherit_addressing_fragment(bridge: str, slave_ifaces: list) -> str:
    """Give the bridge the addressing the NIC it is about to swallow is using.

    `nmcli connection add type bridge` leaves ipv4.method at its default,
    `auto`. On a DHCP host that happens to be right. On a statically addressed
    one -- which a hypervisor usually is -- it is how you build a bridge,
    enslave the NIC that holds 192.168.1.10, and watch the host come up asking
    for a lease nothing answers. Same symptom as the STP delay, different
    cause, and this one does not fix itself after thirty seconds.

    WHERE THIS SITS IN THE COMMAND MATTERS MORE THAN WHAT IT DOES. It runs
    before a single slave profile is added or brought up, while the old profile
    still owns the NIC and the host still has its address. So if the addressing
    cannot be worked out or cannot be applied, the command ABORTS having
    changed nothing that affects reachability, rather than finishing and
    leaving the operator to discover the host is gone.

    The source is the profile currently ACTIVE on the device, because that is
    the one actually carrying the address. If nothing is active, a profile that
    names the device will do. If neither exists the device is not carrying an
    address at all, so the bridge keeps DHCP and says so.
    """
    q_bridge = shlex.quote(bridge)
    devs = " ".join(shlex.quote(d) for d in slave_ifaces)
    # `nmcli -t` escapes ':' in VALUES as '\:', which matters for IPv6
    # addresses and nothing else here. Unescaping unconditionally is a no-op
    # when nmcli did not escape, so it costs nothing to be safe.
    val = r"cut -d: -f2- | sed 's/\\:/:/g'"
    get = f'nmcli -t -f %s connection show "$_src" 2>/dev/null | {val}'
    # No `|| { ...; }` brace groups anywhere below: `if ! cmd; then` says the
    # same thing, reads better, and keeps the braces out of the f-strings that
    # build this.
    return (
        "_src=; "
        # The profile up on the device right now is the one holding the address.
        f"for _d in {devs}; do "
        "_src=$(nmcli -t -f UUID,DEVICE connection show --active 2>/dev/null "
        "| awk -F: -v d=\"$_d\" '$2==d{print $1; exit}'); "
        'if [ -n "$_src" ]; then break; fi; '
        "done; "
        # Nothing active: settle for a profile that at least names the device.
        'if [ -z "$_src" ]; then '
        f"for _d in {devs}; do "
        "for _u in $(nmcli -t -f UUID connection show 2>/dev/null); do "
        f'if [ "$(nmcli -t -f connection.interface-name connection show "$_u" 2>/dev/null | {val})" = "$_d" ]; then '
        "_src=$_u; break; fi; "
        "done; "
        'if [ -n "$_src" ]; then break; fi; '
        "done; "
        "fi; "
        'if [ -z "$_src" ]; then '
        f'echo "sysible: none of the interfaces being enslaved is carrying an address, '
        f'so {bridge} is left on DHCP" >&2; '
        "else "
        f"_m4=$({get % 'ipv4.method'}); "
        f"_m6=$({get % 'ipv6.method'}); "
        f"_name=$({get % 'connection.id'}); "
        'if [ "$_m4" = manual ]; then '
        f"_a4=$({get % 'ipv4.addresses'}); "
        f"_g4=$({get % 'ipv4.gateway'}); "
        f"_d4=$({get % 'ipv4.dns'}); "
        'if [ -z "$_a4" ]; then '
        f'echo "sysible: $_name is set to a static address but none could be read, so '
        f'{bridge} would come up on DHCP and this host would lose its address - '
        f'stopping before anything is changed" >&2; '
        "exit 1; "
        "fi; "
        f"echo \"sysible: moving $_name's address ($_a4) onto {bridge}\"; "
        f"if ! nmcli connection modify {q_bridge} ipv4.method manual "
        'ipv4.addresses "$_a4" ${_g4:+ipv4.gateway "$_g4"} ${_d4:+ipv4.dns "$_d4"}; then '
        f'echo "sysible: could not put that address on {bridge}; this host would come up '
        f'on DHCP without it - stopping before anything is changed" >&2; '
        "exit 1; "
        "fi; "
        "else "
        f'echo "sysible: $_name uses ${{_m4:-DHCP}} for IPv4, which is what {bridge} '
        f'already does - nothing to move"; '
        "fi; "
        'if [ "$_m6" = manual ]; then '
        f"_a6=$({get % 'ipv6.addresses'}); "
        f"_g6=$({get % 'ipv6.gateway'}); "
        'if [ -n "$_a6" ]; then '
        f"echo \"sysible: moving $_name's IPv6 address ($_a6) onto {bridge}\"; "
        f"if ! nmcli connection modify {q_bridge} ipv6.method manual "
        'ipv6.addresses "$_a6" ${_g6:+ipv6.gateway "$_g6"}; then '
        f'echo "sysible: could not put the IPv6 address on {bridge} - stopping before '
        f'anything is changed" >&2; '
        "exit 1; "
        "fi; "
        "fi; "
        "fi; "
        "fi"
    )


def _nmcli_stand_down_rivals_fragment(device: str, keep_id: str) -> str:
    """Stop the profile that ALREADY owns `device` from racing the new slave.

    Enslaving eth0 adds a second profile for that one device. The profile the
    host is using now -- "Wired connection 1", or whatever the installer left
    -- is still there, still autoconnect=yes, still pointing at eth0. Which of
    the two claims the device is then not a matter of configuration at all.
    NetworkManager orders the candidates (nm_settings_connection_cmp_autoconnect_priority):

        NM_CMP_RETURN(nm_utils_cmp_connection_by_autoconnect_priority(...));
        NM_CMP_RETURN(_cmp_timestamp(a, b));
        return _cmp_last_resort(a, b);

    autoconnect-priority first, then the timestamp of each profile's last
    SUCCESSFUL activation, then a tiebreak. Both profiles here have the default
    priority 0, so the winner is decided by which one last came up -- and the
    loser is whichever the host happened to boot with. The enslaved NIC can be
    claimed by the old profile instead of by the bridge port.

    So the old profile's autoconnect is turned off, and the operator is told
    which one and why. It is NOT deleted: it holds their addressing, and they
    may want it back if the bridge is torn down. Turning autoconnect off is
    reversible; deleting is not.
    """
    q_dev = shlex.quote(device)
    q_keep = shlex.quote(keep_id)
    # `-t -f`, not `-g`: this file already uses that idiom throughout and it
    # works on the older nmcli that `-g` (NM 1.10+) would rule out. `cut` strips
    # the "field:" prefix that -t prints.
    get = "cut -d: -f2-"
    return (
        'for _u in $(nmcli -t -f UUID connection show 2>/dev/null); do '
        f'if [ "$(nmcli -t -f connection.interface-name connection show "$_u" 2>/dev/null | {get})" = {q_dev} ] '
        f'&& [ "$(nmcli -t -f connection.id connection show "$_u" 2>/dev/null | {get})" != {q_keep} ] '
        f'&& [ "$(nmcli -t -f connection.autoconnect connection show "$_u" 2>/dev/null | {get})" = "yes" ]; then '
        f'echo "sysible: another profile ($(nmcli -t -f connection.id connection show "$_u" 2>/dev/null | {get})) '
        f'also starts itself on {device}; turning its autoconnect off so it cannot claim the NIC instead of {keep_id}"; '
        'nmcli connection modify "$_u" connection.autoconnect no || '
        f'echo "sysible: could not turn off autoconnect on $_u - it may still race {keep_id} at boot" >&2; '
        'fi; '
        'done'
    )


def _nmcli_add_slaves_fragment(master: str, slave_ifaces: list, master_type: str) -> str:
    parts = []
    for s in slave_ifaces:
        slave_id = f"{s}-{master_type}-slave"
        q_slave_name = shlex.quote(slave_id)
        q_slave_dev = shlex.quote(s)
        q_master = shlex.quote(master)
        parts.append(
            f"nmcli connection add type ethernet con-name {q_slave_name} "
            f"ifname {q_slave_dev} master {q_master} && "
            f"{_nmcli_stand_down_rivals_fragment(s, slave_id)} && "
            f"nmcli connection up {q_slave_name}"
        )
    return " && ".join(parts)


_VALID_BOND_MODES = {
    "balance-rr", "active-backup", "balance-xor", "broadcast",
    "802.3ad", "balance-tlb", "balance-alb",
}


def cmd_configure_bonding(bond_name: str, mode: str, slave_ifaces: str) -> str:
    bond_name = _validate_iface(bond_name, "Bond name")
    mode = (mode or "").strip() or "active-backup"
    if mode not in _VALID_BOND_MODES:
        raise ValueError(f"Unknown bond mode '{mode}'.")
    slaves = _ifaces_list(slave_ifaces, "Slave interface(s)")
    q_bond = shlex.quote(bond_name)
    slaves_fragment = _nmcli_add_slaves_fragment(bond_name, slaves, "bond")

    return (
        f"{_require_nmcli_fragment()}"
        f'nmcli connection add type bond con-name {q_bond} ifname {q_bond} '
        f'bond.options "mode={mode}" && '
        f"{slaves_fragment} && "
        f"nmcli connection up {q_bond} 2>&1"
    )


_VALID_TEAM_RUNNERS = {"roundrobin", "activebackup", "loadbalance", "lacp", "broadcast"}


def cmd_configure_teaming(team_name: str, runner: str, slave_ifaces: str) -> str:
    team_name = _validate_iface(team_name, "Team name")
    runner = (runner or "").strip() or "roundrobin"
    if runner not in _VALID_TEAM_RUNNERS:
        raise ValueError(f"Unknown team runner '{runner}'.")
    slaves = _ifaces_list(slave_ifaces, "Slave interface(s)")
    q_team = shlex.quote(team_name)

    team_config = json.dumps({"runner": {"name": runner}})
    q_config = shlex.quote(team_config)

    slaves_fragment = _nmcli_add_slaves_fragment(team_name, slaves, "team")

    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection add type team con-name {q_team} ifname {q_team} "
        f"team.config {q_config} && "
        f"{slaves_fragment} && "
        f"nmcli connection up {q_team} 2>&1"
    )


def cmd_configure_vlan(parent_iface: str, vlan_id, vlan_name: str = "") -> str:
    parent = _validate_iface(parent_iface, "Parent interface")
    vlan_id = _validate_int_range(vlan_id, 1, 4094, "VLAN ID")
    vlan_name = (vlan_name or "").strip() or f"{parent}.{vlan_id}"
    vlan_name = _validate_iface(vlan_name, "VLAN interface name")
    q_name = shlex.quote(vlan_name)
    q_parent = shlex.quote(parent)
    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection add type vlan con-name {q_name} ifname {q_name} "
        f"dev {q_parent} id {vlan_id} && "
        f"nmcli connection up {q_name} 2>&1"
    )


def cmd_configure_bridge(bridge_name: str, slave_ifaces: str, stp: str = "no") -> str:
    """Create a bridge and enslave NICs to it.

    SPANNING TREE IS OFF BY DEFAULT, and that is the whole point of the `stp`
    argument. NetworkManager's own defaults are stp=yes with a 15-second
    forward delay:

        #define NM_BRIDGE_STP_DEF           TRUE
        #define NM_BRIDGE_FORWARD_DELAY_DEF 15u

    With kernel STP a port walks BLOCKING -> LISTENING -> LEARNING ->
    FORWARDING, one forward delay for each of the last two steps
    (br_forward_delay_timer_expired), so it is 30 seconds, not 15. And the
    kernel brings the BRIDGE device's carrier up only when a port gets to
    FORWARDING -- `netif_carrier_on(br->dev)` sits in that branch. A DHCP
    client on the bridge waits on carrier, so a bridge built with the defaults
    can be a bridge with no address for half a minute, then an operator
    wondering why the host came up without one.

    A hypervisor bridge is one uplink plus VM taps. There is no loop for STP
    to break, so it buys nothing and costs that delay on every single
    bring-up. Off by default; an operator who really does have a loop to worry
    about passes stp=yes and gets NetworkManager's standard timings with it.

    forward-delay is deliberately NOT set. It does not need to be -- the kernel
    short-circuits on either condition:

        if (br->stp_enabled == BR_NO_STP || br->forward_delay == 0) {
                br_set_state(p, BR_STATE_FORWARDING);

    -- so `stp no` alone already means immediate forwarding. Setting
    forward-delay 0 as well would also booby-trap the profile: NM validates it
    as check_range(..., zero=!priv->stp), which accepts 0 only while STP is
    off, so a later `nmcli con mod br0 bridge.stp yes` would be REJECTED as
    out of range <2-30> rather than just turning STP on.
    """
    bridge_name = _validate_iface(bridge_name, "Bridge name")
    slaves = _ifaces_list(slave_ifaces, "Slave interface(s)")
    # strip BEFORE defaulting: the field is optional, so a cleared one arrives
    # as "" or "  ", and `(stp or "no")` would call that a bad value instead of
    # an absent one.
    stp = (stp or "").strip().lower() or "no"
    if stp not in ("no", "yes"):
        raise ValueError(
            f"Spanning Tree Protocol must be 'yes' or 'no', not {stp!r}.")
    q_bridge = shlex.quote(bridge_name)
    slaves_fragment = _nmcli_add_slaves_fragment(bridge_name, slaves, "bridge")

    note = (
        f'echo "sysible: spanning tree is off on {bridge_name}, so its ports '
        f'forward as soon as they come up"'
        if stp == "no" else
        f'echo "sysible: spanning tree is ON for {bridge_name} as requested - '
        f'its ports take about 30 seconds to start forwarding, and the bridge '
        f'has no carrier until then" >&2'
    )

    return (
        f"{_require_nmcli_fragment()}"
        f"nmcli connection add type bridge con-name {q_bridge} ifname {q_bridge} "
        f"bridge.stp {stp} && "
        f"{note} && "
        # Before the slaves, deliberately: see
        # _nmcli_inherit_addressing_fragment. If the addressing cannot be
        # carried over this exits while the NIC is still owned by its old
        # profile and the host is still reachable.
        f"{_nmcli_inherit_addressing_fragment(bridge_name, slaves)} && "
        f"{slaves_fragment} && "
        f"nmcli connection up {q_bridge} 2>&1"
    )
