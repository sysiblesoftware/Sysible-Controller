"""Which posture metrics this fleet is judged on.

ASKED FOR: "I want to be able to add or remove each of these metrics from the
dashboard to set a baseline for all the hosts or configure each host
differently."

NOT THE SAME THING AS A SUPPRESSION, which already exists beside this file.
A suppression says "this finding is fine ON THIS HOST" -- the row still
renders, the value is still visible, it just stops being counted. This says
"this estate does not care about this metric at all": the row is not drawn and
the metric cannot make a host critical. An operator who has never deployed
SELinux wants the second; an operator with one box that legitimately permits
root SSH wants the first. Keeping them apart is why this is a new file rather
than a fourth suppression type.

NOT CALLED A "BASELINE" IN THE UI EITHER, although that is the word the request
used. Sysible Baseline is a product in this platform: desired-state
configuration that makes a host conform. This decides what a host is JUDGED on.
Two different things, and sharing the word would make both harder to explain.

RESOLUTION is fleet -> environment -> host, most specific wins, and a scope
that says nothing inherits rather than overriding with a default. So turning a
metric off for the fleet and back on for one host is two entries, not ninety-
eight. Every metric is ON until somebody says otherwise: a console that hides
things it was never told to hide is worse than a noisy one.

A JSON side-store at run/webgui_posture_policy.json (mode 0600), mirroring
webgui/suppressions.py and host_meta.

THE CATALOGUE BELOW IS DUPLICATED KNOWLEDGE and that is a deliberate, tested
trade. The sections and labels are the SPA's (views/HostDetail.jsx SECTIONS)
because that is where they are rendered; the server needs the same list to
validate a policy and to decide whether a disabled metric should still make a
host critical. tests/test_a_metric_can_be_taken_off_the_dashboard.py fails the
moment the two disagree, so neither can grow a metric the other has not heard
of.
"""
import json
import os
import threading
from pathlib import Path

from webgui._jsonstore import atomic_write_json

_REPO_ROOT = Path(__file__).resolve().parent.parent
_RUN_DIR = Path(os.getenv("SYSIBLE_RUN_DIR") or (_REPO_ROOT / "run"))
_DATA_FILE = _RUN_DIR / "webgui_posture_policy.json"
_LOCK = threading.RLock()

SCOPES = ("fleet", "env", "host")

