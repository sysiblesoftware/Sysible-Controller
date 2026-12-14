"""The restart that a cert reissue schedules has to actually happen.

REPORTED from a real run of `sysiblectl certs --fix` on a containerised
controller. The audit was right about everything:

    covers: 4784b0a9b2f5, localhost, 127.0.0.1, 172.18.0.9
    agents are told to call: 192.168.8.247
    ERROR: agent bundles tell hosts to call 192.168.8.247, which this
           certificate does not cover
    ==> Fixing
      reissued the Controller certificate for: 192.168.8.247 ...
      the Controller is restarting to serve it
    ERROR: the Controller is STILL SERVING THE OLD CERTIFICATE.

Twenty seconds of polling, and the old certificate throughout. The reissue
worked; the restart never ran.

tls_manager.restart_backend() defers the restart to a thread that sleeps 1.5s
first, so the HTTP response for the request that triggered it can flush before
uvicorn is killed. That is correct when the caller is the serving process. But
`certs --fix` runs cert_health.repair() through `docker exec` as a script that
calls repair(), prints four lines and exits -- and the thread was created with
daemon=True, which Python kills the instant the interpreter exits. The sleep
never finished, supervisorctl was never reached, and the command reported a
restart it had not performed.

Measured rather than reasoned about: a daemon thread with a deferred write
produces nothing after its process exits; a non-daemon one completes, because
Python joins it at exit. Non-daemon costs the serving process nothing -- that
process is not exiting, so there is nothing to join.

What makes this worth a test is that the command's OWN verification was already
honest about the result. The check was right and the thing it checked could not
succeed, so the fix is not in the checker.

Run: pytest tests/test_a_reissued_certificate_actually_gets_served.py
"""
import pathlib
import subprocess
import sys
import textwrap

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _restart_backend_src() -> str:
    """The function's real body, to its closing boundary.

    Not a fixed-size window: the first version of this test took src[i:i+4000]
    and restart_backend is 5053 characters, so the line it was asserting about
    sat outside the slice and both assertions failed on a correct file."""
    src = (ROOT / "backend" / "tls_manager.py").read_text()
    i = src.index("def restart_backend")
    j = src.find("\ndef ", i + 10)
    return src[i:j if j > 0 else len(src)]


def _restart_backend_code() -> str:
    """The body with its docstring removed, for anything about ORDER.

    The docstring explains the systemd-run path at length, several hundred
    characters before the container branch it is not supposed to precede -- so
    an order check against the raw text reports the opposite of the truth."""
    body = _restart_backend_src()
    q = body.find('"""')
    if q < 0:
        return body
    end = body.find('"""', q + 3)
    return body[:q] + body[end + 3:] if end > 0 else body[:q]


def test_the_restart_thread_is_not_a_daemon():
    """THE BUG, in one line of the product."""
    body = _restart_backend_src()
    assert "daemon=False" in body, (
        "the deferred restart runs on a daemon thread, so it is killed when a "
        "one-shot caller exits -- `sysiblectl certs --fix` reissues the cert and "
        "never restarts the backend")
    code = _restart_backend_code()
    assert "daemon=True" not in code, (
        "the restart thread is still created as a daemon somewhere in this "
        "function:\n" + code[code.index("daemon=True") - 200:][:400])


def test_a_deferred_restart_survives_its_caller_exiting(tmp_path):
    """The mechanism, exercised rather than asserted: this is the difference
    between the command working and silently not."""
    out = tmp_path / "ran.txt"
    script = textwrap.dedent(f"""
        import threading, time, pathlib
        def work():
            time.sleep(0.4)
            pathlib.Path({str(out)!r}).write_text("ran")
        threading.Thread(target=work, daemon=False).start()
    """)
    subprocess.run([sys.executable, "-c", script], timeout=60, check=True)
    assert out.exists(), (
        "a non-daemon thread's deferred work did not survive interpreter exit, "
        "so the reasoning behind the fix does not hold on this Python")


def test_a_daemon_thread_would_have_lost_it(tmp_path):
    """The other half, so the test above is not passing for some other reason."""
    out = tmp_path / "ran.txt"
    script = textwrap.dedent(f"""
        import threading, time, pathlib
        def work():
            time.sleep(0.4)
            pathlib.Path({str(out)!r}).write_text("ran")
        threading.Thread(target=work, daemon=True).start()
    """)
    subprocess.run([sys.executable, "-c", script], timeout=60, check=True)
    assert not out.exists(), (
        "a daemon thread completed deferred work after its process exited, which "
        "means this Python does not behave the way the bug report describes and "
        "the test above proves nothing")


def test_the_container_restart_path_is_still_the_first_choice():
    """A container has no systemd. If this ordering is ever inverted the restart
    silently falls through to systemctl and fails the same way again."""
    code = _restart_backend_code()
    sup = code.index("supervisorctl")
    assert "systemd-run" not in code[:sup], (
        "the systemd path is attempted before supervisorctl, so a container "
        "takes the branch that cannot work")


def test_the_supervisord_program_name_matches_what_is_restarted():
    """`supervisorctl restart backend` is only correct while the program is
    called backend. A rename elsewhere would make this a silent no-op again."""
    conf = (ROOT / "docker" / "supervisord.conf").read_text()
    body = _restart_backend_src()
    assert '"restart", "backend"' in body or "'restart', 'backend'" in body, body[:200]
    assert "[program:backend]" in conf, (
        "tls_manager restarts a supervisord program called 'backend' and "
        "supervisord.conf does not define one")
    assert "[supervisorctl]" in conf and "unix_http_server" in conf, (
        "supervisord exposes no control socket, so supervisorctl cannot reach it")
