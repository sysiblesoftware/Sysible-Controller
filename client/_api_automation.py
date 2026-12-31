"""CRON & SYSTEMD TIMERS + HOST SOFTWARE MANAGEMENT dual-host command
builders - split out of client/api.py to keep individual file sizes
manageable. Imported via `from client._api_automation import *` at the
bottom of client/api.py.
"""
import re
import shlex


from client._pkgmgr import (
    pkgmgr_detect_fragment as _pkgmgr_detect_fragment,
    pkgmgr_dispatch as _pkgmgr_dispatch,
    zypper_transaction,
)


def cmd_list_cron_jobs() -> str:
    """Everything that can schedule a cron job on a typical Linux host:
    the connecting user's own crontab, /etc/crontab, and every file
    under /etc/cron.d."""
    return r"""
echo '== crontab -l (current user) =='
crontab -l 2>/dev/null || echo '(no crontab for this user, or crontab not available)'
echo
echo '== /etc/crontab =='
if [ -r /etc/crontab ]; then
    grep -vE '^[[:space:]]*(#|$)' /etc/crontab
else
    echo '(not present or not readable)'
fi
echo
echo '== /etc/cron.d/* =='
if [ -d /etc/cron.d ]; then
    for f in /etc/cron.d/*; do
        [ -f "$f" ] || continue
        echo "-- $f --"
        grep -vE '^[[:space:]]*(#|$)' "$f"
    done
else
    echo '(/etc/cron.d not present)'
fi
""".strip()


def cmd_add_cron_job(schedule: str, command: str, comment: str = "") -> str:
    """Appends one line to the connecting user's crontab."""
    schedule = (schedule or "").strip()
    command = (command or "").strip()
    # Reject CR/LF: an embedded newline survives shlex.quote and would inject an extra
    # crontab line (and bypass the 5-field check), just like the unit-file builders guard.
    _reject_newlines(schedule, "schedule")
    _reject_newlines(command, "command")
    _reject_newlines(comment or "", "comment")
    if not schedule:
        raise ValueError("Schedule cannot be empty (e.g. '*/15 * * * *', or '@reboot')")
    if not command:
        raise ValueError("Command cannot be empty")
    if not schedule.startswith("@") and len(schedule.split()) != 5:
        raise ValueError(
            "Schedule must have exactly 5 fields (minute hour day month weekday), "
            "or be an '@'-style shortcut like @reboot/@daily"
        )

    line = f"{schedule} {command}"
    if comment.strip():
        line += f"  # {comment.strip()}"

    return (
        f"(crontab -l 2>/dev/null; echo {shlex.quote(line)}) | crontab - "
        "&& echo 'Cron job added.' "
        "|| echo 'Failed to add cron job (crontab not available on this host?).'"
    )


def cmd_remove_cron_job(match_text: str) -> str:
    """Removes every line in the connecting user's crontab containing
    match_text."""
    match_text = (match_text or "").strip()
    if not match_text:
        raise ValueError("Provide the exact line (or a unique snippet/comment) to remove")

    q = shlex.quote(match_text)
    return (
        f"count=$(crontab -l 2>/dev/null | grep -F {q} | wc -l | tr -d ' '); "
        f"if [ -z \"$count\" ] || [ \"$count\" -eq 0 ] 2>/dev/null; then "
        "echo 'No crontab line matched that text.'; "
        "else "
        f"crontab -l 2>/dev/null | grep -vF {q} | crontab - "
        f"&& echo \"Removed $count matching line(s).\" "
        "|| echo 'Failed to update crontab.'; "
        "fi"
    )


def _reject_newlines(value: str, field: str) -> str:
    """A stored systemd/unit field is written into a heredoc-delimited file
    (`cat > unit <<'SYSIBLE_EOF'`). An embedded newline — a body line that is
    exactly `SYSIBLE_EOF`, or an injected `ExecStart=`/extra directive — would
    break out of the heredoc and run as shell at the task's privilege. Reject
    CR/LF at ingest (mirrors the guard _api_repo.py already applies)."""
    v = value or ""
    if "\n" in v or "\r" in v:
        raise ValueError(f"{field} may not contain newlines")
    return v


def _safe_unit_base(name: str) -> str:
    """A unit basename joined into /etc/systemd/system/<name>. Reject path
    separators and traversal so the write can't be redirected to another file
    (e.g. `../../etc/cron.d/x`) — shlex.quote blocks shell injection but not '/'."""
    n = (name or "").strip()
    if "/" in n or "\\" in n or ".." in n:
        raise ValueError("Unit name may not contain '/', '\\' or '..'")
    return n


def _timer_unit(name: str) -> str:
    name = _safe_unit_base(name)
    if not name:
        raise ValueError("Timer name cannot be empty")
    return name if name.endswith(".timer") else f"{name}.timer"


def cmd_list_timers() -> str:
    return (
        "systemctl list-timers --all --no-legend 2>/dev/null "
        "|| echo 'systemctl not available on this host'"
    )


def cmd_timer_status(name: str) -> str:
    return f"systemctl status {shlex.quote(_timer_unit(name))} --no-pager -l 2>&1; true"


def cmd_timer_start(name: str) -> str:
    return f"systemctl start {shlex.quote(_timer_unit(name))}"


def cmd_timer_stop(name: str) -> str:
    return f"systemctl stop {shlex.quote(_timer_unit(name))}"


def cmd_timer_enable(name: str) -> str:
    # --now so "Enable timer" actually starts it too (not just at next boot), matching
    # what the label implies and what cmd_create_systemd_timer does.
    u = shlex.quote(_timer_unit(name))
    # Capture the enable's real status so a polkit/sudo refusal surfaces as
    # non-zero (agent then retries under sudo) instead of the trailing `; true`
    # masking it as success. Status tail stays as a diagnostic.
    return (
        f"systemctl enable --now {u} 2>&1; rc=$?; "
        f"systemctl status {u} --no-pager -l 2>&1 | head -n 4; "
        f'exit "$rc"'
    )


def cmd_timer_disable(name: str) -> str:
    # --now so "Disable timer" also stops it immediately.
    u = shlex.quote(_timer_unit(name))
    return (
        f"systemctl disable --now {u} 2>&1; rc=$?; "
        f"if [ \"$rc\" -eq 0 ]; then echo 'Timer disabled and stopped.'; fi; "
        f'exit "$rc"'
    )


def cmd_create_systemd_timer(
    name: str,
    exec_start: str,
    on_calendar: str = "",
    on_boot_sec: str = "",
    on_unit_active_sec: str = "",
    description: str = "",
    run_as_user: str = "root",
    enable_now: bool = True,
) -> str:
    """Writes a paired oneshot .service (the thing that actually runs
    exec_start) and .timer (the schedule) in one action. At least one
    of on_calendar / on_boot_sec / on_unit_active_sec must be set."""
    base = _safe_unit_base(name)
    if base.endswith(".timer"):
        base = base[: -len(".timer")]
    if base.endswith(".service"):
        base = base[: -len(".service")]
    if not base:
        raise ValueError("Timer name cannot be empty")
    if not exec_start.strip():
        raise ValueError("ExecStart command cannot be empty")
    # These all flow into the unit-file heredoc body — reject newline breakout.
    for _fld, _val in (("ExecStart", exec_start), ("Description", description),
                       ("User", run_as_user), ("OnCalendar", on_calendar),
                       ("OnBootSec", on_boot_sec), ("OnUnitActiveSec", on_unit_active_sec)):
        _reject_newlines(_val, _fld)

    timer_lines = ["[Timer]"]
    have_schedule = False
    if on_calendar.strip():
        timer_lines.append(f"OnCalendar={on_calendar.strip()}")
        have_schedule = True
    if on_boot_sec.strip():
        timer_lines.append(f"OnBootSec={on_boot_sec.strip()}")
        have_schedule = True
    if on_unit_active_sec.strip():
        timer_lines.append(f"OnUnitActiveSec={on_unit_active_sec.strip()}")
        have_schedule = True
    if not have_schedule:
        raise ValueError("Set at least one of OnCalendar / OnBootSec / OnUnitActiveSec")
    timer_lines += ["", "[Install]", "WantedBy=timers.target"]

    service_lines = [
        "[Unit]",
        f"Description={description.strip() or base}",
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={exec_start.strip()}",
        f"User={run_as_user.strip() or 'root'}",
    ]

    service_path = f"/etc/systemd/system/{base}.service"
    timer_path = f"/etc/systemd/system/{base}.timer"
    service_body = "\n".join(service_lines)
    timer_body = "\n".join(timer_lines)

    cmd = (
        f"cat > {shlex.quote(service_path)} <<'SYSIBLE_EOF'\n"
        f"{service_body}\n"
        "SYSIBLE_EOF\n"
        f"cat > {shlex.quote(timer_path)} <<'SYSIBLE_EOF'\n"
        f"{timer_body}\n"
        "SYSIBLE_EOF\n"
        "systemctl daemon-reload"
    )
    if enable_now:
        cmd += f" && systemctl enable --now {shlex.quote(base + '.timer')}"
    return cmd


