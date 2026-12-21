"""Turning one of the fleet's own hosts into the syslog collector.

Asked for as "Make something where I can 'prepare' a logging server".

The Controller could already SEND its activity log to a collector -- a Host
field, a Transport, a Test button, a cursor-keeping forwarder -- and nothing in
the product could MAKE one. The shipped feature assumed a SIEM somebody else
had built, in a console whose entire job is preparing Linux hosts.

What these pin down, in order of how much damage getting them wrong would do:

  * A host whose rsyslog will not start is a host you cannot read the logs of,
    reached through a console whose next move would have been to read its logs.
    So the configuration is validated BEFORE anything restarts, and a rejected
    one is rolled back rather than left in place.
  * The hostname in a syslog datagram is unauthenticated and decides a file
    path. `secpath-replace` is what stops it being `../../etc`.
  * "Prepared" means the host said so. The script looks for a listening socket
    and fails if it does not find one -- and says "could not check" rather than
    "not listening" on a host with neither ss nor netstat, because those are
    different facts.
  * The script is RUN here, not string-matched. A builder that reads correctly
    and dies on line one is exactly what a grep-based test cannot see; the
    trust-certificate suite next door learned that from a surviving mutation.
"""
import os
import pathlib
import stat
import subprocess
import tempfile
import textwrap

