"""The portal's two POSTs had one lock, and it was the browser's.

backend/portal_app.py takes a login and a file upload as HTML forms and carries
no CSRF token. What stops a cross-site submission is the session cookie's
SameSite=Strict, which is a real defence -- and the only one, enforced entirely
by the visitor's browser, on what the upload route's own comment calls "the
shared portal credential (the most exposed login)". Every other form-posting
surface on the platform has two locks: the IdP checks Origin/Referer AND a CSRF
token on all 23 of its mutating routes.

This adds the second lock, and deliberately not the IdP's version of it. The
portal has a cli=1 path -- the copy-paste curl command an operator runs on a host
being provisioned -- and curl sends no Origin. The IdP's _origin_ok fails closed
when neither Origin nor Referer is present, which would refuse exactly that. So
this refuses only what it can PROVE is cross-site: a header that is present and
does not match. Absent headers fall back to the cookie's own protection.

Run: pytest tests/test_the_portal_refuses_a_cross_site_post.py
"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from backend import portal_app as pa  # noqa: E402


class _Req:
    def __init__(self, **headers):
        self.headers = {k.replace("_", "-"): v for k, v in headers.items() if v is not None}


# ------------------------------------------------------- what it refuses

@pytest.mark.parametrize("hdrs", [
    {"host": "slop.lan", "origin": "https://evil.example"},
    {"host": "slop.lan", "referer": "https://evil.example/page"},
    {"host": "slop.lan", "origin": "https://slop.lan.evil.example"},
    {"x_forwarded_host": "slop.lan", "origin": "https://evil.example"},
])
def test_a_browser_posting_from_somewhere_else_is_refused(hdrs):
    assert pa._cross_site_post(_Req(**hdrs)) is True


# ------------------------------------------------------- what it allows

@pytest.mark.parametrize("hdrs", [
    {"host": "slop.lan", "origin": "https://slop.lan"},
    {"host": "slop.lan:8443", "origin": "https://slop.lan"},
    {"host": "slop.lan", "origin": "http://slop.lan:9000"},
    {"host": "slop.lan", "referer": "https://slop.lan/files"},
    {"x_forwarded_host": "slop.lan, other", "origin": "https://slop.lan"},
    {"host": "10.0.0.5", "origin": "https://10.0.0.5"},
])
def test_the_portals_own_page_is_allowed(hdrs):
    assert pa._cross_site_post(_Req(**hdrs)) is False


def test_a_client_that_sends_neither_header_is_left_to_the_cookie():
    """THE cli=1 PATH. curl sends no Origin and no Referer, and refusing it
    would break provisioning -- which is why this is not the IdP's fail-closed
    check copied over."""
    assert pa._cross_site_post(_Req(host="slop.lan")) is False
    assert pa._cross_site_post(_Req()) is False


def test_origin_wins_over_referer():
    """A cross-site page can suppress its Referer but not its Origin, so Origin
    is read first and a matching Referer must not rescue a bad Origin."""
    assert pa._cross_site_post(_Req(host="slop.lan", origin="https://evil.example",
                                    referer="https://slop.lan/files")) is True


# ------------------------------------------------------------ the wiring

@pytest.mark.parametrize("fn", ["login", "upload_file"])
def test_both_posts_actually_call_it(fn):
    import inspect
    src = inspect.getsource(getattr(pa, fn))
    assert "_cross_site_post(request)" in src, f"{fn} does not check"
    assert src.index("_cross_site_post") < (src.index("SESSION_COOKIE")
                                            if "SESSION_COOKIE" in src else len(src)), \
        f"{fn} checks the session before refusing a cross-site post"


def test_the_cookie_is_still_the_first_lock():
    """This is the SECOND lock. If SameSite ever stops being set, the thing that
    works without JavaScript and without a token is gone."""
    import inspect
    src = inspect.getsource(pa.login)
    assert 'samesite="strict"' in src, "the portal session cookie is no longer SameSite=Strict"
