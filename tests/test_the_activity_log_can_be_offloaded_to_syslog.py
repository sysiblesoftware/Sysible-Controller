"""The activity log, forwarded to a syslog server.

Asked for as: "I should also be able to offload those logs to a syslog server
or something".

What these pin down, in order of how much damage getting them wrong would do:

  * NOTHING runs inline with an operator's action. The activity log is a
    tamper-evident hash chain and writing the row is the thing that must not
    fail, so a collector that is down delays the offload and never the work.
  * A row is never skipped. The cursor advances only over rows that were
    actually sent, so a failure half way through a batch is resumed, not
    restarted and not stepped over.
  * The wire format is the format. A collector parses bytes, so the bytes are
    asserted against RFC 5424 and RFC 3164 rather than against a round-trip
    through this module's own parser, which would agree with any mistake.
  * It does not claim a delivery it cannot observe. A UDP send cannot fail.
"""
import socket
import threading
import time

import pytest

import backend.db as db
from backend import log_forward
from conftest import key_headers


# ---------------------------------------------------------------------------
# A collector, for the tests that need bytes to arrive somewhere
# ---------------------------------------------------------------------------
class _Collector:
    """A one-shot TCP or UDP syslog listener on a loopback port."""

    def __init__(self, proto="tcp"):
        self.proto = proto
        self.received = []
        self._stop = threading.Event()
        if proto == "tcp":
            self.sock = socket.socket()
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", 0))
            self.sock.listen(4)
        else:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.3)
        while not self._stop.is_set():
            try:
                if self.proto == "tcp":
                    conn, _ = self.sock.accept()
                    with conn:
                        conn.settimeout(1.0)
                        buf = b""
                        while True:
                            try:
                                chunk = conn.recv(65536)
                            except socket.timeout:
                                break
                            if not chunk:
                                break
                            buf += chunk
                        if buf:
                            self.received.append(buf)
                else:
                    data, _ = self.sock.recvfrom(65536)
                    self.received.append(data)
            except socket.timeout:
                continue
            except OSError:
                break

    def wait(self, n=1, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end and len(self.received) < n:
            time.sleep(0.05)
        return self.received

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture()
def tcp_collector():
    c = _Collector("tcp")
    yield c
    c.close()


@pytest.fixture()
def udp_collector():
    c = _Collector("udp")
    yield c
    c.close()


ROW = {"id": 4242, "timestamp": 1700000000.5, "username": "alice", "host": "web-01",
       "description": "Restarted nginx", "command": "systemctl restart nginx",
       "source": "user", "entry_hash": "abc123"}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def test_an_unset_offload_is_off():
    state = db.get_log_forwarding()
    assert log_forward.normalize(state["config"])["enabled"] is False
    assert state["cursor_id"] == 0


def test_a_nonsense_value_falls_back_rather_than_being_stored():
    cfg = log_forward.normalize({"protocol": "carrier-pigeon", "port": 99999,
                                 "format": "yaml", "facility": 99})
    assert cfg["protocol"] == "udp"
    assert cfg["port"] == 514
    assert cfg["format"] == "rfc5424"
    assert cfg["facility"] == log_forward.DEFAULT_FACILITY


def test_an_app_name_is_bounded_to_what_rfc5424_allows():
    cfg = log_forward.normalize({"app_name": "my collector name with spaces " + "x" * 80})
    assert " " not in cfg["app_name"]
    assert len(cfg["app_name"]) <= 48


def test_an_unknown_source_is_dropped_from_the_filter():
    cfg = log_forward.normalize({"sources": ["user", "wizard", "schedule"]})
    assert cfg["sources"] == ["schedule", "user"]


def test_enabling_it_without_a_server_is_refused():
    with pytest.raises(ValueError) as e:
        log_forward.validate({"enabled": True, "host": ""})
    assert "syslog server" in str(e.value)


def test_a_ca_file_that_is_not_there_is_refused():
    with pytest.raises(ValueError) as e:
        log_forward.validate({"enabled": True, "host": "siem", "protocol": "tls",
                              "ca_file": "/no/such/ca.pem"})
    assert "/no/such/ca.pem" in str(e.value)


def test_nothing_has_to_be_valid_while_it_is_off():
    """A half-filled form must be savable, or an operator cannot leave the screen
    without either finishing or losing their work."""
    log_forward.validate({"enabled": False, "host": "", "protocol": "tls",
                          "ca_file": "/no/such/ca.pem"})


# ---------------------------------------------------------------------------
# The bytes on the wire
# ---------------------------------------------------------------------------
def test_an_rfc5424_message_is_shaped_like_one():
    msg = log_forward.frame(ROW, log_forward.normalize({}), "controller-1").decode()
    # <PRI>VERSION TIMESTAMP HOSTNAME APP-NAME PROCID MSGID [SD] BOM MSG
    assert msg.startswith(f"<{log_forward.DEFAULT_FACILITY * 8 + 6}>1 ")
    parts = msg.split(" ", 6)
    assert parts[1].startswith("2023-11-14T") and parts[1].endswith("Z"), parts[1]
    assert parts[2] == "controller-1"
    assert parts[3] == "sysible-controller"
    assert parts[4] == "-"              # PROCID: absent is '-', never empty
    assert parts[5] == "activity"       # MSGID
    assert "\ufeff" in msg, "the MSG is not marked as UTF-8"


def test_the_structured_data_carries_the_row_id_and_its_chain_hash():
    """What lets a collector's copy be reconciled against the controller's own
    tamper-evident chain. Prose alone cannot."""
    msg = log_forward.frame(ROW, log_forward.normalize({}), "c1").decode()
    assert 'id="4242"' in msg
    assert 'source="user"' in msg
    assert 'user="alice"' in msg
    assert 'host="web-01"' in msg
    assert 'entry_hash="abc123"' in msg


def test_structured_data_is_escaped():
    """A quote or a ] inside a value would otherwise end the SD element early and
    make the rest of the record part of the message."""
    row = dict(ROW, username='al"ice]\\x', host="")
    msg = log_forward.frame(row, log_forward.normalize({}), "c1").decode()
    assert 'user="al\\"ice\\]\\\\x"' in msg


def test_a_multi_line_command_stays_one_record():
    """A newline in the MSG splits one audit record into two at the collector,
    and this log holds multi-line scripts."""
    row = dict(ROW, command="set -e\nrm -rf /tmp/x\necho done")
    msg = log_forward.frame(row, log_forward.normalize({}), "c1").decode()
    assert "\n" not in msg
    assert "rm -rf /tmp/x" in msg


def test_an_absent_hostname_is_a_dash_not_an_empty_field():
    msg = log_forward.frame(ROW, log_forward.normalize({}), "").decode()
    assert msg.split(" ")[2] == "-"


def test_rfc3164_is_plain_and_carries_no_structured_data():
    msg = log_forward.frame(ROW, log_forward.normalize({"format": "rfc3164"}),
                            "c1").decode()
    assert "[sysible@0" not in msg
    assert "\ufeff" not in msg
    assert "alice" in msg and "Restarted nginx" in msg


def test_the_facility_sets_the_priority():
    msg = log_forward.frame(ROW, log_forward.normalize({"facility": 4}), "c1").decode()
    assert msg.startswith("<38>1 ")     # 4*8 + 6


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
def test_a_tcp_send_is_octet_counted(tcp_collector):
    cfg = {"enabled": True, "host": "127.0.0.1", "port": tcp_collector.port,
           "protocol": "tcp", "framing": "octet-counted"}
    assert log_forward.send_batch([ROW], cfg, "c1") == 1
    got = tcp_collector.wait()[0]
    length, _, rest = got.partition(b" ")
    assert length.isdigit(), got[:40]
    assert len(rest) == int(length), "the length prefix does not match the frame"


def test_a_newline_framed_send_is_newline_framed(tcp_collector):
    cfg = {"enabled": True, "host": "127.0.0.1", "port": tcp_collector.port,
           "protocol": "tcp", "framing": "newline"}
    log_forward.send_batch([ROW, dict(ROW, id=4243)], cfg, "c1")
    got = tcp_collector.wait()[0]
    assert got.endswith(b"\n")
    assert got.count(b"\n") == 2, "two records did not arrive as two lines"


def test_a_collector_that_is_not_there_is_an_error_not_a_crash():
    cfg = {"enabled": True, "host": "127.0.0.1", "port": 9, "protocol": "tcp"}
    with pytest.raises(log_forward.ForwardError) as e:
        log_forward.send_batch([ROW], cfg, "c1")
    assert str(e.value), "the failure came back with no reason"


def test_a_udp_send_does_not_claim_a_delivery(udp_collector):
    cfg = log_forward.normalize({"enabled": True, "host": "127.0.0.1",
                                 "port": udp_collector.port, "protocol": "udp"})
    assert log_forward.send_batch([ROW], cfg, "c1") == 1
    assert udp_collector.wait()
    said = log_forward.describe_delivery(cfg, 1)
    assert "does not prove" in said, said


def test_a_tcp_send_does_claim_one(tcp_collector):
    cfg = log_forward.normalize({"enabled": True, "host": "127.0.0.1",
                                 "port": tcp_collector.port, "protocol": "tcp"})
    said = log_forward.describe_delivery(cfg, 3)
    assert "accepted" in said and "does not prove" not in said


# ---------------------------------------------------------------------------
# The forwarder: a row is never skipped
# ---------------------------------------------------------------------------
def _enable(port, proto="tcp", start_at=0, **extra):
    cfg = {"enabled": True, "host": "127.0.0.1", "port": port, "protocol": proto}
    cfg.update(extra)
    db.set_log_forwarding(log_forward.normalize(cfg), start_at=start_at)


def _seed(n=3):
    for i in range(n):
        db.log_activity("alice", f"host{i}", f"did thing {i}", f"cmd {i}", source="user")


def test_a_pass_sends_the_backlog_and_advances_the_cursor(tcp_collector):
    _seed(3)
    _enable(tcp_collector.port)
    result = log_forward.forward_once("c1")
    assert result["sent"] == 3, result
    assert not result["error"]
    assert db.get_log_forwarding()["cursor_id"] == db.newest_activity_id()


def test_a_second_pass_sends_nothing_twice(tcp_collector):
    _seed(2)
    _enable(tcp_collector.port)
    assert log_forward.forward_once("c1")["sent"] == 2
    assert log_forward.forward_once("c1")["sent"] == 0


def test_a_failed_send_leaves_the_rows_owed():
    """The cursor must not move past a row nobody took. Port 9 (discard) with
    TCP refuses the connection."""
    _seed(2)
    _enable(9, "tcp")
    before = db.get_log_forwarding()["cursor_id"]
    result = log_forward.forward_once("c1")
    assert result["sent"] == 0
    assert result["error"], "a failure with no reason recorded"
    state = db.get_log_forwarding()
    assert state["cursor_id"] == before, "the cursor stepped over rows that never left"
    assert state["last_error"], "the error was not recorded for the operator"


def test_a_later_success_clears_the_error(tcp_collector):
    _seed(1)
    _enable(9, "tcp")
    log_forward.forward_once("c1")
    assert db.get_log_forwarding()["last_error"]
    _enable(tcp_collector.port, "tcp", start_at=None)
    assert log_forward.forward_once("c1")["sent"] == 1
    assert db.get_log_forwarding()["last_error"] == ""


def test_starting_from_now_leaves_the_history_behind(tcp_collector):
    _seed(5)
    newest = db.newest_activity_id()
    _enable(tcp_collector.port, start_at=newest)
    assert log_forward.forward_once("c1")["sent"] == 0
    db.log_activity("alice", "host9", "after the switch", "cmd", source="user")
    assert log_forward.forward_once("c1")["sent"] == 1


def test_a_source_filter_narrows_what_leaves(tcp_collector):
    db.log_activity("alice", "h", "a person did it", "cmd", source="user")
    db.log_activity("api-key", "h", "collected host posture", "POSTURE|x",
                    source="automation")
    db.log_activity("alice", "h", "another person thing", "cmd", source="user")
    _enable(tcp_collector.port, sources=["user"])
    assert log_forward.forward_once("c1")["sent"] == 2
    # ...and the cursor sits past the sweep, so it is not retried for ever.
    assert db.get_log_forwarding()["cursor_id"] == db.newest_activity_id()


def test_a_disabled_offload_sends_nothing(tcp_collector):
    _seed(3)
    db.set_log_forwarding(log_forward.normalize(
        {"enabled": False, "host": "127.0.0.1", "port": tcp_collector.port,
         "protocol": "tcp"}), start_at=0)
    assert log_forward.forward_once("c1") == {"sent": 0, "pending": False, "error": ""}
    assert tcp_collector.received == []


def test_a_full_batch_asks_to_be_called_again(tcp_collector, monkeypatch):
    """Otherwise a backlog drains one batch per poll interval, which on a real
    log is hours."""
    monkeypatch.setattr(log_forward, "BATCH", 2)
    _seed(5)
    _enable(tcp_collector.port)
    r = log_forward.forward_once("c1")
    assert r["sent"] == 2 and r["pending"] is True


def test_the_rows_arrive_oldest_first(tcp_collector):
    _seed(4)
    _enable(tcp_collector.port, framing="newline")
    log_forward.forward_once("c1")
    body = b"".join(tcp_collector.wait()).decode(errors="replace")
    order = [int(line.split('id="')[1].split('"')[0])
             for line in body.splitlines() if 'id="' in line]
    assert order == sorted(order), order


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------
def test_the_settings_are_superuser_only(controller, make_admin):
    make_admin("super", "superuser")
    assert controller.get("/log-forwarding", headers=key_headers()).status_code in (401, 403)
    tok = make_admin("audit", "auditor")
    assert controller.get("/log-forwarding",
                          headers=key_headers({"X-Sysible-Admin-Token": tok})
                          ).status_code == 403, "an auditor can read where the audit log goes"


def test_a_superuser_sees_the_state_not_just_the_config(controller, superuser_headers):
    _seed(4)
    r = controller.get("/log-forwarding", headers=superuser_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["config"]["enabled"] is False
    assert body["newest_id"] == db.newest_activity_id()
    assert body["behind"] == body["newest_id"], "the backlog is not reported"
    assert "last_error" in body


def test_saving_a_broken_config_is_refused_at_the_route(controller, superuser_headers):
    r = controller.post("/log-forwarding", headers=superuser_headers,
                        json={"enabled": True, "host": ""})
    assert r.status_code == 400, r.text
    assert "syslog server" in r.text


def test_saving_from_now_sets_the_cursor_to_the_newest_row(controller, superuser_headers):
    _seed(6)
    r = controller.post("/log-forwarding", headers=superuser_headers,
                        json={"enabled": True, "host": "siem.example.com",
                              "start_at": "now"})
    assert r.status_code == 200, r.text
    assert r.json()["cursor_id"] == db.newest_activity_id()


def test_saving_everything_retained_rewinds_to_zero(controller, superuser_headers):
    _seed(6)
    controller.post("/log-forwarding", headers=superuser_headers,
                    json={"enabled": True, "host": "siem", "start_at": "now"})
    r = controller.post("/log-forwarding", headers=superuser_headers,
                        json={"enabled": True, "host": "siem", "start_at": "all"})
    assert r.json()["cursor_id"] == 0


def test_a_change_is_recorded_in_the_admin_audit_log(controller, superuser_headers):
    controller.post("/log-forwarding", headers=superuser_headers,
                    json={"enabled": True, "host": "siem.example.com", "port": 6514,
                          "protocol": "tls", "start_at": "now"})
    rows = db.get_admin_audit_log(limit=10)
    joined = " ".join(f"{r.get('event')} {r.get('detail')}" for r in rows)
    assert "log_forwarding_changed" in joined, joined
    assert "siem.example.com" in joined


def test_the_test_route_sends_one_message_and_saves_nothing(controller, superuser_headers,
                                                            tcp_collector):
    r = controller.post("/log-forwarding/test", headers=superuser_headers,
                        json={"host": "127.0.0.1", "port": tcp_collector.port,
                              "protocol": "tcp"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert tcp_collector.wait(), "nothing arrived"
    # Saving nothing is the point: a test must not turn the offload on.
    assert db.get_log_forwarding()["config"] == {}


def test_a_failing_test_says_why(controller, superuser_headers):
    r = controller.post("/log-forwarding/test", headers=superuser_headers,
                        json={"host": "127.0.0.1", "port": 9, "protocol": "tcp"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False and body["error"]


def test_a_udp_test_says_what_it_does_not_prove(controller, superuser_headers,
                                                udp_collector):
    r = controller.post("/log-forwarding/test", headers=superuser_headers,
                        json={"host": "127.0.0.1", "port": udp_collector.port,
                              "protocol": "udp"})
    assert r.status_code == 200, r.text
    assert "does not prove" in r.json()["detail"]
