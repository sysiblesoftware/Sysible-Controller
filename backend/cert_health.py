"""Is the controller's TLS identity actually usable by the fleet?

THE CERT AND THE ADDRESS ARE DECIDED IN TWO DIFFERENT PLACES AND NOTHING
RECONCILED THEM.

  docker/entrypoint.sh mints the self-signed cert from what the CONTAINER can
  see -- localhost, 127.0.0.1, its own hostname, its own docker-bridge IPs.
  The address agents are told to call comes from Controller Configuration,
  which is the HOST's address and is never any of those.

The result is a controller that looks healthy from every angle: the cert is
valid, the config is saved, the console works (it connects as `controller` or
`localhost`, which the cert DOES cover), and the agent bundle downloads. Then
every remote agent installs cleanly, fails the TLS name check against the
certificate it was told to pin, and crash-loops for ever. Observed as
"0/4 enrolled", four times, on four distributions, with nothing anywhere in the
product saying the word "certificate".

`agent_bundle.cert_uncovered_addresses` now refuses to mint such a bundle, but a
refusal at download time is the LAST place to find out. This module is the
check: it compares, in one pass,

  * the certificate on disk against every address it must authenticate,
  * THE CERTIFICATE UVICORN IS ACTUALLY SERVING against the one on disk, because
    uvicorn loads it once at start and a reissue whose restart did not happen
    leaves the two disagreeing -- invisible to every file-based check here,
  * the trust anchor handed to new agents against the certificate it is supposed
    to anchor (a stale trust.crt pins agents to a cert that no longer exists),
  * expiry, which breaks a correctly-named cert just as completely.

and `repair()` fixes what it finds. The CLI (`sysiblectl certs`) adds the sides
that live outside this container -- SLEP's pinned copy and the local agent's --
because they are in other containers and on the host.

Everything here is read-only except `repair()`.
"""

import os
from pathlib import Path

from backend import tls_manager
from backend.agent_bundle import (bundle_addresses, cert_uncovered_addresses,
                                  required_cert_addresses, _trust_cert_path,
                                  IN_STACK_NAMES)

# Shown when a cert cannot be parsed at all, so the caller prints something
# truthful instead of an empty field that reads as "fine".
UNREADABLE = "unreadable"


def _leaf(path):
    """The leaf certificate at `path`, or None if it cannot be read/parsed."""
    try:
        from cryptography import x509
        blocks = tls_manager._split_pem_blocks(Path(path).read_bytes(), "CERTIFICATE")
        if not blocks:
            return None
        return x509.load_pem_x509_certificate(blocks[0])
    except Exception:    # noqa: BLE001 - missing, truncated, DER, garbage
        return None


def _san(leaf):
    """(dns_names, ip_strings) from the leaf's SAN, or ([], []) if it has none."""
    try:
        from cryptography import x509
        san = leaf.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        return (sorted(d for d in san.get_values_for_type(x509.DNSName)),
                sorted(str(i) for i in san.get_values_for_type(x509.IPAddress)))
    except Exception:    # noqa: BLE001 - no SAN extension at all
        return ([], [])


def served_fingerprint(timeout: float = 2.0) -> str:
    """The fingerprint of the certificate uvicorn is ACTUALLY SERVING, or "".

    EVERY OTHER CHECK IN THIS MODULE READS A FILE. uvicorn loads its certificate
    once, when it starts, so after a reissue the files on disk and the bytes on
    the wire disagree until the process restarts -- and restart_backend() runs in
    a daemon thread and swallows every failure, so it can fail to happen without
    anyone being told.

    A file-based audit cannot see that gap, and this module called the platform
    "consistent across the platform" while a four-host fleet could not enrol
    against it: the agents had re-fetched the OLD cert that was still being
    served, SLEP had been re-pinned to the NEW one on disk, and no check
    anywhere in the product looked at the difference.

    verify_mode is CERT_NONE deliberately, and it is NOT the `curl -k` mistake.
    The point is to READ the certificate being presented, so the handshake has
    to complete precisely when that certificate is the wrong one. Nothing here
    trusts what it reads: the fingerprint is then compared against the file.
    `curl -k` skipped the comparison; this exists to make it.

    Returns "" when the probe cannot run at all -- nothing listening, no TLS,
    refused. That is not evidence of anything either way, so the caller reports
    it as unknown rather than as a fault.
    """
    import os
    import socket
    import ssl

    port = 9000
    try:
        port = int(os.environ.get("SYSIBLE_BACKEND_PORT") or 9000)
    except (TypeError, ValueError):
        pass

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname="localhost") as tls:
                der = tls.getpeercert(binary_form=True)
    except Exception:    # noqa: BLE001 - refused, not listening, plain HTTP, timeout
        return ""
    if not der:
        return ""
    try:
        from cryptography import x509
        # Fingerprinted by the SAME helper the file side uses, so the two values
        # are comparable by construction rather than by matching formats twice.
        return tls_manager._sha256_fingerprint(x509.load_der_x509_certificate(der))
    except Exception:    # noqa: BLE001 - unparseable DER
        return ""


