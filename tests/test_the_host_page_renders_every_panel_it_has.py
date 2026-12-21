"""The host page, rendered — including the panels you have to click to see.

Reported as "This isn't working", with the console's error screen and
`showMetrics is not defined`.

It was true, and it had shipped. The Metrics panel added to this view was
pasted into the middle of HostMetaPanel's edit form -- inside the Owner / Tags
/ Notes fields -- while the state it reads, `showMetrics`, lives in HostDetail.
JSX in the untaken branch of a ternary is never evaluated, so the page was
fine until somebody pressed Edit on Host info, and then the whole console went
down: the error boundary is around the app, not around the panel.

Nothing caught it. The tests written with that feature drive PostureMetrics
and Settings, each bundled on its own, and neither of them renders HostDetail
at all -- so the file carrying the fault was never executed by anything. A
view that is never mounted is a view with no tests, however many tests mention
its feature.

So this mounts the real HostDetail against a stand-in api and walks it: the
page itself, the Host info panel, that panel's EDIT form, and the Metrics
panel. Any page error at any point is a failure, because any page error here
is the screen in that report.

Run: pytest tests/
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = REPO / "webgui" / "frontend"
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

# The real shape: GET /host-posture returns categories under `posture`, which
# is what SECTIONS reads. A flat map of dotted keys renders "No posture data."
# and the page under test is then only half of itself.
POSTURE = {
    "host": "web-01", "environment": "prod", "gathered_at": 1765000000,
    "posture": {
        "os": {"distro": "ubuntu", "name": "Ubuntu", "version": "24.04",
               "kernel": "6.8.0-41-generic", "arch": "x86_64", "uptime_s": 86400,
               "boot_epoch": 1764900000, "eol": False},
        "reboot": {"required": False},
        "ssh": {"permit_root_login": "no"},
        "fw": {"active": True},
        "users": {"uid0_count": 1, "empty_pw_count": 0},
        "time": {"synced": True},
        "svc": {"failed_count": 0},
        "fs": {"disk_pct": 41},
        "meta": {"privileged": "1"},
    },
}
META = {"criticality": ["low", "normal", "high", "critical"],
        "meta": {"web-01": {"tags": ["web", "edge"], "owner": "platform",
                            "notes": "front end", "criticality": "high"}}}
# Every metric on, which is what a fleet with no policy set looks like.
POLICY = {"effective": {}, "scope": "host", "target": "web-01"}


def _metrics():
    """Six hours of readings, with a gap where the host was offline and a CPU
    spike inside it. Real data, because the Performance panel's whole job is
    drawing it and a stub that returns nothing renders the empty state instead —
    which is how a chart that throws on real readings ships green."""
    now = 1765000000.0
    out = []
    ts = now - 6 * 3600
    while ts <= now:
        frac = (ts - (now - 6 * 3600)) / (6 * 3600)
        if not (0.2 < frac < 0.3):                 # the offline window
            out.append({"ts": ts,
                        "cpu": 70.0 if 0.6 < frac < 0.65 else 14.0,
                        "mem": round(45 + 20 * frac, 1), "swap": 2.0,
                        "disk": 61.0, "load1": round(0.4 + frac, 2),
                        "net_rx": 900.0, "net_tx": 500.0,
                        "io_r": 1.0, "io_w": 2.0, "procs": 190.0})
        ts += 60
    return {"host_id": "web-01", "agent": True, "samples": out,
            "fields": ["cpu", "mem", "swap", "disk", "load1",
                       "net_rx", "net_tx", "io_r", "io_w", "procs"],
            "now": now, "window_s": 6 * 3600, "retention_s": 7 * 24 * 3600,
            "fine_s": 6 * 3600, "bucket_s": 900}


_STUB_API = """
const explicit = {
  hostMetrics: () => Promise.resolve(__METRICS__),
  hostPosture: () => Promise.resolve(__POSTURE__),
  hostMeta: () => Promise.resolve(__META__),
  setHostMeta: () => Promise.resolve(__META__.meta["web-01"]),
  posturePolicy: () => Promise.resolve(__POLICY__),
  suppressions: () => Promise.resolve([]),
  removeSuppression: () => Promise.resolve({}),
  fleet: () => Promise.resolve({ hosts: [] }),
};
const api = new Proxy(explicit, {
  get(t, k) { return (k in t) ? t[k] : (typeof k === "string" ? () => Promise.resolve({}) : undefined); },
});
export function noteRawStatus() {}
export default api; export { api };
"""

_STUB_CONFIRM = """
export function confirmDialog(msg) {
  (window.__confirms = window.__confirms || []).push(msg);
  return Promise.resolve(true);
}
"""

_MAIN = """
import React from "react";
import { createRoot } from "react-dom/client";
import HostDetail from "./views/HostDetail.jsx";
createRoot(document.getElementById("root")).render(
  <HostDetail hostId="web-01" label="web-01" onBack={() => {}} onOpen={() => {}} canAct={true} />);
