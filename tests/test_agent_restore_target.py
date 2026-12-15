"""A restore may only overwrite config this host actually tracks.

THE AGENT RUNS AS ROOT. Before this guard, _fb_apply_restore wrote whatever
absolute path the restore payload named — the only check was a leading "/". That
turns control of the controller, or a poisoned row in the version store, or a
bug in either, into root on EVERY managed host in one poll interval: drop a file
in /etc/cron.d, append to /root/.ssh/authorized_keys, write a systemd unit.

The agent is the last component in that chain that can say no, and it must not
have to trust the thing telling it what to write. A restore is only ever a
rollback of something this host captured, so the rule is the capture rule.
"""
import importlib.util
import os
import shutil
import tempfile

import pytest

AGENT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "host_agent", "agent.py")


def _load(paths=None, exclude=None):
    if paths is not None:
        os.environ["SYSIBLE_FLASHBACK_PATHS"] = paths
    if exclude is not None:
        os.environ["SYSIBLE_FLASHBACK_EXCLUDE"] = exclude
    d = tempfile.mkdtemp()
    copy = os.path.join(d, "agent.py")
    shutil.copy(AGENT, copy)
    spec = importlib.util.spec_from_file_location("sysagent_restore", copy)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture()
def ag(monkeypatch):
    monkeypatch.setenv("SYSIBLE_FLASHBACK_PATHS", "/etc:/boot/grub/grub.cfg:/var/spool/cron")
    monkeypatch.setenv("SYSIBLE_FLASHBACK_EXCLUDE",
                       "/etc/shadow:/etc/ssh/ssh_host_*_key:/etc/ssl/private/*")
    return _load()


# --- what a restore is FOR ---------------------------------------------------
@pytest.mark.parametrize("path", [
    "/etc/hosts",
    "/etc/nginx/nginx.conf",
    "/etc/systemd/system/thing.service",
    "/boot/grub/grub.cfg",                 # a tracked root that is a FILE
    "/var/spool/cron/crontabs/root",
])
def test_a_tracked_config_path_is_allowed(ag, path):
    ok, why = ag._fb_restorable(path)
    assert ok, f"{path} was refused: {why}"


# --- the kill chain this closes ----------------------------------------------
@pytest.mark.parametrize("path,label", [
    ("/root/.ssh/authorized_keys", "an SSH key for root"),
    ("/etc/../root/.ssh/authorized_keys", "the same, via traversal"),
    ("/usr/lib/systemd/system/evil.service", "a systemd unit"),
    ("/usr/local/bin/sysible-agent", "the agent's own binary"),
    ("/home/deploy/.bashrc", "someone's shell profile"),
    ("/tmp/x", "anywhere at all"),
    ("//etc/hosts", "a non-normal form of a tracked path"),
    ("/etc/./hosts", "the same again"),
])
def test_writing_outside_the_tracked_config_is_refused(ag, path, label):
    ok, why = ag._fb_restorable(path)
    assert not ok, f"{label} ({path}) was allowed"
    assert why


def test_a_relative_path_is_refused(ag):
    for p in ("etc/hosts", "", "../etc/hosts", "C:/windows"):
        assert not ag._fb_restorable(p)[0], p


def test_the_never_captured_files_are_never_restorable_either(ag):
    """These are excluded from capture BECAUSE they are credentials. A write path
    into them would be a way to set them."""
    for p in ("/etc/shadow", "/etc/ssh/ssh_host_ed25519_key", "/etc/ssl/private/site.key"):
        ok, why = ag._fb_restorable(p)
        assert not ok, p
        assert "exclude" in why


def test_a_host_that_tracks_nothing_restores_nothing(monkeypatch):
    monkeypatch.setenv("SYSIBLE_FLASHBACK_PATHS", "")
    m = _load()
    assert not m._fb_restorable("/etc/hosts")[0]


