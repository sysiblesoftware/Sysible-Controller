"""The agent end of "this capture never seems to finish".

Every failure path in host_agent/agent.py's _rp_capture used to `return` a
sentence -- "manifest refused (HTTP 413)", "content refused (HTTP 400)", "could
not seal: ..." -- into this agent's own log, leaving the restore point OPEN. A
point could only be open or sealed, so a capture that died an hour ago looked
exactly like one still running, on a console with no way to tell them apart and
no reason to ever stop saying "capturing…".

And the likeliest reason it died is here too: the manifest is written from a
walk of a LIVE machine and the content is read afterwards. A file that changed
in between has a recorded digest of bytes that no longer exist, and the store
verifies digests (rightly -- it is content-addressed), so the upload came back
400 and the capture stopped dead. A file that vanished was skipped, so the
manifest went on naming content nothing could supply and seal refused for ever.

These drive the real _rp_capture against real files on disk and a fake server,
so what is asserted is what the agent actually sends.

Run: pytest tests/test_a_capture_that_dies_reports_it.py
"""
import hashlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from host_agent import agent as ag  # noqa: E402


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._p, self.text = status, (payload or {}), text

    def json(self):
        return self._p


def _server(monkeypatch, *, missing, blobs_status=200, seal_status=200,
            seal_detail="", manifest_status=200):
    """A fake Controller relay that records what the agent sent."""
    sent = {"manifest": [], "drop": [], "blobs": [], "fail": None, "sealed": False}

    def fake(method, path, headers=None, json=None, timeout=None, **kw):
        body = json or {}
        if path.endswith("/restore-point/open"):
            return _Resp(200, {"point_id": 7})
        if path.endswith("/restore-point/manifest"):
            if manifest_status >= 400:
                return _Resp(manifest_status)
            sent["manifest"] += body.get("entries") or []
            sent["drop"] += body.get("drop") or []
            return _Resp(200, {"missing": list(missing)})
        if path.endswith("/restore-point/blobs"):
            if blobs_status >= 400:
                return _Resp(blobs_status)
            for b in body.get("blobs") or []:
                raw = __import__("base64").b64decode(b["content_b64"])
                if hashlib.sha256(raw).hexdigest() != b["sha256"]:
                    return _Resp(400, {"detail": "content does not match its digest"})
                sent["blobs"].append(b["sha256"])
            return _Resp(200, {"stored": len(body.get("blobs") or [])})
        if path.endswith("/restore-point/fail"):
            sent["fail"] = body.get("reason")
            return _Resp(200, {})
        if path.endswith("/restore-point/seal"):
            if seal_status >= 400:
                return _Resp(seal_status, {"detail": seal_detail})
            sent["sealed"] = True
            return _Resp(200, {})
        return _Resp(200, {})

    monkeypatch.setattr(ag, "_request", fake)
    return sent


def _walk(tmp_path, files):
    """Real files on disk, and the manifest a walk of them would produce."""
    entries = []
    for name, content in files.items():
        p = tmp_path / name
        p.write_bytes(content)
        entries.append({"path": str(p), "kind": "f", "mode": 0o644, "uid": 0,
                        "gid": 0, "size": len(content),
                        "sha256": hashlib.sha256(content).hexdigest()})
    return entries


STATE = {"host_id": "web-01", "agent_secret": "s3cret"}


# ------------------------------------------------------- it says when it dies

def test_a_refused_upload_is_reported_not_just_logged(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"127.0.0.1 x"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[entries[0]["sha256"]], blobs_status=413)
    out = ag._rp_capture(STATE)
    assert "content refused" in out, out
    assert sent["fail"] and "content refused" in sent["fail"], sent["fail"]
    assert not sent["sealed"]


def test_a_refused_manifest_is_reported(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"x"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[], manifest_status=413)
    out = ag._rp_capture(STATE)
    assert "manifest refused" in out, out
    assert sent["fail"] and "manifest refused" in sent["fail"]


def test_a_refused_seal_is_reported_with_the_reason_given(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"x"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[], seal_status=400,
                   seal_detail="3 file(s) are missing their content")
    out = ag._rp_capture(STATE)
    assert "could not seal" in out, out
    assert "missing their content" in (sent["fail"] or ""), sent["fail"]


def test_a_capture_that_works_reports_no_failure(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"x"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[entries[0]["sha256"]])
    out = ag._rp_capture(STATE)
    assert sent["sealed"], out
    assert sent["fail"] is None, sent["fail"]


# ------------------------------------------- a machine that moves while captured

def test_a_file_edited_mid_capture_is_captured_as_it_is_now(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"OLD"})
    old_sha = entries[0]["sha256"]
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[old_sha])
    # The edit happens between the walk and the upload.
    (tmp_path / "hosts").write_bytes(b"NEW")
    new_sha = hashlib.sha256(b"NEW").hexdigest()

    out = ag._rp_capture(STATE)
    assert sent["sealed"], out
    assert sent["fail"] is None, sent["fail"]
    assert new_sha in sent["blobs"], sent["blobs"]
    assert old_sha not in sent["blobs"]
    corrected = [e for e in sent["manifest"] if e["sha256"] == new_sha]
    assert corrected, "the manifest still names bytes that no longer exist"
    assert corrected[-1]["size"] == 3


def test_a_file_that_vanished_mid_capture_is_dropped_not_fatal(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"hosts": b"x", "gone.tmp": b"bye"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[e["sha256"] for e in entries])
    gone = str(tmp_path / "gone.tmp")
    os.remove(gone)

    out = ag._rp_capture(STATE)
    assert sent["sealed"], out
    assert sent["fail"] is None, sent["fail"]
    assert gone in sent["drop"], sent["drop"]


def test_an_untouched_capture_corrects_and_drops_nothing(tmp_path, monkeypatch):
    entries = _walk(tmp_path, {"a": b"a", "b": b"b"})
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: entries)
    sent = _server(monkeypatch, missing=[e["sha256"] for e in entries])
    ag._rp_capture(STATE)
    assert sent["drop"] == []
    # Only the two chunks of the original manifest, no corrections after them.
    assert len(sent["manifest"]) == 2, sent["manifest"]


def test_nothing_to_capture_never_opens_a_point(monkeypatch):
    """An empty walk must not leave an open point behind to go stale."""
    monkeypatch.setattr(ag, "_rp_walk", lambda roots: [])
    sent = _server(monkeypatch, missing=[])
    assert ag._rp_capture(STATE) == "nothing to capture"
    assert sent["fail"] is None and not sent["sealed"]
