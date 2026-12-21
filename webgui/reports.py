"""Daily / monthly / yearly operations report for the fleet.

Asked for as: "there should be some kind of exportable daily monthly and yearly
report on all hosts, patching, scheduled events etc".

What this can and cannot honestly say
-------------------------------------
The controller keeps two very different kinds of record, and a report that
blurred them would be worse than no report:

  * A DURABLE, period-scoped record — the activity log. Every operator action,
    every key-only call, every scheduled run, each with a timestamp, and now
    (see the 'schedule' source) including the unattended 02:00 runs that used
    to leave no trace at all. Anything this report says about a PERIOD comes
    from there.

  * A CURRENT snapshot — the host inventory and the last patch sweep. There are
    no daily snapshots of either, so nobody can say from this data what the
    fleet looked like last March. Those sections are therefore labelled as of
    now, with the age of the sweep they came from, rather than being presented
    as if they described the period.

Keeping that distinction explicit is the point. A "yearly patching report" that
silently showed today's pending-update counts under a 2025 heading would be
read as history, and acted on as history.

The builder is a pure function over data handed to it, so the shape of a report
can be tested without a controller, a fleet or a clock.
"""
from __future__ import annotations

import csv
import io
import time
from datetime import datetime, timedelta, timezone

PERIODS = ("day", "month", "year")

# Report rows are grouped by what they ARE, not by who called them. These are
# matched against the recorded command (which the controller stores verbatim,
# secrets redacted) and against the human description, because the same action
# arrives by three routes: a console tool run, a schedule, and the API.
_PATCH_CMD_FRAGMENTS = (
    "apt-get upgrade", "apt-get dist-upgrade", "apt upgrade",
    "unattended-upgrade", "dnf upgrade", "dnf update", "yum update",
    "yum --security update", "zypper --non-interactive update",
    "zypper --non-interactive patch", "pacman -syu",
    "apt-get install --only-upgrade",
)
_PATCH_DESC_FRAGMENTS = (
    "install all updates", "install security updates", "install updates",
    "security updates installed",
)
# A bare "reboot" is NOT in this list, and that is deliberate: the posture sweep
# runs `cat /var/run/reboot-required` on every host on every dashboard load, and
# a fragment match on the word counted each of those as a reboot. A report that
# said a fleet rebooted 300 times last month because it checked 300 times is
# worse than one that said nothing. These are the invocations that actually
# bring a host down (see client/_api_dispatch.cmd_reboot_host, which emits both
# of the first two).
_REBOOT_CMD_FRAGMENTS = ("shutdown -r", "systemctl reboot", "reboot -f",
                         "/sbin/reboot", "systemd-run", "init 6")
_REBOOT_DESC_FRAGMENTS = ("reboot",)


def _tz(name=None):
    """A tzinfo for `name`, or UTC. NEVER raises: a slim container with no tz
    database must still be able to produce a report, in UTC, rather than 500."""
    if not name:
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:          # noqa: BLE001 — unknown zone, or no tz database
        return timezone.utc


def period_bounds(period, date=None, tz=None):
    """(start_ts, end_ts, label) for one reporting period, half-open: a row at
    exactly end_ts belongs to the NEXT period, so consecutive reports neither
    double-count a row nor drop one.

    `date` is 'YYYY-MM-DD' (day), 'YYYY-MM' (month) or 'YYYY' (year); a longer
    form is accepted for a shorter period, so one date picker can drive all
    three. Omitted means the period containing now, IN THE GIVEN ZONE — the
    whole point of carrying a timezone is that "today" is not the same day for
    the operator and for a container running UTC.
    """
    if period not in PERIODS:
        raise ValueError(f"period must be one of {', '.join(PERIODS)}")
    zone = _tz(tz)
    now = datetime.now(zone)
    y, m, d = now.year, now.month, now.day
    if date:
        parts = str(date).strip().split("-")
        try:
            y = int(parts[0])
            if len(parts) > 1:
                m = int(parts[1])
            if len(parts) > 2:
                d = int(parts[2])
        except (TypeError, ValueError):
            raise ValueError(f"could not read '{date}' as a date")
        if len(parts) < 2:
            m = 1
        if len(parts) < 3:
            d = 1
    if not 1 <= m <= 12:
        raise ValueError(f"month {m} is not a month")

    if period == "day":
        try:
            start = datetime(y, m, d, tzinfo=zone)
        except ValueError:
            raise ValueError(f"{y:04d}-{m:02d}-{d:02d} is not a date")
        end = start + timedelta(days=1)
        label = start.strftime("%A %d %B %Y")
    elif period == "month":
        start = datetime(y, m, 1, tzinfo=zone)
        end = datetime(y + (m == 12), (m % 12) + 1, 1, tzinfo=zone)
        label = start.strftime("%B %Y")
    else:
        start = datetime(y, 1, 1, tzinfo=zone)
        end = datetime(y + 1, 1, 1, tzinfo=zone)
        label = start.strftime("%Y")
    # A day is not always 86400 seconds long and a local midnight is not always
    # a UTC midnight: the bounds are computed in the zone and converted, so a
    # DST changeover shortens or lengthens the day instead of shifting it.
    return start.timestamp(), end.timestamp(), label


