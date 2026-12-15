"""Named, revocable API identities instead of one shared machine key.

"There should be a way to enter a service account on controller."

WHAT THERE WAS. Exactly one API credential: the machine key written to
/opt/sysible/api_key.txt on first run. It authenticates everything, and it has no
name, no owner, no expiry and no individual revocation. Two consequences that
cost real operational time:

  * the activity log can only ever say "an API key" -- LiveActivity.jsx already
    labels such actors "non-human automation" and cannot say WHICH automation,
  * taking one integration's access away means rotating the credential for every
    integration at once.

A service account is that credential with an identity attached. The key is stored
hashed, with the same _token_at_rest used for admin sessions, and returned to the
operator exactly once -- no endpoint can read it back.

SCOPE IS THE API-KEY FLOOR, NOT THE ROLE FLOOR. A service account satisfies
require_api_key. It does NOT satisfy require_superuser, whose docstring spells
out why the separation exists ("otherwise the superuser / sysadmin split could be
bypassed by simply omitting the header while holding the install-time API key").
Automation holding the superuser role is a decision with consequences and it is
not made implicitly here. These tests pin that boundary.
"""
import re
import time

import pytest

from backend import db
from tests.conftest import key_headers


@pytest.fixture
def account(controller, superuser_headers):
    r = controller.post("/admin/service-accounts", headers=superuser_headers,
                        json={"name": "ci-runner", "description": "GitHub Actions"})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------- the credential
def test_the_key_is_returned_once_and_never_again(controller, superuser_headers, account):
    """Nothing can read it back. If anything could, a leaked admin session would
    hand over every integration's credential."""
    assert account["key"].startswith("sysa_")
    assert "shown once" in account["note"]
    listed = controller.get("/admin/service-accounts", headers=superuser_headers).json()
    row = next(a for a in listed["accounts"] if a["name"] == "ci-runner")
    assert "key" not in row and "key_hash" not in row
    assert account["key"] not in controller.get(
        "/admin/service-accounts", headers=superuser_headers).text


def test_only_the_hash_is_stored(account):
    """A database snapshot -- a backup, a file disclosure, a SQL read -- must not
    yield a usable credential."""
    import sqlite3
    conn = sqlite3.connect(db.DB_PATH)
    rows = conn.execute("SELECT key_hash, key_prefix FROM service_accounts").fetchall()
    conn.close()
    stored = [r[0] for r in rows]
    assert account["key"] not in stored
    # The prefix IS in clear on purpose: it is how a key found in a CI config is
    # matched to the account to revoke. It must not be enough to authenticate.
    assert rows[0][1] and account["key"].startswith(rows[0][1])
    assert len(rows[0][1]) < len(account["key"]) / 2


# ----------------------------------------------------------------- it works
def test_the_key_authenticates_the_api(controller, account):
    r = controller.get("/agents", headers={"X-API-Key": account["key"]})
    assert r.status_code == 200, r.text


def test_it_also_works_on_the_routes_behind_the_combined_gate(controller, account):
    """require_api_key_or_gateway gates the fleet/remote transport routes. A
    credential that works on some of the API and 401s on the rest is worse than
    one that works on none, because the failure looks like a caller bug."""
    r = controller.get("/remote/hosts", headers={"X-API-Key": account["key"]})
    assert r.status_code != 401, r.text


def test_a_wrong_key_is_still_rejected(controller):
    r = controller.get("/agents", headers={"X-API-Key": "sysa_not-a-real-key"})
    assert r.status_code == 401


def test_the_machine_key_still_works(controller):
    """It is the install-time credential and it is checked without touching the
    database, so it keeps working when the DB is the thing that is broken."""
    assert controller.get("/agents", headers=key_headers()).status_code == 200


# ------------------------------------------------------------- revocation
def test_disabling_takes_effect_on_the_next_request(controller, superuser_headers, account):
    sid = account["account"]["id"]
    r = controller.post(f"/admin/service-accounts/{sid}/disabled",
                        headers=superuser_headers, json={"disabled": True})
    assert r.status_code == 200, r.text
    assert controller.get("/agents", headers={"X-API-Key": account["key"]}).status_code == 401
    controller.post(f"/admin/service-accounts/{sid}/disabled",
                    headers=superuser_headers, json={"disabled": False})
    assert controller.get("/agents", headers={"X-API-Key": account["key"]}).status_code == 200


