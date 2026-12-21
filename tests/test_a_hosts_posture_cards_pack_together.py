"""A host's posture sections pack, rather than being ruled into rows.

    "the layout needs to be more together. Everything is spaced out especially
     when there are alerts"

Sent with a screenshot of a host page where the top of the screen held two
cards carrying expanded findings and the cards beside them ended a third of the
way down, each followed by a column of empty ground reaching to the next row.

THE CAUSE IS THE LAYOUT MODE, not the spacing. The sections were a CSS grid of
`repeat(auto-fill, minmax(340px, 1fr))`. A grid lays out in rows and a row is
as tall as its tallest member, so one card with two findings open in it — each
"Why it matters", "How to fix" and an action row is about five lines — set the
height of every card on that line. `align-items: start` was already set, which
stops a card STRETCHING but does nothing about the gap after it.

Measured on the real stylesheet with eleven cards at the heights a real host
produces: 962px as a grid, 672px packed. The complaint is worth 30% of the
page.

Multi-column has no rows to quantise into, which is why the fix is `columns`
and not a smaller gap: tightening the gap would have taken a few pixels off a
problem that is hundreds.
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS = (ROOT / "webgui" / "frontend" / "src" / "styles.css").read_text(encoding="utf-8")
VIEW = (ROOT / "webgui" / "frontend" / "src" / "views" / "HostDetail.jsx").read_text(
    encoding="utf-8")


def _rule(selector: str) -> str:
    i = CSS.index(selector)
    return CSS[i:CSS.index("}", i) + 1]


def test_the_sections_are_not_laid_out_in_rows():
    """The specific thing that produced the gaps. A grid of columns puts these
    in rows whether anybody meant it to or not."""
    assert "posture-masonry" in VIEW, "the posture sections left the masonry container"
    block = VIEW[VIEW.index("posture-masonry") - 1200:VIEW.index("posture-masonry") + 200]
    assert "gridTemplateColumns" not in block, \
        "the posture sections are back in a grid, which lays them out in rows"


def test_the_container_packs_by_column():
    rule = _rule(".posture-masonry {")
    assert "columns:" in rule, rule
    # The same minimum the grid used: this was never about making them narrower.
    assert "340px" in rule, rule


def test_a_card_is_never_split_down_the_middle():
    """The one thing multi-column does that a grid never would. break-inside
    alone is not reliably honoured in Chromium, so the inline-block/width pair
    goes with it — drop either and a card can be torn across a column
    boundary, which is worse than the gaps this replaced."""
    rule = _rule(".posture-masonry > * {")
    assert "break-inside: avoid" in rule, rule
    assert "display: inline-block" in rule, rule
    assert re.search(r"width:\s*100%", rule), rule


def test_the_gap_between_cards_is_the_shared_spacing_token():
    """Not a number typed twice. The column gap and the gap under each card are
    the same distance, or the packing looks accidental."""
    container = _rule(".posture-masonry {")
    child = _rule(".posture-masonry > * {")
    col = re.search(r"column-gap:\s*([^;]+);", container)
    bottom = re.search(r"margin:\s*0 0 ([^;]+);", child)
    assert col and bottom, (container, child)
    assert col.group(1).strip() == bottom.group(1).strip(), \
        f"column gap {col.group(1)!r} does not match the gap under a card {bottom.group(1)!r}"
    assert col.group(1).strip().startswith("var(--sp-"), \
        "the gap is a hard-coded number rather than the shared spacing scale"


@pytest.mark.parametrize("prop", ["-webkit-column-break-inside", "page-break-inside"])
def test_the_older_spellings_are_carried_too(prop):
    """This console ships on an ISO and is opened by whatever browser is on the
    machine in front of the rack, which is not always this year's."""
    assert prop in _rule(".posture-masonry > * {")