# --- symlinked parents -------------------------------------------------------
def test_a_symlinked_directory_cannot_walk_the_write_out_of_the_root(tmp_path, monkeypatch):
    """The classic escape: a tracked directory contains a symlink to somewhere
    else, and the write lands there instead. The FILE may be a symlink (that is
    what /etc/resolv.conf is, and os.replace swaps the link itself); its PARENT
    may not."""
    root = tmp_path / "etc"
    (root / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside)

    monkeypatch.setenv("SYSIBLE_FLASHBACK_PATHS", str(root))
    monkeypatch.setenv("SYSIBLE_FLASHBACK_EXCLUDE", "")
    m = _load()
    assert m._fb_restorable(str(root / "real" / "conf"))[0]
    ok, why = m._fb_restorable(str(root / "escape" / "authorized_keys"))
    assert not ok, "a symlinked directory inside the root walked the write out of it"
    assert "resolves outside" in why


def test_the_file_itself_may_still_be_a_symlink(tmp_path, monkeypatch):
    """/etc/resolv.conf is a symlink on most systems and must stay restorable."""
    root = tmp_path / "etc"
    root.mkdir()
    target = tmp_path / "run-resolv.conf"
    target.write_text("nameserver 1.1.1.1\n")
    (root / "resolv.conf").symlink_to(target)
    monkeypatch.setenv("SYSIBLE_FLASHBACK_PATHS", str(root))
    monkeypatch.setenv("SYSIBLE_FLASHBACK_EXCLUDE", "")
    m = _load()
    assert m._fb_restorable(str(root / "resolv.conf"))[0]


# --- the refusal has to be visible -------------------------------------------
def test_a_refused_restore_is_acked_as_failed_not_left_pending(ag, monkeypatch):
    """Silence would leave it pending forever and tell nobody the host said no."""
    acks = []
    monkeypatch.setattr(ag, "_fb_ack",
                        lambda state, rid, ok, path="": acks.append((rid, ok, path)))

    class _R:
        status_code = 200
        headers = {"X-Flashback-Path": "/root/.ssh/authorized_keys",
                   "X-Flashback-Sha256": ""}
        content = b"ssh-rsa AAAA attacker\n"
    monkeypatch.setattr(ag, "_request", lambda *a, **kw: _R())
    def _refuse(*a, **kw):
        raise AssertionError("the agent opened a file it should have refused")
    # BOTH names. The write is an os.open now -- 0600 at creation, see the mode
    # tests below -- so a stub on the builtin alone would guard nothing and this
    # test would keep passing whatever the agent wrote.
    monkeypatch.setattr(ag, "open", _refuse, raising=False)
    monkeypatch.setattr(ag.os, "open", _refuse)

    ag._fb_apply_restore({"host_id": "h1", "agent_secret": "s"}, {"id": 7})
    assert acks == [(7, False, "/root/.ssh/authorized_keys")]


# --- the mode a recreated file lands with ------------------------------------
# A restore used to take its mode from the file ON DISK, so a file that was not
# there got whatever the umask gave: root's default umask makes 0644. The default
# exclude list covers the classic secrets (/etc/shadow, ssh host keys,
# /etc/ssl/private, /etc/pki/**/private), but not the ones nobody listed --
# /etc/NetworkManager/system-connections/* (WiFi PSKs, 0600),
# /etc/wireguard/*.conf (private keys, 0600), /etc/ppp/chap-secrets,
# /var/spool/cron/<user>. An exclude list is a denylist of remembered secrets;
# the mode is what protects the rest.
def _root(tmp_path, monkeypatch):
    root = tmp_path / "etc"
    root.mkdir()
    monkeypatch.setenv("SYSIBLE_FLASHBACK_PATHS", str(root))
    monkeypatch.setenv("SYSIBLE_FLASHBACK_EXCLUDE", "")
    return root, _load()


def _drive(m, monkeypatch, path, content=b"PrivateKey = secret\n", mode_header=None):
    """Put one restore through _fb_apply_restore; returns the acks it sent."""
    import hashlib
    acks = []
    monkeypatch.setattr(m, "_fb_ack",
                        lambda state, rid, ok, p="": acks.append((rid, ok, p)))
    headers = {"X-Flashback-Path": path,
               "X-Flashback-Sha256": hashlib.sha256(content).hexdigest()}
    if mode_header is not None:
        headers["X-Flashback-Mode"] = mode_header

    class _R:
        status_code = 200
    _R.headers = headers
    _R.content = content
    monkeypatch.setattr(m, "_request", lambda *a, **kw: _R())
    m._fb_apply_restore({"host_id": "h1", "agent_secret": "s"}, {"id": 3})
    return acks