def test_deleting_one_revokes_only_that_one(controller, superuser_headers, account):
    second = controller.post("/admin/service-accounts", headers=superuser_headers,
                             json={"name": "backup-bot"}).json()
    controller.delete(f"/admin/service-accounts/{account['account']['id']}",
                      headers=superuser_headers)
    assert controller.get("/agents", headers={"X-API-Key": account["key"]}).status_code == 401
    assert controller.get("/agents", headers={"X-API-Key": second["key"]}).status_code == 200
    assert controller.get("/agents", headers=key_headers()).status_code == 200


def test_last_used_is_recorded_so_you_can_see_what_is_still_live(controller, superuser_headers, account):
    """"Is anything still using this?" is the question you always have before
    revoking and never have an answer to."""
    sid = account["account"]["id"]
    before = controller.get("/admin/service-accounts", headers=superuser_headers).json()
    assert not next(a for a in before["accounts"] if a["id"] == sid)["last_used"]
    controller.get("/agents", headers={"X-API-Key": account["key"]})
    after = controller.get("/admin/service-accounts", headers=superuser_headers).json()
    assert next(a for a in after["accounts"] if a["id"] == sid)["last_used"]


# ------------------------------------------------------------- the boundary
def test_a_service_account_is_not_a_superuser(controller, account):
    """THE LINE THIS FEATURE MUST NOT CROSS. require_superuser's own comment says
    the split "could be bypassed by simply omitting the header while holding the
    install-time API key". A service account is that key with a name on it, so it
    must not clear the role floor either."""
    r = controller.post("/admin/enroll-token/generate",
                        headers={"X-API-Key": account["key"]})
    assert r.status_code in (401, 403), r.text


def test_managing_them_needs_a_superuser(controller, account):
    """Minting an API credential is granting access. A service account must not be
    able to mint itself a second one."""
    for call in (
        lambda: controller.get("/admin/service-accounts", headers={"X-API-Key": account["key"]}),
        lambda: controller.post("/admin/service-accounts", headers={"X-API-Key": account["key"]},
                                json={"name": "escalation"}),
    ):
        assert call().status_code in (401, 403)


# ------------------------------------------------------------- bookkeeping
def test_a_nameless_or_duplicate_account_is_refused(controller, superuser_headers, account):
    """An account nobody can name is one nobody can revoke."""
    assert controller.post("/admin/service-accounts", headers=superuser_headers,
                           json={"name": "  "}).status_code == 400
    r = controller.post("/admin/service-accounts", headers=superuser_headers,
                        json={"name": "ci-runner"})
    assert r.status_code == 400 and "already exists" in r.text


def test_creating_and_revoking_are_in_the_activity_log(controller, superuser_headers, account):
    """Who granted this access, and who took it away."""
    sid = account["account"]["id"]
    controller.delete(f"/admin/service-accounts/{sid}", headers=superuser_headers)
    # get_activity_log, not get_activity. The first version of this guarded the
    # call with hasattr() and fell back to [], so it compared against an empty
    # string and would have passed with no logging at all -- a vacuous test that
    # looked like coverage.
    rows = db.get_activity_log(limit=50)
    text = " ".join(str(r) for r in rows)
    assert "ci-runner" in text, text[:400]
    assert "created service account" in text and "deleted service account" in text


def test_a_missing_account_is_a_404_not_a_500(controller, superuser_headers):
    assert controller.post("/admin/service-accounts/99999/disabled",
                           headers=superuser_headers, json={"disabled": True}).status_code == 404
    assert controller.delete("/admin/service-accounts/99999",
                             headers=superuser_headers).status_code == 404


# =======================================================================
# THE CONSOLE SIDE
# =======================================================================
# Static checks over the view and the two layers between it and the API. The
# behaviour was verified in Chromium against the real Settings component with a
# stubbed fetch: the tab renders under SSO, the table shows name, key prefix,
# last used and created with working Disable/Delete, and creating one shows the
# key once behind an "I have copied it" acknowledgement.
from pathlib import Path as _P

