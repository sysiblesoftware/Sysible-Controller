"""The TLS cert covers the names this controller is reached by inside the stack.

REPORTED, eventually, as the real text of a failure that had been chased for
days under three wrong diagnoses:

    SSLError: _PinnedHTTPSPool(host='controller', port=9000) ...
    certificate verify failed: Hostname mismatch, certificate is not valid
    for 'controller'

Sysible Connect dials the compose SERVICE ALIAS, https://controller:9000 --
that is the default of SYSIBLE_CONNECT_CONTROLLER_URL. The certificate covered
localhost, 127.0.0.1, the CONTAINER name from $(hostname) (sysible-controller),
the container IPs, and whatever SYSIBLE_CONTROLLER_HOSTNAMES held. "controller"
is a different name from "sysible-controller", so it was in none of them, and
every in-stack HTTPS call failed verification regardless of credentials.

It presented as an authentication or import problem -- hosts in the Controller,
never in Connect -- and survived several rounds of diagnosis because every probe
used `curl -k`, which skips precisely the check that was failing. The transport
looked healthy at 200 each time.

required_cert_addresses' docstring already said SYSIBLE_TLS_HOSTS carried "the
INTERNAL service names (in a container the console reaches the controller as
https://controller:9000); dropping those breaks every in-cluster call after a
regen". The mechanism was right and the wiring was absent: docker-compose.yml
never passed SYSIBLE_TLS_HOSTS into the container, so os.getenv returned nothing
and the sentence described something that could not happen.

So the in-stack names are no longer configuration. They are a fact about the
compose topology, and leaving a fact about the topology to an env var an
operator can overwrite -- or a compose file can forget -- is what lost them.

Run: pytest tests/test_the_cert_covers_the_name_the_stack_dials.py
"""
import pathlib

import pytest

from backend import agent_bundle, tls_manager
from backend.agent_bundle import IN_STACK_NAMES, required_cert_addresses

ENTRYPOINT = (pathlib.Path(__file__).resolve().parent.parent / "docker"
              / "entrypoint.sh").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_tls_hosts(monkeypatch):
    # The state every real stack was in: the variable was never passed in.
    monkeypatch.delenv("SYSIBLE_TLS_HOSTS", raising=False)


def test_the_service_alias_is_covered_without_any_env():
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "controller" in got, (
        "the cert would not be valid for https://controller:9000, which is what "
        f"every co-located app dials -- got {got}")


def test_the_container_name_is_covered_too():
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "sysible-controller" in got


def test_the_saved_address_still_leads():
    # Agents reach the controller by its routable address; that must not be
    # displaced by the in-stack names.
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert got[0] != "controller", f"the saved address lost its place: {got}"


def test_the_names_are_not_duplicated_when_the_env_also_lists_them(monkeypatch):
    monkeypatch.setenv("SYSIBLE_TLS_HOSTS", "controller, sysible-controller")
    got = required_cert_addresses({"address": "10.0.0.5"})
    for n in IN_STACK_NAMES:
        assert got.count(n) == 1, f"{n} appears {got.count(n)} times: {got}"


def test_an_operator_env_is_still_honoured(monkeypatch):
    monkeypatch.setenv("SYSIBLE_TLS_HOSTS", "controller.example.com")
    got = required_cert_addresses({"address": "10.0.0.5"})
    assert "controller.example.com" in got
    assert "controller" in got, "the in-stack names were displaced by the env"


