"""The Reports screen, in a real browser.

The report's own numbers are tested against the builder; what is tested here is
the part only a browser can answer: that the view renders every section without
throwing, that changing the period is a NEW request (not a reshuffle of what is
already on screen), that the CSV link is a download rather than a fetch, and
that the print stylesheet actually removes the controls — because the PDF this
feature promises is the browser's own print of this page, so the print rules are
the PDF's layout and nothing else checks them.

Run: pytest tests/
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = REPO / "webgui" / "frontend"
VIEW = FRONTEND / "src" / "views" / "Reports.jsx"
ESBUILD = FRONTEND / "node_modules" / ".bin" / "esbuild"
NODE_MODULES = FRONTEND / "node_modules"

_CHROMIUM_CANDIDATES = ("/opt/pw-browsers/chromium", "/usr/bin/chromium",
                        "/usr/bin/chromium-browser", "/usr/bin/google-chrome")


def _chromium():
    for c in _CHROMIUM_CANDIDATES:
        if pathlib.Path(c).is_file():
            return c
    return shutil.which("chromium") or shutil.which("google-chrome")


def _playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


pytestmark = [
    pytest.mark.skipif(not ESBUILD.is_file(), reason="esbuild is not installed"),
    pytest.mark.skipif(not _playwright(), reason="playwright is not installed"),
    pytest.mark.skipif(not _chromium(), reason="no chromium to drive"),
]

_REPORT = {
    "meta": {"period": "day", "label": "Sunday 15 March 2026",
             "start": "2026-03-15T00:00:00+00:00", "end": "2026-03-16T00:00:00+00:00",
             "start_ts": 1773532800, "end_ts": 1773619200, "timezone": "UTC",
             "generated_at": "2026-03-16T09:00:00+00:00", "generated_by": "alice",
             "controller_version": "3.0.1",
             "scope_note": "Activity, patching actions and scheduled runs cover the "
                           "period. The host inventory and the pending-update counts "
                           "are the CURRENT state."},
    "hosts": {"as_of": "2026-03-16T09:00:00+00:00", "total": 3, "online": 1,
              "offline": 1, "unknown": 1, "by_environment": {"prod": 2, "Unassigned": 1},
              "rows": [{"host": "web-01", "environment": "prod", "kind": "agent",
                        "address": "10.0.0.11", "online": True,
                        "last_seen": "2026-03-16T08:59:00+00:00", "os": "Ubuntu 24.04",
                        "agent_version": "3.0.1"},
                       {"host": "lab-01", "environment": "Unassigned", "kind": "ssh",
                        "address": "10.0.0.13", "online": None, "last_seen": "",
                        "os": "", "agent_version": ""}]},
    "patching": {"pending_as_of": "2026-03-16T08:45:00+00:00", "pending_from_cache": True,
                 "hosts_scanned": 2, "pending_updates": 12, "pending_security_updates": 3,
                 "hosts_awaiting_reboot": 1,
                 "pending_rows": [{"host": "web-01", "updates": 12, "security": 3,
                                   "reboot_required": True, "error": ""}],
                 "actions_in_period": 2, "hosts_patched_in_period": ["db-01", "web-01"],
                 "reboots_in_period": 1,
                 "action_rows": [{"when": "2026-03-15T02:00:11+00:00", "who": "schedule",
                                  "source": "schedule", "host": "web-01",
                                  "action": "[scheduled by alice] Install all updates"}]},
    "schedules": {"configured": 2, "runs_in_period": 1,
                  "rows": [{"schedule": "Nightly patching", "action": "all_updates",
                            "cadence": "daily", "at": "02:00", "enabled": True,
                            "targets": 2, "created_by": "alice", "runs_in_period": 1,
                            "ok": 0, "partial": 1, "error": 0,
                            "last_run": "2026-03-15T02:00:00+00:00",
                            "last_status": "partial",
                            "last_detail": "1/2 host(s) succeeded"}],
                  "orphan_runs": [{"when": "2026-03-15T03:00:00+00:00",
                                   "summary": "Scheduled: Deleted job · error · gone"}],
                  "dispatch_rows": [{"when": "2026-03-15T02:00:11+00:00",
                                     "host": "web-01",
                                     "action": "[scheduled by alice] Install all updates"}]},
    "activity": {"total": 7, "by_source": {"user": 2, "schedule": 4, "automation": 1},
                 "by_actor": {"schedule": 4, "alice": 2, "api-key": 1},
                 "operator_actions": 2,
                 "rows": [{"when": "2026-03-15T01:00:00+00:00", "who": "alice",
                           "source": "user", "host": "web-01",
                           "action": "Restarted nginx"}]},
}

_STUB_API = """
const calls = []; window.__calls = calls;
const REPORT = __REPORT__;
const explicit = {
  report: (period, date, tz) => {
    calls.push(["report", period, date, tz]);
    return Promise.resolve({ ...REPORT,
      meta: { ...REPORT.meta, period, label: period + " " + date } });
  },
};
const api = new Proxy(explicit, {
  get(t, k) { return (k in t) ? t[k] : (typeof k === "string" ? () => Promise.resolve([]) : undefined); },
});
export function apiUrl(p) { return p; }
export default api; export { api };
"""

_MAIN = """
import React from "react";
import { createRoot } from "react-dom/client";
import Reports from "./views/Reports.jsx";
createRoot(document.getElementById("root")).render(<Reports />);
"""

_HTML = ('<!doctype html><html lang="en" data-skin="brand"><head><meta charset="utf-8">'
         '<title>Reports</title><link rel="stylesheet" href="./styles.css">'
         '</head><body><div id="root"></div><script src="./app.js"></script></body></html>')


def _build(tmp):
    src = tmp / "src"
    (src / "views").mkdir(parents=True)
    shutil.copy2(VIEW, src / "views" / "Reports.jsx")
    (src / "components").mkdir(parents=True, exist_ok=True)
    for comp in ("CopyButton.jsx",):
        shutil.copy2(FRONTEND / "src" / "components" / comp, src / "components" / comp)
    (src / "api.js").write_text(_STUB_API.replace("__REPORT__", json.dumps(_REPORT)),
                                encoding="utf-8")
    (src / "main.jsx").write_text(_MAIN, encoding="utf-8")
    (tmp / "index.html").write_text(_HTML, encoding="utf-8")
    shutil.copy2(FRONTEND / "src" / "styles.css", tmp / "styles.css")
    (tmp / "node_modules").symlink_to(NODE_MODULES)
    r = subprocess.run(
        [str(ESBUILD), str(src / "main.jsx"), "--bundle", "--loader:.jsx=jsx",
         "--jsx=automatic", "--format=iife", f"--outfile={tmp / 'app.js'}",
         "--log-level=error"],
        capture_output=True, text=True, cwd=str(FRONTEND))
    assert r.returncode == 0, f"the view does not bundle:\n{r.stderr}"
    return tmp


def _drive(page_dir):
    from playwright.sync_api import sync_playwright
    out = {}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=_chromium())
        pg = b.new_page(viewport={"width": 1280, "height": 1100})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(f"file://{page_dir}/index.html", wait_until="load")
        pg.wait_for_timeout(500)
        out["first_calls"] = pg.evaluate("() => window.__calls.slice()")
        out["body"] = pg.locator("body").text_content()
        out["tables"] = pg.locator("table").count()
        out["csv_href"] = pg.get_attribute("a[download]", "href") or ""
        out["csv_download_attr"] = pg.get_attribute("a[download]", "download") is not None
        out["stats"] = pg.locator(".report-stats .card").count()

        # Changing the period must be a new REQUEST.
        pg.evaluate("() => window.__calls.length = 0")
        pg.locator("[aria-label='Reporting period'] button", has_text="Month").first.click()
        pg.wait_for_timeout(400)
        out["after_month"] = pg.evaluate("() => window.__calls.slice()")
        out["month_input"] = pg.locator("input[type=month]").count()
        out["csv_href_month"] = pg.get_attribute("a[download]", "href") or ""

        pg.evaluate("() => window.__calls.length = 0")
        pg.locator("[aria-label='Reporting period'] button", has_text="Year").first.click()
        pg.wait_for_timeout(400)
        out["after_year"] = pg.evaluate("() => window.__calls.slice()")

        # What the printed page looks like: the controls have to go, and nothing
        # may stay inside a scroll box.
        pg.emulate_media(media="print")
        pg.wait_for_timeout(200)
        out["print"] = pg.evaluate(
            """() => {
                 const vis = (sel) => {
                   const el = document.querySelector(sel);
                   if (!el) return null;
                   return getComputedStyle(el).display !== 'none';
                 };
                 const t = document.querySelector('table');
                 return { actions: vis('.report-actions'), foot: vis('.report-foot'),
                          tableWidth: t ? getComputedStyle(t).width : '',
                          headerGroup: t ? getComputedStyle(t.querySelector('thead')).display : '' };
               }""")
        out["errors"] = errors
        b.close()
    return out


@pytest.fixture(scope="module")
def shown(tmp_path_factory):
    return _drive(_build(tmp_path_factory.mktemp("reports")))


def test_the_view_renders_without_throwing(shown):
    assert shown["errors"] == [], shown["errors"]


def test_it_asks_for_a_day_first_with_the_browsers_own_zone(shown):
    calls = [c for c in shown["first_calls"] if c[0] == "report"]
    assert calls, "the view made no report request"
    assert calls[0][1] == "day"
    assert calls[0][2], "no date was sent — the server would have to guess"
    assert calls[0][3], "no timezone was sent, so 'today' is the container's today"


def test_every_section_is_drawn(shown):
    body = shown["body"]
    for heading in ("Fleet (current)", "Patching", "Scheduled events", "Activity"):
        assert heading in body, f"no {heading} section"
    # Four sections, each with its own table, plus the sub-tables.
    assert shown["tables"] >= 6, shown["tables"]
    assert shown["stats"] >= 12, "the stat tiles are missing"


def test_the_scope_note_is_shown_not_hidden(shown):
    """It is what stops the current-state columns being read as history."""
    assert "CURRENT state" in shown["body"]


def test_an_unprobed_host_reads_as_unknown_not_offline(shown):
    assert "unknown" in shown["body"]
    assert "Not probed" in shown["body"]


def test_the_period_and_outcome_detail_make_it_to_the_page(shown):
    body = shown["body"]
    assert "Nightly patching" in body
    assert "1/2 host(s) succeeded" in body
    assert "Deleted job" in body, "a deleted schedule's run is not shown"
    assert "db-01, web-01" in body, "the hosts patched in the period are not listed"


def test_changing_the_period_asks_again(shown):
    assert [c[1] for c in shown["after_month"] if c[0] == "report"] == ["month"], \
        shown["after_month"]
    assert shown["month_input"] == 1, "a month report still shows a day picker"
    assert [c[1] for c in shown["after_year"] if c[0] == "report"] == ["year"], \
        shown["after_year"]


def test_the_csv_is_a_download_link_not_a_fetch(shown):
    assert shown["csv_download_attr"], "the CSV link is not marked as a download"
    assert "/api/reports.csv" in shown["csv_href"], shown["csv_href"]
    assert "period=day" in shown["csv_href"]
    assert "period=month" in shown["csv_href_month"], \
        "the CSV link did not follow the period"


# ---- the print layout IS the PDF ------------------------------------------

def test_printing_drops_the_controls(shown):
    assert shown["print"]["actions"] is False, "the buttons print as ink"
    assert shown["print"]["foot"] is False


def test_a_printed_table_repeats_its_header_on_every_page(shown):
    assert shown["print"]["headerGroup"] == "table-header-group", shown["print"]