def _vouches_for(anchor, leaf) -> bool:
    """Did `anchor` actually sign `leaf`?

    Both halves matter, for the reason is_signed_by_local_ca() states: the
    issuer name says who CLAIMS to have signed it, which anyone can write, and
    the signature is what makes it true. This is the general form of that
    function -- it takes the anchor as an argument instead of loading OUR CA, so
    it also answers for a leaf issued by a real PKI.
    """
    if leaf is None or anchor is None:
        return False
    if leaf.issuer != anchor.subject:
        return False
    try:
        leaf.verify_directly_issued_by(anchor)
        return True
    except AttributeError:    # cryptography < 40; fall through to the manual check
        pass
    except Exception:    # noqa: BLE001 - bad signature, wrong key
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric import padding
        anchor.public_key().verify(
            leaf.signature, leaf.tbs_certificate_bytes,
            padding.PKCS1v15(), leaf.signature_hash_algorithm)
        return True
    except Exception:    # noqa: BLE001 - bad signature, odd algorithm
        return False


def pin_verdict(pem, leaf_path=None) -> dict:
    """Can a party holding `pem` as its trust store verify what we serve?

    THIS IS NOT FINGERPRINT EQUALITY, and that distinction is the whole reason
    the function exists. A pin and a leaf are byte-identical only under the old
    self-signed scheme. Under a CA the pin is the CA and the leaf is signed by
    it: two different certificates, two different fingerprints, and a perfectly
    working fleet. Equality reports every correctly migrated install as broken
    -- and reports it forever, because the only remedy it offers is a re-pin
    that writes the same anchor back and then truthfully says there was nothing
    to do. `sysiblectl certs` said exactly that about SLEP's pin and about the
    controller's own agent, in the same run that called them both stale.

    Check 3 in report() already asks this question of the anchor we hand to new
    agents. This is the same question asked of a pin that lives somewhere else,
    so the two cannot drift apart again.

    Returns {"state", "detail"}, where state is one of:
      "match"      the pin IS the served leaf AND that leaf is self-signed,
                   so it anchors itself -- the legacy scheme, still valid
      "leaf"       the pin IS the served leaf but the leaf is CA-ISSUED, so it
                   cannot anchor itself and every handshake fails
      "ca"         the pin signed the served leaf -- the CA case, also valid
      "stale"      the pin can neither be, nor vouch for, the served leaf
      "unreadable" the pin is not a parseable certificate
      "empty"      there is no pin; verification falls to the public CA store
    """
    raw = pem.encode() if isinstance(pem, str) else (pem or b"")
    if not raw.strip():
        return {"state": "empty", "detail": "no pinned certificate"}

    anchor = None
    try:
        from cryptography import x509
        blocks = tls_manager._split_pem_blocks(raw, "CERTIFICATE")
        if blocks:
            anchor = x509.load_pem_x509_certificate(blocks[0])
    except Exception:    # noqa: BLE001 - truncated, DER, garbage
        anchor = None
    if anchor is None:
        return {"state": "unreadable",
                "detail": "not a readable PEM certificate"}

    leaf = _leaf(leaf_path or tls_manager.CERT_FILE)
    if leaf is None:
        return {"state": "unreadable",
                "detail": "the Controller's own certificate could not be read, "
                          "so the pin cannot be judged either way"}

    if tls_manager._sha256_fingerprint(anchor) == \
            tls_manager._sha256_fingerprint(leaf):
        # EQUALITY IS NOT ENOUGH. Only a SELF-SIGNED leaf anchors itself; a cert
        # vouches for itself exactly when it is self-signed, which is what this
        # asks. A CA-issued leaf used as a trust store sends OpenSSL looking for
        # an issuer that is not in the bundle, and it fails with "unable to get
        # local issuer certificate" -- measured, not assumed, in
        # test_the_console_can_reach_its_own_backend.py.
        #
        # Reporting that as a match would be the dangerous direction of this
        # bug: a component that CANNOT connect, certified healthy.
        if _vouches_for(leaf, leaf):
            return {"state": "match",
                    "detail": "pin matches the certificate the Controller serves"}
        return {"state": "leaf",
                "detail": "pins the served certificate itself, but that "
                          "certificate is CA-issued and cannot anchor itself -- "
                          "every handshake fails with \"unable to get local "
                          "issuer certificate\". Pin the CA (trust.crt)"}
    if _vouches_for(anchor, leaf):
        return {"state": "ca",
                "detail": "pins the CA that issued the served certificate, so "
                          "reissuing the leaf does not require re-pinning"}
    return {"state": "stale",
            "detail": "neither is, nor signed, the certificate this Controller "
                      "serves"}


