"""
Offline documentation download (web console BFF).

The left-rail "Documentation" item links to GET /api/docs/view. This endpoint is
the DOWNLOAD beside it; the rail pointed here once, which is what this said.
GET /api/docs/download serves
the bundled, self-contained HTML manual so an operator can save it and read it
without network access. Verify it is login-gated, streams the file, and rejects
an unknown selector.
"""
import pytest


def _login_override(srv):
    # require_login normally validates the session cookie against the controller;
    # override it so we can exercise the route without a full login round-trip.
    srv.app.dependency_overrides[srv.require_login] = lambda: "tester"


def test_docs_download_requires_login(bff):
    import webgui.server as srv
    srv.app.dependency_overrides.pop(srv.require_login, None)
    r = bff.get("/api/docs/download")
    # Unauthenticated → not a 200 file stream (401/403/redirect depending on
    # the login guard), never the document.
    assert r.status_code != 200


def test_docs_download_streams_full_manual(bff):
    import webgui.server as srv
    _login_override(srv)
    try:
        r = bff.get("/api/docs/download")
        assert r.status_code == 200, r.text
        assert "text/html" in r.headers.get("content-type", "")
        assert "attachment" in r.headers.get("content-disposition", "").lower()
        assert "Sysible_Controller_Documentation.html" in r.headers.get("content-disposition", "")
        assert len(r.content) > 1000        # the real manual, not an empty stub
    finally:
        srv.app.dependency_overrides.clear()


def test_docs_download_quickstart_selector(bff):
    import webgui.server as srv
    _login_override(srv)
    try:
        r = bff.get("/api/docs/download", params={"which": "quickstart"})
        assert r.status_code == 200
        assert "Quickstart" in r.headers.get("content-disposition", "")
    finally:
        srv.app.dependency_overrides.clear()


def test_docs_download_rejects_unknown_selector(bff):
    import webgui.server as srv
    _login_override(srv)
    try:
        r = bff.get("/api/docs/download", params={"which": "../../etc/passwd"})
        assert r.status_code == 404
    finally:
        srv.app.dependency_overrides.clear()


def test_docs_view_renders_inline_as_webpage(bff):
    """The rail 'Documentation' item opens /api/docs/view, which serves the manual
    with an INLINE disposition so the browser renders it as a webpage (not a save)."""
    import webgui.server as srv
    _login_override(srv)
    try:
        r = bff.get("/api/docs/view")
        assert r.status_code == 200, r.text
        assert "text/html" in r.headers.get("content-type", "")
        cd = r.headers.get("content-disposition", "").lower()
        assert "inline" in cd and "attachment" not in cd
        assert len(r.content) > 1000
    finally:
        srv.app.dependency_overrides.clear()


def test_docs_view_requires_login(bff):
    import webgui.server as srv
    srv.app.dependency_overrides.pop(srv.require_login, None)
    assert bff.get("/api/docs/view").status_code != 200


# ---------------------------------------------------------------------------
# The documents link each other by FILENAME, and that only worked offline.
#
# The quickstart ends with a link to "Sysible_Controller_Documentation.html".
# Saved to disk side by side -- the case the offline manual exists for -- it
# resolves. Served from /api/docs/view it resolves to
# /api/docs/Sysible_Controller_Documentation.html, and the SPA catch-all answers
# anything under api/ with a hard 404. So the link worked in exactly one of the
# two ways these documents are meant to be read, and the console was the half
# that was broken.
#
# Rewriting the links would have fixed the console and broken the saved copy.
# The server answers to the same names instead.

import re


def _links_in(html: str):
    return re.findall(r'href="([^"]+\.html[^"]*)"', html)


def test_the_quickstart_links_the_manual_by_filename(bff):
    """Pin the shape the fix depends on: if these became absolute or API-style
    links, the saved-to-disk copy would be the broken half instead."""
    import webgui.server as srv
    _login_override(srv)
    r = bff.get("/api/docs/view?which=quickstart")
    assert r.status_code == 200, r.text
    links = _links_in(r.text)
    assert links, "the quickstart links nothing"
    assert all(not l.startswith(("/", "http://", "https://")) for l in links), links


def test_every_link_the_quickstart_makes_resolves_when_served(bff):
    """THE BUG. Follow each link the way a browser would from /api/docs/view."""
    import webgui.server as srv
    _login_override(srv)
    import posixpath
    page = bff.get("/api/docs/view?which=quickstart")
    assert page.status_code == 200
    for href in _links_in(page.text):
        target = posixpath.normpath(posixpath.join("/api/docs/", href.split("#")[0]))
        got = bff.get(target)
        assert got.status_code == 200, (
            f"{href} -> {target} answered {got.status_code}; the quickstart's own "
            "link to the manual is a dead end in the console")


def test_the_manual_is_served_under_its_own_name(bff):
    import webgui.server as srv
    _login_override(srv)
    r = bff.get("/api/docs/Sysible_Controller_Documentation.html")
    assert r.status_code == 200
    assert "troubleshooting" in r.text
    assert r.headers["content-type"].startswith("text/html")


def test_the_named_route_did_not_swallow_view_or_download(bff):
    """{filename} is declared last on purpose: Starlette matches in registration
    order, and declaring it first would capture both of these."""
    import webgui.server as srv
    _login_override(srv)
    assert bff.get("/api/docs/view").status_code == 200
    d = bff.get("/api/docs/download")
    assert d.status_code == 200
    assert "attachment" in d.headers.get("content-disposition", "")


@pytest.mark.parametrize("name", [
    "server.py", "webgui/server.py", "Sysible_Controller_Documentation.html.bak",
    "%2e%2e%2f%2e%2e%2fetc%2fpasswd", "..%2fserver.py", ".env",
])
def test_the_filename_route_serves_only_the_bundled_documents(bff, name):
    """An allowlist, not a path join: this parameter is attacker-controlled.

    The obvious payload, "/api/docs/../../etc/passwd", is NOT here: httpx
    normalises it to /etc/passwd before it is sent, so it never reaches this
    route at all and the 200 it returns is the SPA shell. Asserting on it
    tests the HTTP client. The encoded form below does reach the route, and
    that is the one worth pinning.
    """
    import webgui.server as srv
    _login_override(srv)
    r = bff.get(f"/api/docs/{name}")
    assert r.status_code != 200, f"{name!r} was served"
    for leak in ("root:x:", "import ", "SYSIBLE_"):
        assert leak not in r.text, f"{name!r} leaked file contents: {r.text[:120]!r}"


def test_a_path_the_client_does_not_rewrite_cannot_escape(bff):
    """Sent raw, with no client-side normalisation, so the server decides."""
    import webgui.server as srv
    _login_override(srv)
    r = bff.request("GET", "/api/docs/..%2F..%2Fetc%2Fpasswd")
    assert r.status_code != 200 or "root:x:" not in r.text


def test_the_filename_route_needs_a_login(bff):
    import webgui.server as srv
    srv.app.dependency_overrides.pop(srv.require_login, None)
    try:
        r = bff.get("/api/docs/Sysible_Controller_Documentation.html")
        assert r.status_code in (401, 403), r.status_code
    finally:
        srv.app.dependency_overrides[srv.require_login] = lambda: "tester"
