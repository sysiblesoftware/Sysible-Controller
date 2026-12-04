"""A screen must not shout every action at once.

    "Reduce complicated UIs and fields that would be confusing to users. The
     products look bloated. Don't reduce functionality just the busyness of
     some of the menus."

Measured on the Enrolled Hosts tab, rendered in a real browser with the five
hosts from the report (arch-1, rocky-1, suse-1, sysible-server, ubuntu-1),
nothing checked:

    before   28 visible buttons
    after    15

and with one host checked, all twenty-one actions are present again. Nothing was
removed; what went away was controls that could not act yet.

Three rules came out of it, and this file holds them:

  1. A PAIR OF OPPOSITES IS ONE CONTROL. "Select All" beside "Deselect All"
     always leaves one of the two doing nothing, and the same for Collapse/Expand.
     One button that says which way it will go costs nothing and halves the row.

  2. ACTIONS ON A SELECTION APPEAR WITH THE SELECTION. Disenroll, Force Delete
     and Revoke Checked sat permanently across the footer, greyed, next to a
     heading reading "0 checked" -- three near-synonymous red verbs the operator
     was asked to tell apart before they had chosen anything. Same for "Set
     Environment applies to 0 checked host(s)" and "For the checked host(s) — 0
     selected".

  3. PER-ROW ACTIONS BELONG TO THE ROW. Five hosts drew ten buttons -- Reissue
     and Revoke on every one -- before the operator had picked a host.

Rule 3 is NOT the pattern complained about in SLEP ("it's not intuitive for the
user to click Manage to see those options"). That was a whole feature reachable
only through a button that named no action. This is a row the operator has
already singled out, and the menu items carry the same words the buttons did.
Restore and Resume deliberately stay OUT of the menu: both mean "this host is
broken, here is the way back", they only render on a host in that state, and a
recovery you have to go hunting for is the wrong kind of tidy.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VIEW = ROOT / "webgui/frontend/src/views/HostEnrollment.jsx"
MENU = ROOT / "webgui/frontend/src/components/RowMenu.jsx"
SRC = VIEW.read_text(encoding="utf-8")


def _hosts_tab():
    """Just the Enrolled Hosts tab, so the other three tabs' controls do not
    count toward this screen."""
    start = SRC.index('{tab === "hosts" && (')
    end = SRC.index('{tab === "enroll" && (')
    return SRC[start:end]


def test_opposite_buttons_were_merged_into_one_toggle():
    tab = _hosts_tab()
    for gone in (">Select All<", ">Deselect All<", ">Collapse All<", ">Expand All<"):
        assert gone not in tab, (
            f"{gone} is back -- a pair of opposites is one control, and both "
            f"halves of each pair were on screen at once")
    assert "allChecked ?" in tab and "allCollapsed ?" in tab, \
        "the toggles no longer say which way they will go"


@pytest.mark.parametrize("label,why", [
    ("Disenroll Host(s)", "acts on the checked hosts"),
    ("Force Delete", "acts on the checked hosts"),
    ("Revoke Checked", "acts on the checked hosts"),
    ("Requires Password", "sets sudo policy on the checked hosts"),
    ("Passwordless (NOPASSWD)", "sets sudo policy on the checked hosts"),
])
def test_a_control_that_needs_a_selection_waits_for_one(label, why):
    """Each of these must sit inside a `checked.length > 0 &&` block. Checked by
    brace-counting from the guard, NOT by a regex over the source: the bodies
    contain their own braces, and every `[^}]*` shortcut in this codebase has
    stopped at a nested one and matched the wrong thing."""
    tab = _hosts_tab()
    assert label in tab, f"{label} is gone entirely -- it {why}, it should still exist"
    guarded = False
    for m in re.finditer(r"\{checked\.length > 0 && \(", tab):
        i, depth = m.end() - 1, 0
        while i < len(tab):
            if tab[i] == "(":
                depth += 1
            elif tab[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if label in tab[m.end():i]:
            guarded = True
            break
    assert guarded, (
        f"{label} renders with nothing selected. It {why}, so it is a dead "
        f"control the operator still has to read and tell apart from its "
        f"neighbours")


def test_the_row_actions_moved_into_the_row_menu():
    tab = _hosts_tab()
    assert "<RowMenu" in tab, "the per-row overflow is gone"
    for label in ("Reissue enroll token", "Revoke agent"):
        assert label in tab, f"{label} is not offered anywhere on the row"
    # ...and not ALSO as bare buttons, or nothing was saved.
    for gone in (">Reissue<", ">Revoke<", ">Forget<"):
        assert gone not in tab, (
            f"{gone} is still a button on every row as well as being in the menu")


def test_a_recovery_action_is_never_buried():
    """Restore and Resume stay visible on the rows that have them."""
    tab = _hosts_tab()
    for label in (">Restore<", ">Resume<"):
        assert label in tab, (
            f"{label} was moved into the overflow menu. It only appears on a host "
            f"that is revoked or quarantined, and it is the way out of that state "
            f"-- it must not need looking for")


def test_an_empty_row_menu_draws_nothing():
    """A row whose every action is unavailable must not grow a button that opens
    an empty box."""
    assert "if (shown.length === 0) return null;" in MENU.read_text(encoding="utf-8"), \
        "RowMenu renders a trigger even with no items"


def test_the_menu_does_not_toggle_the_row_it_sits_in():
    """The host rows are <label> elements, so a click anywhere in them hits the
    checkbox. Opening the menu must not also select the host."""
    src = MENU.read_text(encoding="utf-8")
    assert "e.preventDefault(); e.stopPropagation();" in src, \
        "clicking the row menu would also toggle the row's checkbox"


def test_the_bulk_bar_is_hidden_by_rendering_not_by_the_hidden_attribute():
    """`hidden` is only display:none via a UA rule, and .he-footer-actions sets
    display:flex, which beats it. The first attempt at this used the attribute
    and the bar stayed on screen -- measured in a browser, not assumed."""
    tab = _hosts_tab()
    assert 'className="he-footer-actions" hidden' not in tab, (
        "the bulk bar is hidden with the `hidden` attribute, which its own CSS "
        "(display:flex) overrides -- it will still be visible")
    css = (ROOT / "webgui/frontend/src/styles.css").read_text(encoding="utf-8")
    assert "display: flex" in css[css.index(".he-footer-actions"):][:120], \
        "the CSS changed -- re-check whether `hidden` would now work after all"


# ---------------------------------------------------------------- the same rules, elsewhere
USERS = ROOT / "webgui/frontend/src/views/UserGroupPage.jsx"


def test_user_and_group_admin_has_the_same_toolbar_fixed():
    """It carried the Enrolled Hosts toolbar almost verbatim -- Select All beside
    Deselect All, Collapse beside Expand -- and a "Sync Checked Hosts" button
    sitting greyed above a list with nothing checked. Rendered: 15 visible
    buttons, now 12.

    Worth a test of its own because the rules are only worth having if they are
    applied in both places. A console where one screen was tidied and its twin
    was not is a console that looks inconsistent rather than tidy."""
    src = USERS.read_text(encoding="utf-8")
    for gone in (">Select All<", ">Deselect All<", ">Collapse<", ">Expand<"):
        assert gone not in src, f"{gone} is back"
    assert "allChecked ?" in src and "allCollapsed ?" in src, \
        "the toggles do not say which way they will go"
    assert "{checked.length > 0 && (" in src, \
        "nothing on this screen waits for a selection any more"


def test_no_button_offers_to_act_on_zero_hosts():
    """"Create on 0 host(s)" and "Sync Checked Hosts" with nothing checked both
    read as an offer to do something to nothing. A label that counts to zero is
    worse than one that says what is missing."""
    src = USERS.read_text(encoding="utf-8")
    assert '"Pick target hosts first"' in src, (
        "the create button counts to zero again instead of naming what is missing")
    assert "`Sync ${checked.length} checked host(s)`" in src, \
        "the sync button no longer says how many hosts it will touch"