def cmd_delete_timer(name: str, delete_service: bool = True) -> str:
    """Stops + disables the timer, removes its unit file, and (by
    default) removes the paired .service unit cmd_create_systemd_timer()
    wrote alongside it."""
    # Strip a supplied .timer/.service suffix, then run through _safe_unit_base so a
    # traversal like `../../../etc/cron.d/foo` can't redirect the rm -f outside
    # /etc/systemd/system/ (shlex.quote blocks shell injection but NOT the '/' / '..').
    # Its sibling builders (cmd_create_systemd_timer, _timer_unit) already do this.
    base = (name or "").strip()
    if base.endswith(".timer"):
        base = base[: -len(".timer")]
    if base.endswith(".service"):
        base = base[: -len(".service")]
    base = _safe_unit_base(base)
    if not base:
        raise ValueError("Timer name cannot be empty")

    timer_unit = shlex.quote(f"{base}.timer")
    timer_path = shlex.quote(f"/etc/systemd/system/{base}.timer")

    cmd = (
        f"systemctl disable --now {timer_unit} 2>/dev/null; "
        f"rm -f {timer_path}"
    )
    if delete_service:
        service_path = shlex.quote(f"/etc/systemd/system/{base}.service")
        cmd += f"; rm -f {service_path}"
    cmd += "; systemctl daemon-reload && echo 'Timer removed.'"
    return cmd


# ---------------------------------------------------------
# ENVIRONMENT & SHELL - persistent, system-wide environment variables and
# shell aliases, managed through drop-in files under /etc/profile.d so every
# NEW login shell picks them up (existing sessions must re-login / re-source).
# The variable/alias NAME is charset-whitelisted (so it is safe to interpolate
# into the sed match regex); the VALUE/COMMAND is shlex.quote'd into the file
# line and CR/LF-rejected, then that whole line is written with a quoted
# `printf` - so a value can neither break out into the shell nor inject a
# second profile.d directive. Idempotent: setting an existing name replaces its
# line rather than appending a duplicate.
# ---------------------------------------------------------
_SYSIBLE_ENV_FILE = "/etc/profile.d/sysible-env.sh"
_SYSIBLE_ALIAS_FILE = "/etc/profile.d/sysible-aliases.sh"
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_ALIAS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*\Z")


def _validate_env_key(name: str) -> str:
    key = (name or "").strip()
    if not _ENV_KEY_RE.match(key):
        raise ValueError(
            "Environment variable name must start with a letter or underscore and "
            "contain only letters, digits, and underscores.")
    return key


def _validate_alias_name(name: str) -> str:
    a = (name or "").strip()
    if not _ALIAS_NAME_RE.match(a):
        raise ValueError(
            "Alias name must start with a letter or underscore and contain only "
            "letters, digits, underscores, or hyphens.")
    return a


def cmd_set_env_var(name: str, value: str = "") -> str:
    """Persist a system-wide environment variable in /etc/profile.d/sysible-env.sh
    (export NAME=VALUE), replacing any existing definition of NAME. Applies to new
    login shells."""
    key = _validate_env_key(name)
    _reject_newlines(value or "", "value")
    f = shlex.quote(_SYSIBLE_ENV_FILE)
    line = f"export {key}={shlex.quote(value or '')}"
    return (
        f"touch {f} && chmod 644 {f}; "
        f"sed -i '/^export {key}=/d' {f}; "
        f"printf '%s\\n' {shlex.quote(line)} >> {f} && "
        f"echo 'Set {key} in {_SYSIBLE_ENV_FILE} (applies to new login shells).'"
    )


def cmd_unset_env_var(name: str) -> str:
    """Remove a system-wide environment variable previously set via
    cmd_set_env_var (deletes its line from /etc/profile.d/sysible-env.sh)."""
    key = _validate_env_key(name)
    f = shlex.quote(_SYSIBLE_ENV_FILE)
    return (
        f"if [ -f {f} ]; then sed -i '/^export {key}=/d' {f} && "
        f"echo 'Removed {key} from {_SYSIBLE_ENV_FILE} (new login shells only).'; "
        f"else echo '{_SYSIBLE_ENV_FILE} does not exist; nothing to remove.'; fi"
    )


def cmd_set_alias(name: str, command: str) -> str:
    """Persist a system-wide shell alias in /etc/profile.d/sysible-aliases.sh
    (alias NAME='COMMAND'), replacing any existing alias of NAME. Applies to new
    login shells."""
    a = _validate_alias_name(name)
    _reject_newlines(command or "", "command")
    if not (command or "").strip():
        raise ValueError("Alias command cannot be empty.")
    f = shlex.quote(_SYSIBLE_ALIAS_FILE)
    line = f"alias {a}={shlex.quote(command)}"
    return (
        f"touch {f} && chmod 644 {f}; "
        f"sed -i '/^alias {a}=/d' {f}; "
        f"printf '%s\\n' {shlex.quote(line)} >> {f} && "
        f"echo 'Set alias {a} in {_SYSIBLE_ALIAS_FILE} (applies to new login shells).'"
    )


def cmd_remove_alias(name: str) -> str:
    """Remove a system-wide shell alias previously set via cmd_set_alias
    (deletes its line from /etc/profile.d/sysible-aliases.sh)."""
    a = _validate_alias_name(name)
    f = shlex.quote(_SYSIBLE_ALIAS_FILE)
    return (
        f"if [ -f {f} ]; then sed -i '/^alias {a}=/d' {f} && "
        f"echo 'Removed alias {a} from {_SYSIBLE_ALIAS_FILE}.'; "
        f"else echo '{_SYSIBLE_ALIAS_FILE} does not exist; nothing to remove.'; fi"
    )


def cmd_list_env_and_aliases() -> str:
    """Show the Sysible-managed environment variables and shell aliases (the
    contents of both drop-in files), so an operator can see what's set."""
    ef = shlex.quote(_SYSIBLE_ENV_FILE)
    af = shlex.quote(_SYSIBLE_ALIAS_FILE)
    return (
        f"echo '# {_SYSIBLE_ENV_FILE}'; [ -f {ef} ] && cat {ef} || echo '(none)'; "
        f"echo; echo '# {_SYSIBLE_ALIAS_FILE}'; [ -f {af} ] && cat {af} || echo '(none)'"
    )


# ---------------------------------------------------------
# HOST SOFTWARE MANAGEMENT - cross-distro package manager detection
# + package actions. Every command below detects which of dnf / yum /
# zypper / apt-get is actually present on the specific host it runs
# against at the moment it runs, so one click with a mixed-distro
# fleet checked does the right thing everywhere.
# ---------------------------------------------------------


def _pkg_quote_list(text: str) -> str:
    """Split whitespace-separated package names and shell-quote each one.

    Rejects any token beginning with '-'. shlex.quote stops shell-metacharacter
    injection but NOT *option* injection: a token like ``-o`` would otherwise be
    parsed by apt-get/dnf as an OPTION rather than a package operand
    (``-o DPkg::Pre-Invoke=<cmd>`` runs an arbitrary command as root and hides it
    from the command-policy scan of the built string). Callers additionally place
    a ``--`` end-of-options separator before the operands as a second layer."""
    out = []
    for tok in (text or "").split():
        if tok.startswith("-"):
            raise ValueError(
                f"Invalid package name {tok!r}: package names cannot begin with "
                "'-' (it would be interpreted as a command-line option).")
        out.append(shlex.quote(tok))
    return " ".join(out)


_SAFE_REPO_ALIAS_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")


def _validate_repo_alias(alias: str) -> str:
    alias = (alias or "").strip()
    if not alias:
        raise ValueError("Alias / Repository ID is required.")
    if not _SAFE_REPO_ALIAS_RE.match(alias):
        raise ValueError(
            "Alias / Repository ID may only contain letters, numbers, "
            "dots, dashes, and underscores."
        )
    return alias


def cmd_detect_host_environment() -> str:
    """Read-only: reports the OS distro (from /etc/os-release) and
    which package manager Host Software Management / Repository
    Management will use on this host."""
    detect = _pkgmgr_detect_fragment()
    return (
        f"{detect}; "
        "if [ -r /etc/os-release ]; then "
        ". /etc/os-release; "
        'echo "OS: ${PRETTY_NAME:-$NAME $VERSION}"; '
        "else echo 'OS: unknown (no /etc/os-release on this host)'; fi; "
        'echo "Package manager: $PKGMGR"'
    )