def is_patching(row):
    cmd = (row.get("command") or "").lower()
    desc = (row.get("description") or "").lower()
    return (any(f in cmd for f in _PATCH_CMD_FRAGMENTS)
            or any(f in desc for f in _PATCH_DESC_FRAGMENTS))


def is_reboot(row):
    cmd = (row.get("command") or "").lower()
    desc = (row.get("description") or "").lower()
    # Guard against "rebooted" inside an unrelated sentence being enough: a
    # reboot shows as a reboot COMMAND or as an action whose label is about
    # rebooting, not as any row that happens to mention the word.
    # systemd-run alone is a scheduler, not a reboot — it is in the list because
    # that is how the controller defers one, so it only counts alongside the
    # reboot it defers.
    if "systemd-run" in cmd and "reboot" not in cmd:
        return False
    if any(f in cmd for f in _REBOOT_CMD_FRAGMENTS):
        return True
    # A CHECK for a pending reboot is a read, not a reboot.
    if "reboot-required" in cmd or "pending" in desc:
        return False
    return desc.startswith("reboot") or desc.endswith("reboot") or ": reboot" in desc


def _iso(ts, zone):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), zone).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _schedule_name(job):
    return (job.get("name") or job.get("action") or job.get("id") or "schedule")


def build(period, start_ts, end_ts, label, *, hosts=None, updates=None,
          schedules=None, activity=None, tz=None, now=None, updates_ts=None,
          updates_cached=None, generated_by="", controller_version=""):
    """Assemble the report. Pure: everything it reports on is handed in.

    `activity` is every retained activity row inside [start_ts, end_ts).
    `hosts` and `updates` are CURRENT readings and are labelled as such.
    """
    zone = _tz(tz)
    now = time.time() if now is None else now
    hosts = list(hosts or [])
    updates = list(updates or [])
    schedules = list(schedules or [])
    activity = list(activity or [])

    # ---- who and what acted, over the period ------------------------------
    by_source, by_actor = {}, {}
    for r in activity:
        src = r.get("source") or "api"
        by_source[src] = by_source.get(src, 0) + 1
        who = r.get("username") or "(unknown)"
        by_actor[who] = by_actor.get(who, 0) + 1

    patch_rows = [r for r in activity if is_patching(r)]
    reboot_rows = [r for r in activity if is_reboot(r)]
    scheduled_rows = [r for r in activity if (r.get("source") == "schedule")]
    # The scheduler writes one summary row per RUN with no host; the per-host
    # rows of the same run carry the host. Separating them is what makes
    # "patching ran on 9 of 10 hosts" readable as one line plus its detail.
    run_rows = [r for r in scheduled_rows
                if (r.get("description") or "").startswith("Scheduled:")]
    operator_rows = [r for r in activity if (r.get("source") == "user")]

    def _hosts_touched(rows):
        return sorted({(r.get("host") or "").strip() for r in rows} - {""})

    # ---- the fleet, as it stands now --------------------------------------
    env_counts = {}
    for h in hosts:
        env = h.get("environment") or "Unassigned"
        env_counts[env] = env_counts.get(env, 0) + 1
    online = sum(1 for h in hosts if h.get("online") is True)
    offline = sum(1 for h in hosts if h.get("online") is False)
    unknown = sum(1 for h in hosts if h.get("online") is None)

    host_rows = [{
        "host": h.get("label") or h.get("id") or "",
        "environment": h.get("environment") or "Unassigned",
        "kind": h.get("kind") or "",
        "address": h.get("address") or "",
        "online": h.get("online"),
        "last_seen": _iso(h.get("last_seen"), zone),
        "os": h.get("os") or h.get("os_pretty") or "",
        "agent_version": h.get("agent_version") or "",
    } for h in sorted(hosts, key=lambda x: (x.get("environment") or "~",
                                            (x.get("label") or "").lower()))]

    # ---- patching, in two halves that must not be confused ----------------
    pending_rows, pending_total, pending_security, needs_reboot = [], 0, 0, 0
    # The patch sweep names its columns `host`/`total`/`security`/`reboot`; the
    # host inventory names the same host `label`. Both spellings are read here
    # rather than renamed at one call site, because a report that silently
    # reported 0 pending updates for every host — which is what a key miss looks
    # like — is indistinguishable from a fully patched fleet.
    def _pick(d, *names):
        for n in names:
            if d.get(n) is not None:
                return d[n]
        return None

    for u in sorted(updates, key=lambda x: str(_pick(x, "host", "label", "id") or "").lower()):
        n = _pick(u, "total", "updates")
        sec = _pick(u, "security", "security_updates")
        reboot = bool(_pick(u, "reboot", "reboot_required"))
        pending_rows.append({
            "host": _pick(u, "host", "label", "id") or "",
            "updates": n,
            "security": sec,
            "reboot_required": reboot,
            "error": u.get("error") or "",
        })
        if isinstance(n, int):
            pending_total += n
        if isinstance(sec, int):
            pending_security += sec
        if reboot:
            needs_reboot += 1

    # ---- scheduled events --------------------------------------------------
    sched_rows = []
    for job in schedules:
        name = _schedule_name(job)
        runs = [r for r in run_rows
                if f"Scheduled: {name} ·" in (r.get("description") or "")]
        outcomes = {"ok": 0, "partial": 0, "error": 0, "other": 0}
        for r in runs:
            d = (r.get("description") or "")
            bits = [b.strip() for b in d.split("·")]
            st = bits[1] if len(bits) > 1 else ""
            outcomes[st if st in outcomes else "other"] += 1
        sched_rows.append({
            "schedule": name,
            "action": job.get("action") or "",
            "cadence": job.get("cadence") or "",
            "at": job.get("at") or "",
            "enabled": bool(job.get("enabled", True)),
            "targets": len(job.get("targets") or []) or "all",
            "created_by": job.get("created_by") or "",
            "runs_in_period": len(runs),
            "ok": outcomes["ok"], "partial": outcomes["partial"],
            "error": outcomes["error"],
            "last_run": _iso(job.get("last_run"), zone),
            "last_status": job.get("last_status") or "",
            "last_detail": job.get("last_detail") or "",
        })

    # Runs whose schedule no longer exists still happened, and a report that
    # dropped them would under-count exactly the deleted-schedule case an
    # operator is most likely to be asking about.
    named = {f"Scheduled: {_schedule_name(j)} ·" for j in schedules}
    orphan_runs = [r for r in run_rows
                   if not any(n in (r.get("description") or "") for n in named)]

    return {
        "meta": {
            "period": period,
            "label": label,
            "start": _iso(start_ts, zone),
            "end": _iso(end_ts, zone),
            "start_ts": start_ts,
            "end_ts": end_ts,
            "timezone": getattr(zone, "key", "UTC"),
            "generated_at": _iso(now, zone),
            "generated_by": generated_by,
            "controller_version": controller_version,
            # Said plainly, in the report, because it governs how every number
            # below may be read.
            "scope_note": ("Activity, patching actions and scheduled runs cover "
                           "the period. The host inventory and the pending-update "
                           "counts are the CURRENT state — the controller keeps no "
                           "daily snapshot of either, so they describe the fleet "
                           "now, not during the period."),
        },
        "hosts": {
            "as_of": _iso(now, zone),
            "total": len(hosts),
            "online": online, "offline": offline, "unknown": unknown,
            "by_environment": env_counts,
            "rows": host_rows,
        },
        "patching": {
            "pending_as_of": _iso(updates_ts, zone) if updates_ts else "",
            "pending_from_cache": updates_cached,
            "hosts_scanned": len(pending_rows),
            "pending_updates": pending_total,
            "pending_security_updates": pending_security,
            "hosts_awaiting_reboot": needs_reboot,
            "pending_rows": pending_rows,
            "actions_in_period": len(patch_rows),
            "hosts_patched_in_period": _hosts_touched(patch_rows),
            "reboots_in_period": len(reboot_rows),
            "action_rows": [{
                "when": _iso(r.get("timestamp"), zone),
                "who": r.get("username") or "",
                "source": r.get("source") or "",
                "host": r.get("host") or "",
                "action": r.get("description") or "",
            } for r in sorted(patch_rows, key=lambda r: r.get("timestamp") or 0)],
        },
        "schedules": {
            "configured": len(schedules),
            "runs_in_period": len(run_rows),
            "rows": sched_rows,
            "orphan_runs": [{
                "when": _iso(r.get("timestamp"), zone),
                "summary": r.get("description") or "",
            } for r in sorted(orphan_runs, key=lambda r: r.get("timestamp") or 0)],
            "dispatch_rows": [{
                "when": _iso(r.get("timestamp"), zone),
                "host": r.get("host") or "",
                "action": r.get("description") or "",
            } for r in sorted((r for r in scheduled_rows if r not in run_rows),
                              key=lambda r: r.get("timestamp") or 0)],
        },
        "activity": {
            "total": len(activity),
            "by_source": by_source,
            "by_actor": dict(sorted(by_actor.items(), key=lambda kv: -kv[1])),
            "operator_actions": len(operator_rows),
            "rows": [{
                "when": _iso(r.get("timestamp"), zone),
                "who": r.get("username") or "",
                "source": r.get("source") or "",
                "host": r.get("host") or "",
                "action": r.get("description") or "",
            } for r in sorted(activity, key=lambda r: r.get("timestamp") or 0)],
        },
    }


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def to_csv(report):
    """One CSV holding every section, each under a `# section` banner row.

    One file rather than a zip of five, because the thing an operator does with
    this is open it in a spreadsheet and send it on, and a report split across
    five downloads stops being one report.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    meta = report.get("meta", {})
    w.writerow(["# Sysible Controller report"])
    for k in ("period", "label", "start", "end", "timezone", "generated_at",
              "generated_by", "controller_version"):
        if meta.get(k) not in (None, ""):
            w.writerow([k, meta[k]])
    if meta.get("scope_note"):
        w.writerow(["note", meta["scope_note"]])

    def section(title, headers, rows):
        w.writerow([])
        w.writerow([f"# {title}"])
        if not rows:
            w.writerow(["(nothing recorded)"])
            return
        w.writerow(headers)
        for r in rows:
            w.writerow([("" if r.get(h) is None else r.get(h)) for h in headers])

    h = report.get("hosts", {})
    w.writerow([])
    w.writerow(["# Fleet summary (current)"])
    w.writerow(["as_of", h.get("as_of", "")])
    w.writerow(["hosts", h.get("total", 0)])
    w.writerow(["online", h.get("online", 0)])
    w.writerow(["offline", h.get("offline", 0)])
    w.writerow(["unknown", h.get("unknown", 0)])
    for env, n in (h.get("by_environment") or {}).items():
        w.writerow([f"environment: {env}", n])
    section("Hosts (current)",
            ["host", "environment", "kind", "address", "online", "last_seen",
             "os", "agent_version"], h.get("rows") or [])

    p = report.get("patching", {})
    w.writerow([])
    w.writerow(["# Patching"])
    w.writerow(["pending_as_of", p.get("pending_as_of", "")])
    w.writerow(["hosts_scanned", p.get("hosts_scanned", 0)])
    w.writerow(["pending_updates", p.get("pending_updates", 0)])
    w.writerow(["pending_security_updates", p.get("pending_security_updates", 0)])
    w.writerow(["hosts_awaiting_reboot", p.get("hosts_awaiting_reboot", 0)])
    w.writerow(["patch_actions_in_period", p.get("actions_in_period", 0)])
    w.writerow(["hosts_patched_in_period", ", ".join(p.get("hosts_patched_in_period") or [])])
    w.writerow(["reboots_in_period", p.get("reboots_in_period", 0)])
    section("Pending updates per host (current)",
            ["host", "updates", "security", "reboot_required", "error"],
            p.get("pending_rows") or [])
    section("Patching actions in the period",
            ["when", "who", "source", "host", "action"], p.get("action_rows") or [])

    s = report.get("schedules", {})
    w.writerow([])
    w.writerow(["# Scheduled events"])
    w.writerow(["schedules_configured", s.get("configured", 0)])
    w.writerow(["runs_in_period", s.get("runs_in_period", 0)])
    section("Schedules",
            ["schedule", "action", "cadence", "at", "enabled", "targets",
             "created_by", "runs_in_period", "ok", "partial", "error",
             "last_run", "last_status", "last_detail"], s.get("rows") or [])
    section("Scheduled runs with no matching schedule",
            ["when", "summary"], s.get("orphan_runs") or [])
    section("Scheduled dispatches per host",
            ["when", "host", "action"], s.get("dispatch_rows") or [])

    a = report.get("activity", {})
    w.writerow([])
    w.writerow(["# Activity"])
    w.writerow(["entries_in_period", a.get("total", 0)])
    w.writerow(["operator_actions", a.get("operator_actions", 0)])
    for src, n in (a.get("by_source") or {}).items():
        w.writerow([f"source: {src}", n])
    for who, n in (a.get("by_actor") or {}).items():
        w.writerow([f"actor: {who}", n])
    section("Activity in the period",
            ["when", "who", "source", "host", "action"], a.get("rows") or [])
    return buf.getvalue()


def filename(report, ext):
    """A download name that says what the file is without being opened."""
    meta = report.get("meta", {})
    stamp = (meta.get("start") or "")[:10] or "report"
    period = meta.get("period") or "report"
    if period == "month":
        stamp = stamp[:7]
    elif period == "year":
        stamp = stamp[:4]
    return f"sysible-{period}-report-{stamp}.{ext}"
