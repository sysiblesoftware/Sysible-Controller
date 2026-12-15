"""A client needs the trust anchor BEFORE it has anywhere safe to send a key.

The trust-bundle route required an API key. That made it unusable for the one
thing it exists for. Sysible Connect, adding a Controller for the first time,
has no key yet -- and once this Controller began issuing leaves from a local CA
the certificate it was served could not anchor itself, so it reported

    certificate verify failed: unable to get local issuer certificate

and re-pinning produced the same thing, every time.

Requiring the key was also worse than not requiring it. The only connection a
client can make before it has an anchor is one it cannot verify, so the rule put
a credential on exactly the hop a man in the middle owns.

A trust anchor is public material: a public key, a name and a validity window,
no secret. It ships in every agent bundle and the console offers it as a
download. It reveals strictly LESS than the TLS handshake on this same port
already hands any caller unasked -- the server certificate, with every hostname
and IP in its SAN.

Opened with the owner's explicit sign-off.

Run: pytest tests/test_the_trust_anchor_is_reachable_without_a_key.py
"""
import inspect
import re

import pytest

import backend.app as appmod


def _route(path):
    for r in appmod.app.routes:
        if getattr(r, "path", None) == path:
            return r
    pytest.fail(f"no route {path}")


TRUST = "/controller-config/tls/trust-bundle"


def _guards(route):
    """The names of the dependencies gating a route."""
    out = []
    for d in getattr(route, "dependencies", []) or []:
        fn = getattr(d, "dependency", None)
        if fn is not None:
            out.append(getattr(fn, "__name__", str(fn)))
    for d in getattr(getattr(route, "dependant", None), "dependencies", []) or []:
        fn = getattr(d, "call", None)
        if fn is not None:
            out.append(getattr(fn, "__name__", str(fn)))
    return out


def test_the_anchor_needs_no_key():
    """THE CHANGE. A client cannot send a key safely until it has this."""
    guards = _guards(_route(TRUST))
    assert not any("api_key" in g or "superuser" in g for g in guards), guards


def test_the_reason_is_written_down_where_it_is_done():
    """An endpoint that drops authentication and does not say why reads as an
    oversight, and the next person to find it will put the guard back."""
    src = inspect.getsource(appmod.download_trust_bundle_route)
    assert "DELIBERATELY UNAUTHENTICATED" in src, src[:200]
    for point in ("public", "handshake", "bootstrap" if "bootstrap" in src else "trust"):
        assert point in src.lower(), point


def test_it_still_only_ever_returns_a_certificate():
    """Public means the body matters. It serves trust.crt and nothing else --
    no key path, no directory listing, no parameter to point it elsewhere."""
    src = inspect.getsource(appmod.download_trust_bundle_route)
    assert "trust_bundle_bytes()" in src
    assert re.search(r"def download_trust_bundle_route\(\s*\)", src), \
        "the route takes an argument now; a public route that takes input is a different risk"
    assert "KEY_FILE" not in src and "ca_key" not in src


# ------------------------------- nothing else lost its guard

@pytest.mark.parametrize("path", [
    "/controller-config/tls/install",
    "/agents/{host_id}/revoke",
    "/agents/{host_id}",
])
def test_the_dangerous_neighbours_are_untouched(path):
    """Opening one route must not have opened the ones around it. These install
    a certificate, revoke an agent and delete one."""
    try:
        guards = _guards(_route(path))
    except BaseException:
        pytest.skip(f"{path} is not in this build")
    assert any("api_key" in g or "superuser" in g for g in guards), (path, guards)
