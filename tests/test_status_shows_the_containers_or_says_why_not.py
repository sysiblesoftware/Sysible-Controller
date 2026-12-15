"""`status all` lists the containers, or explains itself.

    "status all should show all of the containers"

It was trying to. The line was:

    if _discover "$p"; then _compose ps 2>/dev/null || true

which prints the table when compose can read its files and prints NOTHING AT ALL
when it cannot. On a host whose COMPOSE_FILE does not resolve, `status all` was
therefore a status board with no containers on it and not one word about why --
while the SAME host's `restart all` said exactly what was wrong, loudly, because
that path does not redirect stderr:

    compose file ".../docker-compose.yml,.../docker-compose.integrated.yml" is
    invalid: open ...: no such file or directory

The one line that would have connected the empty board to the broken restart was
being discarded by `2>/dev/null`.
"""
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "sysiblectl"
SRC = SCRIPT.read_text(encoding="utf-8")


def _status_block() -> str:
    """The container-listing block out of p_status."""
    i = SRC.index('  if _discover "$p"; then\n    local _ps_out _ps_rc')
    j = SRC.index("\n  _warn_half_recreated", i)
    return SRC[i:j]


def _run(block: str, *, compose_rc: int, compose_out: str) -> str:
    prog = f'''
p=slop
_discover() {{ return 0; }}
_warn() {{ printf '%s\\n' "$*" >&2; }}
_p_container() {{ echo "sysible-$1"; }}
_compose() {{ printf '%s\\n' {compose_out!r}; return {compose_rc}; }}
docker() {{ echo "DOCKER_FALLBACK_RAN"; }}
{block}
'''
    r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True)
    return r.stdout + r.stderr


def test_the_table_is_printed_when_compose_can_read_its_files():
    out = _run(_status_block(), compose_rc=0, compose_out="NAME STATUS\nsysible-slep Up")
    assert "sysible-slep Up" in out, out
    assert "DOCKER_FALLBACK_RAN" not in out, "fell back when compose had worked: " + out


def test_a_compose_failure_is_shown_not_swallowed():
    """The whole bug. Compose's own message is the diagnosis."""
    msg = 'compose file "a.yml,b.yml" is invalid: open a.yml,b.yml: no such file or directory'
    out = _run(_status_block(), compose_rc=15, compose_out=msg)
    assert "no such file or directory" in out, "compose's error was discarded: " + out
    assert "could not list this project's containers" in out, out
    assert "15" in out, "the exit code is not reported: " + out


def test_a_compose_failure_still_lists_what_docker_knows():
    """An operator asking for containers should get containers even when the
    project's own file list is broken -- that is when they need them most."""
    out = _run(_status_block(), compose_rc=15, compose_out="boom")
    assert "DOCKER_FALLBACK_RAN" in out, "no fallback listing: " + out


def test_stderr_is_no_longer_thrown_away_in_the_status_listing():
    block = _status_block()
    # Scoped to the COMPOSE call. The docker fallback keeps its own 2>/dev/null on
    # purpose: its stderr is not the diagnosis, and a missing docker binary there
    # would just be noise on top of the message that matters.
    compose_line = [l for l in block.split("\n") if "_compose ps" in l]
    assert compose_line, "no _compose ps call in the status block"
    for l in compose_line:
        assert "2>/dev/null" not in l, "stderr still discarded: " + l
        assert "|| true" not in l, "the compose call is still unconditionally forgiven: " + l
    assert "2>&1" in compose_line[0], "stderr is not captured for reporting: " + compose_line[0]


def test_the_other_compose_ps_callers_are_untouched():
    """Three other call sites legitimately want a quiet probe -- they ask for ids
    to count or test, not a table for a human to read. Widening this change into
    them would turn ordinary 'nothing there' checks into noise."""
    for frag in ('ids="$(_compose ps -q 2>/dev/null || true)"',
                 'out="$(_compose ps -aq 2>/dev/null || true)"'):
        assert frag in SRC, "a quiet id probe was changed: " + frag


def test_the_script_still_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