def report(config: dict = None) -> dict:
    """Everything the controller itself can say about its TLS identity.

    JSON-able on purpose: `sysiblectl certs` runs this through `docker exec` and
    reads the result, so the logic lives here (testable, one copy) and the shell
    only formats it.

    `problems` is the answer. It is a list of {code, detail} and it is empty when
    there is nothing to fix -- NOT a severity score, because every entry here
    means some part of the fleet cannot complete a TLS handshake.
    """
    from backend.db import get_controller_config
    config = get_controller_config() if config is None else config

    out = {
        "cert_path": str(tls_manager.CERT_FILE),
        "trust_path": str(_trust_cert_path() or ""),
        "installed": False,
        "self_signed": None,
        "fingerprint": "",
        "san_dns": [],
        "san_ips": [],
        "required": required_cert_addresses(config),
        "bundle": list(bundle_addresses(config)),
        "uncovered": [],
        "bundle_uncovered": [],
        "trust_fingerprint": "",
        # What the fleet is pinned to: 'local-ca' | 'self-signed' | 'pki' | 'none'.
        # Declared here so the no-certificate early return still carries it.
        "anchor": tls_manager.anchor_kind(),
        # "" means the probe could not run, NOT that the wire agrees.
        "served_fingerprint": "",
        "expires": "",
        "days_remaining": None,
        "problems": [],
    }

    leaf = _leaf(tls_manager.CERT_FILE)
    if leaf is None:
        out["fingerprint"] = UNREADABLE
        out["problems"].append({
            "code": "no_cert",
            "detail": "there is no readable certificate at %s, so nothing can "
                      "connect over TLS" % out["cert_path"]})
        return out

    meta = tls_manager._cert_metadata(leaf)
    out["installed"] = True
    # current_is_self_signed(), NOT meta["is_self_signed"]: repair() and the
    # Regenerate route gate on that function, and it deliberately fails CLOSED
    # on a cert it cannot read so a transiently-corrupt PKI cert is never
    # regenerated over. Deciding it a second way here let the report offer
    # --fix for a certificate the repair would then refuse to touch.
    # "Ours to reissue", not "self-signed". Since the local CA, a certificate we
    # issued has subject != issuer, so the old question answered False and the
    # report would have offered no --fix for a cert we can reissue perfectly
    # well. The label the operator reads comes from anchor_kind() below.
    out["self_signed"] = tls_manager.current_is_ours_to_reissue()
    out["anchor"] = tls_manager.anchor_kind()
    out["fingerprint"] = meta["sha256_fingerprint"]
    out["expires"] = meta["not_valid_after"]
    out["days_remaining"] = meta["days_remaining"]
    out["san_dns"], out["san_ips"] = _san(leaf)

    # 1. THE ONE THAT STOPS ENROLMENT. Addresses baked into agent bundles that
    #    the SERVED cert cannot authenticate: the agent installs and never
    #    registers.
    #
    #    Checked against the LEAF. It used to be checked against the trust
    #    anchor, which was right only while the anchor WAS the leaf: with a CA
    #    the anchor has no useful SAN at all, so that check would have compared
    #    the bundle's addresses against the CA's name and declared every address
    #    uncovered. What an agent name-checks is the certificate the controller
    #    presents, which is the leaf; what the anchor does is vouch for it, and
    #    check 3 below is what tests that.
    pin = _trust_cert_path()
    if out["bundle"]:
        out["bundle_uncovered"] = cert_uncovered_addresses(
            tls_manager.CERT_FILE, out["bundle"])
        if out["bundle_uncovered"]:
            out["problems"].append({
                "code": "bundle_uncovered",
                "detail": "agent bundles tell hosts to call %s, which this "
                          "certificate does not cover -- every agent will "
                          "install and then fail the TLS name check"
                          % ", ".join(out["bundle_uncovered"])})

    # 2. Addresses the cert must cover but does not, beyond the bundle's: the
    #    console, the BFF and in-cluster callers use these names too.
    out["uncovered"] = cert_uncovered_addresses(tls_manager.CERT_FILE, out["required"])
    extra = [a for a in out["uncovered"] if a not in out["bundle_uncovered"]]
    if extra:
        out["problems"].append({
            "code": "uncovered",
            "detail": "the certificate does not cover %s" % ", ".join(extra)})

    # 3. DOES THE ANCHOR ACTUALLY VOUCH FOR THE SERVED CERTIFICATE?
    #
    #    This used to be fingerprint equality, which was the right test only
    #    while the anchor WAS the leaf. Under the local CA they differ by design,
    #    so equality would report every healthy migrated controller as broken.
    #
    #    The question that holds in both worlds is whether an agent holding
    #    trust.crt can verify what this controller serves:
    #      * anchor == leaf            -> legacy self-signed, still fine
    #      * anchor signed the leaf    -> the CA case
    #      * neither                   -> a freshly enrolled agent pins something
    #                                     that cannot verify the served cert
    trust_leaf = _leaf(pin) if pin else None
    if trust_leaf is not None:
        out["trust_fingerprint"] = tls_manager._sha256_fingerprint(trust_leaf)
        same = out["trust_fingerprint"] == out["fingerprint"]
        signs = False
        if not same:
            try:
                signs = tls_manager.is_signed_by_local_ca(leaf) and \
                    out["trust_fingerprint"] == tls_manager._sha256_fingerprint(
                        tls_manager._load_ca()[0])
            except Exception:    # noqa: BLE001 - no CA, unreadable CA
                signs = False
        if out["self_signed"] and not (same or signs):
            out["problems"].append({
                "code": "stale_trust",
                "detail": "the trust anchor handed to new agents neither is, nor "
                          "signed, the certificate this controller serves -- so a "
                          "freshly enrolled agent pins something that cannot "
                          "verify it"})
    elif pin:
        out["trust_fingerprint"] = UNREADABLE

    # 4. WHAT IS ACTUALLY ON THE WIRE. The three checks above compare files to
    #    each other; this one compares the serving process to the files. A
    #    reissue whose restart silently did not happen leaves a controller
    #    serving a certificate that nothing is pinned to any more, and the fix
    #    is a RESTART -- reissuing again rotates the cert a second time and
    #    strands the fleet further, which is why this code is in UNFIXABLE.
    out["served_fingerprint"] = served_fingerprint()
    if (out["served_fingerprint"]
            and out["served_fingerprint"] != out["fingerprint"]):
        out["problems"].append({
            "code": "stale_server",
            "detail": "the Controller is still SERVING an older certificate "
                      "than the one on disk, so it has not restarted since the "
                      "last reissue. Agents and apps that pin the new one "
                      "cannot complete a handshake with it. RESTART the "
                      "Controller container -- do not reissue again, which "
                      "would rotate the certificate a second time"})

    # 5. THE PIN THIS BOX USES ON ITSELF.
    #
    #    Checks 1-4 ask whether the FLEET can reach this controller. This one
    #    asks whether the controller's own console can. The BFF on :8800
    #    verifies every call to the backend against SYSIBLE_CA_CERT, and the
    #    image shipped that pointing at server.crt -- THE LEAF.
    #
    #    That worked only while the leaf was self-signed and therefore its own
    #    anchor. The migration onto the local CA made it CA-issued, and a
    #    CA-issued leaf cannot anchor itself: OpenSSL looks for its issuer, does
    #    not find it in the bundle, and fails with "unable to get local issuer
    #    certificate". Every page of the console then renders fine and every
    #    round-trip behind it returns "Controller unreachable."
    #
    #    Nothing in this audit looked at that file, so `certs` could report a
    #    consistent platform while the console could not reach its own backend.
    client_pin = os.getenv("SYSIBLE_CA_CERT", "")
    if client_pin:
        out["client_pin_path"] = client_pin
        try:
            pem = Path(client_pin).read_text()
        except Exception:    # noqa: BLE001 - missing, unreadable, a directory
            pem = ""
        out["client_pin"] = pin_verdict(pem)["state"]
        if out["client_pin"] != "match" and out["client_pin"] != "ca":
            why = {
                "empty": "is missing or empty, and the client fails closed "
                         "rather than silently trusting the public CA store",
                "unreadable": "is not a readable certificate",
                "leaf": "is the served certificate itself, which is CA-issued "
                        "and cannot anchor itself",
                "stale": "neither is, nor signed, the certificate this "
                         "Controller serves",
            }.get(out["client_pin"], "cannot verify this Controller")
            out["problems"].append({
                "code": "client_pin",
                "detail": "this Controller's own console verifies its calls to "
                          "the backend against %s, which %s. Every page will "
                          "show \"Controller unreachable.\" Point "
                          "SYSIBLE_CA_CERT at the TRUST ANCHOR (trust.crt), not "
                          "the leaf, and restart the container"
                          % (client_pin, why)})

    # 6. Expiry. A perfectly named cert that has run out fails exactly as hard.
    if meta["is_expired"]:
        out["problems"].append({
            "code": "expired",
            "detail": "the certificate expired on %s" % meta["not_valid_after"]})
    elif meta["days_remaining"] <= 30:
        out["problems"].append({
            "code": "expiring",
            "detail": "the certificate expires in %d day(s), on %s"
                      % (meta["days_remaining"], meta["not_valid_after"])})

    return out


