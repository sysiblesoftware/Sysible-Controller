"""Every .jsx file must parse. The suite reads source; it never ran a compiler.

CAUGHT THE HARD WAY IN SLEP, and this console is built the same way, so it gets
the same guard before it happens here. Two SLEP commits shipped a view that could
not build:

        {nets.length ? (
          {/* value falls back to '' when it is not among the options ... */}
          <select value={...}>

Inside a ternary's parentheses, `{/* ... */}` is not a comment. That position
takes ONE expression, so it parses as an object literal and the file stops
compiling. The console would have served a blank page.

SLEP's 1553 tests were green through all of it, because every front-end test in this
suite reads the file as TEXT -- asserting that a string is present, that a prop
is spelled a certain way, that a handler exists. Not one of them asks whether
what they are reading is valid JavaScript. That is the same shape as the ISO that
failed on a change whose test suite was green: being finished editing is not the
same as being finished.

So the compiler gets a vote. This is deliberately a PARSE, not `npm run build`:
it needs no network, takes well under a second for the whole tree, and fails with
the file and line rather than a bundler's stack.
"""
import json
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.join(os.path.dirname(HERE), "webgui", "frontend")
SRC = os.path.join(FRONTEND, "src")
ESBUILD = os.path.join(FRONTEND, "node_modules", ".bin", "esbuild")

pytestmark = pytest.mark.skipif(
    not os.path.exists(ESBUILD),
    reason="esbuild is not installed (run npm install in webgui/frontend)")


def _sources():
    out = []
    for root, _dirs, files in os.walk(SRC):
        if "node_modules" in root or os.sep + "dist" in root:
            continue
        for f in files:
            if f.endswith((".jsx", ".js")):
                out.append(os.path.join(root, f))
    return sorted(out)


def test_there_are_sources_to_check():
    """A guard that silently checks nothing is worse than no guard."""
    assert len(_sources()) >= 10, \
        "almost no front-end sources were found -- this test is not looking where it thinks"


@pytest.mark.parametrize("path", _sources(), ids=lambda p: os.path.relpath(p, SRC))
def test_it_parses(path):
    r = subprocess.run(
        [ESBUILD, path, "--loader:.jsx=jsx", "--loader:.js=jsx", "--outfile=" + os.devnull],
        capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, (
        f"{os.path.relpath(path, SRC)} does not compile:\n{r.stderr.strip()}")
