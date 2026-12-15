"""Every path this console asks for must be a path this server serves.

A button that calls a URL nobody serves fails only when somebody presses it,
and it fails as a 404 that the view blames on something else. That is not
hypothetical: Host Enrollment's "Use the server's hosts file" button called
/api/names/server-hosts, this repository's webgui had no such route, and the
SPA catch-all answers any unknown api/ path with a flat 404 -- so the operator
was told the Controller "cannot read /etc/hosts" and advised to mount /etc into
the container, which would not have helped, because the file was never asked
for.

Both sides' tests passed the whole time. backend/remote_routes.py has had
/remote/names/server-hosts under require_superuser, with a test asserting it is
registered. The console's client has called /api/names/server-hosts for just as
long. Nothing checked that the path the client asks for is a path the server it
talks to actually has.

WHICH SERVER IT TALKS TO is the thing to get right. The console talks to the
BFF in webgui/, not to backend/ -- the BFF makes that second hop itself. A
census pointed at backend/ reports most of the console dead, which reads like a
catastrophe and is a broken census.

The monorepo has the same census across SLEP, Connect and the Controller. This
one is scoped to this repository, because this repository ships on its own and
drifted: the route above was added there on 29 November and never came here.

Run: pytest tests/test_every_button_calls_a_route_that_exists.py
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "webgui" / "frontend" / "src"
SERVER = ROOT / "webgui"

ROUTE_RE = re.compile(
    r"""@[a-z_]+\.(?:get|post|put|delete|patch|websocket)\(\s*['"]([^'"]+)""")
# A typed client: every URL the console will ever request lives in api.js.
CLIENT_RE = re.compile(r"""["'`](/[A-Za-z0-9/_\-.${}]*)["'`]""")


def _norm(p):
    """One spelling whether or not the /api mount is written out."""
    p = "/" + p.lstrip("/")
    if p == "/api" or p.startswith("/api/"):
        p = p[4:] or "/"
    return p


def _calls():
    """{normalised path: is_prefix}. is_prefix means the literal was the start
    of a templated URL (`/api/hosts/${id}`), so the rest is built at run time
    and only the prefix can be checked."""
    out = {}
    for m in CLIENT_RE.finditer((FRONTEND / "api.js").read_text(errors="ignore")):
        lit = m.group(1)
        if "${" in lit:
            out[_norm(lit.split("${")[0])] = True
        else:
            out[_norm(lit)] = lit.endswith("/")
    return out


def _routes():
    out = set()
    for f in SERVER.rglob("*.py"):
        for m in ROUTE_RE.finditer(f.read_text(errors="ignore")):
            out.add(_norm(m.group(1)))
    return out


def _served(call, is_prefix, routes):
    c = call.rstrip("/") or "/"
    for r in routes:
        rr = r.rstrip("/") or "/"
        if c == rr:
            return True
        if "{" in rr and re.match(
                "^" + re.sub(r"\\\{[^}]*\\\}", r"[^/]+", re.escape(rr)) + "$", c):
            return True
        if is_prefix and rr.startswith(c + "/"):
            return True
    return False


def test_the_census_found_something():
    """A guard on the guard. A parse that finds nothing would make the real
    assertion below pass silently forever."""
    calls, routes = _calls(), _routes()
    assert len(calls) >= 20, f"only {len(calls)} console paths -- the parse is broken"
    assert len(routes) >= 20, f"only {len(routes)} routes -- the parse is broken"


def test_every_path_the_console_asks_for_is_served():
    routes = _routes()
    dead = sorted(c for c, pref in _calls().items() if not _served(c, pref, routes))
    assert not dead, (
        "the console calls paths this server does not serve, so the buttons "
        f"behind them 404: {dead}")


def test_the_button_that_started_this_is_wired_end_to_end():
    """Named on its own, so a regression says which button broke rather than
    appearing as one entry in a list."""
    api_js = (FRONTEND / "api.js").read_text()
    assert "/api/names/server-hosts" in api_js, "the console stopped asking for it"
    assert "/api/names/server-hosts" in (SERVER / "server.py").read_text(), \
        "the BFF hop is gone again -- 'Use the server's hosts file' now 404s"
    assert "/names/server-hosts" in (ROOT / "backend" / "remote_routes.py").read_text(), \
        "the controller-side route is gone"
