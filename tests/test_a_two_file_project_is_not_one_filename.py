"""A multi-file compose project gets one -f per file.

Reported from a real host as a total failure of update, restart and status:

    compose file "/opt/.../docker-compose.yml,/opt/.../docker-compose.integrated.yml"
    is invalid: open /opt/.../docker-compose.yml,/opt/.../docker-compose.integrated.yml:
    no such file or directory

Both files existed. The fault was here: _discover reads the compose file from the
container's own label,

    com.docker.compose.project.config_files

which docker compose writes COMMA-SEPARATED once a project has more than one
compose file. _compose then passed the whole label to a single -f, asking compose
to open a path with a comma in the middle. Every compose command in the project
failed the same way -- including `ps`, which is why `status all` showed no
containers at all and said nothing about why.

The code had always read that label; it had simply never met a two-file project
until the integrated overlay made one, so the overlay was blamed for a defect that
was sitting here waiting. Deleting COMPOSE_FILE from the .env did not help, which
is the proof: the label lives on the already-created containers.
"""
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "sysiblectl"
SRC = SCRIPT.read_text(encoding="utf-8")


def _fn(name: str) -> str:
    m = re.search(r"^" + re.escape(name) + r"\(\) \{.*?^\}", SRC, re.S | re.M)
    assert m, f"{name} not found"
    return m.group(0)


def _argv_for(label: str) -> str:
    """The argv _compose would hand to docker compose, given this config_files label."""
    prog = f'''
CONTAINER=''; CFG=''; WD=''; CFG_FILES=()
_p_container() {{ echo "sysible-$1"; }}
_p_dir_override() {{ echo ""; }}
_detect_compose() {{ DC=(echo ARGV:); }}
_integrated_args() {{ :; }}
docker() {{
  case "$*" in
    *config_files*) printf '%s\\n' {label!r} ;;
    *working_dir*)  printf '%s\\n' "/tmp" ;;
    *) return 0 ;;
  esac
}}
{_fn("_discover")}
{_fn("_compose")}
_discover slop && _compose ps
'''
    r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_two_files_become_two_f_flags():
    out = _argv_for("/a/docker-compose.yml,/a/docker-compose.integrated.yml")
    assert out.count("-f") == 2, out
    assert "-f /a/docker-compose.yml -f /a/docker-compose.integrated.yml" in out, out
    assert "," not in out, "a comma survived into the argv: " + out


def test_one_file_is_unchanged():
    out = _argv_for("/a/docker-compose.yml")
    assert out.count("-f") == 1, out
    assert "-f /a/docker-compose.yml" in out, out


def test_three_files_all_arrive():
    out = _argv_for("/a/one.yml,/a/two.yml,/a/three.yml")
    assert out.count("-f") == 3, out
    for f in ("/a/one.yml", "/a/two.yml", "/a/three.yml"):
        assert f"-f {f}" in out, out


def test_a_trailing_or_empty_field_is_not_passed_as_a_file():
    """An empty -f argument makes compose read stdin or error; neither is wanted."""
    out = _argv_for("/a/one.yml,,/a/two.yml,")
    assert out.count("-f") == 2, out
    assert "-f -f" not in out and not out.rstrip().endswith("-f"), out


def test_a_filename_containing_a_comma_found_on_disk_is_not_split(tmp_path):
    """Only the LABEL is comma-separated. A path discovered on disk is one file, and
    a comma is legal in a filename -- splitting it would invent a second file that
    does not exist, which is the same class of bug in the opposite direction."""
    body = _fn("_discover")
    assert "Only the LABEL is split" in SRC, "the reasoning is not recorded in the code"
    # The split is gated on the label branch, not applied to the on-disk fallback.
    assert re.search(r'if \[\[ "\$CFG" == \*,\* \]\]', body), body[-600:]


def test_cfg_still_names_a_single_file_for_its_other_callers():
    """CFG is also used for dirname() and for reading a checkout's revision. If it
    kept the whole comma-joined label, those would be broken in a quieter way."""
    out = subprocess.run(["bash", "-c", f'''
CONTAINER=''; CFG=''; WD=''; CFG_FILES=()
_p_container() {{ echo c; }}
_p_dir_override() {{ echo ""; }}
docker() {{ case "$*" in *config_files*) echo "/a/one.yml,/a/two.yml";; *working_dir*) echo /a;; *) return 0;; esac; }}
{_fn("_discover")}
_discover slop && echo "CFG=$CFG" && echo "N=${{#CFG_FILES[@]}}"
'''], capture_output=True, text=True)
    # EXACT line, not a substring: "CFG=/a/one.yml" is a prefix of
    # "CFG=/a/one.yml,/a/two.yml", so `in` passed happily while CFG still held the
    # whole comma-joined label. Mutating the assignment away did not fail a single
    # test until this was tightened.
    lines = out.stdout.split("\n")
    assert "CFG=/a/one.yml" in lines, out.stdout + out.stderr
    assert "N=2" in lines, out.stdout


def test_the_script_still_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
