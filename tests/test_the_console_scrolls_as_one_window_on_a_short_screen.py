"""On a short screen the console must scroll as ONE window.

REPORTED, with screenshots at roughly 1640x660: "the controller windows and
banners are broken on smaller screens. It should be scrollable from the whole
window" -- the rail's footer clipped off the bottom, dashboard cards cut through
the middle of a row, and the SSH panel's first rows out of reach above.

THE SHELL IS VIEWPORT-LOCKED. html/body/#root are height:100%, .shell and .main
are height:100%, and .main-scroll is the only scroller. That is a normal
app-shell and it works while the viewport is tall enough to hold the rail.

Two things go wrong when it is not:

  1. .rail had NO overflow of its own, so its footer -- the theme toggle, Sudo
     Password and LOG OUT -- hung past the bottom of a 100%-tall box with no way
     to reach it. Measured in Chromium at 1640x660: the rail overflows its box by
     142px and Log Out sits exactly 142px below the viewport. Not small, not
     subtle, and not reachable by any scroll.

  2. That overflow makes the DOCUMENT taller than the shell, so the window grows
     a scrollbar too. Scrolling it moves the rail while .main-scroll keeps the
     content, and the pane's bottom edge lands below the window with its last row
     cut in half. Two scrollbars, neither scrolling what you are looking at.

The fix releases the viewport lock below the breakpoint and lets the page be an
ordinary scrolling document. Above it, nothing changes.

These are static checks on the stylesheet. A browser cannot fail a build and a
dropped or missing declaration is silent, which is the same reason
test_the_stylesheet_is_not_quietly_broken.py exists. The behavioural
verification was done in Chromium at 1640x660, 1366x700 and 1920x1200; the
numbers above come from it.
"""
import re
from pathlib import Path

import pytest

CSS = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src" / "styles.css"


@pytest.fixture(scope="module")
def css():
    return CSS.read_text(encoding="utf-8")


def _short_screen_block(css_text):
    """The body of the short-screen media query."""
    m = re.search(r"@media\s*\(max-height:\s*820px\)[^{]*\{", css_text)
    assert m, "the short-screen media query is gone"
    i = m.end()
    depth, out = 1, []
    while i < len(css_text) and depth:
        c = css_text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if not depth:
                break
        out.append(c)
        i += 1
    return "".join(out)


def test_the_rail_can_always_scroll_itself(css):
    """Unconditional, not inside the media query: a Log Out you cannot reach is a
    bug at every size, and the rail grows with the nav, not with the screen."""
    m = re.search(r"^\.rail\s*\{([^}]*)\}", css, re.M)
    assert m, ".rail rule is gone"
    rule_bodies = [b for b in re.findall(r"^\.rail\s*\{([^}]*)\}", css, re.M)]
    assert any("overflow-y" in b and "auto" in b for b in rule_bodies), \
        "the rail has no overflow of its own — its footer will hang off the bottom again"


def test_the_short_screen_query_releases_the_viewport_lock(css):
    body = _short_screen_block(css)
    # Every part of the lock has to go, or the document still cannot scroll.
    assert re.search(r"html,\s*body,\s*#root\s*\{[^}]*height:\s*auto", body), \
        "html/body/#root stay at height:100%, so the document cannot grow"
    assert re.search(r"\.shell\s*\{[^}]*height:\s*auto", body), ".shell stays viewport-locked"
    assert re.search(r"\.main\s*\{[^}]*height:\s*auto", body), ".main stays viewport-locked"


def test_the_inner_scroller_stops_being_one(css):
    """If .main-scroll keeps overflow-y:auto there are two scrollbars again, and
    the inner one is the one that does not reach the bottom."""
    body = _short_screen_block(css)
    m = re.search(r"\.main-scroll\s*\{([^}]*)\}", body)
    assert m, ".main-scroll is not released on short screens"
    assert re.search(r"overflow-y:\s*visible", m.group(1)), \
        ".main-scroll is still a scroller on a short screen"


def test_every_viewport_sized_panel_is_released(css):
    """A panel capped at calc(100vh - 230px) is 430px tall at 660px of viewport,
    and less once a banner opens. THIS IS THE RECURRENCE MODE: the next panel
    someone caps against 100vh breaks short screens again and nothing says so, so
    the check is derived from the stylesheet rather than from a fixed list."""
    body = _short_screen_block(css)
    capped = set()
    for m in re.finditer(r"([^{}]+)\{([^}]*calc\(100vh[^}]*)\}", css):
        selector = m.group(1).strip().splitlines()[-1].strip().rstrip(",")
        # Skip the ones inside the media query itself and any comment text.
        if selector.startswith("@") or not selector.startswith(("." , "#")):
            continue
        capped.add(selector)
    assert capped, "no viewport-capped panels found — has the pattern changed?"
    missing = sorted(s for s in capped if s not in body)
    assert not missing, (
        "these panels are sized against the viewport but never released on a "
        "short screen, so they collapse there: %s" % missing)


def test_the_title_bar_stays_while_the_page_moves(css):
    """The one piece of the app-shell worth keeping at this size — without it the
    view loses its heading as soon as you scroll."""
    body = _short_screen_block(css)
    m = re.search(r"\.main-top\s*\{([^}]*)\}", body)
    assert m and "sticky" in m.group(1), ".main-top does not stay put"
    assert "background" in m.group(1), \
        "a sticky bar with no background lets the content show through it"


def test_the_desktop_layout_is_untouched(css):
    """Everything above the breakpoint must keep the app-shell: the base rules
    still lock to the viewport and .main-scroll is still the scroller. A fix that
    changed the desktop layout would be a redesign nobody asked for."""
    base = css[:css.index("@media (max-height: 820px)")]
    assert re.search(r"html,\s*body,\s*#root\s*\{[^}]*height:\s*100%", base)
    assert re.search(r"\.shell\s*\{[^}]*height:\s*100%", base)
    assert re.search(r"\.main-scroll\s*\{[^}]*overflow-y:\s*auto", base)
