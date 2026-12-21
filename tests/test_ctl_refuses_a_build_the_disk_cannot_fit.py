"""A build needs room, and nothing ever checked for it.

A full disk does not announce itself. It announces whatever happens to fail
first, and on this platform that was the container-DNS probe: the probe
container could not create its own directories, the check that ran it read a
failed probe as a name-resolution fault, and the operator was told to put
resolvers in /etc/docker/daemon.json. The real state was this:

    /dev/sda2        19G   18G     0 100% /
    mkdir: cannot create directory '/data/certs': No space left on device

Reported as "sysiblectl update is failing", chased through DNS first, and it
cost an evening. _build_net_ready already refuses a build this host cannot
fetch; nothing refused one it cannot store.

Run: pytest apps/controller/tests/test_ctl_refuses_a_build_the_disk_cannot_fit.py
"""
import os
import re
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")
SRC = open(CTL, encoding="utf-8").read()


def _fn(name):
    """The REAL function out of the shipped CLI, not a copy of it here.

    One-liners FIRST. The multi-line pattern ends at the next line that is just
    `}`, so against `_gb() { ...; }` it runs on and swallows whichever function
    comes after -- which still sources cleanly and quietly tests the wrong
    thing."""
    one = re.search(r"^%s\(\)\s*\{[^\n]*\}\s*$" % re.escape(name), SRC, re.M)
    if one:
        return one.group(0)
    m = re.search(r"^%s\(\)\s*\{.*?^\}" % re.escape(name), SRC, re.S | re.M)
    assert m, f"{name} is not in the CLI at all"
    return m.group(0)


_STUBS = (
    'RED=""; YELLOW=""; GREEN=""; BOLD=""; RESET=""\n'
    '_warn() { printf "%s\\n" "$*" >&2; }\n'
    '_err()  { printf "%s\\n" "$*" >&2; }\n'
    '_ok()   { printf "%s\\n" "$*"; }\n'
    '_hdr()  { printf "== %s\\n" "$*"; }\n'
    '_die()  { printf "%s\\n" "$*" >&2; exit 2; }\n'
    '_need_docker() { :; }\n'
)