def repair(config: dict = None) -> dict:
    """Reissue the self-signed cert so it covers every required address, re-trust
    this controller's own agent, and restart uvicorn to serve it.

    Refuses on an imported PKI certificate: regenerating would REPLACE the
    admin's real cert with a self-signed one, which is a downgrade dressed up as
    a fix. Reissue that from the CA instead.

    Returns {"fixed": bool, "reason"/"addresses"/...}. The caller restarts
    nothing and re-pins nothing -- it is all done here -- but REMOTE agents still
    have to be re-pointed at the new cert, because a self-signed rotation
    invalidates every pin by design. `sysiblectl certs --fix` does that part.
    """
    from backend.db import get_controller_config
    config = get_controller_config() if config is None else config

    if not tls_manager.current_is_ours_to_reissue():
        return {"fixed": False, "reason": "pki",
                "detail": "a custom (PKI) certificate is installed; regenerating "
                          "would replace it with a self-signed one. Reissue it "
                          "from your CA for the addresses listed above."}

    addresses = required_cert_addresses(config)
    # Ignore the in-stack names when asking "is there anything to cover?".
    # They are ALWAYS present now (a cert without them fails verification for
    # every co-located app), so a bare `not addresses` can no longer detect a
    # controller with no configured address: it would quietly reissue a cert
    # covering only the compose aliases and report success, while the fleet still
    # had no address to reach. The existing test caught exactly that.
    if not [a for a in addresses if a not in IN_STACK_NAMES]:
        return {"fixed": False, "reason": "no_address",
                "detail": "the controller has no configured address, so there is "
                          "nothing for a certificate to cover. Set one in "
                          "Controller Configuration first."}

    try:
        info = tls_manager.reissue_server_cert(hostnames=addresses)
    except RuntimeError as e:
        # ensure_local_ca() refuses when ca.crt exists but its key does not --
        # minting over the fleet's anchor would strand every agent. Returned as
        # a structured refusal so the CLI prints the explanation instead of a
        # traceback, and so UNFIXABLE suppresses a --fix that cannot work.
        return {"fixed": False, "reason": "ca_unusable", "detail": str(e)}
    retrusted = tls_manager.refresh_local_agent_trust()
    tls_manager.restart_backend()
    return {"fixed": True, "addresses": addresses,
            "fingerprint": info.get("sha256_fingerprint", ""),
            "local_agent_retrusted": retrusted}


