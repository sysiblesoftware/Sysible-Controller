"""An update should show what it is doing, not 150 lines of CACHED.

REPORTED against a restart, which shows exactly the right thing:

    ==> Restarting Sysible SLOP gateway
    [+] restart 0/9
     Container sysible-connect       Restarting   7.0s
     Container sysible-slop-gateway  Restarting   7.0s
     ...
    restarted

    "Why don't I get this style output when I restart, start, update etc.
     Instead of restarting it would say updating with a progress bar"

`compose up --build` prints BuildKit's whole log. For this platform's nine
services that is ~150 lines, almost every one of them the word CACHED, and it
buries the progress block compose draws for the containers -- the part that says
what the command is doing -- along with the result underneath it.

--quiet-build drops BuildKit's log and keeps the block. The log is not thrown
away: a build that FAILS is repeated with it on, because "see the output above"
is useless advice when nothing was printed above.

PROBED, never assumed: an older compose handed a flag it does not know fails the
whole command, which would turn a cosmetic preference into an update that cannot
run at all.

Run: pytest tests/test_an_update_shows_progress_not_a_wall.py
"""
import os
import re
import subprocess
import textwrap

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")

FAKE_DOCKER = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOG"
case "$1" in
  compose)
    case " $* " in
      *" up --help "*) cat "$FAKE_HELP" 2>/dev/null; exit 0 ;;
      *" config --images "*) printf 'sysible-slep:latest\n' ; exit 0 ;;
      *" up "*) exit "${FAKE_UP_RC:-0}" ;;
    esac
    exit 0 ;;
  inspect) exit 1 ;;
  image) exit "${FAKE_IMAGE_RC:-1}" ;;
