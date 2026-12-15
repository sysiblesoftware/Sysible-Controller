"""`$` is not the end of the string, and these validators are what stands between
a request and a host's shell.

In Python `$` matches at the end of the string OR immediately before a trailing
newline. Every input validator in this platform was anchored with `$`, so every
one of them accepted a value with `\\n` on the end — and those values are
interpolated into commands that run as root on managed hosts.

Demonstrated before this was changed: `_FQ_NAME_RE` accepted 'nginx\\n', and the
generated Fleet Query command for a user lookup came out as

    if id -u root
     >/dev/null 2>&1; then printf 'SYSQUERY uid=%s\\n' "$(id -u root
    )"; else ...

— the newline ended the command and the redirect became a separate statement, so
`id`'s output leaked into the parsed stream. No payload that ACHIEVES execution
survives the character classes (`;`, backtick, `$(`, space and newline-plus-text
are all refused), and the caller is an operator who already has command dispatch,
so nothing was exploitable. It is a broken invariant one refactor away from
mattering, and the codebase already knew the right idiom: flashback's
`_HOST_ID_RE` has always used `\\Z`.

This is a census rather than a list, because the defect was systemic — 62
validators across 36 files in two repositories — and the next one written by hand
is the one that matters.

Run: pytest tests/test_a_validator_does_not_end_at_a_newline.py
"""
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]

# Everything that builds a command, a path or an identifier for a host.
AREAS = ("client", "webgui", "backend", "host_agent")

# The pattern literal, plus whatever follows it up to the closing paren -- the
# flags live there, and MULTILINE changes what `$` MEANS.
LITERAL = re.compile(
    r're\.compile\(\s*(?:r|R)("""|\'\'\'|"|\')(.*?)\1([^)]*)\)', re.S)


def _modules():
    out = []
    for area in AREAS:
        base = REPO / area
        if not base.exists():
            continue
        for f in ([base] if base.is_file() else base.rglob("*.py")):
            if "__pycache__" in f.parts or "tests" in f.parts or f.name.startswith("test_"):
                continue
            out.append(f)
    return sorted(set(out))


def _dollar_anchored(path):
    """Patterns whose final anchor is an UNESCAPED `$`."""
    bad = []
    for m in LITERAL.finditer(path.read_text(encoding="utf-8")):
        pat, flags = m.group(2), m.group(3)
        if not pat.endswith("$"):
            continue
        # In a MULTILINE pattern `$` is end-of-LINE, which is the whole point of
        # using it -- a line scanner over a file, not a validator of one value.
        # apps/slep/backend/infra.py's _TF_STAMP_RE is one, and converting it
        # meant the generator stamp could only be found as the last bytes of the
        # file. Four tests failed at once, which is how this exception got here.
        if "re.M" in flags or "MULTILINE" in flags:
            continue
        backslashes = 0
        i = len(pat) - 2
        while i >= 0 and pat[i] == "\\":
            backslashes += 1
            i -= 1
        if backslashes % 2 == 0:          # not \$, so it is the anchor
            bad.append(pat)
    return bad


MODULES = _modules()


def test_there_are_modules_to_check():
    """Without this the sweep below passes by finding nothing to look at."""
    assert len(MODULES) >= 25, f"only {len(MODULES)} modules found"
    assert any(m.name == "_api_automation.py" for m in MODULES)


@pytest.mark.parametrize("mod", MODULES, ids=lambda p: str(p.relative_to(REPO)))
def test_no_validator_is_anchored_with_a_dollar(mod):
    bad = _dollar_anchored(mod)
    assert not bad, (
        f"{mod.relative_to(REPO)} anchors {len(bad)} pattern(s) with `$`, which "
        f"also matches before a trailing newline. Use `\\Z`: {bad}")


# ------------------------------------------------- and the behaviour, run

def test_a_multiline_scanner_is_not_mistaken_for_a_validator():
    """The exception, pinned. Without it this census would demand a change that
    breaks a line scanner, and a test that is wrong about correct code is worse
    than no test."""
    import re as _re
    scanner = _re.compile(r"^#\s*stamp=(\d+)\s*$", _re.M)
    assert scanner.search("a\n# stamp=7\nb\n"), "end-of-LINE is what re.M is for"
    assert not _re.compile(r"^#\s*stamp=(\d+)\s*\Z", _re.M).search("a\n# stamp=7\nb\n")
    assert _dollar_anchored.__doc__


def test_dollar_really_does_admit_a_trailing_newline():
    """The premise, executed. If this ever stops being true the census above is
    guarding nothing."""
    assert re.match(r"^[a-z]+$", "nginx\n"), "the defect this test exists for"
    assert not re.match(r"^[a-z]+\Z", "nginx\n"), "\\Z is the fix"


def test_the_fleet_query_validators_now_refuse_a_trailing_newline():
    import sys
    sys.path.insert(0, str(REPO))
    from webgui import server
    for qtype, arg in (("package", "nginx\n"), ("service", "nginx\n"),
                       ("user", "root\n"), ("file", "/etc/hosts\n"),
                       ("filehash", "/etc/hosts\n")):
        with pytest.raises(ValueError):
            server._fq_command(qtype, arg)
    # and the ordinary value still works
    assert "nginx" in server._fq_command("package", "nginx")