# (section title, gather categories, ((metric key, label), ...))
CATALOGUE = (
    ("Operating System", ('os', 'sub', 'reboot'), (
        ("os.distro", "Distribution ID"),
        ("os.name", "Release"),
        ("os.version", "Version"),
        ("os.kernel", "Kernel"),
        ("os.arch", "Architecture"),
        ("os.uptime_s", "Uptime"),
        ("os.boot_epoch", "Booted"),
        ("sub.rhsm", "RHEL subscription"),
        ("sub.ubuntu_pro", "Ubuntu Pro"),
        ("os.eol", "End-of-life / unsupported OS"),
        ("reboot.required", "Reboot required"),
    )),
    ("Security & Hardening", ('mac', 'sec', 'fw'), (
        ("mac.selinux", "SELinux"),
        ("mac.apparmor", "AppArmor"),
        ("sec.fips", "FIPS mode"),
        ("sec.aslr", "ASLR (randomize_va_space)"),
        ("sec.secureboot", "Secure Boot"),
        ("sec.auditd", "auditd"),
        ("sec.fail2ban", "fail2ban"),
        ("sec.usb_storage", "USB storage"),
        ("fw.backend", "Firewall backend"),
        ("fw.active", "Firewall active"),
        ("fw.enabled_at_boot", "Firewall enabled at boot"),
    )),
    ("Users & Accounts", ('users',), (
        ("users.uid0", "UID-0 accounts"),
        ("users.uid0_count", "UID-0 count"),
        ("users.empty_pw", "Empty-password accounts"),
        ("users.empty_pw_count", "Empty-password count"),
        ("users.dup_uid", "Duplicate UIDs"),
        ("users.dup_gid", "Duplicate GIDs"),
        ("users.admins", "Admin group members"),
        ("users.pw_max_days", "Password max age (days)"),
        ("users.pw_min_len", "Password min length"),
        ("users.locked_count", "Locked accounts"),
        ("users.svc_login_shells", "Service accounts with login shell"),
        ("users.pw_complexity", "Password complexity"),
    )),
    ("SSH", ('ssh',), (
        ("ssh.permit_root_login", "PermitRootLogin"),
        ("ssh.password_auth", "Password auth"),
        ("ssh.pubkey_auth", "Pubkey auth"),
        ("ssh.max_auth_tries", "MaxAuthTries"),
        ("ssh.idle_timeout", "ClientAliveInterval"),
        ("ssh.banner", "Banner"),
        ("ssh.allow_users", "AllowUsers"),
        ("ssh.allow_groups", "AllowGroups"),
        ("ssh.x11_forwarding", "X11 forwarding"),
        ("ssh.weak_ciphers", "Weak ciphers"),
        ("ssh.weak_macs", "Weak MACs"),
        ("ssh.weak_kex", "Weak key exchange"),
        ("ssh.version", "Version"),
    )),
    ("Filesystem", ('fs', 'mount'), (
        ("fs.disk_pct", "Disk usage (worst)"),
        ("fs.inode_pct", "Inode usage (worst)"),
        ("fs.suid_sgid_count", "SUID/SGID files"),
        ("fs.world_writable_count", "World-writable files"),
        ("fs.unowned_count", "Unowned files"),
    )),
    ("Time Synchronization", ('time',), (
        ("time.synced", "Clock synchronized"),
        ("time.ntp_service", "NTP service"),
        ("time.timezone", "Timezone"),
        ("time.source", "Time source"),
        ("time.offset", "Last offset"),
    )),
    ("Logging", ('log',), (
        ("log.rsyslog", "rsyslog"),
        ("log.journald", "journald"),
        ("log.remote_forward", "Remote forwarding"),
        ("log.logrotate", "logrotate"),
        ("log.var_log_mb", "/var/log size (MB)"),
    )),
    ("Networking", ('net',), (
        ("net.ipv4", "IPv4 addresses"),
        ("net.ipv6", "IPv6 addresses"),
        ("net.listen_count", "Listening sockets"),
        ("net.listen_ports", "Listening ports"),
        ("net.dns", "DNS servers"),
        ("net.gateway", "Default gateway"),
        ("net.ip_forward", "IP forwarding"),
        ("net.ipv6_disabled", "IPv6 disabled"),
        ("net.hostname", "Hostname"),
    )),
    ("TLS Certificates", ('cert',), (
        ("cert.count", "Certificates found"),
        ("cert.expiring_30d", "Expiring < 30 days"),
        ("cert.self_signed", "Self-signed"),
        ("cert.nearest_days", "Nearest expiry (days)"),
    )),
    ("Services", ('svc',), (
        ("svc.failed_count", "Failed units"),
        ("svc.failed", "Failed unit names"),
        ("svc.zombies", "Zombie processes"),
    )),
    ("Hardware", ('hw',), (
        ("hw.mem_pct", "Memory usage"),
        ("hw.swap_pct", "Swap usage"),
        ("hw.cores", "CPU cores"),
        ("hw.raid", "RAID arrays"),
        ("hw.smart", "SMART health"),
    )),
    ("Virtualization & Containers", ('virt', 'cont'), (
        ("virt.type", "Platform"),
        ("virt.guest_agent", "Guest agent"),
        ("cont.docker", "Docker version"),
        ("cont.docker_running", "Docker running"),
        ("cont.docker_privileged", "Privileged containers"),
        ("cont.podman", "Podman version"),
        ("cont.podman_running", "Podman running"),
    )),
    ("Identity & Directory", ('ad',), (
        ("ad.domain", "AD domain"),
        ("ad.sssd", "sssd"),
        ("ad.kerberos", "Kerberos"),
    )),
    ("Performance & Misc", ('perf', 'misc'), (
        ("perf.load1", "Load (1m)"),
        ("perf.oom", "OOM events"),
        ("misc.last_login", "Last login"),
        ("misc.cron_jobs", "Cron jobs (/etc/cron.d)"),
        ("misc.timers", "systemd timers"),
    )),
)

ALL_KEYS = frozenset(k for _, _, rows in CATALOGUE for k, _ in rows)
LABELS = {k: lbl for _, _, rows in CATALOGUE for k, lbl in rows}
SECTION_OF = {k: title for title, _, rows in CATALOGUE for k, _ in rows}

# Which metrics back each signal that can make a host CRITICAL
# (_CRITICAL_POSTURE_LABELS in webgui/server.py). Those are the only signals a
# policy has to reason about: the rest do not change a verdict, so switching
# their metrics off changes what is SHOWN and nothing else.
#
# Written signal -> metrics rather than the other way round, which is how
# disabled_signals actually asks the question, and because the relationship is
# many-to-many in both directions: risky_accounts has two metrics behind it,
# and fw.active backs two signals.
#
# fw.active backs firewall_failed_to_start as well as firewall_disabled. The
# SPA maps a separate fw.failed_to_start key, but that key has no row of its
# own on the dashboard -- an operator who stops watching whether the firewall
# is up has not asked to be told it failed to come up. Written the other way
# first, and the test below caught it: a signal mapped to a metric that does
# not exist can never be switched off.
SIGNALS = {
    "ssh_root_login": ("ssh.permit_root_login",),
    "firewall_disabled": ("fw.active",),
    "firewall_failed_to_start": ("fw.active",),
    "risky_accounts": ("users.uid0_count", "users.empty_pw_count"),
    "eol_os": ("os.eol",),
}