def cmd_install_packages(names: str) -> str:
    pkgs = _pkg_quote_list(names)
    if not pkgs:
        raise ValueError("Specify at least one package name.")
    return _pkgmgr_dispatch(
        rpm_cmd=f'"$PKGMGR" install -y -- {pkgs}',
        zypper_cmd=f'zypper --non-interactive install -- {pkgs}',
        apt_cmd=f'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y -- {pkgs}',
        pacman_cmd=f'pacman -Sy --needed --noconfirm {pkgs}',
    )


def cmd_install_local_package(remote_path: str) -> str:
    """Install a package FILE already sitting on the host (uploaded to
    `remote_path`, e.g. /tmp/foo.deb or /tmp/bar.rpm) via the host's package
    manager, so dependencies resolve from its repos. apt-get/dnf/yum take a
    local path directly; zypper needs --allow-unsigned-rpm for an unsigned
    file."""
    import shlex as _shlex
    remote_path = (remote_path or "").strip()
    if not remote_path:
        raise ValueError("No package file path given.")
    # A leading '-' would be parsed as an option by every manager; reject it, and
    # put a `--` end-of-options separator before the path as defense in depth
    # (apt-get/dnf/yum/zypper/pacman all honor `--`).
    if remote_path.startswith("-"):
        raise ValueError("Package file path cannot begin with '-' (it would be parsed as a command-line option); use an absolute path such as /tmp/foo.rpm.")
    q = _shlex.quote(remote_path)
    return _pkgmgr_dispatch(
        rpm_cmd=f'"$PKGMGR" install -y -- {q}',
        zypper_cmd=f'zypper --non-interactive install --allow-unsigned-rpm -- {q}',
        apt_cmd=f'DEBIAN_FRONTEND=noninteractive apt-get install -y -- {q}',
        # Arch installs a local package FILE (.pkg.tar.zst) with -U.
        pacman_cmd=f'pacman -U --noconfirm -- {q}',
    )


def cmd_remove_packages(names: str) -> str:
    pkgs = _pkg_quote_list(names)
    if not pkgs:
        raise ValueError("Specify at least one package name.")
    return _pkgmgr_dispatch(
        rpm_cmd=f'"$PKGMGR" remove -y -- {pkgs}',
        zypper_cmd=f'zypper --non-interactive remove -- {pkgs}',
        apt_cmd=f'DEBIAN_FRONTEND=noninteractive apt-get remove -y -- {pkgs}',
        pacman_cmd=f'pacman -R --noconfirm {pkgs}',
    )


# Opt-in resolver flags for the RPM (dnf/yum) update command, for when an update
# dead-ends on a dependency conflict (dnf itself suggests these). WHITELIST ONLY -- a
# free-form flag string would be a shell-injection vector, so only these known tokens map
# to a fixed flag and anything else is dropped. dnf-centric; that's where these conflicts
# arise. (`--nobest` is dnf-only, harmless-to-omit on yum.)
_RPM_UPDATE_FLAGS = {
    "nobest": "--nobest",
    "skip-broken": "--skip-broken",
    "allowerasing": "--allowerasing",
}


def _rpm_update_flags(flags: str) -> str:
    """Map an opt-in, space/comma-separated flag list to a VALIDATED dnf/yum flag string.
    Accepts tokens with or without leading dashes (e.g. 'nobest' or '--nobest'); unknown
    tokens are silently dropped, so a hostile value can never inject shell."""
    out = []
    for tok in (flags or "").replace(",", " ").split():
        mapped = _RPM_UPDATE_FLAGS.get(tok.strip().lstrip("-"))
        if mapped and mapped not in out:
            out.append(mapped)
    return (" " + " ".join(out)) if out else ""


# --------------------------------------------------------------------------
# PATCHING MUST NOT TAKE THE HOST OFF THE NETWORK.
#
# Reported: "my hypervisor isn't getting an IP after patching through the
# scheduler -- I have to reboot it to get an IP back."
#
# A Debian upgrade restarts services as it goes. NOT needrestart -- that was
# the obvious suspect and it is innocent: under DEBIAN_FRONTEND=noninteractive
# it downgrades ITSELF to list-only. From needrestart's own source:
#     $is_tty = 0   if($opt_r eq 'i' && $debian_noninteractive);
#     $opt_r  = 'l' if(!$is_tty && $opt_r eq 'i');
# The restarts come from the packages themselves. Every maintainer script that
# ships a systemd unit calls deb-systemd-invoke on upgrade, so upgrading
# network-manager, systemd, ifupdown or openvswitch restarts the network stack
# underneath whatever is running.
#
# On an ordinary host that is a blip. On a hypervisor the host's address sits
# on a bridge with the physical NIC enslaved, and a NetworkManager restart can
# leave the bridge up with no carrier and no lease: no IP until a reboot
# re-runs the whole startup sequence. Which is exactly the report, including
# why a reboot fixes it -- the on-disk config was never wrong, only the
# runtime state.
#
# policy-rc.d is the documented way to say "install it, do not start it":
# dpkg's invoke-rc.d consults it and treats exit 101 as "action forbidden". It
# is what container image builds use for the same reason. Services therefore
# keep running their OLD code until something restarts them, so this is only
# honest if the host SAYS so afterwards -- hence the needrestart list and the
# reboot-required report at the end, both of which the console already reads.
_APT_NO_RESTART_PRE = r"""
_PRC=/usr/sbin/policy-rc.d; _PRC_BAK=; _MARK=/run/sysible-patching
if [ -e "$_PRC" ]; then _PRC_BAK="$_PRC.sysible-$$"; cp -a "$_PRC" "$_PRC_BAK"; fi
_sysible_unhold() {
  rm -f "$_MARK"
  if [ -n "$_PRC_BAK" ]; then mv -f "$_PRC_BAK" "$_PRC"; else rm -f "$_PRC"; fi
}
# A trap is NOT enough and must not be relied on alone. POSIX shells run a
# trap only once the foreground command returns, so a TERM arriving during a
# twenty-minute apt sits unhandled until apt finishes -- and SIGKILL cannot be
# trapped at all. A policy-rc.d left behind forbids EVERY service start on
# that host, for good: far worse than the bug this fixes.
#
# So the guard is self-limiting. It forbids nothing unless a marker in /run
# exists and is recent. /run is a tmpfs, so a reboot clears it; the age check
# clears it even without one. Worst case after a kill -9 is a file that does
# nothing.
trap '_sysible_unhold' EXIT INT TERM HUP
: > "$_MARK" 2>/dev/null || _MARK=/tmp/sysible-patching; : > "$_MARK"
cat > "$_PRC" <<SYSIBLE_PRC && chmod 0755 "$_PRC"
#!/bin/sh
# Written by Sysible while patching, so a maintainer script cannot restart a
# running service -- the host's network above all -- underneath the upgrade.
# Self-limiting on purpose: see the marker checks below.
[ -f "$_MARK" ] || exit 0
[ -n "\$(find "$_MARK" -mmin +60 2>/dev/null)" ] && exit 0
exit 101
SYSIBLE_PRC
"""

# Even with policy-rc.d in place, make needrestart's mode explicit: a host
# whose /etc/needrestart/needrestart.conf sets $nrconf{restart} = 'a' restarts
# services on its own, and that setting beats the noninteractive downgrade.
_APT_NO_RESTART_ENV = (
    "DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 "
)

_APT_NO_RESTART_POST = r"""
_rc=$?
_sysible_unhold; trap - EXIT INT TERM HUP
# A patch that strands the host is worse than a patch that fails. The agent
# runs this LOCALLY, so it is still alive to put the network back even when
# the address it was reached on has gone.
if ! ip route show default 2>/dev/null | grep -q .; then
  echo "sysible: the default route disappeared during the upgrade - restoring networking" >&2
  { nmcli networking on \
      || systemctl restart NetworkManager \
      || systemctl restart systemd-networkd \
      || ifup -a; } >/dev/null 2>&1 || true
  sleep 5
  if ip route show default 2>/dev/null | grep -q .; then
    echo "sysible: networking restored" >&2
  else
    echo "sysible: STILL NO DEFAULT ROUTE after the upgrade - this host needs a reboot" >&2
  fi
fi
# Nothing was restarted, so say what is still running old code.
if command -v needrestart >/dev/null 2>&1; then
  _nr=$(needrestart -r l -b 2>/dev/null | grep -E '^NEEDRESTART-(SVC|KSTA)' || true)
  if [ -n "$_nr" ]; then
    echo "sysible: services are still running their old code (restart or reboot to apply):"
    echo "$_nr" | sed 's/^/  /'
  fi
fi
if [ -f /var/run/reboot-required ]; then
  echo "sysible: A REBOOT IS REQUIRED to finish applying these updates"
  [ -f /var/run/reboot-required.pkgs ] && sed 's/^/  /' /var/run/reboot-required.pkgs
fi
exit $_rc
"""


