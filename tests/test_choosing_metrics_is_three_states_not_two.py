"""The metric picker, driven in a browser.

The policy resolves fleet -> environment -> host and a scope that says nothing
INHERITS. A checkbox has two states and cannot express the third, so the
control is a segmented Inherit/On/Off and the provenance of the current answer
is printed beside it. That distinction is the whole feature: clearing a host
override has to hand the decision back to the environment, not quietly switch
the metric back on.

None of that is checked by the server tests, which know nothing about what the
operator is shown. This bundles the real component against a stand-in api and
asserts on what it renders and on exactly what it sends back.

Run: pytest tests/
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = REPO / "webgui" / "frontend"
COMPONENT = FRONTEND / "src" / "components" / "PostureMetrics.jsx"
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

# Shaped exactly like GET /api/posture-policy. The fleet has switched Secure
# Boot off; this host has switched it back on; auditd is off here only.
POLICY = {
    "catalogue": [
        {"section": "Security & Hardening", "metrics": [
            {"key": "sec.secureboot", "label": "Secure Boot"},
            {"key": "sec.auditd", "label": "auditd"},
            {"key": "sec.fips", "label": "FIPS mode"}]},
        {"section": "SSH", "metrics": [
            {"key": "ssh.permit_root_login", "label": "PermitRootLogin"}]},
    ],
    "stored": {"fleet": {"sec.secureboot": False},
               "env": {}, "host": {"db-1": {"sec.secureboot": True, "sec.auditd": False}}},
    "effective": {
        "sec.secureboot": {"on": True, "from": "host"},
        "sec.auditd": {"on": False, "from": "host"},
        "sec.fips": {"on": True, "from": "default"},
        "ssh.permit_root_login": {"on": False, "from": "fleet"},
    },
    "summary": [], "scopes": ["fleet", "env", "host"],
}

_STUB_API = """
const calls = []; window.__calls = calls;
const POLICY = __POLICY__;
const explicit = {
  posturePolicy: (h, e) => { calls.push(["get", h, e]); return Promise.resolve(POLICY); },
  setPostureMetric: (b) => { calls.push(["set", b]); return Promise.resolve({}); },
  clearPosturePolicy: (s, t) => { calls.push(["clear", s, t]); return Promise.resolve({}); },
};
const api = new Proxy(explicit, {
  get(t, k) { return (k in t) ? t[k] : (typeof k === "string" ? () => Promise.resolve({}) : undefined); },
});
export default api; export { api };
"""

_MAIN = """
import React from "react";
import { createRoot } from "react-dom/client";
import PostureMetrics from "./components/PostureMetrics.jsx";
createRoot(document.getElementById("root")).render(
  <PostureMetrics scope="host" target="db-1" env="prod" canWrite={true} />);
