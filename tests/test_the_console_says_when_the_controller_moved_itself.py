"""The controller moved its own address — does the operator ever find out?

`backend/self_address.py` watches which address the fleet actually dials this
controller at. When a host it runs on comes back from a reboot on a new DHCP
lease, it reissues the TLS certificate for the new address and rewrites the
configuration, and records what it did in `address_repair` on
`GET /controller-config`. The webgui hands that config to the console
unchanged.

For months the console threw it away. Nothing in `webgui/frontend/src` read
`address_repair` or `observed_addresses`, so a controller that had moved
itself looked identical to one that had not, and the only account of it was a
line in the service log. That matters more than it sounds: the move is only
half automatic. Agents enrolled before it still dial the OLD address and will
keep failing until they are repointed, and nothing but this notice says so.

So these tests drive the REAL Settings.jsx in a browser against a stand-in api
and check four things:

  * a controller that healed itself says so, names both addresses, and says
    the already-enrolled agents need repointing;
  * a controller that is being dialled somewhere unexpected but has NOT moved
    says that instead -- without the repointing warning, which would be a lie;
  * a controller that never moved says NOTHING. A permanent banner on a
    healthy controller is how a notice gets ignored;
  * the addresses it is being reached at are listed when there is more than
    one, because "which IP do I put in this box?" is the question this panel
    exists to answer.

Run: pytest tests/
"""
import json
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
FRONTEND = REPO / "webgui" / "frontend"
VIEW = FRONTEND / "src" / "views" / "Settings.jsx"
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

# Shaped exactly like backend/self_address.py's assess()/heal() output, which is
# what GET /controller-config returns under `address_repair`.
HEALED = {
    "old": "192.168.1.22",
    "new": "192.168.1.40",
    "healed": True,
    "at": 1765000000,
    "reason": "agents have been reaching this controller at 192.168.1.40 for 47 minutes",
    "note": "certificate reissued for 192.168.1.40",
}
SEEN_ONLY = dict(HEALED, healed=False, note="", reason="seen at 192.168.1.40 by 3 peers")
# heal() returns this when the certificate could not be reissued: it TRIED to
# move and could not, so it is still advertising an address the fleet is not
# reaching it at. Nothing fixes that on its own.
BLOCKED = dict(HEALED, healed=False, blocked=True,
               note="left the address alone: could not reissue TLS (no key material)")
# The state with NO replacement address, which is the one a fleet pinned to a
# literal IP actually produces. There is no `new` here and there never will be:
# the evidence assess() needs can only come from agents that can still reach us.
STRANDED = {"old": "192.168.8.135", "healed": False, "stranded": True,
            "enrolled": 12, "at": 1765000000,
            "reason": "192.168.8.135 is never seen, and nothing else has earned replacing it"}

SEEN = [
    {"address": "192.168.1.40", "count": 214, "sources": 7, "last": 1765000000},
    {"address": "192.168.1.22", "count": 3, "sources": 1, "last": 1764990000},
]

# Everything the controller tab touches. The default answers {} rather than []:
# these panels read fields off their response, and an array would make them fail
# for a reason that has nothing to do with what is under test.
_STUB_API = """
const CFG = __CFG__;
const explicit = {
  controllerConfig: () => Promise.resolve(CFG),
  controllerVersion: () => Promise.resolve({ version: "1.0.13", running_dir: "/opt/sysible" }),
  localIps: () => Promise.resolve({ ips: [] }),
  tlsInfo: () => Promise.resolve({}),
  updateStatus: () => Promise.resolve({}),
  controllerUpdateStatus: () => Promise.resolve({}),
  controllerUpdateLog: () => Promise.resolve({ text: "" }),
  agents: () => Promise.resolve([]),
  admins: () => Promise.resolve([]),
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
import Settings from "./views/Settings.jsx";
createRoot(document.getElementById("root")).render(<Settings initialTab="controller" />);
"""

# data-skin="brand", exactly as webgui/frontend/index.html sets it, so the
# notice is styled by the palette the product actually ships.
_HTML = ('<!doctype html><html lang="en" data-skin="brand"><head><meta charset="utf-8">'
         '<title>Settings</title><link rel="stylesheet" href="./styles.css">'
         '</head><body><div id="root"></div><script src="./app.js"></script></body></html>')


def _build(tmp_path, cfg):
    d = tmp_path
    src = d / "src"
    (src / "views").mkdir(parents=True)
    shutil.copy2(VIEW, src / "views" / "Settings.jsx")
    # Every component the view imports, staged rather than stubbed, so a new
    # import in the view fails this bundle naming the missing file.
    (src / "components").mkdir(parents=True, exist_ok=True)
    for comp in ("CopyButton.jsx", "PostureMetrics.jsx"):
        shutil.copy2(FRONTEND / "src" / "components" / comp, src / "components" / comp)
    (src / "api.js").write_text(_STUB_API.replace("__CFG__", json.dumps(cfg)),
                                encoding="utf-8")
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
    assert r.returncode == 0, f"the view does not bundle:\n{r.stderr}"
    return d


