"""The console has to be usable on a phone, and it was not.

REPORTED with a screenshot: the Controller on a 390px screen, with "Fleet / no
/ critical / findings" stacked one word per line and "Run posture scan" on
three. The cause was not a missing viewport meta -- every page declares one --
it was that .rail is 216px with flex-shrink: 0 inside a flex .shell, so 216 of
the 390 went to navigation and the console wrapped into the 170 that were left.
Underneath that, the NARROWEST breakpoint in the whole stylesheet was 720px.

This drives the real stylesheet in a real browser at a real phone size. It
builds a page out of the shell markup the console actually renders, because the
fault is in the CSS and a React build is not needed to show it.

Run: pytest apps/controller/tests/test_the_console_fits_a_phone.py
"""
import pathlib
import shutil

import pytest

HERE = pathlib.Path(__file__).resolve().parent
CSS = HERE.parent / "webgui" / "frontend" / "src" / "styles.css"
_CHROMIUM_CANDIDATES = ("/opt/pw-browsers/chromium",)
PHONE = {"width": 390, "height": 844}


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
    pytest.mark.skipif(not CSS.is_file(), reason="no stylesheet to check"),
    pytest.mark.skipif(not _playwright(), reason="playwright is not installed"),
    pytest.mark.skipif(not _chromium(), reason="no chromium to drive"),
]

# The shell the console renders, trimmed to the parts that decide the layout.
# Long words on purpose: a host id that cannot wrap is what pushes a phone
# into sideways scrolling.
PAGE = """<!doctype html><html lang=en data-theme=dark><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<link rel=stylesheet href="styles.css"></head><body>
<div class=shell>
  <nav class=rail>
    <div class=rail-brand><span class=rail-name>Sysible</span></div>
    <div class=rail-group>OPERATE</div>
    <div class=rail-nav>
      <a class="rail-item active" href=#>Dashboard</a>
      <a class=rail-item href=#>Hosts</a>
      <a class=rail-item href=#>Posture</a>
      <a class=rail-item href=#>Software &amp; services</a>
    </div>
  </nav>
  <main class=main>
    <div class=three-pane>
      <div class=host-pane>
        <div class=host-row><span class=host-name>rocky-lab-1</span>
          <span class=meta>a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0</span></div>
      </div>
      <div class=panel>
        <div class=metric-row><div class=card>5 OK</div><div class=card>0 warning</div>
          <div class=card>0 critical</div><div class=card>4 offline</div></div>
        <div class=tool-grid><div class=card>Run posture scan</div>
          <div class=card>Refresh</div><div class=card>Fleet</div><div class=card>Logs</div></div>
      </div>
    </div>
  </main>
</div></body></html>"""


MEASURE = r"""
import json, sys
from playwright.sync_api import sync_playwright
css, html, chrome = sys.argv[1], sys.argv[2], sys.argv[3]
out = {}
with sync_playwright() as p:
    b = p.chromium.launch(executable_path=chrome,
                          args=["--no-sandbox", "--disable-dev-shm-usage"])
    for name, vp in (("phone", {"width": 390, "height": 844}),
                     ("desk",  {"width": 1440, "height": 900})):
        pg = b.new_context(viewport=vp).new_page()
        pg.goto("file://" + html)
        out[name] = pg.evaluate('''() => ({
            overflow: document.documentElement.scrollWidth
                      - document.documentElement.clientWidth,
            rail: document.querySelector('.rail').getBoundingClientRect().width,
            navItems: Array.from(document.querySelectorAll('.rail-item'))
                        .filter(e => e.getBoundingClientRect().height > 0).length,
            navMinHeight: Math.min(...Array.from(
                document.querySelectorAll('.rail-item'))
                .map(e => e.getBoundingClientRect().height)),
            metaWidth: document.querySelector('.meta').getBoundingClientRect().width,
            cols: Object.fromEntries(['.three-pane', '.metric-row', '.tool-grid']
                .map(s => [s, getComputedStyle(document.querySelector(s))
                               .gridTemplateColumns])),
        })''')
    b.close()
print(json.dumps(out))
"""


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    """Measured in a SUBPROCESS. Playwright's sync API refuses to run inside
    the event loop this suite's conftest already has going, and the async API
    would mean every assertion below became a coroutine for no gain."""
    import json
    import subprocess
    import sys
    d = tmp_path_factory.mktemp("phone")
    (d / "styles.css").write_text(CSS.read_text(), encoding="utf-8")
    (d / "index.html").write_text(PAGE, encoding="utf-8")
    script = d / "measure.py"
    script.write_text(MEASURE, encoding="utf-8")
    r = subprocess.run([sys.executable, str(script), str(d / "styles.css"),
                        str(d / "index.html"), _chromium()],
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, f"the browser run failed:\n{r.stderr[-2000:]}"
    return json.loads(r.stdout)


def test_the_page_does_not_scroll_sideways(measured):
    """THE REPORT, as an assertion. A console you have to drag left and right
    to read is one you cannot use one-handed on a phone."""
    over = measured["phone"]["overflow"]
    assert over <= 1, f"the page is {over}px wider than the screen"


def test_the_rail_stops_eating_half_the_screen(measured):
    """216px of a 390px screen went to navigation, leaving 170 for the
    console. That is the whole fault in the screenshot."""
    w = measured["phone"]["rail"]
    assert w > PHONE["width"] * 0.8, \
        f"the rail is still a {w:.0f}px column on a {PHONE['width']}px screen"


def test_navigation_is_still_reachable(measured):
    """Collapsing the rail must not hide it. Every destination stays one tap
    away -- a strip that scrolls, not a drawer that needs JavaScript."""
    assert measured["phone"]["navItems"] == 4, \
        f"only {measured['phone']['navItems']} of 4 navigation items are visible"


@pytest.mark.parametrize("sel", [".three-pane", ".metric-row", ".tool-grid"])
def test_nothing_is_multi_column(measured, sel):
    cols = measured["phone"]["cols"][sel]
    assert len(cols.split()) == 1, f"{sel} is still {len(cols.split())} columns: {cols}"


def test_a_long_host_id_wraps_instead_of_widening_the_page(measured):
    """An unbreakable 40-character fingerprint is exactly what turns a cramped
    column into a sideways-scrolling page."""
    w = measured["phone"]["metaWidth"]
    assert w <= PHONE["width"], f"the host id alone is {w:.0f}px wide"


def test_a_thumb_can_hit_the_controls(measured):
    """9px of padding is a comfortable mouse target and a mean one for a
    thumb."""
    h = measured["phone"]["navMinHeight"]
    assert h >= 38, f"the smallest navigation target is {h:.0f}px tall"


def test_the_desktop_layout_is_untouched(measured):
    """The floor is a floor. At desk width the rail is still a 216px column and
    the three-pane is still two columns -- this must not have quietly turned
    the console into a phone app everywhere."""
    rail = measured["desk"]["rail"]
    cols = measured["desk"]["cols"][".three-pane"]
    assert 200 < rail < 240, f"the desktop rail is now {rail:.0f}px"
    assert len(cols.split()) == 2, f"the desktop three-pane is {cols}"