esac
exit 0
"""

HELP_WITH = "  --build  Build images before starting containers\n  --quiet-build  Suppress the build output\n"
HELP_WITHOUT = "  --build  Build images before starting containers\n"


@pytest.fixture
def sandbox(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", FAKE_DOCKER),
                       ("sleep", "#!/bin/sh\nexit 0\n"),
                       ("curl", "#!/bin/sh\nprintf 302\nexit 0\n")):
        f = bindir / name
        f.write_text(body)
        f.chmod(0o755)
    src = open(CTL, encoding="utf-8").read()
    lib = re.sub(r'^main "\$@"\s*$', "", src, flags=re.M)
    libp = tmp_path / "ctl.lib.sh"
    libp.write_text(lib)
    help_file = tmp_path / "up-help.txt"
    help_file.write_text(HELP_WITH)
    return {"bin": str(bindir), "lib": str(libp), "log": str(tmp_path / "docker.log"),
            "help": help_file, "tmp": tmp_path}


def run(sandbox, snippet, **env):
    script = f'. "{sandbox["lib"]}"\nDC=(docker compose)\n' + textwrap.dedent(snippet)
    e = {"PATH": sandbox["bin"] + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
         "FAKE_LOG": sandbox["log"], "HOME": os.environ.get("HOME", "/root"),
         "FAKE_HELP": str(sandbox["help"]), "NO_COLOR": "1"}
    e.update({k: str(v) for k, v in env.items()})
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env=e, timeout=180)
    return r.returncode, r.stdout, r.stderr


def log(sandbox):
    try:
        return open(sandbox["log"], encoding="utf-8").read()
    except FileNotFoundError:
        return ""


def builds(sandbox):
    return [ln for ln in log(sandbox).splitlines() if " up " in f" {ln} " and "--build" in ln]


def _checkout(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "docker-compose.yml").write_text("services:\n  x:\n    image: busybox\n")
    (root / ".env").write_text("SYSIBLE_SSO_SHARED_SECRET=" + "s" * 32 + "\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=root, check=True, env=env)
    return root


# ---- the ask ----------------------------------------------------------------
def test_an_update_does_not_print_the_build_log(sandbox):
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    bs = builds(sandbox)
    assert bs, "nothing was built at all:\n" + log(sandbox)
    for ln in bs:
        assert "--quiet-build" in ln, "the build wall is still printed: " + ln


def test_the_heading_says_updating(sandbox):
    _checkout(sandbox["tmp"] / "co")
    _, out, err = run(sandbox, 'p_update controller || true',
                      SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    assert "Updating containers" in out + err, out + err


def test_a_rebuild_that_builds_is_quiet_too(sandbox):
    """`start` on a host with nothing built goes through here, so it is the same
    wall by another verb."""
    _checkout(sandbox["tmp"] / "slop")
    run(sandbox, 'p_rebuild slop || true', SYSIBLE_SLOP_DIR=str(sandbox["tmp"] / "slop"))
    bs = builds(sandbox)
    assert bs, "nothing was built:\n" + log(sandbox)
    for ln in bs:
        assert "--quiet-build" in ln, ln


# ---- but the log is not lost ------------------------------------------------
def test_a_failed_build_is_repeated_with_the_full_log(sandbox):
    """"see the output above" is useless advice when nothing was printed above."""
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"), FAKE_UP_RC="1")
    lines = log(sandbox).splitlines()
    verbose = [ln for ln in lines if re.search(r"(^|\s)build(\s|$)", ln)
               and "--quiet-build" not in ln and " up " not in f" {ln} "]
    assert verbose, "a failed build was never repeated with its log:\n" + log(sandbox)


def test_a_successful_build_is_not_repeated(sandbox):
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    repeats = [ln for ln in log(sandbox).splitlines()
               if re.search(r"(^|\s)build(\s|$)", ln) and " up " not in f" {ln} "]
    assert not repeats, "the build ran twice on a successful update: " + str(repeats)


# ---- and it is never guessed at ---------------------------------------------
def test_a_compose_without_the_flag_is_not_given_it(sandbox):
    """An older compose handed an unknown flag fails the whole command — that
    would make an update impossible in the name of tidier output."""
    sandbox["help"].write_text(HELP_WITHOUT)
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    bs = builds(sandbox)
    assert bs, "nothing was built:\n" + log(sandbox)
    for ln in bs:
        assert "--quiet-build" not in ln, "a flag this compose does not have: " + ln


def test_the_probe_asks_compose_itself(sandbox):
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    assert [ln for ln in log(sandbox).splitlines() if "up --help" in ln], \
        "the flag was assumed rather than probed:\n" + log(sandbox)


def test_the_probe_is_asked_once(sandbox):
    """Once per process, not once per build: it is a fork and a pipe each time."""
    rc, out, err = run(sandbox, '''
        _quiet_build_args >/dev/null
        _quiet_build_args >/dev/null
        _quiet_build_args >/dev/null
    ''')
    probes = [ln for ln in log(sandbox).splitlines() if "up --help" in ln]
    assert len(probes) == 1, f"probed {len(probes)} times"


# ---- the operator can still have it all -------------------------------------
@pytest.mark.parametrize("value", ["full", "verbose", "all"])
def test_the_full_log_can_be_asked_for(sandbox, value):
    _checkout(sandbox["tmp"] / "co")
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"), SYSIBLE_BUILD_OUTPUT=value)
    bs = builds(sandbox)
    assert bs, log(sandbox)
    for ln in bs:
        assert "--quiet-build" not in ln, f"SYSIBLE_BUILD_OUTPUT={value} was ignored: " + ln


def test_the_stamp_still_reaches_the_build(sandbox):
    """The quiet flag must not displace the revision: an unstamped image is a
    console that cannot say which build it is."""
    co = _checkout(sandbox["tmp"] / "co")
    rev = subprocess.run(["git", "-C", str(co), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    _, out, err = run(sandbox, '''
        _discover controller || true
        CFG="$SYSIBLE_CONTROLLER_DIR/docker-compose.yml"
        rev="$(_p_rev "$SYSIBLE_CONTROLLER_DIR")"
        echo "REV=$rev"
    ''', SYSIBLE_CONTROLLER_DIR=str(co))
    assert f"REV={rev}" in out, out + err