# THE SAN IS NOW BUILT IN ONE PLACE. These three used to read the SAN string out
# of entrypoint.sh, because the shell built its own with `openssl req -addext`
# while every later reissue built one in Python. Two lists, maintained
# separately -- and the drift between them IS this file's bug: the shell list had
# no `controller` in it.
#
# So the entrypoint no longer builds a SAN at all; it calls
# tls_manager.bootstrap_first_cert(). These now test that function, which is the
# only remaining place the answer is decided.
def test_the_first_cert_covers_the_alias_too(tmp_path, monkeypatch):
    """Fixing only required_cert_addresses would mean every NEW install still
    came up broken and had to be repaired by hand from the console."""
    d = tmp_path / "certs"
    d.mkdir()
    monkeypatch.setattr(tls_manager, "CERT_DIR", d, raising=False)
    monkeypatch.setattr(tls_manager, "CERT_FILE", d / "server.crt", raising=False)
    monkeypatch.setattr(tls_manager, "KEY_FILE", d / "server.key", raising=False)
    monkeypatch.setattr(tls_manager, "TRUST_FILE", d / "trust.crt", raising=False)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])

    assert tls_manager.bootstrap_first_cert() is True
    from cryptography import x509
    leaf = x509.load_pem_x509_certificate((d / "server.crt").read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = {n.lower() for n in san.get_values_for_type(x509.DNSName)}
    ips = {str(i) for i in san.get_values_for_type(x509.IPAddress)}

    assert "controller" in dns, f"the first cert omits the compose alias: {dns}"
    assert "sysible-controller" in dns, f"it omits the container name: {dns}"
    assert "localhost" in dns and "127.0.0.1" in ips, f"{dns} / {ips}"
    import socket
    assert socket.gethostname().lower() in dns, \
        f"it omits the container's own hostname: {dns}"


def test_the_first_cert_takes_the_operators_extra_hostnames(tmp_path, monkeypatch):
    """SYSIBLE_CONTROLLER_HOSTNAMES is how an install names a public address up
    front, instead of coming up unreachable and being repaired afterwards."""
    d = tmp_path / "certs"
    d.mkdir()
    monkeypatch.setattr(tls_manager, "CERT_DIR", d, raising=False)
    monkeypatch.setattr(tls_manager, "CERT_FILE", d / "server.crt", raising=False)
    monkeypatch.setattr(tls_manager, "KEY_FILE", d / "server.key", raising=False)
    monkeypatch.setattr(tls_manager, "TRUST_FILE", d / "trust.crt", raising=False)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])

    tls_manager.bootstrap_first_cert(extra_hosts=["ctrl.corp.example", "10.9.9.9"])
    from cryptography import x509
    leaf = x509.load_pem_x509_certificate((d / "server.crt").read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "ctrl.corp.example" in {n.lower() for n in san.get_values_for_type(x509.DNSName)}
    assert "10.9.9.9" in {str(i) for i in san.get_values_for_type(x509.IPAddress)}, \
        "a numeric extra host must become an IP entry, not a DNS name"


def test_the_cert_is_still_not_rotated_on_restart(tmp_path, monkeypatch):
    """"never rotate a pinned cert" is load-bearing: agents pin it, and a
    container restart must not strand them."""
    d = tmp_path / "certs"
    d.mkdir()
    monkeypatch.setattr(tls_manager, "CERT_DIR", d, raising=False)
    monkeypatch.setattr(tls_manager, "CERT_FILE", d / "server.crt", raising=False)
    monkeypatch.setattr(tls_manager, "KEY_FILE", d / "server.key", raising=False)
    monkeypatch.setattr(tls_manager, "TRUST_FILE", d / "trust.crt", raising=False)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])

    assert tls_manager.bootstrap_first_cert() is True
    cert = (d / "server.crt").read_bytes()
    anchor = (d / "trust.crt").read_bytes()

    # Every subsequent start.
    for _ in range(3):
        assert tls_manager.bootstrap_first_cert() is False, "it reissued on restart"
    assert (d / "server.crt").read_bytes() == cert
    assert (d / "trust.crt").read_bytes() == anchor, \
        "a restart moved the anchor, which would strand every agent"


def _entrypoint_code() -> str:
    """entrypoint.sh with comment lines removed.

    Both assertions below are about CODE. Matching the whole file matched the
    explanatory comment instead -- the first draft of the next test asserted
    "subjectAltName" was absent and failed on its own comment saying why it
    should be, and the one after it scanned a fixed window from the first
    mention of the function and never reached the code at all.
    """
    return "\n".join(l for l in ENTRYPOINT.splitlines()
                      if not l.lstrip().startswith("#"))


def test_the_entrypoint_does_not_build_a_san_of_its_own():
    """The duplication IS the bug. If a SAN is ever assembled in shell again it
    will drift from the Python one exactly as it did before."""
    code = _entrypoint_code()
    for forbidden in ("subjectAltName", "-addext", "openssl req"):
        assert forbidden not in code, \
            f"entrypoint.sh builds its own SAN again ({forbidden}); call Python"
    assert "bootstrap_first_cert" in code, \
        "the entrypoint no longer asks Python for the first certificate"


def test_a_failed_first_cert_stops_the_container():
    """A container that comes up with no TLS identity is worse than one that
    does not come up: it looks healthy and refuses every connection."""
    code = _entrypoint_code()
    at = code.index("bootstrap_first_cert")
    tail = code[at:]
    assert "exit 1" in tail, "a failure to issue the certificate is swallowed"
    assert "FATAL" in tail, "and it does not say what went wrong"