"""

_HTML = ('<!doctype html><html lang="en" data-skin="brand"><head><meta charset="utf-8">'
         '<title>Host</title><link rel="stylesheet" href="./styles.css">'
         '</head><body><div id="root"></div><script src="./app.js"></script></body></html>')


def _build(tmp_path):
    d = tmp_path
    src = d / "src"
    (src / "views").mkdir(parents=True)
    shutil.copy2(FRONTEND / "src" / "views" / "HostDetail.jsx", src / "views" / "HostDetail.jsx")
    # Staged, not stubbed: a new import in the view fails this bundle by name
    # rather than quietly rendering something that is not the product.
    (src / "components").mkdir(parents=True, exist_ok=True)
    for comp in ("SuppressMenu.jsx", "PostureMetrics.jsx", "HostCharts.jsx"):
        shutil.copy2(FRONTEND / "src" / "components" / comp, src / "components" / comp)
    for mod in ("suppress.js", "hypervisor.js"):
        shutil.copy2(FRONTEND / "src" / mod, src / mod)
    (src / "api.js").write_text(
        _STUB_API.replace("__POSTURE__", json.dumps(POSTURE))
                 .replace("__META__", json.dumps(META))
                 .replace("__METRICS__", json.dumps(_metrics()))
                 .replace("__POLICY__", json.dumps(POLICY)), encoding="utf-8")
    (src / "confirmDialog.js").write_text(_STUB_CONFIRM, encoding="utf-8")
    (src / "main.jsx").write_text(_MAIN, encoding="utf-8")
    (d / "index.html").write_text(_HTML, encoding="utf-8")
    shutil.copy2(FRONTEND / "src" / "styles.css", d / "styles.css")
    (d / "node_modules").symlink_to(NODE_MODULES)
    r = subprocess.run(
        [str(ESBUILD), str(src / "main.jsx"), "--bundle", "--loader:.jsx=jsx",
         "--jsx=automatic", "--format=iife", f"--outfile={d / 'app.js'}",
         "--log-level=error"],
        capture_output=True, text=True, cwd=str(FRONTEND))
    assert r.returncode == 0, f"the host view does not bundle:\n{r.stderr}"
    return d


@pytest.fixture(scope="module")
def walked(tmp_path_factory):
    """Mount the page and press everything that reveals a panel, collecting any
    error the console threw along the way."""
    from playwright.sync_api import sync_playwright
    d = _build(tmp_path_factory.mktemp("hostdetail"))
    out = {"errors": [], "steps": []}
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=_chromium(),
                              args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            pg = b.new_page()
            pg.on("pageerror", lambda e: out["errors"].append(str(e)))
            pg.goto((d / "index.html").as_uri())
            pg.wait_for_selector("text=Host info", timeout=15000)
            out["steps"].append("mounted")
            out["mounted_text"] = pg.inner_text("#root")

            # THE EDIT FORM. This is the branch the fault was hiding in: JSX in
            # the untaken arm of a ternary is never evaluated, so the page was
            # fine until this button was pressed.
            out["buttons"] = pg.eval_on_selector_all(
                "#root button", "els => els.map(e => e.textContent.trim())")
            pg.click("button:text-is('Edit')")
            pg.wait_for_selector("textarea", timeout=5000)
            out["steps"].append("edit")
            out["edit_text"] = pg.inner_text("#root")
            pg.click("text=Cancel")

            pg.click("button[aria-pressed]:has-text('Metrics')")
            pg.wait_for_timeout(400)
            out["steps"].append("metrics")
            out["metrics_text"] = pg.inner_text("#root")
            out["metrics_html"] = pg.inner_html("#root")
            pg.click("button[aria-pressed]:has-text('Metrics')")   # close it again

            # THE PERFORMANCE CHARTS. Drawing is the one thing nothing else
            # here executes: a view that renders is not a view whose charts
            # plot, and the arithmetic that turns readings into a path has no
            # other test that runs it.
            pg.wait_for_selector("text=Performance", timeout=5000)
            out["paths"] = pg.eval_on_selector_all(
                "#root svg path", "els => els.map(e => e.getAttribute('d'))")
            # Hover one chart: every chart must move its crosshair to the same
            # moment, which is what makes four plots readable against each other.
            svg = pg.query_selector("#root svg")
            box = svg.bounding_box()
            pg.mouse.move(box["x"] + box["width"] * 0.7, box["y"] + box["height"] / 2)
            pg.wait_for_timeout(250)
            out["crosshairs"] = pg.eval_on_selector_all(
                "#root svg line[stroke*='text-faint']", "els => els.length")
            out["hovered_text"] = pg.inner_text("#root")
            out["steps"].append("charts")

            pg.click("button:text-is('Values')")
            pg.wait_for_timeout(300)
            out["value_rows"] = pg.eval_on_selector_all("#root tbody tr", "els => els.length")
            out["steps"].append("values")
        finally:
            b.close()
    return out


def test_the_page_renders_at_all(walked):
    assert "mounted" in walked["steps"]
    # Not the host's name: the page title belongs to the view above this one.
    # Its own furniture is what says this rendered.
    # Lowercased on both sides: `.section-title` is uppercased by the
    # stylesheet, and inner_text returns what is rendered, not what the source
    # said. Comparing against the source spelling tests the stylesheet.
    body = walked["mounted_text"].lower()
    for want in ("host info", "refresh posture", "operating system"):
        assert want in body, (
            f"{want!r} is missing, so the page did not really render:\n"
            + walked["mounted_text"][:400])
    assert not walked["errors"], f"the console threw on load: {walked['errors']}"


def test_editing_host_info_does_not_bring_the_console_down(walked):
    """`showMetrics is not defined` -- the panel was pasted into this form,
    and its state lives in the view two components up."""
    assert "edit" in walked["steps"], (
        f"never reached the edit form; errors so far: {walked['errors']}")
    assert not walked["errors"], (
        f"pressing Edit on Host info threw: {walked['errors']}")


def test_the_edit_form_is_the_edit_form_and_nothing_else(walked):
    """The panel does not belong in here even when it works: it is about the
    whole host, not about the fields you are editing."""
    assert "metrics watched on" not in walked["edit_text"].lower(), (
        "the metrics panel is rendering inside the Host info edit form")


def test_the_metrics_panel_opens_from_its_own_button(walked):
    assert "metrics" in walked["steps"], (
        f"never reached the metrics panel; errors: {walked['errors']}")
    assert "metrics watched on" in walked["metrics_text"].lower(), (
        "the Metrics button is wired to nothing")
    assert not walked["errors"], f"opening the metrics panel threw: {walked['errors']}"


def test_the_performance_charts_actually_plot(walked):
    """Not "the panel rendered" — the lines are there. The panel renders a
    sentence when it has no readings, so a chart that cannot draw its data
    passes every test that only looks for the heading."""
    assert "charts" in walked["steps"], (
        f"never reached the charts; errors: {walked['errors']}")
    paths = [d for d in walked["paths"] if d and d.startswith("M")]
    # Four series, each split in two by the host's offline window.
    assert len(paths) >= 8, (
        f"expected a line per series either side of the gap, drew {len(paths)}")
    assert not walked["errors"], f"drawing the charts threw: {walked['errors']}"


def test_the_host_being_offline_is_a_GAP_not_a_straight_line(walked):
    """The readings stop when the host does. Joining the points either side
    draws a confident line through hours in which nothing was measured."""
    per_series = len([d for d in walked["paths"] if d and d.startswith("M")])
    assert per_series % 4 == 0 and per_series > 4, (
        "every series drew one unbroken path, so the offline window was "
        f"interpolated across: {per_series} paths for 4 series")


def test_hovering_one_chart_reads_them_all(walked):
    assert walked["crosshairs"] >= 4, (
        "hovering one chart did not put a crosshair on the others, so the four "
        f"plots cannot be read against each other: {walked['crosshairs']}")
    assert not walked["errors"], f"hovering a chart threw: {walked['errors']}"


def test_the_readings_are_available_as_values_too(walked):
    """Colour and a hover are not the only way to get a number out of this."""
    assert "values" in walked["steps"], (
        f"never reached the values table; errors: {walked['errors']}")
    assert walked["value_rows"] > 10, (
        f"the Values table rendered {walked['value_rows']} rows")
    assert not walked["errors"], f"opening the values table threw: {walked['errors']}"


def test_nothing_threw_anywhere_on_the_way(walked):
    """Named on its own so a failure says 'the host page throws', not 'a
    metrics assertion failed'."""
    assert not walked["errors"], walked["errors"]