def _apt_upgrade_without_restarting_services(apt_cmd: str) -> str:
    """Wrap an apt UPGRADE so no maintainer script restarts a running service.

    Upgrades only. Installing a new package and having it start is what the
    operator asked for; upgrading one that is already carrying the host's
    network is not.
    """
    # No trailing newline: the dispatcher appends "; fi" straight after this,
    # and a newline before it leaves a bare ";" at the start of a line, which
    # is a shell syntax error that would break EVERY apt upgrade. Caught by
    # running the generated command through `dash -n`, which is now a test.
    return (_APT_NO_RESTART_PRE
            + apt_cmd.replace("DEBIAN_FRONTEND=noninteractive ",
                              _APT_NO_RESTART_ENV, 1)
            + "\n" + _APT_NO_RESTART_POST).strip()


def cmd_update_packages(names: str = "", flags: str = "") -> str:
    """Upgrades the named package(s), or every installed package if left blank.

    `flags` is an opt-in, whitelisted set of dnf/yum resolver flags (nobest, skip-broken,
    allowerasing) for when an update dead-ends on a dependency conflict -- applied only to
    the RPM command; ignored for apt/zypper."""
    pkgs = _pkg_quote_list(names)
    rf = _rpm_update_flags(flags)
    if pkgs:
        return _pkgmgr_dispatch(
            rpm_cmd=f'"$PKGMGR" update -y{rf} -- {pkgs}',
            zypper_cmd=zypper_transaction(f'zypper --non-interactive update -- {pkgs}',
                                         rerun_on_restart=True),
            apt_cmd=_apt_upgrade_without_restarting_services(
                f'apt-get update && DEBIAN_FRONTEND=noninteractive '
                f'apt-get install --only-upgrade -y -- {pkgs}'),
            # Arch does NOT support partial upgrades (`pacman -Sy pkg` is a documented
            # system-breaker). The only safe way to update anything is a full sync-upgrade,
            # so run that and say why rather than emitting the footgun.
            pacman_cmd=('echo "Arch does not support upgrading individual packages safely; '
                        'running a full system upgrade (pacman -Syu) instead." >&2; '
                        'pacman -Syu --noconfirm'),
        )
    return _pkgmgr_dispatch(
        rpm_cmd=f'"$PKGMGR" upgrade -y{rf}',
        zypper_cmd=zypper_transaction('zypper --non-interactive update',
                                      rerun_on_restart=True),
        apt_cmd=_apt_upgrade_without_restarting_services(
            'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y'),
        pacman_cmd='pacman -Syu --noconfirm',
    )


def cmd_package_status(names: str) -> str:
    """Read-only: for each named package, report whether it's installed on the
    host and its version, one clean machine-parseable line per package:
        SYSIBLE_PKG <name> installed <version>
        SYSIBLE_PKG <name> absent
    This is what makes the multi-host view meaningful — the console turns these
    lines into a per-host installed/not-installed tally instead of a wall of
    package-manager text."""
    pkgs = _pkg_quote_list(names)
    if not pkgs:
        raise ValueError("Specify at least one package name.")
    # Single quotes around the dpkg/rpm format specs so the shell leaves
    # ${db:...}/%{...} for the tool to expand; double quotes on echo so $p/$v
    # do expand.
    apt = (
        "for p in " + pkgs + "; do "
        "st=$(dpkg-query -W -f='${db:Status-Status}' \"$p\" 2>/dev/null); "
        "v=$(dpkg-query -W -f='${Version}' \"$p\" 2>/dev/null); "
        "if [ \"$st\" = installed ] && [ -n \"$v\" ]; then echo \"SYSIBLE_PKG $p installed $v\"; "
        "else echo \"SYSIBLE_PKG $p absent\"; fi; done"
    )
    rpm = (
        "for p in " + pkgs + "; do "
        "if v=$(rpm -q --qf '%{VERSION}-%{RELEASE}' \"$p\" 2>/dev/null); "
        "then echo \"SYSIBLE_PKG $p installed $v\"; else echo \"SYSIBLE_PKG $p absent\"; fi; done"
    )
    pacman = (
        "for p in " + pkgs + "; do "
        "v=$(pacman -Q \"$p\" 2>/dev/null | awk '{print $2}'); "
        "if [ -n \"$v\" ]; then echo \"SYSIBLE_PKG $p installed $v\"; "
        "else echo \"SYSIBLE_PKG $p absent\"; fi; done"
    )
    return _pkgmgr_dispatch(rpm_cmd=rpm, zypper_cmd=rpm, apt_cmd=apt, pacman_cmd=pacman)


def cmd_query_package(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("Specify a package name.")
    pkg = shlex.quote(name)
    return _pkgmgr_dispatch(
        rpm_cmd=f'"$PKGMGR" info {pkg} 2>/dev/null || rpm -qi {pkg}',
        zypper_cmd=f'zypper info {pkg}',
        apt_cmd=f'apt-cache show {pkg} 2>/dev/null || dpkg -s {pkg} 2>/dev/null || echo "Package not found:" {pkg}',
        # -Qi: installed package info; -Si: repo info for a not-yet-installed one.
        pacman_cmd=f'pacman -Qi {pkg} 2>/dev/null || pacman -Si {pkg} 2>/dev/null || echo "Package not found:" {pkg}',
    )


def cmd_verify_package(name: str) -> str:
    """Checks an installed package's files against the package
    manager's records. RPM-based hosts use `rpm -V` directly.
    Debian/Ubuntu uses debsums, which isn't installed by default."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Specify a package name.")
    pkg = shlex.quote(name)

    rpm_verify = (
        f'out=$(rpm -V {pkg} 2>&1); '
        f'if [ -z "$out" ]; then echo "OK -" {pkg} "- no discrepancies found."; '
        f'else echo "$out"; fi'
    )

    pacman_verify = (
        f'out=$(pacman -Qkk {pkg} 2>&1 | grep -vE "0 altered files|, 0 missing files"); '
        f'if [ -z "$out" ]; then echo "OK -" {pkg} "- no discrepancies found."; '
        f'else echo "$out"; fi'
    )
    return _pkgmgr_dispatch(
        rpm_cmd=rpm_verify,
        zypper_cmd=rpm_verify,
        apt_cmd=(
            'if ! command -v debsums >/dev/null 2>&1; then '
            'echo "debsums is not installed on this host - install it first '
            '(Install Packages: debsums), then re-run Verify Package Integrity."; '
            f'else out=$(debsums {pkg} 2>&1 | grep -v "OK$"); '
            f'if [ -z "$out" ]; then echo "OK -" {pkg} "- no discrepancies found."; '
            'else echo "$out"; fi; fi'
        ),
        pacman_cmd=pacman_verify,
    )


def cmd_clean_package_cache() -> str:
    return _pkgmgr_dispatch(
        rpm_cmd='"$PKGMGR" clean all',
        zypper_cmd='zypper clean --all',
        apt_cmd='apt-get clean',
        pacman_cmd='pacman -Sc --noconfirm',
    )


def cmd_search_packages(term: str) -> str:
    """Search the host's configured repositories for available packages
    matching `term` (name or summary), so you can find what to install
    without knowing the exact package name. Normalizes dnf/yum, zypper,
    and apt-cache search output to one "<name> <summary>" line per match
    (package name first, so the GUI can pull it out for an Install), and
    caps the result so a broad term doesn't return thousands of rows."""
    term = (term or "").strip()
    if not term:
        raise ValueError("Type something to search for first.")
    t = shlex.quote(term)
    detect = _pkgmgr_detect_fragment()
    return detect + "\n" + r"""{
  if [ "$PKGMGR" = "dnf" ] || [ "$PKGMGR" = "yum" ]; then
    "$PKGMGR" -q search """ + t + r""" 2>/dev/null | grep ' : ' | sed -e 's/\.[^. :]* : / /' -e 's/ : / /'
  elif [ "$PKGMGR" = "zypper" ]; then
    zypper -q search """ + t + r""" 2>/dev/null | awk -F'|' 'NF>=3 {n=$2; sub(/^ +/,"",n); sub(/ +$/,"",n); if(n!="" && n!="Name" && n !~ /^-+$/){s=$3; sub(/^ +/,"",s); sub(/ +$/,"",s); print n" "s}}'
  elif [ "$PKGMGR" = "pacman" ]; then
    pacman -Ss """ + t + r""" 2>/dev/null | awk '/^[^[:space:]]/{split($1,a,"/"); n=a[2]; getline d; sub(/^[[:space:]]+/,"",d); print n" "d}'
  else
    apt-cache search """ + t + r""" 2>/dev/null | sed 's/ - / /'
  fi
} | head -n 300
"""


def cmd_list_installed_packages() -> str:
    """Newline-per-package list, parsed by the GUI's filterable
    "Installed Packages" picker. Reads dpkg/rpm directly instead of
    going through dnf/zypper/apt-get's own listing subcommands."""
    return (
        'if command -v dpkg-query >/dev/null 2>&1; then '
        "dpkg-query -W -f='${Package}\\n' 2>/dev/null; "
        'elif command -v rpm >/dev/null 2>&1; then '
        "rpm -qa --qf '%{NAME}\\n' 2>/dev/null; "
        'elif command -v pacman >/dev/null 2>&1; then '
        "pacman -Qq 2>/dev/null; "
        'else echo "Neither dpkg, rpm nor pacman found on this host."; fi'
    )


# ----------------------------------------------------------------------
# Major / distribution release upgrade (leapp, dnf system-upgrade,
# do-release-upgrade, zypper migration / dup)
# ----------------------------------------------------------------------
# A `target` release/codename is interpolated into the shell (--releasever=,
# --target, leap $releasever). It is therefore STRICTLY whitelisted: it must
# start alphanumeric and contain only letters, digits, dot, dash or underscore.
# That set covers every real value ("9", "9.4", "40", "15.6", "noble") and
# excludes spaces and every shell metacharacter, so `target` can never inject
# shell. Anything else is rejected before it reaches a command string.
_RELEASE_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}\Z")