_SRC = _P(__file__).resolve().parents[1]
_SETTINGS = (_SRC / "webgui" / "frontend" / "src" / "views" / "Settings.jsx").read_text(encoding="utf-8")
# PROSE IN JSX IS WRAPPED. "cannot be retrieved" is stored as "cannot be\n
# retrieved", so a substring search over the raw file finds nothing and reports a
# sentence that is plainly on screen as missing. Every assertion about WORDING
# runs against this whitespace-collapsed copy; assertions about CODE keep using
# the raw text, where line structure matters.
_FLAT = re.sub(r"\s+", " ", _SETTINGS)
_APIJS = (_SRC / "webgui" / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
_BFF = (_SRC / "webgui" / "server.py").read_text(encoding="utf-8")
_CLIENT = (_SRC / "client" / "api.py").read_text(encoding="utf-8")


def test_the_whole_path_from_the_button_to_the_controller_exists():
    """Four layers, and a gap in any one of them is a button that does nothing:
    the view, api.js, the BFF route, and the Python client."""
    assert "api.serviceAccounts()" in _SETTINGS and "api.createServiceAccount(" in _SETTINGS
    assert 'serviceAccounts: () => req("/api/service-accounts")' in _APIJS
    assert '@app.get("/api/service-accounts")' in _BFF
    assert 'def list_service_accounts():' in _CLIENT
    assert '"/admin/service-accounts"' in _CLIENT


def test_the_tab_is_not_hidden_under_sso():
    """Administrators and My Account are hidden under SLOP SSO because there is
    one account store and it is SLOP's. A service account is NOT a person's
    login -- it is a machine credential for this Controller's API, which SLOP
    neither manages nor can revoke. Hiding it would make the one thing SSO does
    not cover unreachable."""
    i = _SETTINGS.index("const TABS = [")
    tabs = _SETTINGS[i:_SETTINGS.index("];", i)]
    assert '["service", "Service Accounts"]' in tabs
    # ...and it must sit OUTSIDE the `sso ? [] : [...]` spread that hides the
    # account tabs.
    sso_only = tabs[tabs.index("...(sso"):tabs.index("]", tabs.index("...(sso"))]
    assert "service" not in sso_only, sso_only


def test_the_console_says_the_key_is_shown_once():
    """A key someone believes they can look up later is a key they will not copy."""
    assert "only time this key is shown" in _FLAT
    assert "cannot be retrieved" in _FLAT
    assert "I have copied it" in _FLAT, "nothing makes the operator acknowledge it"


def test_the_console_states_the_scope():
    """So nobody reaches for one expecting it to do superuser work."""
    assert "not the superuser role" in _FLAT


def test_deleting_one_warns_what_breaks():
    i = _FLAT.index("Delete service account")
    assert "stops working" in _FLAT[i:i + 240], _FLAT[i:i + 240]
    assert "window.confirm(" in _SETTINGS


def test_an_empty_list_explains_what_is_authenticating_instead():
    """With no service accounts, automation is on the machine key -- which is the
    thing that cannot be revoked individually. Saying so is the point."""
    assert "machine API key" in _FLAT and "cannot be revoked" in _FLAT


def test_the_key_column_shows_only_the_prefix():
    assert "a.key_prefix" in _SETTINGS
    assert "a.key" not in _SETTINGS.replace("a.key_prefix", ""), \
        "the list renders more of the key than the prefix"


def test_timestamps_are_read_as_epoch_seconds():
    """The controller stores time.time(); new Date(n) reads a number as
    MILLISECONDS, so every such timestamp rendered as January 1970. The Audit Log
    tab had shown 1/21/1970 for its whole life; this was found while rendering the
    service-account list, which shares fmtDate."""
    m = re.search(r"function fmtDate\(v\) \{(.*?)\n\}", _SETTINGS, re.S)
    assert m, "fmtDate is gone"
    body = m.group(1)
    assert "1e11" in body, "a bare number is still read as milliseconds"
    assert "* 1000" in body
