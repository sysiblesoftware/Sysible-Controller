"""One compose project should take one pass, not five.

Reported after a real first boot, as "why were there so many installs?" — and the
answer was that there was one. The update built eight images in 273 seconds and
started nine containers. Then `start all` walked the product list and repeated a
no-op `compose up` once per app, each announcing

    ==> Sysible Controller is not built yet — building it from source
        first run for this product: this builds images and takes a few minutes.

and then reporting "every image is already in the local store — starting without
a rebuild". Four times. Before that, `update all` had printed

    Nothing to update for: controller slep connect
      Sysible Controller: no containers and no checkout on this host.

about containers that were running by the time the message appeared.

Four causes, pinned here:
  * the gateway was LAST in PRODUCTS, so the apps were judged before its update
    created them;
  * p_all ran every product even where they are one project;
  * p_start claimed a build that p_rebuild then declined to do;
  * the .env seeding recreated a product per key rather than per product.
"""
import os
import re
import subprocess
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")


def _src():
    return open(CTL, encoding="utf-8").read()


def _lib(tmp_path):
    """sysiblectl as a sourceable library (its final `main "$@"` removed)."""
    lib = tmp_path / "ctl.lib.sh"
    lib.write_text(re.sub(r'^main "\$@"\s*$', "", _src(), flags=re.M), encoding="utf-8")
    return str(lib)


def _run(tmp_path, snippet):
    script = f'. "{_lib(tmp_path)}"\n' + textwrap.dedent(snippet)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": os.environ.get("HOME", "/root")})
    return r.stdout + r.stderr


# --- the gateway is assessed first ------------------------------------------

def test_the_gateway_comes_first_in_the_product_list():
    m = re.search(r'^PRODUCTS="([^"]+)"', _src(), re.M)
    assert m, "PRODUCTS is not where this test expects it"
    assert m.group(1).split()[0] == "slop", (
        f"PRODUCTS is {m.group(1)!r}. p_all judges present-or-absent in this order, "
        "so with the gateway last the apps are assessed before its update has "
        "created them — which is how `update all` reported running containers as "
        "'no containers and no checkout on this host'."
    )


# --- one project, one pass ---------------------------------------------------

def test_an_integrated_host_runs_the_project_once(tmp_path):
    """`start all` must act on the gateway and stop, not repeat a no-op per app."""
    out = _run(tmp_path, '''
        _apps_are_in_slop() { return 0; }
        _present() { return 0; }
        _find_checkout() { printf '/tmp/slop\\n'; }
        p_start() { printf 'STARTED:%s\\n' "$1"; }
        _warn() { :; }
        p_all start
    ''')
    started = re.findall(r"STARTED:(\S+)", out)
    assert started == ["slop"], (
        f"start all touched {started} on a host where the apps are services inside "
        "the SLOP project. Each extra pass is a no-op compose up that announces "
        f"itself as an install.\n{out}"
    )


def test_a_split_host_still_gets_every_product(tmp_path):
    """The collapse must not reach a host that really does keep separate stacks."""
    out = _run(tmp_path, '''
        _apps_are_in_slop() { return 1; }
        _present() { return 0; }
        _find_checkout() { printf '/tmp/x\\n'; }
        p_start() { printf 'STARTED:%s\\n' "$1"; }
        _warn() { :; }
        p_all start
    ''')
    started = re.findall(r"STARTED:(\S+)", out)
    assert sorted(started) == ["connect", "controller", "slep", "slop"], (
        f"a split host only got {started} — the collapse is not conditional\n{out}")


def test_the_per_app_verbs_are_not_collapsed(tmp_path):
    """logs, backup and destroy still mean something per app.

    `status` was in this list and has deliberately left it. It was collapsed on
    the operator's own instruction -- "I want this layout for sysiblectl status
    all", against the one-pass shape of `restart all` -- because on an integrated
    host every product resolves to SLOP's compose file, so the four passes
    printed the SAME nine-container table four times and pushed the diagnostic
    sections off the screen. It is not a per-app verb there: the slop pass
    already reports app by app (_slop_upstream_status, and the half-recreated
    check in p_status). test_status_all_is_one_board.py holds that, including
    that a split host still gets four passes.

    backup and destroy are different in kind and stay: each app has its own
    volumes, and one tarball per app is the deliverable, not a view of one.
    """
    for cmd in ("backup",):
        out = _run(tmp_path, f'''
            _apps_are_in_slop() {{ return 0; }}
            _present() {{ return 0; }}
            _find_checkout() {{ printf '/tmp/slop\\n'; }}
            p_{cmd}() {{ printf 'RAN:%s\\n' "$1"; }}
            _warn() {{ :; }}
            p_all {cmd}
        ''')
        ran = re.findall(r"RAN:(\S+)", out)
        assert len(ran) == 4, (
            f"`{cmd} all` was collapsed to {ran}; it reports per app and must not be\n{out}")


def test_the_collapse_says_what_it_did(tmp_path):
    """Acting on one product when four were asked for has to be stated, or it
    reads as three products being silently skipped."""
    out = _run(tmp_path, '''
        _apps_are_in_slop() { return 0; }
        _present() { return 0; }
        _find_checkout() { printf '/tmp/slop\\n'; }
        p_start() { :; }
        p_all start
    ''')
    assert "covers" in out and "Controller" in out, (
        f"the collapse is silent — nothing tells the operator the apps were included\n{out}")


# --- do not announce a build that does not happen ----------------------------

def test_bringing_a_product_up_does_not_promise_a_build():
    src = _src()
    assert "is not built yet — building it from source" not in src, (
        "p_start still announces a build before anything has checked. p_rebuild "
        "decides that, and on a host whose images are in the local store it "
        "answers 'starting without a rebuild' — so the claim is contradicted two "
        "lines later, which is how one install read as five."
    )
    assert "is not running — bringing it up" in src, \
        "p_start no longer says what it is doing at all"


# --- seed every key, then recreate once --------------------------------------

def test_the_seeding_recreates_each_product_once():
    src = _src()
    assert "_queue_recreate" in src, "the seeding has no way to defer a recreate"
    assert "_flush_recreates" in src, "nothing performs the deferred recreates"
    # inside the seeding function, nothing may recreate immediately
    start = src.index("_slop_seed_cross_app_env() {")
    end = src.index("\n}", src.index("_flush_recreates\n}", start))
    body = src[start:end]
    assert "_recreate_product" not in body, (
        "the seeding still recreates a product the moment a key is written. It "
        "writes keys in several passes, so that restarted the Controller twice in "
        "one update."
    )