# Codes whose remedy is NOT `--fix`: reissuing a self-signed cert over an
# admin's PKI cert is a downgrade, a controller with no configured address has
# nothing for any cert to cover, and a controller that has not restarted needs a
# restart -- another reissue would rotate the cert again and invalidate the pins
# that are currently correct.
UNFIXABLE = ("pki", "no_address", "stale_server", "ca_unusable", "client_pin")


def render(data: dict = None) -> str:
    """report() as tagged lines for `sysiblectl certs`: "TAG\\tTEXT", one per line.

    The shell colours TAG and prints TEXT. All the wording lives here -- on the
    Python side, where a test can read it -- because the last round of this bug
    was invisible for weeks precisely because no component said the word
    "certificate" out loud.

    The last line is always "COUNT\\t<n>" so the caller gets an exit status
    without re-deriving anything.
    """
    data = report() if data is None else data
    out = []
    add = lambda tag, text: out.append("%s\t%s" % (tag, text))   # noqa: E731

    if not data["installed"]:
        add("BAD", "no certificate: %s cannot be read" % data["cert_path"])
        add("COUNT", "1")
        return "\n".join(out)

    anchor = data.get("anchor") or "none"
    kind = {"local-ca": "issued by this controller's local CA",
            "self-signed": "self-signed",
            "pki": "CA-issued (PKI)",
            "none": "self-signed" if data["self_signed"] else "CA-issued (PKI)"}[anchor]
    add("INFO", "certificate: %s, expires %s (%s day(s) left)"
        % (kind, (data["expires"] or "?")[:10], data["days_remaining"]))
    # WHAT THE FLEET IS PINNED TO decides whether a reissue is routine or an
    # outage, so it is stated rather than left for the operator to deduce.
    if anchor == "local-ca":
        add("INFO", "  agents pin: the local CA — reissuing this certificate "
                    "does NOT require re-pinning them")
    elif anchor == "self-signed" and data["self_signed"]:
        add("WARN", "  agents pin: this certificate ITSELF, so every reissue "
                    "breaks every agent until each is re-pinned")
        add("WARN", "    migrate once with `certs --fix`: it moves the fleet "
                    "onto a local CA, after which reissues are free")
    add("INFO", "  covers: %s" % (", ".join(data["san_dns"] + data["san_ips"]) or "nothing"))
    if data["bundle"]:
        add("INFO", "  agents are told to call: %s" % ", ".join(data["bundle"]))
    # Positively state that the wire was checked. Silence here used to mean
    # "the files agree with each other", which is not the same thing and was
    # read as if it were.
    if not data.get("served_fingerprint"):
        add("INFO", "  on the wire: could not be read from inside the container")
    elif data["served_fingerprint"] == data["fingerprint"]:
        add("INFO", "  on the wire: the Controller is serving this certificate")

    codes = {p["code"] for p in data["problems"]}
    for p in data["problems"]:
        add("WARN" if p["code"] == "expiring" else "BAD", p["detail"])
    if not data["problems"]:
        add("OK", "the certificate authenticates every address this controller "
                  "publishes")
    elif data["self_signed"]:
        if not codes - set(UNFIXABLE):
            pass          # nothing --fix can do; the detail already says why
        else:
            add("FIX", "reissue the certificate for %s"
                % ", ".join(data["required"]))
    else:
        add("INFO", "this is a CA-issued certificate, so it cannot be reissued "
                    "here -- get one from your CA covering: %s"
            % ", ".join(data["required"]))

    add("FINGERPRINT", data["fingerprint"])
    # The CLI reads this to decide what to tell the operator after a --fix: a
    # reissue under the local CA needs nothing from the fleet, while the one-time
    # migration off a self-signed leaf needs every agent re-pinned exactly once.
    # Saying "re-pin everything" unconditionally would train operators to ignore
    # it, which is worse than saying nothing.
    add("ANCHOR", data.get("anchor") or "none")
    add("COUNT", str(len([p for p in data["problems"] if p["code"] != "expiring"])))
    return "\n".join(out)
