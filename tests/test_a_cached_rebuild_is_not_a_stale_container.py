"""A rebuild that changed nothing must not be reported as eight stale containers.

Reported from a live host, twice in a row, after `sysiblectl update all`:

    ERROR: Sysible SLOP gateway: the build did NOT become what is running:
           sysible-baseline: running image b4e7fd18..., but sysible-baseline is
             now 9a6c98bc...
             -- a new image was built and this container was never moved onto it
           ... and the same for all eight built services

Every service had built entirely from cache, the checkout had not moved
("Already at 34fec3a — no new commits to pull"), and the containers were serving
that very commit. The check was wrong, and the second run proves why: it exported
sysible-baseline as 9a6c98bc... and then, minutes later with nothing changed at
all, as 2db421ca... BuildKit re-exports the image on every build -- the log shows
`exporting attestation manifest` and `exporting manifest list` even when all 123
steps are CACHED -- so the manifest digest is new every time and an id comparison
says "stale" after every single build.

Worse, it was the FIRST arm of an if/elif, so it shadowed the commit comparison
that would have said the containers were current.

The commit stamp is the test that answers the question. And when a container IS
behind, `update` now recreates it instead of printing a flag for the operator to
re-run the whole update with.

Run: pytest tests/test_a_cached_rebuild_is_not_a_stale_container.py
"""
import os
import re
import subprocess
import textwrap

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CTL = os.path.join(os.path.dirname(HERE), "deploy", "sysiblectl")

# Models container and tag state from two pipe-separated tables, so a test can
# put a host into the exact shape that was reported rather than approximating it.
#   FAKE_CONTAINERS: id|name|tag|image_id|rev
#   FAKE_TAGS:       tag|current_id|repodigest_count
FAKE_DOCKER = r"""#!/bin/sh
printf '%s | SYSIBLE_SLOP_REV=%s\n' "$*" "${SYSIBLE_SLOP_REV-<unset>}" >> "$FAKE_LOG"
_field() { awk -F'|' -v k="$2" -v n="$3" '$1==k{print $n; exit}' "$1" 2>/dev/null; }
case "$1" in
  compose)
    case " $* " in
      *" ps -q "*) awk -F'|' '{print $1}' "$FAKE_CONTAINERS" 2>/dev/null ;;
      *" ps "*)    echo "NAME STATUS" ;;
    esac
    exit 0 ;;
  inspect)
    _id=$2; _fmt=$4
    case "$_fmt" in
      *Config.Env*)   _r=$(_field "$FAKE_CONTAINERS" "$_id" 5)
                      [ -n "$_r" ] && echo "SYSIBLE_REV=$_r" ;;
      *Config.Image*) _field "$FAKE_CONTAINERS" "$_id" 3 ;;
      *.Name*)        _n=$(_field "$FAKE_CONTAINERS" "$_id" 2); [ -n "$_n" ] && echo "/$_n" ;;
      *.Image*)       _field "$FAKE_CONTAINERS" "$_id" 4 ;;
    esac
    exit 0 ;;
  image)
    _tag=$3; _fmt=$5
    case "$_fmt" in
      *RepoDigests*) _v=$(_field "$FAKE_TAGS" "$_tag" 3); echo "${_v:-0}" ;;
      *.Id*)         _field "$FAKE_TAGS" "$_tag" 2 ;;
    esac
    exit 0 ;;
esac
exit 0
"""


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
    return {"bin": str(bindir), "lib": str(libp), "log": str(tmp_path / "docker.log"),
            "containers": tmp_path / "containers", "tags": tmp_path / "tags",
            "tmp": tmp_path}


def state(sandbox, containers, tags):
    sandbox["containers"].write_text("".join(c + "\n" for c in containers))
    sandbox["tags"].write_text("".join(t + "\n" for t in tags))


def run(sandbox, snippet, **env):
    script = f'. "{sandbox["lib"]}"\n' + textwrap.dedent(snippet)
    e = {"PATH": sandbox["bin"] + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
         "FAKE_LOG": sandbox["log"], "HOME": os.environ.get("HOME", "/root"),
         "FAKE_CONTAINERS": str(sandbox["containers"]),
         "FAKE_TAGS": str(sandbox["tags"]),
         "CFG": str(sandbox["tmp"] / "docker-compose.yml"),
         "NO_COLOR": "1"}
    e.update({k: str(v) for k, v in env.items()})
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env=e, timeout=180)
    return r.returncode, r.stdout, r.stderr


def log(sandbox):
    try:
        return open(sandbox["log"], encoding="utf-8").read()
    except FileNotFoundError:
        return ""