def test_a_snapshot_records_each_files_mode(tmp_path, monkeypatch):
    """Nothing downstream can restore a mode the capture never sent."""
    root, m = _root(tmp_path, monkeypatch)
    (root / "wg0.conf").write_text("PrivateKey = secret\n")
    os.chmod(root / "wg0.conf", 0o600)
    (root / "hosts").write_text("127.0.0.1\n")
    os.chmod(root / "hosts", 0o644)
    files, _skipped, _trunc = m._fb_collect()
    got = {os.path.basename(f["path"]): f.get("mode") for f in files}
    assert got == {"wg0.conf": 0o600, "hosts": 0o644}, got


def test_a_recreated_file_gets_the_mode_the_snapshot_recorded(tmp_path, monkeypatch):
    """The file is GONE, which is the headline use of a config time machine. With
    no mode on disk to keep, it comes from the snapshot."""
    root, m = _root(tmp_path, monkeypatch)
    target = root / "wg0.conf"
    assert not target.exists()
    acks = _drive(m, monkeypatch, str(target), mode_header="0600")
    assert acks == [(3, True, str(target))], acks
    assert target.read_bytes() == b"PrivateKey = secret\n"
    assert oct(target.stat().st_mode & 0o7777) == oct(0o600)


def test_a_recreated_file_with_no_recorded_mode_is_private(tmp_path, monkeypatch, capfd):
    """A snapshot taken before the mode was carried. The umask used to decide and
    root's umask makes 0644, so a recreated WiFi PSK or wireguard key was
    readable by every local user. 0600 is the only safe guess -- a file that
    should be readable is one chmod away and the agent says so out loud, while a
    secret handed to every user on the host cannot be taken back."""
    root, m = _root(tmp_path, monkeypatch)
    target = root / "wg0.conf"
    _drive(m, monkeypatch, str(target), mode_header=None)
    assert oct(target.stat().st_mode & 0o7777) == oct(0o600)
    out = capfd.readouterr().out
    assert "recorded no mode" in out, out
    assert "0600" in out, out


def test_a_file_that_is_still_there_keeps_the_mode_it_has(tmp_path, monkeypatch):
    """Unchanged behaviour, deliberately: rolling the CONTENT back does not undo
    a chmod somebody made on purpose."""
    root, m = _root(tmp_path, monkeypatch)
    target = root / "wg0.conf"
    target.write_text("old\n")
    os.chmod(target, 0o640)
    _drive(m, monkeypatch, str(target), mode_header="0600")
    assert target.read_bytes() == b"PrivateKey = secret\n"
    assert oct(target.stat().st_mode & 0o7777) == oct(0o640)


def test_the_bytes_are_never_world_readable_while_being_written(tmp_path, monkeypatch):
    """The temp file is created 0600 and chmod'ed afterwards. Created with the
    umask instead, a secret would sit readable for as long as the write takes --
    and the window is not theoretical on a slow disk with a large file."""
    root, m = _root(tmp_path, monkeypatch)
    target = root / "hosts"
    seen = {}
    real_fsync = m.os.fsync

    def spy(fd):
        seen["mode"] = m.os.fstat(fd).st_mode & 0o7777
        return real_fsync(fd)

    monkeypatch.setattr(m.os, "fsync", spy)
    _drive(m, monkeypatch, str(target), mode_header="0644")
    assert seen.get("mode") == 0o600, oct(seen.get("mode") or 0)
    # ...and the file it becomes still ends up with the mode that was recorded.
    assert oct(target.stat().st_mode & 0o7777) == oct(0o644)


def test_a_mode_header_that_is_not_octal_falls_back_rather_than_crashing(tmp_path, monkeypatch):
    """A relay that sends something unparseable must not take the agent down, and
    must not be read as a mode either."""
    root, m = _root(tmp_path, monkeypatch)
    target = root / "wg0.conf"
    acks = _drive(m, monkeypatch, str(target), mode_header="not-a-mode")
    assert acks == [(3, True, str(target))], acks
    assert oct(target.stat().st_mode & 0o7777) == oct(0o600)