def _validate_release_target(target: str) -> str:
    """Return the trimmed target if it is empty or matches the whitelist; raise
    otherwise. Per-distro *requiredness* is enforced in the generated script (it
    depends on the host's distro, only known at run time), so empty is allowed
    here — format is all we can safely check up front."""
    t = (target or "").strip()
    if not t:
        return ""
    if not _RELEASE_TARGET_RE.match(t):
        raise ValueError(
            "Invalid target release. Use only letters, digits, dot, dash or "
            "underscore — e.g. '9', '9.4', '40', '15.6', or an Ubuntu codename "
            "like 'noble'."
        )
    return t


def _release_upgrade_script(target: str, assess: bool) -> str:
    """Build a distro-aware major/release-upgrade (or, when ``assess`` is True, a
    non-destructive pre-flight assessment) script.

    The mechanism is chosen from /etc/os-release at run time because it varies by
    distro *family*, which `dnf`-vs-`zypper`-vs-`apt` alone can't distinguish:
      * RHEL family (rhel/rocky/almalinux/centos/oracle) -> Leapp
      * Fedora                                           -> dnf system-upgrade (needs target releasever)
      * Ubuntu                                           -> do-release-upgrade
      * Debian                                           -> not automated (guidance only; sources-list rewrite)
      * openSUSE Leap                                    -> zypper dup at --releasever (needs target)
      * openSUSE Tumbleweed                              -> zypper dup (rolling; no target)
      * SLES/SLED                                        -> zypper migration (needs SCC/RMT registration)

    Nothing here auto-reboots: RHEL/Fedora stage the transaction and print the
    reboot command; the operator (or a follow-up rollout) reboots deliberately.
    `target` is whitelisted by _validate_release_target() so it is safe to inline.
    """
    t = _validate_release_target(target)
    mode = "assess" if assess else "upgrade"
    # `set -e` is deliberately omitted: several assessment commands (e.g.
    # `do-release-upgrade -c`) return non-zero benignly, and each branch does its
    # own error handling.
    return f'''MODE={mode}
TARGET="{t}"
if [ ! -r /etc/os-release ]; then echo "Cannot detect OS: /etc/os-release is missing." >&2; exit 1; fi
. /etc/os-release
echo "Current OS: ${{PRETTY_NAME:-${{ID:-unknown}}}}"

# Resolve the distro family (explicit IDs first, then ID_LIKE as a fallback).
family=unknown
case "${{ID:-}}" in
  fedora) family=fedora ;;
  rhel|centos|rocky|almalinux|ol|oracle|scientific) family=rhel ;;
  ubuntu) family=ubuntu ;;
  debian|raspbian) family=debian ;;
  opensuse-leap|opensuse|opensuse-microos) family=leap ;;
  opensuse-tumbleweed) family=tumbleweed ;;
  sles|sled|suse) family=sles ;;
  *)
    case " ${{ID_LIKE:-}} " in
      *rhel*|*centos*|*fedora*) family=rhel ;;
      *suse*) family=leap ;;
      *ubuntu*) family=ubuntu ;;
      *debian*) family=debian ;;
    esac ;;
esac
echo "Upgrade family: $family (mode: $MODE)"
echo

need_target() {{
  if [ -z "$TARGET" ]; then
    echo "This host ($family) needs an explicit target version — re-run with the Target field set (e.g. $1)." >&2
    exit 2
  fi
}}

case "$family" in
  rhel)
    PKGMGR="$(command -v dnf 2>/dev/null || command -v yum 2>/dev/null)"
    if [ -z "$PKGMGR" ]; then echo "No dnf/yum found — cannot run Leapp." >&2; exit 1; fi
    if ! "$PKGMGR" install -y leapp-upgrade; then
      echo "Could not install leapp-upgrade. Ensure the OS repos/subscription that ship Leapp are enabled." >&2
      exit 1
    fi
    if [ "$MODE" = assess ]; then
      echo "Running Leapp pre-upgrade assessment (no changes to the running system)…"
      leapp preupgrade ${{TARGET:+--target "$TARGET"}} || true
      echo
      echo "Review the report and resolve every inhibitor BEFORE upgrading:"
      echo "  /var/log/leapp/leapp-report.txt"
    else
      echo "Running Leapp upgrade (this refuses to proceed if inhibitors remain)…"
      leapp upgrade ${{TARGET:+--target "$TARGET"}}
      echo
      echo "Leapp staged the upgrade. REBOOT to run the actual upgrade transaction:"
      echo "  sudo shutdown -r now"
      echo "The first boot runs the RPM transaction in the upgrade initramfs — do NOT interrupt it."
    fi
    ;;

  fedora)
    need_target "40"
    if [ "$MODE" = assess ]; then
      echo "Plan: dnf system-upgrade to Fedora $TARGET. Assessment refreshes metadata only."
      dnf -y --refresh check-update >/dev/null 2>&1 || true
      echo "Ready. Run the upgrade action to download Fedora $TARGET, then reboot to apply."
    else
      dnf -y --refresh upgrade
      # Install the plugin matching the ACTIVE dnf: on Fedora 41+ /usr/bin/dnf is
      # dnf5, which does not load the dnf4 Python plugin - installing the dnf4
      # `dnf-plugin-system-upgrade` there succeeds but never registers the
      # `system-upgrade` command, so download fails with "unknown command". Key off
      # the backend rather than relying on install-failure fallthrough.
      if dnf --version 2>/dev/null | grep -q '^dnf5'; then
        dnf -y install dnf5-plugin-system-upgrade || true
      else
        dnf -y install dnf-plugin-system-upgrade || true
      fi
      dnf -y system-upgrade download --releasever="$TARGET"
      echo
      echo "Downloaded Fedora $TARGET. Apply it with a reboot into the offline upgrade:"
      echo "  sudo dnf system-upgrade reboot"
    fi
    ;;

  ubuntu)
    export DEBIAN_FRONTEND=noninteractive
    apt-get install -y update-manager-core >/dev/null 2>&1 || true
    if [ "$MODE" = assess ]; then
      echo "Checking for an available Ubuntu release upgrade…"
      if do-release-upgrade -c; then :; else
        echo "No new release offered (or /etc/update-manager/release-upgrades Prompt= policy blocks it)."
      fi
    else
      apt-get update && apt-get -y upgrade
      echo "Starting do-release-upgrade (non-interactive)…"
      do-release-upgrade -f DistUpgradeViewNonInteractive
    fi
    ;;

  debian)
    echo "Debian has no do-release-upgrade. Major-version upgrades are done by:" >&2
    echo "  1) point /etc/apt/sources.list (and sources.list.d/*) at the new codename (e.g. bookworm)" >&2
    echo "  2) apt-get update && apt-get -y upgrade && apt-get -y full-upgrade" >&2
    echo "Sysible does not auto-rewrite Debian sources — run this through your change process." >&2
    [ "$MODE" = assess ] && exit 0 || exit 2
    ;;

  tumbleweed)
    zypper --non-interactive refresh
    if [ "$MODE" = assess ]; then
      echo "openSUSE Tumbleweed is rolling — assessing with a dry-run dup…"
      zypper --non-interactive dup --dry-run
    else
      zypper --non-interactive dup
      echo
      echo "Distribution upgrade applied. Reboot to boot the new kernel: sudo shutdown -r now"
    fi
    ;;

  leap)
    need_target "15.6"
    zypper --releasever="$TARGET" refresh
    if [ "$MODE" = assess ]; then
      echo "Assessing openSUSE Leap $TARGET distribution upgrade (dry-run)…"
      zypper --releasever="$TARGET" --non-interactive dup --dry-run --allow-vendor-change
    else
      zypper --releasever="$TARGET" --non-interactive dup --allow-vendor-change
      echo
      echo "Distribution upgrade to Leap $TARGET applied. Reboot to boot the new kernel: sudo shutdown -r now"
    fi
    ;;

  sles)
    if ! command -v zypper >/dev/null 2>&1; then echo "zypper not found." >&2; exit 1; fi
    if [ "$MODE" = assess ]; then
      echo "Assessing SLES migration (needs SCC/RMT registration). Available targets:"
      zypper --non-interactive migration --dry-run || {{
        echo "Migration query failed — confirm the system is registered (SUSEConnect --status-text)." >&2; exit 1; }}
    else
      echo "Running SLES migration (zypper migration)…"
      zypper --non-interactive migration --auto-agree-with-licenses
      echo
      echo "Migration complete. Reboot to boot the new kernel: sudo shutdown -r now"
    fi
    ;;

  *)
    echo "Release upgrade is not supported/automated for this distro (ID=${{ID:-unknown}})." >&2
    exit 1
    ;;
esac'''