def _checkout(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "docker-compose.yml").write_text("services:\n  x:\n    image: busybox\n")
    (root / ".env").write_text("SYSIBLE_SSO_SHARED_SECRET=" + "s" * 32 + "\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=root, check=True, env=env)
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root,
                          capture_output=True, text=True, check=True, env=env)
    return head.stdout.strip()


# ---- the false alarm itself --------------------------------------------------
def test_a_cached_rebuild_of_the_same_commit_is_not_a_failure(sandbox):
    """The reported host, reduced: the tag has moved to a freshly exported image,
    the container has not, and the container is serving the commit just built."""
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:OLDEXPORT|34fec3a"],
          ["sysible-slep:latest|sha256:NEWEXPORT|0"])
    rc, out, err = run(sandbox, 'rc=0; _verify_build_landed slep 34fec3a || rc=$?; echo "rc=$rc"')
    assert "rc=0" in out, out + err
    assert "did NOT become what is running" not in out + err, out + err
    assert "never moved onto it" not in out + err


def test_all_eight_of_them(sandbox):
    """Reported as eight services at once; one passing is not evidence."""
    names = ["baseline", "connect", "controller", "flashback", "slep", "idp",
             "updater", "visualizer"]
    state(sandbox,
          [f"c{i}|sysible-{n}|sysible-{n}:latest|sha256:WAS{i}|34fec3a"
           for i, n in enumerate(names)],
          [f"sysible-{n}:latest|sha256:NOW{i}|0" for i, n in enumerate(names)])
    rc, out, err = run(sandbox, 'rc=0; _verify_build_landed slop 34fec3a || rc=$?; echo "rc=$rc"')
    assert "rc=0" in out, out + err
    assert "did NOT become" not in out + err, out + err


# ---- and the failure it was standing in front of ----------------------------
def test_a_container_serving_older_code_still_fails(sandbox):
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:OLD|0bada55"],
          ["sysible-slep:latest|sha256:NEW|0"])
    rc, out, err = run(sandbox, 'rc=0; _verify_build_landed slep 34fec3a || rc=$?; echo "rc=$rc"')
    both = out + err
    assert "rc=1" in out, both
    assert "did NOT become what is running" in both, both
    assert "0bada55" in both and "34fec3a" in both, \
        "the message must name the commit it found AND the one it wanted: " + both


def test_the_image_id_is_shown_as_a_detail_not_as_the_verdict(sandbox):
    """It distinguishes "compose never moved the container" from "the image was
    built from older source", which is worth knowing once the commit is wrong."""
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:OLD|0bada55"],
          ["sysible-slep:latest|sha256:NEW|0"])
    rc, out, err = run(sandbox, '_verify_build_landed slep 34fec3a')
    both = out + err
    assert "now points at" in both, both
    assert "NEW" in both and "OLD" in both, both


def test_no_force_recreate_in_the_advice(sandbox):
    """`update` recreates a container that is behind by itself now, so reaching
    the failure means recreating did not help. Sending the operator round that
    same loop is the advice that wastes the trip."""
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:OLD|0bada55"],
          ["sysible-slep:latest|sha256:NEW|0"])
    rc, out, err = run(sandbox, '_verify_build_landed slep 34fec3a')
    assert "--force-recreate" not in out + err, out + err
    assert "rebuild slep" in out + err, out + err


# ---- the containers that are not ours ---------------------------------------
def test_a_pulled_image_without_a_stamp_is_not_judged(sandbox):
    """caddy. It has no SYSIBLE_REV and never will, and it is not ours to fail."""
    state(sandbox,
          ["c1|sysible-slop-gateway|caddy:2-alpine|sha256:CADDY|"],
          ["caddy:2-alpine|sha256:CADDYNEW|1"])
    rc, out, err = run(sandbox, 'rc=0; _verify_build_landed slop 34fec3a || rc=$?; echo "rc=$rc"')
    assert "rc=0" in out, out + err
    assert "gateway" not in (out + err).replace("SLOP gateway", ""), out + err


def test_an_unstamped_local_build_is_still_called_out(sandbox):
    """No stamp AND no RepoDigest means one of ours that lost its stamp — said
    out loud, because "nothing was checked" must not read like "all checked"."""
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:X|"],
          ["sysible-slep:latest|sha256:X|0"])
    rc, out, err = run(sandbox, 'rc=0; _verify_build_landed slep 34fec3a || rc=$?; echo "rc=$rc"')
    both = out + err
    assert "rc=0" in out, both
    assert "no SYSIBLE_REV" in both, both