def _text(page_dir):
    """Render the controller tab and hand back the text an operator would read."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=_chromium(),
                              args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            pg = b.new_page()
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto((page_dir / "index.html").as_uri())
            # The panel renders a spinner until controllerConfig resolves.
            pg.wait_for_selector(".card input[type=number]", timeout=15000)
            assert not errors, f"the console threw while rendering: {errors}"
            return pg.inner_text("#root")
        finally:
            b.close()


@pytest.fixture(scope="module")
def healed_text(tmp_path_factory):
    cfg = {"ip": "192.168.1.40", "port": 9000, "address_mode": "ip",
           "address_repair": HEALED, "observed_addresses": SEEN}
    return _text(_build(tmp_path_factory.mktemp("healed"), cfg))


@pytest.fixture(scope="module")
def seen_text(tmp_path_factory):
    cfg = {"ip": "192.168.1.22", "port": 9000, "address_mode": "ip",
           "address_repair": SEEN_ONLY, "observed_addresses": SEEN}
    return _text(_build(tmp_path_factory.mktemp("seen"), cfg))


@pytest.fixture(scope="module")
def blocked_text(tmp_path_factory):
    cfg = {"ip": "192.168.1.22", "port": 9000, "address_mode": "ip",
           "address_repair": BLOCKED, "observed_addresses": SEEN}
    return _text(_build(tmp_path_factory.mktemp("blocked"), cfg))


@pytest.fixture(scope="module")
def stranded_text(tmp_path_factory):
    cfg = {"ip": "192.168.8.135", "port": 9000, "address_mode": "ip",
           "address_repair": STRANDED,
           "observed_addresses": [{"address": "192.168.8.21", "count": 61,
                                   "sources": 1, "last": 1765000000}]}
    return _text(_build(tmp_path_factory.mktemp("stranded"), cfg))


@pytest.fixture(scope="module")
def quiet_text(tmp_path_factory):
    cfg = {"ip": "192.168.1.22", "port": 9000, "address_mode": "ip",
           "address_repair": None,
           "observed_addresses": [SEEN[1]]}
    return _text(_build(tmp_path_factory.mktemp("quiet"), cfg))


# ---------------------------------------------------------------- it moved

def test_a_controller_that_moved_itself_says_so(healed_text):
    assert "moved itself" in healed_text, (
        "the controller rewrote its own address and the console said nothing:\n"
        + healed_text)


def test_it_names_the_address_it_moved_to(healed_text):
    assert "192.168.1.40" in healed_text


def test_it_names_the_address_it_moved_from(healed_text):
    # Without the OLD address the notice is unactionable: every agent in the
    # fleet is still dialling it, and it is no longer anywhere in the config.
    assert "192.168.1.22" in healed_text, (
        "the notice does not say which address the fleet is still dialling:\n"
        + healed_text)


def test_it_says_the_enrolled_agents_are_still_pointing_at_the_old_address(healed_text):
    low = healed_text.lower()
    assert "still dial" in low, (
        "nothing warns that already-enrolled agents keep the old address:\n"
        + healed_text)
    assert "migrate_agent.sh" in healed_text, (
        "the notice does not say how to repoint them:\n" + healed_text)


def test_it_says_when_it_happened(healed_text):
    # 1765000000 is in 2025 in every timezone this runs in.
    assert "2025" in healed_text or "2026" in healed_text, (
        "no timestamp on the move:\n" + healed_text)


def test_it_repeats_the_reason_the_backend_recorded(healed_text):
    assert "47 minutes" in healed_text, (
        "the backend's reason for moving was dropped:\n" + healed_text)


def test_it_repeats_what_happened_to_the_certificate(healed_text):
    assert "certificate reissued" in healed_text, (
        "the cert note was dropped -- that is the part that decides whether "
        "agents can still complete a TLS handshake:\n" + healed_text)


# ------------------------------------------------- seen, but not moved yet

def test_an_address_seen_but_not_adopted_does_not_claim_a_move(seen_text):
    assert "moved itself" not in seen_text, (
        "nothing has moved, but the console says it has:\n" + seen_text)
    assert "being reached at" in seen_text, (
        "the console does not mention that the fleet is dialling an address "
        "that is not the configured one:\n" + seen_text)


def test_an_address_seen_but_not_adopted_does_not_tell_anyone_to_repoint_agents(seen_text):
    # The agents are fine -- they are reaching it. Telling an operator to run
    # migrate_agent.sh across the fleet here is work for nothing.
    assert "migrate_agent.sh" not in seen_text, (
        "a move that has not happened should not send anyone round the fleet:\n"
        + seen_text)


# ------------------------------------------------------------ it is fine

def test_a_controller_that_never_moved_says_nothing_about_moving(quiet_text):
    low = quiet_text.lower()
    for phrase in ("moved itself", "being reached at", "migrate_agent.sh"):
        assert phrase.lower() not in low, (
            f"a healthy controller is showing {phrase!r}; a banner that is "
            "always there is a banner nobody reads:\n" + quiet_text)


def test_the_controller_panel_still_renders_without_the_new_fields(quiet_text):
    # The fields are optional on the API (older builds, self-repair switched
    # off). The panel must not depend on them being there.
    assert "Address mode" in quiet_text
    assert "Port" in quiet_text


# ------------------------------------------------------- observed addresses

def test_the_addresses_it_is_reached_at_are_listed(healed_text):
    assert "Reached at" in healed_text, (
        "the console knows which addresses the fleet dials and does not show "
        "them:\n" + healed_text)
    assert "214 requests from 7 peers" in healed_text, (
        "the evidence behind the addresses is missing:\n" + healed_text)


def test_the_configured_address_is_marked_among_them(healed_text):
    assert "(configured)" in healed_text, (
        "nothing distinguishes the address in the box from the others:\n"
        + healed_text)


def test_one_observed_address_is_not_worth_a_list(quiet_text):
    assert "Reached at" not in quiet_text, (
        "a controller reached at exactly the address it is configured for does "
        "not need a list of one:\n" + quiet_text)


# --------------------------------------------- it tried and could not move

def test_a_move_that_failed_does_not_read_as_a_move_that_happened(blocked_text):
    assert "moved itself" not in blocked_text, (
        "the certificate reissue failed and the address did not move, but the "
        "console says it did:\n" + blocked_text)
    assert "could not move itself" in blocked_text, (
        "a failed self-repair leaves the controller stuck on a dead address "
        "and the console does not say so:\n" + blocked_text)


def test_a_failed_move_says_what_the_stale_address_will_do_to_new_agents(blocked_text):
    low = blocked_text.lower()
    assert "still advertising" in low, (
        "nothing says the controller is handing out the address nobody can "
        "reach it at:\n" + blocked_text)
    assert "could not reissue tls" in low, (
        "the reason the move failed was dropped; that is the thing to fix:\n"
        + blocked_text)


def test_a_failed_move_does_not_send_anyone_round_the_fleet(blocked_text):
    # Nothing moved, so every agent is still pointing where it always was.
    assert "migrate_agent.sh" not in blocked_text, (
        "the address did not change; repointing the fleet would be work for "
        "nothing:\n" + blocked_text)


# ------------------------------------ the address is dead and there is no other

def test_a_dead_address_with_no_replacement_is_still_reported(stranded_text):
    """The case this whole feature exists for, and the one it cannot act on.

    Every agent pinned to one literal IP, the controller's host back from a
    reboot on a different lease: nothing reaches it, so assess() never earns a
    candidate, so the pass used to record nothing and this panel stayed blank.
    """
    assert "Nothing is reaching this controller" in stranded_text, (
        "the configured address is dead, the fleet is on it, and the console "
        "says nothing:\n" + stranded_text)
    assert "192.168.8.135" in stranded_text


def test_it_says_how_many_hosts_are_pointed_at_the_dead_address(stranded_text):
    assert "12 enrolled agents" in stranded_text, (
        "nothing says how much of the fleet this is:\n" + stranded_text)


def test_it_says_that_migrate_cannot_fix_this(stranded_text):
    """An operator who reaches for Migrate here loses an hour: it queues a task
    per host, and a task is collected by an agent that polls. These cannot."""
    low = stranded_text.lower()
    assert "migrate" in low and "polling" in low, (
        "nothing warns that the Migrate page cannot reach these agents:\n"
        + stranded_text)


def test_it_names_the_fix_that_needs_no_per_host_work(stranded_text):
    low = stranded_text.lower()
    assert "dhcp reservation" in low or "static address" in low, (
        "the one-change fix -- give the host its old address back -- is not "
        "offered:\n" + stranded_text)
    assert "migrate_agent.sh" in stranded_text, (
        "the per-host fallback is not named:\n" + stranded_text)


def test_a_stranded_controller_is_not_described_as_having_moved(stranded_text):
    for phrase in ("moved itself", "could not move itself", "being reached at"):
        assert phrase not in stranded_text, (
            f"nothing moved and nothing was attempted, but the panel says "
            f"{phrase!r}:\n" + stranded_text)


def test_a_stranded_controller_does_not_claim_a_former_address(stranded_text):
    # 192.168.8.135 is still the configured address. "Was 192.168.8.135" would
    # send an operator looking for a move that never happened.
    assert "Was " not in stranded_text, (
        "the panel implies the address changed; it did not:\n" + stranded_text)