def cmd_release_upgrade_check(target: str = "") -> str:
    """Non-destructive pre-flight assessment of a major/distribution upgrade:
    detects the distro family and runs its assessment step (Leapp preupgrade,
    do-release-upgrade -c, zypper dup --dry-run, …). RHEL's Leapp path installs
    the leapp-upgrade tooling to produce its report; nothing else changes the
    running system, and nothing reboots."""
    return _release_upgrade_script(target, assess=True)


def cmd_release_upgrade(target: str = "") -> str:
    """Perform a major/distribution release upgrade with the right mechanism for
    the host's distro (Leapp, dnf system-upgrade, do-release-upgrade, zypper
    migration/dup). Fedora and openSUSE Leap require an explicit `target`
    version; RHEL/Ubuntu/Tumbleweed/SLES auto-select. Nothing auto-reboots — the
    RPM-family paths stage the transaction and print the reboot command."""
    return _release_upgrade_script(target, assess=False)


# ---------------------------------------------------------------------------
# Salt, for Sysible Baseline
# ---------------------------------------------------------------------------
# Baseline declares what a host must look like and evaluates it with
# `salt-call --local` ON THE HOST. Salt is therefore a hard prerequisite on
# every managed host, and until this existed there was no way to satisfy it
# from the product: a fleet without Salt failed every apply at once, and the
# console said so in a sentence about JSON.
#
# THE BUILDER LIVES HERE, not in Baseline. Baseline asks the Controller to
# install Salt on a host by name; it does not hand over a command to run. The
# Controller holds the only authenticated channel to the fleet and runs as root
# through it, so it builds every command it executes and accepts none from a
# caller — the same rule the updater states about its own allowlist. A Baseline
# that could post arbitrary shell here would be a second root on every host.

# Candidate packages that provide /usr/bin/salt-call, per package manager, in
# the order to try them.
#
# TRIED, NOT ASSUMED. Which package ships salt-call differs by distribution and
# has moved between releases: Debian splits the library into salt-common and
# the daemon into salt-minion, RHEL and openSUSE have shipped it under both
# `salt` and `salt-minion`, Arch has a single `salt`. Rather than encode one
# guess per distro and be quietly wrong on whichever changed, each candidate is
# tried and `command -v salt-call` decides. The CHECK is the source of truth,
# never the package name.
_SALT_PACKAGES = {
    "apt-get": ("salt-common", "salt-minion", "salt"),
    "dnf": ("salt", "salt-minion"),
    "yum": ("salt", "salt-minion"),
    "zypper": ("salt", "salt-minion"),
    "pacman": ("salt",),
}


def _pkg_refresh(mgr: str) -> str:
    """Refresh package metadata, where the manager needs that as its own step.

    Written for the Salt install and now shared with the log-server prepare:
    two builders that put a package on a host with the same five managers want
    the same two lines, and a second copy is a second place for a missing
    `|| true` to hide."""
    if mgr == "apt-get":
        return "apt-get update -qq || true;"
    if mgr == "zypper":
        return "zypper --non-interactive refresh >/dev/null 2>&1 || true;"
    return ""          # dnf/yum refresh as part of install; pacman uses -Sy


def _pkg_install_one(mgr: str, pkg: str, log: str = '"$PKG_LOG"') -> str:
    """One install attempt, with what the package manager said KEPT.

    Every attempt used to end in `>/dev/null 2>&1`, so the one thing that
    explains a failure — no network, no such package, an expired repo key, a
    404 on a mirror — was discarded at the moment it was produced. All the
    script could then say was "the package manager ran, but salt-call is still
    not on PATH", which is true of every one of those causes and distinguishes
    none of them. Nine hosts reported exactly that and the operator had nowhere
    to go next.

    The output goes to the caller's log file instead, appended so a cascade of
    attempts keeps all of them, and it is printed only if the host ends up
    without the thing. A successful install stays quiet: apt's progress chatter
    is not something anybody needs on the way past.
    """
    if mgr == "apt-get":
        cmd = f"DEBIAN_FRONTEND=noninteractive apt-get install -y -qq {pkg}"
    elif mgr == "pacman":
        cmd = f"pacman -Sy --needed --noconfirm {pkg}"
    elif mgr == "zypper":
        cmd = f"zypper --non-interactive install {pkg}"
    else:
        cmd = f"{mgr} install -y {pkg}"
    # The command is echoed into the log too: a bare error message does not say
    # which of the three candidate packages produced it.
    return (f'{{ echo "$ {cmd}"; {cmd} 2>&1; }} >>{log} 2>&1')


_TRUST_DIR = "/etc/sysible"
_TRUST_PATH = f"{_TRUST_DIR}/controller.crt"


def cmd_install_trust_cert(pem: str) -> str:
    """Put this Controller's trust anchor on a host, and restart its agent.

    Asked for as "There should be a 1 click option to push the trust cert to
    all the hosts", because replacing the Controller's certificate made every
    enrolled agent fail to connect until somebody downloaded the bundle and
    copied it to each machine by hand — which the Settings page said to do, in
    a red warning, with no way to do it.

    WRITTEN BESIDE, VERIFIED, THEN MOVED INTO PLACE. A half-written or
    truncated certificate at this path is worse than an out-of-date one: the
    agent cannot verify the Controller, so it cannot be reached to fix it, and
    the host is then only recoverable with physical or SSH access. openssl
    parses the new file BEFORE anything replaces the working one, and the move
    is atomic, so a host either keeps the cert it had or gets a whole valid new
    one.

    A PUBLIC CERTIFICATE, so it travels in the command itself. There is no
    private key here and nothing secret about a trust anchor — it is the thing
    the Controller hands to anyone who asks at /api/trust-certificate.

    The agent restart is conditional and never fatal: a host with no agent is a
    perfectly good place to have put the anchor ready for one, and saying "the
    install failed" because there was no service to bounce would be false.
    """
    pem = (pem or "").strip()
    if not pem:
        raise ValueError("no certificate to install")
    # The heredoc terminator must not occur in the body. It cannot — a PEM is
    # base64 between BEGIN/END lines — but checking beats assuming for a string
    # that is about to be interpolated into a shell script.
    eof = "SYSIBLE_TRUST_EOF"
    if eof in pem:
        raise ValueError("certificate contains the heredoc terminator")
    return "\n".join([
        "set -e",
        f"install -d -m 755 {_TRUST_DIR}",
        f"cat > {_TRUST_PATH}.new <<'{eof}'",
        pem,
        eof,
        # Parse it before it replaces anything.
        f'if command -v openssl >/dev/null 2>&1; then '
        f'if ! openssl x509 -in {_TRUST_PATH}.new -noout -subject >/dev/null 2>&1; then '
        f'rm -f {_TRUST_PATH}.new; '
        f'echo "The certificate did not arrive intact \u2014 openssl cannot read it, '
        f'so the one already on this host was left alone." >&2; exit 1; fi; fi',
        f"chmod 644 {_TRUST_PATH}.new",
        f"mv -f {_TRUST_PATH}.new {_TRUST_PATH}",
        # Trust stores, where the host keeps one. Best-effort: the agent reads
        # the file above directly, and this only helps anything else on the box
        # that talks to the Controller.
        "if [ -d /usr/local/share/ca-certificates ]; then "
        f"cp -f {_TRUST_PATH} /usr/local/share/ca-certificates/sysible-controller.crt "
        "&& update-ca-certificates >/dev/null 2>&1 || true; "
        "elif [ -d /etc/pki/ca-trust/source/anchors ]; then "
        f"cp -f {_TRUST_PATH} /etc/pki/ca-trust/source/anchors/sysible-controller.crt "
        "&& update-ca-trust extract >/dev/null 2>&1 || true; fi",
        # ...and the agent, if there is one.
        "restarted=no",
        "if command -v systemctl >/dev/null 2>&1 && "
        "systemctl list-unit-files sysible-agent.service >/dev/null 2>&1 && "
        "systemctl is-enabled sysible-agent.service >/dev/null 2>&1; then "
        "systemctl restart sysible-agent.service >/dev/null 2>&1 && restarted=yes; fi",
        f'fp=$(openssl x509 -in {_TRUST_PATH} -noout -fingerprint -sha256 2>/dev/null '
        f'| cut -d= -f2 || echo unknown)',
        'if [ "$restarted" = yes ]; then '
        f'echo "Trust certificate installed at {_TRUST_PATH} and the agent restarted. $fp"; '
        'else '
        f'echo "Trust certificate installed at {_TRUST_PATH}. No sysible-agent service '
        f'on this host, so there was nothing to restart. $fp"; fi',
    ])