"""

_HTML = ('<!doctype html><html lang="en" data-skin="brand"><head><meta charset="utf-8">'
         '<title>Metrics</title><link rel="stylesheet" href="./styles.css">'
         '</head><body><div id="root"></div><script src="./app.js"></script></body></html>')


@pytest.fixture(scope="module")
def page_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("metrics")
    src = d / "src"
    (src / "components").mkdir(parents=True)
    shutil.copy2(COMPONENT, src / "components" / "PostureMetrics.jsx")
    (src / "api.js").write_text(_STUB_API.replace("__POLICY__", json.dumps(POLICY)),
                                encoding="utf-8")
    (src / "main.jsx").write_text(_MAIN, encoding="utf-8")
    (d / "index.html").write_text(_HTML, encoding="utf-8")
    shutil.copy2(FRONTEND / "src" / "styles.css", d / "styles.css")
    (d / "node_modules").symlink_to(NODE_MODULES)
    r = subprocess.run(
        [str(ESBUILD), str(src / "main.jsx"), "--bundle", "--loader:.jsx=jsx",
         "--jsx=automatic", "--format=iife", f"--outfile={d / 'app.js'}",
         "--log-level=error"],
        capture_output=True, text=True, cwd=str(FRONTEND))
    assert r.returncode == 0, f"the component does not bundle:\n{r.stderr}"
    return d


@pytest.fixture(scope="module")
def seen(page_dir):
    """Everything this file asserts on, collected in ONE browser run.

    Not a fixture that hands tests a live page: the other browser tests in this
    directory all drive the page inside a single function and return what they
    saw, because holding playwright's sync API open across pytest's own
    fixtures runs into "Sync API inside the asyncio loop". Following the
    pattern that works here rather than inventing a second one.
    """
    from playwright.sync_api import sync_playwright
    out = {}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=_chromium(),
                              args=["--no-sandbox", "--disable-dev-shm-usage"])
        pg = b.new_page(viewport={"width": 1100, "height": 900})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto((page_dir / "index.html").as_uri(), wait_until="load")
        pg.wait_for_selector("text=Secure Boot")

        def row(label):
            return pg.locator(".row", has=pg.locator(f"text='{label}'")).first

        out["body"] = pg.inner_text("#root")
        out["auditd_row"] = row("auditd").inner_text()
        out["fips_row"] = row("FIPS mode").inner_text()
        seg = row("Secure Boot").locator(".metric-seg .btn")
        out["buttons"] = [seg.nth(i).inner_text() for i in range(seg.count())]

        def selected(label):
            s = row(label).locator(".metric-seg .btn.on")
            return s.inner_text() if s.count() else None
        out["selected"] = {k: selected(k) for k in
                           ("Secure Boot", "auditd", "FIPS mode")}
        # The COMPUTED look of a chosen button against an unchosen one. A class
        # name proves nothing about what an operator sees.
        out["chosen_style"] = row("Secure Boot").locator(".metric-seg .btn.on").evaluate(
            "e => { const c = getComputedStyle(e);"
            " return [c.borderColor, c.backgroundColor, c.color].join('|'); }")
        out["other_style"] = row("Secure Boot").locator(".metric-seg .btn.ghost").first.evaluate(
            "e => { const c = getComputedStyle(e);"
            " return [c.borderColor, c.backgroundColor, c.color].join('|'); }")

        # Each interaction waits for its own call to land before the next.
        def click(label, which):
            """The last SET, not the last call. The component reloads after a
            write, so the most recent entry is always the refetch -- which is
            correct behaviour and made the first version of this read a GET and
            assert on its arguments."""
            n = pg.evaluate("() => window.__calls.filter(c => c[0] === 'set').length")
            row(label).locator(".metric-seg .btn", has_text=which).click()
            pg.wait_for_function(
                "n => window.__calls.filter(c => c[0] === 'set').length > n", arg=n)
            return pg.evaluate(
                "() => window.__calls.filter(c => c[0] === 'set').slice(-1)[0]")

        out["off_call"] = click("FIPS mode", "Off")
        out["inherit_call"] = click("Secure Boot", "Inherit")

        pg.fill("input[type=search]", "ssh")
        out["filtered"] = pg.inner_text("#root")
        pg.fill("input[type=search]", "")
        out["unfiltered"] = pg.inner_text("#root")

        n = pg.evaluate("() => window.__calls.length")
        pg.click("text=Inherit everything")
        pg.wait_for_function("n => window.__calls.length > n", arg=n)
        out["calls"] = pg.evaluate("() => window.__calls")
        out["errors"] = errors

        # The read-only build, in the same run.
        main = (page_dir / "src" / "main.jsx").read_text().replace(
            "canWrite={true}", "canWrite={false}")
        (page_dir / "src" / "main_ro.jsx").write_text(main)
        r = subprocess.run(
            [str(ESBUILD), str(page_dir / "src" / "main_ro.jsx"), "--bundle",
             "--loader:.jsx=jsx", "--jsx=automatic", "--format=iife",
             f"--outfile={page_dir / 'ro.js'}", "--log-level=error"],
            capture_output=True, text=True, cwd=str(FRONTEND))
        assert r.returncode == 0, r.stderr
        (page_dir / "ro.html").write_text(_HTML.replace("./app.js", "./ro.js"))
        pg2 = b.new_page()
        pg2.goto((page_dir / "ro.html").as_uri(), wait_until="load")
        pg2.wait_for_selector("text=Secure Boot")
        out["readonly_body"] = pg2.inner_text("#root")
        out["readonly_disabled"] = pg2.locator(".metric-seg .btn[disabled]").count()
        b.close()
    return out


def test_the_component_renders_without_throwing(seen):
    assert seen["errors"] == [], seen["errors"]


def test_every_metric_in_the_catalogue_is_listed(seen):
    for label in ("Secure Boot", "auditd", "FIPS mode", "PermitRootLogin"):
        assert label in seen["body"], f"{label} is missing:\n{seen['body']}"
    # Case-insensitive: the section headings are uppercased by CSS, so innerText
    # hands back "SECURITY & HARDENING" however they are written in the source.
    upper = seen["body"].upper()
    assert "SECURITY & HARDENING" in upper and "SSH" in upper


def test_each_row_says_where_its_answer_came_from(seen):
    """"Off here" and "off everywhere" need different actions, and an operator
    looking at one host cannot tell them apart from a control alone."""
    for phrase in ("set on this host", "from the fleet", "on by default"):
        assert phrase in seen["body"], f"{phrase!r} missing:\n{seen['body']}"


def test_a_metric_switched_off_says_it_is_not_watched(seen):
    assert "not watched" in seen["auditd_row"]
    assert "watched" in seen["fips_row"]


def test_the_host_scope_offers_inherit_as_well_as_on_and_off(seen):
    """The third state. Without it a host override can be flipped but never
    removed, so a later fleet-wide change can no longer reach that host."""
    assert seen["buttons"] == ["Inherit", "On", "Off"], seen["buttons"]


def test_the_state_set_here_is_the_one_shown_as_selected(seen):
    """Not the EFFECTIVE state. Secure Boot is on for this host because the
    host says so; auditd is off because the host says so; FIPS is inheriting.
    Highlighting the effective answer would make an inherited setting look like
    a local one, and clicking it would then be a no-op nobody could explain."""
    assert seen["selected"] == {"Secure Boot": "On", "auditd": "Off",
                                "FIPS mode": "Inherit"}, seen["selected"]


def test_switching_one_off_sends_the_host_scope_and_the_key(seen):
    assert seen["off_call"] == ["set", {
        "scope": "host", "target": "db-1", "key": "sec.fips", "on": False}], (
        seen["off_call"])


def test_inherit_sends_null_not_false(seen):
    """The difference the server stores as "clear this entry" rather than "off
    here". Sending false would pin the metric off on this host for ever, and a
    later fleet-wide change would never reach it."""
    body = seen["inherit_call"][1]
    assert body["on"] is None, f"Inherit sent {body['on']!r}, not null"
    assert body["key"] == "sec.secureboot"


def test_the_filter_narrows_to_what_was_typed(seen):
    assert "PermitRootLogin" in seen["filtered"]
    assert "Secure Boot" not in seen["filtered"]
    assert "Secure Boot" in seen["unfiltered"]


def test_it_counts_what_is_switched_off_at_this_scope_only(seen):
    """One off ON THIS HOST (auditd). Secure Boot is stored here as ON, and the
    fleet's own off must not be counted as this host's."""
    assert "1 switched off here" in seen["body"], seen["body"][:200]


def test_a_whole_host_can_be_handed_back_to_its_environment(seen):
    assert ["clear", "host", "db-1"] in seen["calls"], seen["calls"]


def test_an_auditor_sees_the_list_but_cannot_change_it(seen):
    assert "needs an operator role" in seen["readonly_body"], seen["readonly_body"][:200]
    assert seen["readonly_disabled"] > 0, (
        "an auditor was offered controls that will 403")


def test_the_chosen_button_actually_looks_different(seen):
    """The class was right and the control was invisible.

    Every button carried the class the first version of this file asserted on,
    and every one of them rendered identically, because the markup used a
    `.seg` class borrowed from the Visualizer's console that does not exist in
    this stylesheet. Twelve passing tests and a control nobody could read. So
    this one asks the browser what it actually painted.
    """
    assert seen["chosen_style"] != seen["other_style"], (
        "the selected button is styled exactly like the unselected ones: "
        + seen["chosen_style"])
