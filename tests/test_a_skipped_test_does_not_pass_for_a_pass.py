"""CI must not report green on tests it never ran.

CI installed neither node nor a browser, so 210 of this suite's tests skipped
on every push and the run went green regardless. Nothing was broken by it --
every one of those passes once the tooling is there -- and that is precisely
why it lasted: a silent skip is the same colour as a pass, so the gap had no
symptom. The only way it surfaced was someone counting the skips by hand.

SYSIBLE_REQUIRE_FULL_SUITE turns a skip for MISSING TOOLING into a failure.
Not every skip -- a suite may legitimately skip what does not apply to the
machine (no firewall installed, no SLEP tree beside this one). Only the ones
that mean "this box was not set up to run me".

These tests run REAL pytest against the REAL conftest. The throwaway test file
is written inside this directory on purpose: a conftest only applies to tests
beneath it, so a file in /tmp would load a copy of the hooks or none at all,
and would be testing the test.
"""
import os
import pathlib
import subprocess
import sys
import uuid

import pytest

TESTS = pathlib.Path(__file__).resolve().parent


def _run(body: str, env_extra: dict):
    """Write a throwaway test beside this one, run it, delete it."""
    name = TESTS / f"test_zz_throwaway_{uuid.uuid4().hex[:8]}.py"
    name.write_text(body)
    try:
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "-p", "no:randomly", str(name)],
            cwd=TESTS.parent, capture_output=True, text=True, timeout=300,
            env={**os.environ, **env_extra})
    finally:
        name.unlink(missing_ok=True)


_TOOLING_SKIP = (
    "import pytest\n"
    "pytestmark = pytest.mark.skip("
    "reason='esbuild is not installed (run npm install in webgui/frontend)')\n"
    "def test_one(): assert True\n"
    "def test_two(): assert True\n")

_HONEST_SKIP = (
    "import pytest\n"
    "pytestmark = pytest.mark.skip("
    "reason='no real firewall tool installed, so nothing could leak')\n"
    "def test_one(): assert True\n")


def test_a_tooling_skip_fails_the_run_when_the_full_suite_is_required():
    r = _run(_TOOLING_SKIP, {"SYSIBLE_REQUIRE_FULL_SUITE": "1"})
    assert r.returncode != 0, (
        "two tests skipped because the tooling was missing and the run still "
        f"reported success.\nstdout={r.stdout}\nstderr={r.stderr}")


def test_it_says_how_many_and_why():
    r = _run(_TOOLING_SKIP, {"SYSIBLE_REQUIRE_FULL_SUITE": "1"})
    out = r.stdout + r.stderr
    assert "esbuild" in out, f"did not say what was missing:\n{out}"
    assert "2" in out, f"did not say how many tests it cost:\n{out}"


def test_a_skip_that_is_not_about_tooling_is_left_alone():
    """Otherwise the guard becomes noise and gets switched off."""
    r = _run(_HONEST_SKIP, {"SYSIBLE_REQUIRE_FULL_SUITE": "1"})
    assert r.returncode == 0, (
        "a legitimate 'does not apply to this machine' skip was treated as a "
        f"missing-tooling one.\nstdout={r.stdout}\nstderr={r.stderr}")


def test_without_the_flag_a_tooling_skip_is_still_just_a_skip():
    """A developer on a laptop with no browser must not get a red suite."""
    r = _run(_TOOLING_SKIP, {"SYSIBLE_REQUIRE_FULL_SUITE": ""})
    assert r.returncode == 0, (
        "a local run with no browser installed went red.\n"
        f"stdout={r.stdout}\nstderr={r.stderr}")


def test_a_passing_run_still_passes_with_the_flag_on():
    """The guard must not fail a run that skipped nothing."""
    r = _run("def test_one(): assert True\n",
             {"SYSIBLE_REQUIRE_FULL_SUITE": "1"})
    assert r.returncode == 0, f"stdout={r.stdout}\nstderr={r.stderr}"


@pytest.mark.parametrize("reason", [
    "playwright is not installed",
    "no chromium to drive",
    "frontend/dist not built in this checkout",
    "esbuild is not installed",
])
def test_every_tooling_skip_this_suite_actually_uses_is_covered(reason):
    """Pinned to the reasons the suite really emits. A new one that this list
    does not match would skip in CI as silently as the old ones did."""
    body = ("import pytest\n"
            f"pytestmark = pytest.mark.skip(reason={reason!r})\n"
            "def test_one(): assert True\n")
    r = _run(body, {"SYSIBLE_REQUIRE_FULL_SUITE": "1"})
    assert r.returncode != 0, (
        f"a skip saying {reason!r} would pass CI unnoticed.\n{r.stdout}{r.stderr}")