def cmd_install_salt() -> str:
    """Put salt-call on this host, or say why it could not be done.

    MASTERLESS. Baseline runs `salt-call --local`: the state is written on the
    host and evaluated there, and there is no Salt master anywhere in this
    product. Several distributions ship salt-call only inside salt-minion,
    whose package starts a DAEMON that will then spend its life trying to reach
    a master that does not exist — filling the host's logs and showing as a
    failed unit on a host the console calls healthy. So where a minion service
    appears, it is stopped and disabled. Baseline is not a Salt installation
    and must not quietly become one.

    IDEMPOTENT. A host that already has salt-call is left completely alone,
    including one where the operator installed and configured Salt themselves.
    Reinstalling over that is not ours to do.

    NEWLINE-SEPARATED, deliberately. An earlier draft joined these with spaces
    and ran `set -e` straight into the `if` that follows it; the whole script
    died on line 1 with "Syntax error: then unexpected". It also makes the job
    log legible to the operator who ends up reading it.
    """
    SALT_LOG = '"$SALT_LOG"'
    lines = [
        "set -e",
        'if command -v salt-call >/dev/null 2>&1; then '
        'echo "salt-call is already installed: $(command -v salt-call)"; exit 0; fi',
        # The SHARED cascade — the same one every other builder here uses, so a
        # host served by dnf for packages is served by dnf for Salt.
        _pkgmgr_detect_fragment() + ";",
        'echo "Installing Salt with $PKGMGR" >&2',
        # Where each attempt's output goes.
        #
        # NO EXTERNAL BINARY. Everything here is a shell builtin or a
        # redirection: $$ for a unique name, `:` with > to create and truncate.
        # The first version used mktemp, rm and tail, which put three coreutils
        # on the critical path of a script that until then needed only
        # `command -v`, the package manager, and systemctl — and a host missing
        # any of them would have failed with "rm: not found" instead of
        # installing Salt. Nine tests caught it by running the script under a
        # PATH holding nothing but the fake package manager, which is exactly
        # what that harness is for.
        'SALT_LOG=/tmp/sysible-salt-install.$$.log',
        ': >"$SALT_LOG"',
    ]
    for mgr, pkgs in _SALT_PACKAGES.items():
        tries = " ".join(
            f'if ! command -v salt-call >/dev/null 2>&1; then '
            f'{_pkg_install_one(mgr, pkg, SALT_LOG)} || true; fi;'
            for pkg in pkgs)
        lines.append(
            f'if [ "$PKGMGR" = "{mgr}" ]; then {_pkg_refresh(mgr)} {tries} fi')
    lines += [
        # THE ANSWER. Everything above is an attempt.
        'if ! command -v salt-call >/dev/null 2>&1; then '
        'echo "$PKGMGR ran and salt-call is still not on PATH. What it said is '
        'below; Salt may simply not be packaged for this distribution, in which '
        'case install it by hand (https://docs.saltproject.io) and apply again." >&2; '
        # The reason, from the manager itself. Last 25 lines: the error is at
        # the end, and a whole apt transcript in a console row helps nobody.
        # Every attempt's command line and whatever it printed. The command
        # lines are logged even when the manager says nothing, so "it ran these
        # three and printed not one word" is itself a legible answer — which is
        # usually a manager that could not start at all.
        'echo "--- $PKGMGR output ---" >&2; '
        # Read with the shell rather than `cat`/`tail`, for the reason above.
        # The whole log, because a failed install's output is short — and
        # whatever reads this truncates it anyway.
        'while IFS= read -r __l; do echo "$__l" >&2; done <"$SALT_LOG"; '
        ': >"$SALT_LOG"; exit 1; fi',
        ': >"$SALT_LOG"',
        'if command -v systemctl >/dev/null 2>&1; then '
        'systemctl disable --now salt-minion >/dev/null 2>&1 || true; fi',
        'echo "Salt installed: $(salt-call --version 2>/dev/null || echo salt-call)"',
    ]
    return "\n".join(lines)


# --------------------------------------------------------- a logging server
#
# Asked for as "Make something where I can 'prepare' a logging server".
#
# The Controller could already SEND its activity log to a syslog collector --
# backend/log_forward.py, a cursor-keeping background forwarder with a Host
# field in Settings -- and the product contained nothing that could MAKE one.
# So the feature shipped assuming a SIEM somebody else had already built, which
# in a fleet of Linux boxes managed by this very console is a strange thing to
# assume.

_COLLECTOR_CONF = "/etc/rsyslog.d/49-sysible-collector.conf"
_COLLECTOR_DIR = "/var/log/sysible/remote"
_COLLECTOR_ROTATE = "/etc/logrotate.d/sysible-collector"

# 49, so it is read BEFORE the distribution's own 50-default.conf. The ruleset
# below ends in `stop`, and a rule that stops has to run before the rules it is
# stopping -- otherwise every received message also lands in the collector's
# own /var/log/syslog, which is the mess this is meant to avoid.

LOG_SERVER_PROTOCOLS = ("udp", "tcp")


def _collector_conf(protocol: str, port: int) -> str:
    """The rsyslog configuration this installs, as text.

    THE HOSTNAME ON THE WIRE DECIDES A FILE PATH, and nothing about a syslog
    datagram is authenticated -- anybody who can reach the port can claim any
    hostname they like, including `../../etc`. `secpath-replace` is rsyslog's
    own answer to exactly that: it replaces the characters that would let a
    property escape its directory. It is not optional decoration.
    """
    mod = "imudp" if protocol == "udp" else "imtcp"
    return "\n".join([
        "# Written by Sysible Controller - Settings > Syslog server > Prepare.",
        "# Edits here are replaced the next time that button is pressed.",
        "",
        f'module(load="{mod}")',
        f'input(type="{mod}" port="{port}" ruleset="sysible_remote")',
        "",
        '# One file per sending host, per program. secpath-replace sanitises both:',
        '# they come off the wire and are not to be trusted with a path.',
        'template(name="sysibleRemoteFile" type="string"',
        f'         string="{_COLLECTOR_DIR}/%HOSTNAME:::secpath-replace%'
        '/%PROGRAMNAME:::secpath-replace%.log")',
        "",
        'ruleset(name="sysible_remote") {',
        '  action(type="omfile" dynaFile="sysibleRemoteFile" createDirs="on"',
        '         dirCreateMode="0750" fileCreateMode="0640")',
        '  # Received messages belong in the files above and NOT also in this',
        "  # host's own syslog, which is what makes a collector unreadable.",
        "  stop",
        "}",
        "",
    ])


def _collector_rotate() -> str:
    """Rotation for what it collects.

    A log server with no rotation is a disk that fills, and this fleet has
    already had a host stop at 100% with the console unable to say why. Eight
    weekly generations, compressed: enough to look back over an incident,
    bounded enough that nobody has to think about it.
    """
    return "\n".join([
        "# Written by Sysible Controller - Settings > Syslog server > Prepare.",
        f"{_COLLECTOR_DIR}/*/*.log {{",
        "    weekly",
        "    rotate 8",
        "    compress",
        "    delaycompress",
        "    missingok",
        "    notifempty",
        "    create 0640 root root",
        "    sharedscripts",
        "    postrotate",
        "        if command -v systemctl >/dev/null 2>&1; then",
        "            systemctl kill -s HUP rsyslog.service >/dev/null 2>&1 || true",
        "        fi",
        "    endscript",
        "}",
        "",
    ])