# ---- update must fix it, not report it --------------------------------------
def test_a_container_left_behind_is_recreated(sandbox):
    rev = _checkout(sandbox["tmp"] / "co")
    state(sandbox,
          [f"c1|sysible-controller|sysible-controller:latest|sha256:OLD|0bada55"],
          ["sysible-controller:latest|sha256:NEW|0"])
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    lines = [l for l in log(sandbox).splitlines() if "up -d" in l]
    forced = [l for l in lines if "--force-recreate" in l]
    assert forced, "a container on older code was not recreated:\n" + "\n".join(lines)


def test_the_recreate_does_not_build_again(sandbox):
    """Rebuilding re-exports every image under a fresh digest, which is what put
    the host in this state. The images were built one command ago."""
    rev = _checkout(sandbox["tmp"] / "co")
    state(sandbox,
          ["c1|sysible-controller|sysible-controller:latest|sha256:OLD|0bada55"],
          ["sysible-controller:latest|sha256:NEW|0"])
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    forced = [l for l in log(sandbox).splitlines()
              if "up -d" in l and "--force-recreate" in l]
    assert forced, "nothing was recreated at all"
    for l in forced:
        assert "--build" not in l, "the recovery rebuilt instead of recreating: " + l


def test_the_recreate_carries_the_revision(sandbox):
    rev = _checkout(sandbox["tmp"] / "co")
    state(sandbox,
          ["c1|sysible-controller|sysible-controller:latest|sha256:OLD|0bada55"],
          ["sysible-controller:latest|sha256:NEW|0"])
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    forced = [l for l in log(sandbox).splitlines()
              if "up -d" in l and "--force-recreate" in l]
    assert forced
    for l in forced:
        assert f"SYSIBLE_SLOP_REV={rev}" in l, l


def test_a_current_stack_is_left_alone(sandbox):
    """The no-op update. This is the half the id comparison got wrong: every
    container restarted on every update is downtime bought with nothing."""
    rev = _checkout(sandbox["tmp"] / "co")
    state(sandbox,
          [f"c1|sysible-controller|sysible-controller:latest|sha256:OLD|{rev}"],
          ["sysible-controller:latest|sha256:NEW|0"])
    run(sandbox, 'p_update controller || true',
        SYSIBLE_CONTROLLER_DIR=str(sandbox["tmp"] / "co"))
    forced = [l for l in log(sandbox).splitlines() if "--force-recreate" in l]
    assert not forced, "a stack already serving this commit was recreated: " + str(forced)


def test_an_unstamped_stack_is_left_alone(sandbox):
    """A tarball install has no commit to compare, so there is nothing to be
    behind. Restarting it on every update would be a guess with a cost."""
    d = sandbox["tmp"] / "notgit"
    d.mkdir()
    (d / "docker-compose.yml").write_text("services:\n  x:\n    image: busybox\n")
    (d / ".env").write_text("SYSIBLE_SSO_SHARED_SECRET=" + "s" * 32 + "\n")
    # The container IS stamped -- its image was built somewhere that had a
    # checkout -- while THIS host has none. That is the case the guard is for,
    # and with an unstamped container instead the test passes either way: the
    # unstamped-container skip covers for the missing guard and the mutation
    # survives. (It did.)
    state(sandbox,
          ["c1|sysible-controller|sysible-controller:latest|sha256:OLD|34fec3a"],
          ["sysible-controller:latest|sha256:NEW|0"])
    run(sandbox, 'p_update controller || true', SYSIBLE_CONTROLLER_DIR=str(d))
    forced = [l for l in log(sandbox).splitlines() if "--force-recreate" in l]
    assert not forced, (
        "with no commit to compare, nothing can be known to be behind -- "
        "recreating is a guess with a cost: " + str(forced))


def test_the_helper_names_only_the_containers_that_are_behind(sandbox):
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:A|34fec3a",
           "c2|sysible-connect|sysible-connect:latest|sha256:B|0bada55",
           "c3|sysible-slop-gateway|caddy:2-alpine|sha256:C|"],
          ["sysible-slep:latest|sha256:A2|0",
           "sysible-connect:latest|sha256:B2|0",
           "caddy:2-alpine|sha256:C2|1"])
    rc, out, err = run(sandbox, 'rc=0; _containers_behind_rev 34fec3a || rc=$?; echo "rc=$rc"')
    assert "sysible-connect" in out, out + err
    assert "sysible-slep" not in out, "a current container was named: " + out
    assert "gateway" not in out, "an unstamped container was named: " + out


def test_nothing_behind_is_an_empty_answer(sandbox):
    state(sandbox,
          ["c1|sysible-slep|sysible-slep:latest|sha256:A|34fec3a"],
          ["sysible-slep:latest|sha256:A2|0"])
    rc, out, err = run(sandbox, 'rc=0; _containers_behind_rev 34fec3a || rc=$?; echo "rc=$rc"')
    assert "rc=1" in out, out + err
    assert out.replace("rc=1", "").strip() == "", out