def _run_disk_check(tmp_path, free_mb, root=None, env=None):
    """_build_disk_ready, against a df and a docker of our choosing.

    free_mb=None means df answers with nothing at all -- a check that cannot
    run, which must not turn into a refusal.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    # A root that EXISTS: _docker_root falls back when the path Docker names is
    # not a directory, and a fallback would silently measure somewhere else.
    if root is None:
        root = str(tmp_path / "docker-root")
    os.makedirs(root, exist_ok=True)
    (bindir / "docker").write_text(f'#!/bin/sh\nprintf "%s\\n" "{root}"\n')
    if free_mb is None:
        (bindir / "df").write_text("#!/bin/sh\nexit 1\n")
    elif isinstance(free_mb, tuple):
        # BEFORE, then AFTER: a df that answers the same however much was
        # reclaimed cannot tell "it worked" from "it did nothing".
        first, later = free_mb
        counter = tmp_path / "df.calls"
        (bindir / "df").write_text(
            "#!/bin/sh\n"
            f'c="{counter}"\n'
            'n=$(cat "$c" 2>/dev/null || echo 0); echo $((n+1)) > "$c"\n'
            f'[ "$n" = 0 ] && a={first} || a={later}\n'
            'printf "Filesystem 1M-blocks Used Available Capacity Mounted\\n"\n'
            'printf "/dev/sda2 19000 100 %s 50%% /\\n" "$a"\n')
    else:
        (bindir / "df").write_text(
            "#!/bin/sh\n"
            'printf "Filesystem 1M-blocks Used Available Capacity Mounted\\n"\n'
            f'printf "/dev/sda2 19000 100 {free_mb} 50%% /\\n"\n')
    for f in ("docker", "df"):
        (bindir / f).chmod(0o755)

    script = tmp_path / "probe.sh"
    script.write_text(
        _STUBS + _fn("_docker_root") + "\n" + _fn("_free_mb") + "\n"
        + _fn("_gb") + "\n" + _fn("_reclaimed") + "\n"
        + re.search(r'^_DISK_MIN_GB=.*$', SRC, re.M).group(0) + "\n"
        + _fn("cmd_disk") + "\n"
        + _fn("_build_disk_ready") + "\n"
        '_build_disk_ready && echo PROCEED || echo REFUSED\n')
    e = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    e.update(env or {})
    return subprocess.run(["bash", str(script)], capture_output=True, text=True,
                          env=e, timeout=60)


def test_a_disk_that_cannot_fit_the_build_refuses_it(tmp_path):
    r = _run_disk_check(tmp_path, free_mb=200)        # 0.2 GB
    assert "REFUSED" in r.stdout, f"the build would have gone ahead: {r.stdout!r}"


def test_a_disk_with_room_is_left_alone(tmp_path):
    r = _run_disk_check(tmp_path, free_mb=20000)      # ~19.5 GB
    assert "PROCEED" in r.stdout, f"it refused a build that fits: {r.stderr!r}"


def test_a_check_that_cannot_run_does_not_become_a_refusal(tmp_path):
    """The same rule the certificate check follows. Turning "df said nothing"
    into "you cannot build" would be worse than the problem it guards."""
    r = _run_disk_check(tmp_path, free_mb=None)
    assert "PROCEED" in r.stdout, f"an unmeasurable disk blocked the build: {r.stderr!r}"


def test_the_refusal_says_how_much_there_is_and_how_much_is_wanted(tmp_path):
    err = _run_disk_check(tmp_path, free_mb=200).stderr
    head = err.strip().splitlines()[0]
    assert "0.2 GB free" in head, f"the first line does not say what is free: {head!r}"
    assert "docker-root" in head, \
        f"it does not say which filesystem it measured: {head!r}"
    assert re.search(r"needs about 5 GB", err), "it never says how much is wanted"


@pytest.mark.parametrize("remedy", [
    "disk",                 # look at it
    "disk --reclaim",       # fix it
    "SYSIBLE_SKIP_DISK_CHECK=1",   # override it
])
def test_the_refusal_names_the_way_out(tmp_path, remedy):
    """A refusal with no remedy is a wall. Every other refusal in this CLI
    names the command that clears it; this one has to as well."""
    err = _run_disk_check(tmp_path, free_mb=200).stderr
    assert remedy in err, f"the refusal never mentions {remedy!r}:\n{err}"


def test_the_check_can_be_skipped_outright(tmp_path):
    r = _run_disk_check(tmp_path, free_mb=200,
                        env={"SYSIBLE_SKIP_DISK_CHECK": "1"})
    assert "PROCEED" in r.stdout, "the documented escape hatch does not work"


def test_the_bar_can_be_moved(tmp_path):
    """A host that genuinely builds in less than 5 GB must not be stuck with a
    number somebody else picked."""
    r = _run_disk_check(tmp_path, free_mb=2500,
                        env={"SYSIBLE_MIN_BUILD_SPACE_GB": "2"})
    assert "PROCEED" in r.stdout, f"the override was ignored: {r.stderr!r}"
    r = _run_disk_check(tmp_path, free_mb=2500,
                        env={"SYSIBLE_MIN_BUILD_SPACE_GB": "9"})
    assert "REFUSED" in r.stdout, "raising the bar did not refuse a disk under it"


def test_the_root_is_asked_for_not_assumed(tmp_path):
    """A host can move Docker's data root, and then every number would describe
    the wrong filesystem."""
    moved = str(tmp_path / "somewhere-else")
    err = _run_disk_check(tmp_path, free_mb=200, root=moved).stderr
    assert moved in err, \
        f"it measured somewhere other than where Docker writes:\n{err}"


# ---- the one thing this command must never do ------------------------------

def test_reclaiming_never_offers_to_delete_a_volume():
    """`docker volume prune` deletes the named volumes holding Flashback's
    version store, the Controller's database and saved architecture diagrams.
    A command whose worst outcome should be "you pull an image again" must
    never also be the one that loses the fleet's backups -- so the words are
    not in it, not behind a flag, not behind a confirmation."""
    body = _fn("cmd_disk")
    assert "volume prune" not in body, \
        "cmd_disk can delete named volumes"
    assert not re.search(r"prune[^\n]*--volumes", body), \
        "cmd_disk passes --volumes to a prune"


def test_asking_for_volumes_is_refused_and_says_what_is_in_them(tmp_path):
    script = tmp_path / "vol.sh"
    script.write_text(_STUBS + _fn("_docker_root") + "\n" + _fn("_free_mb")
                      + "\n" + _fn("_gb") + "\n" + _fn("_reclaimed") + "\n"
                      + re.search(r'^_DISK_MIN_GB=.*$', SRC, re.M).group(0) + "\n"
                      + _fn("cmd_disk") + "\n"
                      'cmd_disk --volumes && echo RAN || echo REFUSED\n')
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                       timeout=60)
    assert "REFUSED" in r.stdout, "it accepted --volumes"
    for w in ("Flashback", "diagrams"):
        assert w in r.stderr, f"the refusal does not say {w} is in there:\n{r.stderr}"


def test_the_report_removes_nothing_until_it_is_asked_to():
    """Typing the name of a command to find out what it does must not delete
    anything. The prunes sit behind --reclaim, and the default path says so."""
    body = _fn("cmd_disk")
    before_reclaim = body.split("if (( ! reclaim ))")[0]
    assert "builder prune" not in before_reclaim, \
        "it prunes before deciding whether it was asked to"
    assert "--reclaim" in body, "there is no way to ask it to reclaim"


# ---- automated, but asked for ----------------------------------------------

def test_auto_reclaim_frees_enough_and_the_build_goes_ahead(tmp_path):
    """The point of the whole thing: a tight build clears the safe caches for
    itself and nobody is woken up."""
    r = _run_disk_check(tmp_path, free_mb=(200, 20000),
                        env={"SYSIBLE_AUTO_RECLAIM": "1"})
    assert "PROCEED" in r.stdout, f"it refused after reclaiming enough: {r.stderr!r}"
    assert "Reclaimed enough" in r.stdout, \
        f"it went ahead without saying it had reclaimed anything: {r.stdout!r}"


def test_auto_reclaim_that_is_not_enough_still_refuses(tmp_path):
    """And it refuses on the NEW numbers, not the ones it started with --
    saying 0.2 GB after freeing some would send the operator after a problem
    that had already partly moved."""
    r = _run_disk_check(tmp_path, free_mb=(200, 900),
                        env={"SYSIBLE_AUTO_RECLAIM": "1"})
    assert "REFUSED" in r.stdout, "it built anyway on a disk that still cannot fit it"
    assert "Still short after reclaiming" in r.stderr, \
        f"it does not say the reclaim was tried and fell short:\n{r.stderr}"
    assert "0.9 GB free" in r.stderr, \
        f"the refusal quotes the space before reclaiming, not after:\n{r.stderr}"


def test_nothing_is_reclaimed_unless_it_was_asked_for(tmp_path):
    """Off by default. Deleting things on someone's server because a build was
    tight is not a decision a build command makes on its own."""
    r = _run_disk_check(tmp_path, free_mb=(200, 20000))
    assert "REFUSED" in r.stdout, "it reclaimed without being asked"
    assert "Reclaimed enough" not in r.stdout