def cmd_prepare_log_server(protocol: str = "udp", port: int = 514) -> str:
    """Turn one host into a syslog collector, or say why it could not be.

    IDEMPOTENT. rsyslog that is already installed is left where it is; the
    configuration is rewritten every time, because the button's whole promise
    is that afterwards the host is receiving on the protocol and port asked
    for, not that it was the first time somebody pressed it.

    IT PUTS THE CONFIGURATION BACK IF IT IS BAD. `rsyslogd -N1` is run against
    the written file before anything is restarted, and a config that does not
    validate is REMOVED and the exit is a failure. The alternative is a host
    whose logging daemon will not start, reached through a console whose next
    move would have been to look at its logs.

    IT DOES NOT CLAIM TO HAVE OPENED A PORT IT CANNOT SEE. The firewall step
    acts only on a ufw or firewalld that is actually running, and the last
    thing the script does is look for a listening socket and say plainly
    whether it found one -- including "could not check" on a host with neither
    ss nor netstat, which is not the same as "not listening".
    """
    protocol = str(protocol or "").strip().lower()
    if protocol == "tls":
        raise ValueError(
            "Preparing a TLS collector is not something this does: rsyslog "
            "needs a server certificate and private key on that host and the "
            "gnutls driver installed, and putting a key there is not a "
            "decision to make behind one button. Prepare the host for TCP, "
            "then add TLS to its rsyslog by hand and point the forwarder at it.")
    if protocol not in LOG_SERVER_PROTOCOLS:
        raise ValueError(
            "A log server can be prepared for udp or tcp, not %r." % protocol)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError("The port has to be a number, not %r." % (port,))
    if not 1 <= port <= 65535:
        raise ValueError("Port %d is not a port number." % port)

    conf = _collector_conf(protocol, port)
    rotate = _collector_rotate()
    # Neither file is operator-supplied -- both are built here out of a
    # validated protocol and a validated port -- so no terminator in them can
    # be anything but the text above.
    eof_c, eof_r = "SYSIBLE_RSYSLOG_EOF", "SYSIBLE_ROTATE_EOF"

    lines = [
        "set -e",
        f'PORT={port}',
        f'PROTO={protocol}',
        _pkgmgr_detect_fragment() + ";",
        # Same shape as the Salt install: keep what the manager said, show it
        # only if the host ends up without the package.
        'PKG_LOG=/tmp/sysible-logserver.$$.log',
        ': >"$PKG_LOG"',
        'if ! command -v rsyslogd >/dev/null 2>&1 '
        '&& ! [ -x /usr/sbin/rsyslogd ]; then '
        'echo "Installing rsyslog with $PKGMGR" >&2; fi',
    ]
    for mgr in ("apt-get", "dnf", "yum", "zypper", "pacman"):
        lines.append(
            f'if [ "$PKGMGR" = "{mgr}" ] '
            f'&& ! command -v rsyslogd >/dev/null 2>&1 '
            f'&& ! [ -x /usr/sbin/rsyslogd ]; then '
            f'{_pkg_refresh(mgr)} {_pkg_install_one(mgr, "rsyslog")} || true; fi')
    lines += [
        # rsyslogd lives in sbin, which is not always on a non-login PATH even
        # for root. Find it once and use that everywhere below.
        'if command -v rsyslogd >/dev/null 2>&1; then RSYSLOGD=rsyslogd; '
        'elif [ -x /usr/sbin/rsyslogd ]; then RSYSLOGD=/usr/sbin/rsyslogd; '
        'elif [ -x /sbin/rsyslogd ]; then RSYSLOGD=/sbin/rsyslogd; '
        'else RSYSLOGD=""; fi',
        'if [ -z "$RSYSLOGD" ]; then '
        'echo "$PKGMGR ran and rsyslogd is still not on this host. What it '
        'said is below." >&2; '
        'echo "--- $PKGMGR output ---" >&2; '
        'while IFS= read -r __l; do echo "$__l" >&2; done <"$PKG_LOG"; '
        ': >"$PKG_LOG"; exit 1; fi',
        ': >"$PKG_LOG"',

        f'mkdir -p {_COLLECTOR_DIR}',
        f'chmod 0750 {_COLLECTOR_DIR}',

        # KEEP WHAT WAS THERE until the new file has been checked.
        f'if [ -f {_COLLECTOR_CONF} ]; then '
        f'cp {_COLLECTOR_CONF} {_COLLECTOR_CONF}.prev 2>/dev/null || true; fi',
        f"cat >{_COLLECTOR_CONF} <<'{eof_c}'\n{conf}{eof_c}",
        f'chmod 0644 {_COLLECTOR_CONF}',

        # THE CHECK, before anything is restarted.
        'if ! "$RSYSLOGD" -N1 >/tmp/sysible-logserver-check.$$ 2>&1; then '
        'echo "rsyslog rejected the configuration this would have installed, '
        'so nothing was changed:" >&2; '
        'while IFS= read -r __l; do echo "$__l" >&2; done '
        '</tmp/sysible-logserver-check.$$; '
        f'if [ -f {_COLLECTOR_CONF}.prev ]; then '
        f'mv {_COLLECTOR_CONF}.prev {_COLLECTOR_CONF}; '
        f'else rm -f {_COLLECTOR_CONF}; fi; '
        'rm -f /tmp/sysible-logserver-check.$$; exit 1; fi',
        'rm -f /tmp/sysible-logserver-check.$$',
        f'rm -f {_COLLECTOR_CONF}.prev',

        f'if [ -d /etc/logrotate.d ]; then '
        f"cat >{_COLLECTOR_ROTATE} <<'{eof_r}'\n{rotate}{eof_r}\n"
        f'chmod 0644 {_COLLECTOR_ROTATE}; '
        f'else echo "No /etc/logrotate.d on this host, so nothing rotates '
        f'{_COLLECTOR_DIR} - set that up before it fills the disk." >&2; fi',

        'if command -v systemctl >/dev/null 2>&1; then '
        'systemctl enable rsyslog >/dev/null 2>&1 || true; '
        'systemctl restart rsyslog || { '
        'echo "rsyslog would not restart:" >&2; '
        'systemctl status rsyslog --no-pager 2>&1 | '
        'while IFS= read -r __l; do echo "$__l" >&2; done; exit 1; }; '
        'elif command -v service >/dev/null 2>&1; then '
        'service rsyslog restart || { echo "rsyslog would not restart." >&2; '
        'exit 1; }; '
        'else echo "No systemctl and no service command, so rsyslog was not '
        'restarted - the configuration is in place and will apply when it '
        'next starts." >&2; fi',

        # THE FIREWALL, only where one is actually running.
        'FW="no ufw or firewalld is running here"',
        'if command -v ufw >/dev/null 2>&1; then '
        'UFW=$(ufw status 2>/dev/null || true); '
        'case "$UFW" in *"Status: active"*) '
        'ufw allow "$PORT/$PROTO" >/dev/null 2>&1 '
        '&& FW="ufw now allows $PORT/$PROTO" '
        '|| FW="ufw is active and refused the rule for $PORT/$PROTO";; '
        'esac; fi',
        'case "$FW" in "no ufw"*) '
        'if command -v firewall-cmd >/dev/null 2>&1 '
        '&& firewall-cmd --state >/dev/null 2>&1; then '
        'if firewall-cmd --permanent --add-port="$PORT/$PROTO" >/dev/null 2>&1 '
        '&& firewall-cmd --reload >/dev/null 2>&1; then '
        'FW="firewalld now allows $PORT/$PROTO"; '
        'else FW="firewalld is running and refused the rule for $PORT/$PROTO"; '
        'fi; fi;; esac',

        # WHAT IS ACTUALLY LISTENING. Three outcomes, and "could not check" is
        # one of them: a host with neither ss nor netstat has not told us the
        # port is closed, and saying it did would be a lie in the one direction
        # that matters.
        'LISTEN=""; SAW=""',
        'if command -v ss >/dev/null 2>&1; then '
        'if [ "$PROTO" = udp ]; then LISTEN=$(ss -lnu 2>/dev/null || true); '
        'else LISTEN=$(ss -lnt 2>/dev/null || true); fi; SAW=ss; '
        'elif command -v netstat >/dev/null 2>&1; then '
        'if [ "$PROTO" = udp ]; then LISTEN=$(netstat -lnu 2>/dev/null || true); '
        'else LISTEN=$(netstat -lnt 2>/dev/null || true); fi; SAW=netstat; fi',
        'if [ -z "$SAW" ]; then '
        'BOUND="neither ss nor netstat is on this host, so whether it is '
        'listening could not be checked"; '
        'else case "$LISTEN" in *":$PORT "*|*":$PORT") '
        'BOUND="$SAW sees it listening on $PORT/$PROTO";; '
        '*) BOUND="$SAW does NOT see anything listening on $PORT/$PROTO";; '
        'esac; fi',

        'echo "rsyslog is configured to receive $PROTO on port $PORT."',
        f'echo "Received logs are filed under {_COLLECTOR_DIR}/<host>/<program>.log."',
        'echo "Firewall: $FW."',
        'echo "Socket: $BOUND."',
        # The exit code is the answer. A host where nothing is listening has
        # not been prepared, whatever the rest of this printed.
        'case "$BOUND" in *"does NOT see"*) exit 1;; esac',
    ]
    return "\n".join(lines)