def test_only_one_place_in_the_product_decides_a_certificate_san():
    """THE DRIFT IS THE BUG, so the invariant is pinned rather than the strings.

    There were THREE implementations: install_sysible.sh built a SAN in shell for
    a native install, docker/entrypoint.sh built another for a container, and
    tls_manager built a third for every later reissue. Maintained separately,
    they drifted -- and the gap was `controller`, the compose service alias that
    co-located apps dial, which only the Python one carried. Sysible Connect
    could not reach the controller beside it, and `curl -k` hid the reason.

    A fourth copy would drift the same way, so this fails the moment one appears.
    """
    root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    for rel in ("install_sysible.sh", "docker/entrypoint.sh", "deploy/sysiblectl"):
        f = root / rel
        if not f.exists():
            continue
        code = "\n".join(l for l in f.read_text(encoding="utf-8").splitlines()
                         if not l.lstrip().startswith("#"))
        for marker in ("subjectAltName", "-addext", "openssl req"):
            if marker in code:
                offenders.append("%s builds its own certificate (%s)" % (rel, marker))
    assert offenders == [], offenders

    # And the one implementation that remains is the one they all call.
    assert "def bootstrap_first_cert" in (
        root / "backend" / "tls_manager.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# THE ADDRESS AGENTS ARE TOLD TO DIAL. Carried here from a test that used to
# live only in the published Sysible-Controller repo and drove the SAN builder
# out of docker/entrypoint.sh -- which no longer builds one, so the test could
# not be published back. Its concern is real and was untested on this side:
#
#     SYSIBLE_CONTROLLER_HOSTNAMES   names the cert should cover
#     SYSIBLE_CONTROLLER_ADDR        what agent bundles advertise
#
# Both default to empty in docker-compose.yml. Setting ADDR and not HOSTNAMES is
# the natural thing to do, because ADDR is what the console and the docs talk
# about -- and an agent then dials an address the certificate may not cover and
# fails verification for ever. It reads as "the agent will not check in", and it
# cost a fleet several rounds of re-copying certificates that could never have
# worked whatever was copied.
# ---------------------------------------------------------------------------
def _cert_dir(tmp_path, monkeypatch):
    d = tmp_path / "certs"
    d.mkdir()
    for name, fn in (("CERT_DIR", d), ("CERT_FILE", d / "server.crt"),
                     ("KEY_FILE", d / "server.key"), ("TRUST_FILE", d / "trust.crt")):
        monkeypatch.setattr(tls_manager, name, fn, raising=False)
    return d


def _san_of(path):
    from cryptography import x509
    leaf = x509.load_pem_x509_certificate(path.read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return ({n.lower() for n in san.get_values_for_type(x509.DNSName)},
            {str(i) for i in san.get_values_for_type(x509.IPAddress)})


def test_setting_only_the_backend_variable_is_enough(tmp_path, monkeypatch):
    """ADDR set, HOSTNAMES not. detect_local_ips() returns the advertised
    address first, and in a container ONLY it -- so bootstrap_first_cert gets it
    without the entrypoint passing anything. Nothing proved that until now."""
    d = _cert_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("SYSIBLE_CONTROLLER_ADDR", "192.168.8.249")
    monkeypatch.delenv("SYSIBLE_CONTROLLER_HOSTNAMES", raising=False)

    assert tls_manager.bootstrap_first_cert() is True
    dns, ips = _san_of(d / "server.crt")
    assert "192.168.8.249" in ips, \
        f"the first cert omits the address agents are told to dial: {dns} / {ips}"


def test_an_address_pasted_as_a_url_is_still_a_usable_san(tmp_path, monkeypatch):
    """The console shows the address as a URL, so that is what gets pasted in.

    A SAN entry cannot be a URL: `https://10.0.0.5:9000` would be pinned as a
    DNS NAME and no agent dialling that host could ever match it. The
    certificate would look right in every listing and fail every verification.
    """
    d = _cert_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("SYSIBLE_CONTROLLER_ADDR", "https://10.0.0.5:9000/")
    monkeypatch.delenv("SYSIBLE_CONTROLLER_HOSTNAMES", raising=False)

    assert tls_manager.bootstrap_first_cert() is True
    dns, ips = _san_of(d / "server.crt")
    assert "10.0.0.5" in ips, f"the pasted URL was not reduced to its host: {dns} / {ips}"
    assert not [n for n in dns if "://" in n or n.endswith(":9000")], \
        f"a URL was pinned as a DNS name: {dns}"


def test_a_name_with_a_port_keeps_its_name(tmp_path, monkeypatch):
    d = _cert_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("SYSIBLE_CONTROLLER_HOSTNAMES", "ctrl.corp.example:9000")
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])
    assert tls_manager.bootstrap_first_cert(
        extra_hosts=["ctrl.corp.example:9000"]) is True
    dns, _ = _san_of(d / "server.crt")
    assert "ctrl.corp.example" in dns, dns


def test_an_ipv6_literal_is_not_mistaken_for_a_host_and_port(tmp_path, monkeypatch):
    """`fe80::1` is colons all the way down. Stripping a ":port" from it would
    leave `fe80`, which is not an address at all -- so a port only comes off
    when there is exactly one colon and digits follow it."""
    d = _cert_dir(tmp_path, monkeypatch)
    monkeypatch.setattr(agent_bundle, "detect_local_ips", lambda: [])
    assert tls_manager.bootstrap_first_cert(
        extra_hosts=["2001:db8::5", "[2001:db8::6]:9000"]) is True
    _, ips = _san_of(d / "server.crt")
    assert "2001:db8::5" in ips, ips
    assert "2001:db8::6" in ips, f"a bracketed IPv6 address was not unwrapped: {ips}"
