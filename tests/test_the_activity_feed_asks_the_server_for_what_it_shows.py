"""The activity feed's filter has to be a QUERY, not a sieve over one page.

Reported as: "The activity and logs section doesn't have all of the logs. Also i
shouldn't have to comb through every action from the automation api. This needs
to be improved. I only see logs from today", with a screenshot reading
"People 0 · API 0 · Automation 23 · All 23".

The view fetched `api.activity(200)` — the newest 200 rows of everything — and
then narrowed them in the browser, counting the chips off the same 200. On a
fleet of any size the controller's read-only sweeps fill that window within
hours, so "People 0" meant "none of the newest 200 was a person" while the log
held thousands, and there was no way to reach any of them.

Driven through the real component in a real browser, with a stub api that
RECORDS what was asked for — the point of the fix is the request, so the test
has to look at the request.

Run: pytest tests/
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = REPO / "webgui" / "frontend"
VIEW = FRONTEND / "src" / "views" / "LiveActivity.jsx"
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

# A log shaped like the reported one: the sweeps outnumber everything, and the
# operator actions and the scheduled runs are NOT in the newest page of it.
_SUMMARY = {"counts": {"user": 1204, "api": 17, "automation": 98311, "schedule": 42},
            "total": 99574, "oldest_id": 1, "newest_id": 99574,
            "oldest_ts": 1670000000, "newest_ts": 1700000000}

_STUB_API = """
const calls = []; window.__calls = calls;
const SUMMARY = __SUMMARY__;
// id ranges per class, so a `before_id` page is verifiably OLDER rows.
function rows(source, n, from) {
  const out = [];
  for (let i = 0; i < n; i++) {
    const id = from - i;
    out.push({ id, timestamp: 1700000000 - id, username: source === "user" ? "alice"
                 : source === "schedule" ? "schedule" : "api-key",
               host: "host" + (id % 3), source,
               description: source + " action " + id,
               command: "echo " + id });
  }
  return out;
}
const explicit = {
  hosts: () => Promise.resolve({ hosts: [] }),
  activitySummary: () => { calls.push(["summary"]); return Promise.resolve(SUMMARY); },
  activity: (limit, sinceId, source, beforeId) => {
    calls.push(["activity", limit, sinceId, source || "", beforeId || 0]);
    const src = source || "automation";          // "" (All) is dominated by sweeps
    // DISTINCT id ranges per class. With one shared range a merge of the new
    // class over the old one is invisible, because the ids collide and the
    // newer rows simply overwrite the older ones — which is how the first
    // version of this stub let "switching class merges" pass.
    const BASE = { user: 9000, schedule: 7000, api: 5000, automation: 3000 };
    const top = beforeId ? beforeId - 1 : (BASE[src] || 1000);
    // Page two is deliberately SHORT for the scheduled class, so "that is the
    // whole retained log" has something to be true of.
    const n = beforeId ? (src === "schedule" ? 2 : 200) : 3;
    return Promise.resolve({ activity: rows(src, n, top) });
  },
  controllerLog: () => Promise.resolve({ log: "controller log body" }),
};
const api = new Proxy(explicit, {
  get(t, k) { return (k in t) ? t[k] : (typeof k === "string" ? () => Promise.resolve([]) : undefined); },
});
export default api; export { api };
"""

_MAIN = """
import React from "react";
import { createRoot } from "react-dom/client";
import LiveActivity from "./views/LiveActivity.jsx";
createRoot(document.getElementById("root")).render(<LiveActivity role="superuser" />);
"""

_HTML = ('<!doctype html><html lang="en" data-skin="brand"><head><meta charset="utf-8">'
         '<title>Live Activity</title><link rel="stylesheet" href="./styles.css">'
         '</head><body><div id="root"></div><script src="./app.js"></script></body></html>')


def _build(tmp):
    src = tmp / "src"
    (src / "views").mkdir(parents=True)
    shutil.copy2(VIEW, src / "views" / "LiveActivity.jsx")
    (src / "components").mkdir(parents=True, exist_ok=True)
    # Staged, not stubbed, so the bundle exercises the real Copy control — and so
    # a new import in the view fails this bundle naming the file it wants.
    for comp in ("CopyButton.jsx",):
        shutil.copy2(FRONTEND / "src" / "components" / comp, src / "components" / comp)
    (src / "api.js").write_text(_STUB_API.replace("__SUMMARY__", json.dumps(_SUMMARY)),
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


def _chip(pg, label):
    return pg.locator("[aria-label='Filter by caller'] button", has_text=label).first


def _drive(page_dir):
    from playwright.sync_api import sync_playwright
    out = {}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=_chromium())
        pg = b.new_page(viewport={"width": 1280, "height": 1000})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(f"file://{page_dir}/index.html", wait_until="load")
        pg.wait_for_timeout(500)
        # Stop the 4s auto-refresh so each step below is one deliberate request.
        pg.locator(".checkrow input[type=checkbox]").first.uncheck()
        pg.wait_for_timeout(200)
        out["first_calls"] = pg.evaluate("() => window.__calls.slice()")
        out["chips"] = pg.locator("[aria-label='Filter by caller'] button").all_text_contents()
        out["rows_people"] = pg.locator("tbody tr").all_text_contents()

        # --- the row click that used to raise ReferenceError: setCopied ------
        pg.evaluate("() => window.__calls.length = 0")
        pg.locator("tbody tr").first.click()
        pg.wait_for_timeout(250)
        out["modal"] = pg.locator(".modal").count()
        out["modal_text"] = (pg.locator(".modal").first.text_content()
                             if pg.locator(".modal").count() else "")
        out["errors_after_click"] = list(errors)
        pg.locator(".modal button", has_text="Close").first.click()
        pg.wait_for_timeout(150)

        # --- switching class is a NEW query ----------------------------------
        pg.evaluate("() => window.__calls.length = 0")
        _chip(pg, "Scheduled").click()
        pg.wait_for_timeout(400)
        out["after_scheduled"] = pg.evaluate("() => window.__calls.slice()")
        out["rows_scheduled"] = pg.locator("tbody tr").all_text_contents()

        # --- paging back ------------------------------------------------------
        pg.evaluate("() => window.__calls.length = 0")
        pg.locator("button", has_text="Load older entries").first.click()
        pg.wait_for_timeout(400)
        out["after_older"] = pg.evaluate("() => window.__calls.slice()")
        out["rows_after_older"] = pg.locator("tbody tr").all_text_contents()
        out["body_after_older"] = pg.locator("body").text_content()

        out["errors"] = errors
        b.close()
    return out


@pytest.fixture(scope="module")
def shown(tmp_path_factory):
    return _drive(_build(tmp_path_factory.mktemp("liveactivity")))


# ---- nothing throws --------------------------------------------------------

def test_the_component_renders_without_throwing(shown):
    assert shown["errors"] == [], shown["errors"]


def test_clicking_a_row_opens_the_command_without_raising(shown):
    """It called setCopied(false) — a setter the component does not have — so
    every click on a row threw ReferenceError into the console."""
    assert shown["errors_after_click"] == [], shown["errors_after_click"]
    assert shown["modal"] == 1, "the exact-command dialog did not open"
    assert "echo" in shown["modal_text"]


# ---- the filter is a query -------------------------------------------------

def test_the_first_fetch_asks_the_server_for_people(shown):
    acts = [c for c in shown["first_calls"] if c[0] == "activity"]
    assert acts, "the view made no activity request at all"
    assert acts[0][3] == "user", \
        f"the default view did not ask the server for operator actions: {acts[0]}"


def test_switching_class_asks_again_rather_than_sieving_what_was_fetched(shown):
    acts = [c for c in shown["after_scheduled"] if c[0] == "activity"]
    assert acts, "clicking a chip made no request — it filtered the page in the browser"
    assert acts[0][3] == "schedule", acts[0]
    assert shown["rows_scheduled"], "no scheduled rows were rendered"
    assert all("schedule action" in r for r in shown["rows_scheduled"]), \
        shown["rows_scheduled"]


def test_the_previous_class_is_not_left_on_screen(shown):
    """The rows held are the answer to the CURRENT query. Merging a new class
    into the old one would show people and schedules at once under one chip."""
    assert not any("user action" in r for r in shown["rows_scheduled"]), \
        shown["rows_scheduled"]


# ---- the counts are of the log ---------------------------------------------

def test_the_chips_count_the_log_not_the_page(shown):
    """Three rows are on screen. The chips must still say 1204 / 42 / 98311."""
    chips = " ".join(shown["chips"])
    assert "1204" in chips, f"People is not counted from the log: {chips}"
    assert "42" in chips, f"Scheduled is not counted from the log: {chips}"
    assert "98311" in chips, f"Automation is not counted from the log: {chips}"
    assert "99574" in chips, f"All is not counted from the log: {chips}"


def test_there_is_a_scheduled_chip_at_all(shown):
    assert any(c.strip().startswith("Scheduled") for c in shown["chips"]), shown["chips"]


def test_the_summary_is_fetched(shown):
    assert any(c[0] == "summary" for c in shown["first_calls"])


# ---- paging back -----------------------------------------------------------

def test_load_older_asks_for_rows_older_than_the_oldest_held(shown):
    acts = [c for c in shown["after_older"] if c[0] == "activity"]
    assert acts, "Load older made no request"
    before = acts[0][4]
    assert before > 0, f"no before_id was sent: {acts[0]}"
    assert acts[0][3] == "schedule", "paging back dropped the active filter"


def test_the_older_page_is_appended_rather_than_replacing(shown):
    assert len(shown["rows_after_older"]) > len(shown["rows_scheduled"]), \
        "the older page replaced the rows instead of extending them"


def test_a_short_page_says_the_log_is_exhausted(shown):
    assert "whole retained log" in shown["body_after_older"], \
        "nothing tells the operator they have reached the end"