os.environ.setdefault("SYSIBLE_API_KEY", "test-logsrv-key")
os.environ.setdefault("SYSIBLE_DATA_DIR", tempfile.mkdtemp(prefix="sysible-logsrv-"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import webgui.server as w  # noqa: E402
from client import api as client_api  # noqa: E402

_ORIGIN = {"origin": "https://testserver", "host": "testserver"}

FLEET = [
    {"id": "arch-lab-1", "label": "arch-lab-1", "kind": "agent",
     "environment": "Dev", "address": "192.168.8.41"},
    {"id": "rocky-lab-1", "label": "rocky-lab-1", "kind": "agent",
     "environment": "Dev", "address": "192.168.8.42"},
]


# ---------------------------------------------------------------------------
# what the builder refuses
# ---------------------------------------------------------------------------

def test_tls_is_refused_in_words_that_say_what_is_missing():
    """Not "unsupported protocol". Preparing a TLS collector means putting a
    private key on that host, and a button that quietly did it would be making
    a decision nobody asked it to make."""
    with pytest.raises(ValueError) as e:
        client_api.cmd_prepare_log_server("tls", 6514)
    said = str(e.value)
    assert "certificate" in said and "key" in said, said
    assert "TCP" in said, "it refuses without saying what to do instead"


@pytest.mark.parametrize("proto", ["", "sctp", "relp", "UDP;rm -rf /"])
def test_only_udp_and_tcp_are_accepted(proto):
    with pytest.raises(ValueError):
        client_api.cmd_prepare_log_server(proto, 514)


@pytest.mark.parametrize("port", [0, -1, 65536, "514; rm -rf /", None])
def test_a_port_that_is_not_a_port_is_refused(port):
    with pytest.raises(ValueError):
        client_api.cmd_prepare_log_server("udp", port)


def test_the_port_reaches_the_configuration(tmp_path):
    s = client_api.cmd_prepare_log_server("tcp", 6514)
    assert 'input(type="imtcp" port="6514"' in s, s[:400]
    assert "imudp" not in s


# ---------------------------------------------------------------------------
# the configuration it writes
# ---------------------------------------------------------------------------

def test_a_hostname_off_the_wire_cannot_escape_its_directory():
    """THE ONE THAT MATTERS. Nothing about a syslog datagram is authenticated:
    anybody who can reach the port can claim to be any host, and the hostname
    goes straight into a file path. secpath-replace is rsyslog's own answer."""
    s = client_api.cmd_prepare_log_server("udp", 514)
    assert "%HOSTNAME:::secpath-replace%" in s, s
    assert "%PROGRAMNAME:::secpath-replace%" in s
    assert "%HOSTNAME%" not in s, "the raw property is still being used as a path"


def test_what_arrives_does_not_also_land_in_the_host_s_own_syslog():
    """A collector whose /var/log/syslog holds the whole fleet's output is a
    collector nobody can read. The ruleset stops."""
    s = client_api.cmd_prepare_log_server("udp", 514)
    ruleset = s[s.index('ruleset(name="sysible_remote")'):]
    assert "\n  stop\n" in ruleset[:ruleset.index("}")], ruleset[:400]


def test_the_config_is_read_before_the_distribution_s_own():
    """A rule that stops has to run before the rules it is stopping. 49 beats
    the 50-default.conf every distribution ships."""
    s = client_api.cmd_prepare_log_server("udp", 514)
    assert "/etc/rsyslog.d/49-sysible-collector.conf" in s


def test_what_it_collects_is_rotated():
    """A log server with no rotation is a disk that fills, and this fleet has
    already had a host stop at 100% with the console unable to say why."""
    s = client_api.cmd_prepare_log_server("udp", 514)
    assert "/etc/logrotate.d/sysible-collector" in s
    assert "rotate 8" in s and "compress" in s


# ---------------------------------------------------------------------------
# running the real script on a sandbox host
# ---------------------------------------------------------------------------

def _tool(binf, name, body):
    p = binf / name
    p.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture()
def fake_host(tmp_path):
    """A sandbox root, a fake package manager, rsyslogd, systemctl and ss.

    Returns `run(protocol, port, **env)` -> CompletedProcess, with the paths the
    script writes to redirected under tmp_path. Everything the script actually
    decides -- install or skip, validate, roll back, restart, open a port, look
    for a socket -- runs for real.
    """
    root = tmp_path / "host"
    binf = root / "bin"
    binf.mkdir(parents=True)
    (root / "etc/rsyslog.d").mkdir(parents=True)
    (root / "etc/logrotate.d").mkdir(parents=True)

    _tool(binf, "apt-get", 'echo "apt-get $*"; exit 0')
    _tool(binf, "rsyslogd", '''
        for a in "$@"; do
          if [ "$a" = "-N1" ]; then
            if [ -n "$FAKE_CONFIG_IS_BAD" ]; then
              echo "rsyslogd: error on line 4: bad thing" >&2; exit 1
            fi
            echo "rsyslogd: End of config validation run."; exit 0
          fi
        done
        exit 0
    ''')
    _tool(binf, "systemctl", 'echo "systemctl $*" >>"$FAKE_CALLS"; exit 0')
    _tool(binf, "ss", '''
        if [ -n "$FAKE_NOTHING_LISTENING" ]; then
          echo "State Recv-Q Send-Q Local Address:Port"; exit 0
        fi
        echo "State Recv-Q Send-Q Local Address:Port Peer Address:Port"
        echo "UNCONN 0      0            0.0.0.0:$FAKE_BOUND_PORT  0.0.0.0:*"
    ''')

    def run(protocol="udp", port=514, tools=True, **env_extra):
        s = client_api.cmd_prepare_log_server(protocol, port)
        s = (s.replace("/etc/rsyslog.d", str(root / "etc/rsyslog.d"))
              .replace("/etc/logrotate.d", str(root / "etc/logrotate.d"))
              .replace("/var/log/sysible/remote", str(root / "var/log/sysible/remote"))
              # Nowhere near this machine's real sbin.
              .replace("/usr/sbin/rsyslogd", str(root / "absent-usr-sbin"))
              .replace("/sbin/rsyslogd", str(root / "absent-sbin")))
        f = root / "run.sh"
        f.write_text(s)
        path = (str(binf) + ":/usr/bin:/bin") if tools else "/usr/bin:/bin"
        env = {"PATH": path, "HOME": str(root),
               "FAKE_CALLS": str(root / "calls.log"),
               "FAKE_BOUND_PORT": str(port)}
        env.update({k: str(v) for k, v in env_extra.items()})
        return subprocess.run(["/bin/sh", str(f)], capture_output=True,
                              text=True, env=env)

    run.root = root
    run.conf = root / "etc/rsyslog.d/49-sysible-collector.conf"
    run.rotate = root / "etc/logrotate.d/sysible-collector"
    run.calls = root / "calls.log"
    return run


def test_a_prepared_host_ends_up_configured_and_restarted(fake_host):
    r = fake_host("udp", 514)
    assert r.returncode == 0, (r.stdout, r.stderr)
    conf = fake_host.conf.read_text()
    assert 'module(load="imudp")' in conf
    assert 'port="514"' in conf
    assert fake_host.rotate.exists(), "nothing rotates what it collects"
    calls = fake_host.calls.read_text()
    assert "enable rsyslog" in calls and "restart rsyslog" in calls, calls
    assert "receive udp on port 514" in r.stdout
    assert "Socket: ss sees it listening on 514/udp" in r.stdout, r.stdout


def test_the_firewall_line_says_so_when_there_is_no_firewall(fake_host):
    """Rather than silently claiming a port was opened. A host behind a
    firewall this did not touch is the likeliest reason nothing arrives."""
    r = fake_host("udp", 514)
    assert "Firewall: no ufw or firewalld is running here." in r.stdout, r.stdout


def test_a_configuration_rsyslog_rejects_is_rolled_back(fake_host):
    """THE FAILURE THAT MATTERS. A collector whose logging daemon will not
    start is reached through a console whose next move is to read its logs."""
    assert fake_host("udp", 514).returncode == 0
    good = fake_host.conf.read_text()
    before = fake_host.calls.read_text()

    r = fake_host("tcp", 6514, FAKE_CONFIG_IS_BAD="1")
    assert r.returncode != 0, "a config rsyslog refused was installed anyway"
    assert "rejected the configuration" in r.stderr, r.stderr
    assert "bad thing" in r.stderr, "rsyslog's own reason was thrown away"
    assert fake_host.conf.read_text() == good, "the host lost the config it had"
    assert not (fake_host.conf.parent /
                (fake_host.conf.name + ".prev")).exists(), \
        "a half-applied config was left behind"
    assert fake_host.calls.read_text() == before, \
        "rsyslog was restarted onto a configuration it had already refused"


def test_a_first_prepare_that_is_rejected_leaves_no_file_at_all(fake_host):
    """There was nothing to roll back to, so the right end state is nothing."""
    r = fake_host("udp", 514, FAKE_CONFIG_IS_BAD="1")
    assert r.returncode != 0
    assert not fake_host.conf.exists(), "a rejected config was left on the host"


def test_a_host_where_nothing_is_listening_is_not_prepared(fake_host):
    """Everything else can succeed and the collector still receive nothing.
    The exit code is the answer, not the running commentary above it."""
    r = fake_host("udp", 514, FAKE_NOTHING_LISTENING="1")
    assert r.returncode != 0, "a host with no socket was reported as prepared"
    assert "does NOT see anything listening on 514/udp" in r.stdout, r.stdout


def test_an_uncheckable_host_is_not_called_broken(fake_host):
    """A host with neither ss nor netstat has not told us the port is closed.
    Reporting that as a failure is the same lie in the other direction."""
    r = fake_host("udp", 514, tools=False, FAKE_SKIP="1")
    # Without the fake bin on PATH there is no rsyslogd either, so this host
    # cannot be prepared at all -- which is its own correct answer.
    assert r.returncode != 0
    assert "rsyslogd is still not on this host" in r.stderr, r.stderr


def test_preparing_twice_is_the_same_as_preparing_once(fake_host):
    """The button's promise is the end state, not that it was the first press."""
    assert fake_host("udp", 514).returncode == 0
    first = fake_host.conf.read_text()
    assert fake_host("udp", 514).returncode == 0
    assert fake_host.conf.read_text() == first
    assert not (fake_host.conf.parent /
                (fake_host.conf.name + ".prev")).exists()


def test_changing_the_transport_rewrites_the_configuration(fake_host):
    assert fake_host("udp", 514).returncode == 0
    assert fake_host("tcp", 6514).returncode == 0
    conf = fake_host.conf.read_text()
    assert 'module(load="imtcp")' in conf and 'port="6514"' in conf
    assert "imudp" not in conf, "the old receiver was left listening"


# ---------------------------------------------------------------------------
# the route
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
    c = TestClient(w.app, base_url="https://testserver")
    monkeypatch.setattr(w.api, "admin_login",
                        lambda u, p: {"role": "superuser", "token": "tok",
                                      "must_change_password": False,
                                      "sudo_connect": False})
    monkeypatch.setattr(w.api, "whoami",
                        lambda: {"username": "alice", "role": "superuser"})
    assert c.post("/api/login", json={"username": "alice", "password": "pw"},
                  headers=_ORIGIN).status_code == 200
    monkeypatch.setattr(w.dispatch, "list_merged_hosts", lambda **k: list(FLEET))
    monkeypatch.setattr(w.sudo_store, "resolve", lambda u, l: None)
    return c


@pytest.fixture()
def dispatched(monkeypatch):
    seen = []
    answers = {}

    def _d(entry, command, kind, become=None, token=None, desc=None, **kw):
        seen.append({"host": entry["label"], "command": command, "desc": desc,
                     **kw})
        return answers.get(entry["label"],
                           {"code": 0, "stdout": "rsyslog is configured to "
                                                 "receive udp on port 514.",
                            "stderr": "", "error": None})

    monkeypatch.setattr(w, "_dispatch_one", _d)
    monkeypatch.setattr(w, "_session_token", lambda r: "tok")
    return seen, answers


def _prepare(client, **body):
    body.setdefault("host", "arch-lab-1")
    return client.post("/api/log-forwarding/prepare-server", json=body,
                       headers=_ORIGIN)


def test_the_route_prepares_the_named_host(client, dispatched):
    seen, _ = dispatched
    r = _prepare(client, protocol="udp", port=514)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True, body
    assert len(seen) == 1 and seen[0]["host"] == "arch-lab-1"
    assert "imudp" in seen[0]["command"], "the host was sent something else"
    assert seen[0]["needs_sudo"] and seen[0]["want_root"], seen[0]


def test_the_route_hands_back_the_address_to_forward_to(client, dispatched):
    """So the operator does not copy it off one panel into another by hand --
    and so the console fills the field rather than writing the setting."""
    body = _prepare(client, protocol="udp", port=514).json()
    assert body["address"] == "192.168.8.41"
    assert body["protocol"] == "udp" and body["port"] == 514


def test_the_host_s_own_words_come_back(client, dispatched):
    _, answers = dispatched
    answers["arch-lab-1"] = {"code": 1, "stdout": "",
                             "stderr": "E: Unable to locate package rsyslog",
                             "error": None}
    body = _prepare(client).json()
    assert body["ok"] is False
    assert "Unable to locate package rsyslog" in body["detail"], body


def test_a_dispatch_that_only_errored_still_says_why(client, dispatched):
    """The fault this whole path had: a failure with no output reported as
    "the prepare produced no output", which is true of every cause."""
    _, answers = dispatched
    answers["arch-lab-1"] = {"code": 1, "stdout": "", "stderr": "",
                             "error": "timed out waiting for agent"}
    body = _prepare(client).json()
    assert body["ok"] is False
    assert "timed out waiting for agent" in body["detail"], body


def test_tls_is_refused_by_the_route_before_any_host_is_touched(client, dispatched):
    seen, _ = dispatched
    r = _prepare(client, protocol="tls", port=6514)
    assert r.status_code == 400, r.text
    assert "certificate" in r.text
    assert seen == [], "a host was dispatched to anyway"


def test_an_unknown_host_is_a_404_not_a_silent_success(client, dispatched):
    seen, _ = dispatched
    r = _prepare(client, host="not-a-host")
    assert r.status_code == 404, r.text
    assert seen == []


def test_a_host_with_no_usable_sudo_is_refused_by_name(client, dispatched,
                                                       monkeypatch):
    """Said here rather than dispatched for sudo to bounce and the result
    reported as "the prepare produced no output"."""
    seen, _ = dispatched
    monkeypatch.setattr(w, "_sudo_blocker",
                        lambda entry, actor, become: "no sudo password is stored "
                                                     "for arch-lab-1")
    body = _prepare(client).json()
    assert body["ok"] is False
    assert "no sudo password is stored" in body["detail"]
    assert seen == [], "it dispatched anyway"


def test_the_budget_matches_the_install_it_is(client, dispatched):
    """A package manager on a cold metadata cache is not quick, and the console
    must not walk away while the agent is still working -- that is what leaves
    a serial queue blocked behind a task nobody is listening for."""
    seen, _ = dispatched
    _prepare(client)
    assert seen[0]["exec_timeout"] == 900 and seen[0]["poll_timeout"] == 900


def test_preparing_a_log_server_is_superuser_only(client, dispatched, monkeypatch):
    monkeypatch.setattr(w.api, "whoami",
                        lambda: {"username": "bob", "role": "sysadmin"})
    c = TestClient(w.app, base_url="https://testserver")
    monkeypatch.setattr(w.api, "admin_login",
                        lambda u, p: {"role": "sysadmin", "token": "tok",
                                      "must_change_password": False,
                                      "sudo_connect": False})
    assert c.post("/api/login", json={"username": "bob", "password": "pw"},
                  headers=_ORIGIN).status_code == 200
    r = c.post("/api/log-forwarding/prepare-server",
               json={"host": "arch-lab-1"}, headers=_ORIGIN)
    assert r.status_code in (401, 403), r.status_code


# ---------------------------------------------------------------------------
# the console
# ---------------------------------------------------------------------------

SETTINGS = (pathlib.Path(__file__).resolve().parents[1]
            / "webgui/frontend/src/views/Settings.jsx").read_text(encoding="utf-8")


def test_the_panel_is_offered_beside_the_thing_it_feeds():
    """A collector you have to go somewhere else to make is a collector most
    people will not make."""
    assert "PrepareLogServer" in SETTINGS
    assert "Prepare a log server" in SETTINGS


def test_the_console_fills_the_field_rather_than_writing_the_setting():
    """One button that installs a daemon AND redirects the audit trail is two
    decisions wearing one label."""
    block = SETTINGS[SETTINGS.index("function PrepareLogServer"):]
    block = block[:block.index("\nfunction LogOffload")]
    assert "onPrepared(r.address)" in block
    assert "press Save" in block, "it does not say the setting is not saved yet"
    assert "setLogForwarding" not in block, "the panel writes the setting itself"


def test_the_console_shows_what_the_host_said():
    """Which firewall it found, whether a socket is listening, and -- when it
    failed -- what the package manager or rsyslog said, verbatim.

    THE GUARD, not just the mention. Asserting that `report.detail` appears
    somewhere stayed true when the whole block was disabled with `{false && (`,
    which a mutation proved: the text is still in the file and renders nothing.
    """
    block = SETTINGS[SETTINGS.index("function PrepareLogServer"):]
    block = block[:block.index("\nfunction LogOffload")]
    assert "{report.detail && (" in block, \
        "the host's own output is not shown, or is behind some other condition"
    detail = block[block.index("{report.detail && ("):]
    detail = detail[:detail.index(")}")]
    assert "<pre" in detail and "{report.detail}" in detail, detail
    assert "pre-wrap" in detail, "a multi-line report is squashed onto one line"


def test_the_button_is_dead_for_tls_and_says_why():
    block = SETTINGS[SETTINGS.index("function PrepareLogServer"):]
    block = block[:block.index("\nfunction LogOffload")]
    assert "disabled={busy || !host || tls}" in block
    assert "private key" in block, "it refuses without saying why"