def _load():
    try:
        d = json.loads(_DATA_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {"fleet": {}, "env": {}, "host": {}}
    if not isinstance(d, dict):
        return {"fleet": {}, "env": {}, "host": {}}
    out = {"fleet": {}, "env": {}, "host": {}}
    if isinstance(d.get("fleet"), dict):
        out["fleet"] = {k: bool(v) for k, v in d["fleet"].items() if k in ALL_KEYS}
    for scope in ("env", "host"):
        src = d.get(scope)
        if isinstance(src, dict):
            for target, keys in src.items():
                if isinstance(keys, dict):
                    kept = {k: bool(v) for k, v in keys.items() if k in ALL_KEYS}
                    if kept:
                        out[scope][str(target)] = kept
    return out


def _save(d):
    _RUN_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(_DATA_FILE, d, mode=0o600)


def read():
    """The stored policy, as written. Only EXPLICIT choices are in here."""
    with _LOCK:
        return _load()


def set_metric(scope, target, key, on):
    """Turn one metric on or off at one scope, or clear the entry.

    `on=None` CLEARS rather than setting false, and the difference matters:
    cleared means "inherit whatever the wider scope says", false means "off
    here even though the fleet says on". A UI with only a checkbox cannot
    express the first, which is why this takes three states.
    """
    if scope not in SCOPES:
        raise ValueError("scope must be one of: " + ", ".join(SCOPES))
    if key not in ALL_KEYS:
        # NOT lenient, unlike suppressions. There the key space is the SPA's and
        # grows independently; here the catalogue IS the contract, so an unknown
        # key is a typo that would silently do nothing at all.
        raise ValueError("unknown metric: " + str(key)[:80])
    target = (str(target or "")).strip()
    if scope != "fleet" and not target:
        raise ValueError("a %s policy needs a target" % scope)
    if len(target) > 128:
        raise ValueError("that target name is too long")
    with _LOCK:
        d = _load()
        if scope == "fleet":
            bucket = d["fleet"]
        else:
            bucket = d[scope].setdefault(target, {})
        if on is None:
            bucket.pop(key, None)
        else:
            bucket[key] = bool(on)
        # Drop a target that is back to inheriting everything, so the file does
        # not accumulate empty objects for every host anyone ever clicked.
        if scope != "fleet" and not bucket:
            d[scope].pop(target, None)
        _save(d)
        return effective(host=target if scope == "host" else None,
                         env=target if scope == "env" else None)


def clear_target(scope, target):
    """Forget a whole scope's overrides -- the host or environment goes back to
    inheriting. Used when a host is decommissioned, and by the UI's Reset."""
    if scope not in ("env", "host"):
        raise ValueError("only env and host policies can be cleared")
    with _LOCK:
        d = _load()
        removed = d[scope].pop(str(target or "").strip(), None) is not None
        if removed:
            _save(d)
        return removed


def effective(host=None, env=None):
    """Every metric's state for one host, and WHERE that state came from.

    The provenance is not decoration. "Secure Boot is off here" and "Secure
    Boot is off everywhere" need different actions, and an operator looking at
    one host cannot tell them apart from a checkbox.
    """
    d = read()
    fleet = d["fleet"]
    env_keys = d["env"].get(str(env or ""), {})
    host_keys = d["host"].get(str(host or ""), {})
    out = {}
    for key in ALL_KEYS:
        if key in host_keys:
            out[key] = {"on": host_keys[key], "from": "host"}
        elif key in env_keys:
            out[key] = {"on": env_keys[key], "from": "env"}
        elif key in fleet:
            out[key] = {"on": fleet[key], "from": "fleet"}
        else:
            out[key] = {"on": True, "from": "default"}
    return out


def disabled_keys(host=None, env=None):
    return {k for k, v in effective(host, env).items() if not v["on"]}


def disabled_signals(host=None, env=None):
    """Critical signals that no longer apply to this host, because EVERY metric
    behind them is switched off.

    Every, not any. firewall_disabled is backed by fw.active alone, but
    risky_accounts is backed by both uid0_count and empty_pw_count -- and
    somebody who stopped watching duplicate UID-0 accounts has not thereby said
    empty passwords are acceptable. Erring towards still flagging is the safe
    direction for a signal that marks a host critical.
    """
    off = disabled_keys(host, env)
    return {sig for sig, keys in SIGNALS.items() if set(keys) <= off}


def summary():
    """One line per scope that has any override, for the policy screen."""
    d = read()
    rows = []
    if d["fleet"]:
        rows.append({"scope": "fleet", "target": "", "off": sorted(
            k for k, v in d["fleet"].items() if not v)})
    for scope in ("env", "host"):
        for target in sorted(d[scope]):
            rows.append({"scope": scope, "target": target, "off": sorted(
                k for k, v in d[scope][target].items() if not v)})
    return rows
