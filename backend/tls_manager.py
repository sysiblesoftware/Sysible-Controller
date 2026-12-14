"""
Validates and installs externally-issued (PKI) TLS certificates for the
controller, as an alternative to the self-signed cert install_sysible.sh
generates on first run (see that script's "PROVISION THE TLS CERTIFICATE"
block).

Three files live in certs/ once this (or install_sysible.sh) has run:
  - server.crt   The leaf cert, plus the intermediate chain concatenated
                  on ("fullchain" style) if one was uploaded - this is
                  what gets handed to uvicorn's --ssl-certfile at
                  startup.
  - server.key   The private key - --ssl-keyfile.
  - trust.crt    What gets copied out to clients/agents for pinning (see
                  client/api.py's _CA_CERT_FILE / host_agent/agent.py's
                  pinned-cert handling - both just read whatever file is
                  at their configured local path, so nothing there has
                  to change to support this). For a self-signed leaf
                  this is identical to server.crt (a self-signed cert is
                  its own trust anchor). For a PKI-issued leaf it has to
                  be the *issuing* CA chain instead - the leaf alone
                  does NOT verify against itself the way a self-signed
                  one does, so pinning the leaf again would just break
                  TLS verification for every client/agent that picks it
                  up.

Nothing in client/api.py or host_agent/agent.py needs to change to
support PKI certs - installing one here only changes what gets copied
out to refresh those local pinned-cert files going forward (trust.crt's
content instead of server.crt's), and what new agent bundles embed (see
backend/agent_bundle.py).
"""

import os
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CERT_DIR = Path(os.getenv("SYSIBLE_CERT_DIR", str(PROJECT_ROOT / "certs")))
CERT_FILE = CERT_DIR / "server.crt"
KEY_FILE = CERT_DIR / "server.key"
TRUST_FILE = CERT_DIR / "trust.crt"

# THE LOCAL CA. The reason this exists:
#
# A self-signed leaf IS its own trust anchor, so trust.crt was a copy of
# server.crt and every agent pinned the leaf itself. That made each reissue a
# fleet-wide outage BY DESIGN -- rotate the cert and all four hosts fail the TLS
# check at once, until every one of them is re-pinned by hand. It happened: a
# `certs --fix` to widen a SAN stranded a fleet, and enrolment then failed 0/4
# with a certificate mismatch the fix itself had created.
#
# With a CA, agents pin the CA and the leaf is just a leaf. Reissuing it for a
# new address, or because it expired, stops touching the fleet at all.
#
# The CA key never leaves this directory and signs nothing but this controller's
# own server certificate. It is not a general-purpose CA and is not offered as
# one.
# Resolved from CERT_DIR at CALL time, not bound at import. CERT_FILE and
# friends are import-time constants, which means every test fixture has to
# redirect each one by name -- and a path a fixture forgets is a test writing
# into the real certs directory. Two functions keep CERT_DIR the single source of
# truth, so a fixture that redirects the directory redirects these too.
CA_CERT_NAME = "ca.crt"
CA_KEY_NAME = "ca.key"


def ca_cert_path() -> Path:
    return CERT_DIR / CA_CERT_NAME


def ca_key_path() -> Path:
    return CERT_DIR / CA_KEY_NAME

# The CA outlives many leaves -- that is the whole point, since its cert is what
# the fleet pins. The leaf is short BECAUSE rotating it is now free.
CA_DAYS = 3650
LEAF_DAYS = 825

CA_SUBJECT_CN = "Sysible Controller Local CA"

SERVICE_NAME = "sysible-backend"


class TLSValidationError(ValueError):
    """Raised for any problem with an uploaded cert/key/chain that
    should be surfaced to the admin as a 400, not a 500 - bad/corrupt
    PEM, key/cert mismatch, expired cert, password-protected key, etc."""


def _utcnow():
    return datetime.now(timezone.utc)


def _split_pem_blocks(pem_bytes: bytes, label: str) -> list:
    """A cert or chain file may contain more than one PEM block
    (leaf+intermediate+root, all concatenated back to back) - split on
    BEGIN/END markers rather than assuming exactly one block."""
    try:
        text = pem_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise TLSValidationError(f"File is not valid PEM text: {e}") from e

    begin, end = f"-----BEGIN {label}-----", f"-----END {label}-----"
    blocks, pos = [], 0
    while True:
        start = text.find(begin, pos)
        if start == -1:
            break
        stop = text.find(end, start)
        if stop == -1:
            raise TLSValidationError(f"Malformed PEM: unterminated {label} block")
        stop += len(end)
        blocks.append(text[start:stop].encode("utf-8"))
        pos = stop
    return blocks


def _load_cert(pem_bytes: bytes) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificate(pem_bytes)
    except ValueError as e:
        raise TLSValidationError(f"Could not parse certificate: {e}") from e


def _load_chain(pem_bytes: bytes) -> list:
    certs = [_load_cert(block) for block in _split_pem_blocks(pem_bytes, "CERTIFICATE")]
    if not certs:
        raise TLSValidationError("Chain file did not contain any certificates")
    return certs


def _load_key(pem_bytes: bytes):
    try:
        return serialization.load_pem_private_key(pem_bytes, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as e:
        raise TLSValidationError(
            "Could not parse private key - make sure this is the PEM "
            "private key that matches the certificate, with no "
            f"passphrase (password-protected keys aren't supported): {e}"
        ) from e


def _public_key_bytes(public_key) -> bytes:
    return public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _sha256_fingerprint(leaf: x509.Certificate) -> str:
    """SHA-256 fingerprint of the cert (DER), as upper-case colon-separated hex —
    the same form `openssl x509 -fingerprint -sha256` prints. This is the value an
    admin reads out-of-band to confirm the self-signed cert their agents/browser
    pinned is the genuine one (trust-on-first-use verification)."""
    import hashlib
    digest = hashlib.sha256(leaf.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _cert_metadata(leaf: x509.Certificate, chain_length: int = 0) -> dict:
    now = _utcnow()
    days_remaining = (leaf.not_valid_after_utc - now).days
    return {
        "subject": leaf.subject.rfc4514_string(),
        "issuer": leaf.issuer.rfc4514_string(),
        "not_valid_before": leaf.not_valid_before_utc.isoformat(),
        "not_valid_after": leaf.not_valid_after_utc.isoformat(),
        "serial_number": format(leaf.serial_number, "x"),
        "sha256_fingerprint": _sha256_fingerprint(leaf),
        "is_self_signed": leaf.subject == leaf.issuer,
        "chain_length": chain_length,
        "days_remaining": days_remaining,
        "is_expired": days_remaining < 0,
    }


def validate_certificate_bundle(cert_pem: bytes, key_pem: bytes, chain_pem: bytes = None) -> dict:
    """Parses and cross-checks an uploaded cert/key(/chain) WITHOUT
    installing anything. Raises TLSValidationError on any problem;
    otherwise returns metadata about the leaf cert for the caller to
    show the admin before committing."""

    leaf = _load_cert(cert_pem)
    key = _load_key(key_pem)

    if _public_key_bytes(leaf.public_key()) != _public_key_bytes(key.public_key()):
        raise TLSValidationError(
            "This private key does not match the certificate - make "
            "sure you uploaded the key that was issued alongside it."
        )

    now = _utcnow()
    if leaf.not_valid_after_utc < now:
        raise TLSValidationError(
            f"This certificate expired on {leaf.not_valid_after_utc:%Y-%m-%d} "
            "- get a renewed one from your PKI team before installing."
        )
    if leaf.not_valid_before_utc > now:
        raise TLSValidationError(
            f"This certificate is not valid until {leaf.not_valid_before_utc:%Y-%m-%d}."
        )

    chain_certs = _load_chain(chain_pem) if chain_pem else []

    return _cert_metadata(leaf, chain_length=len(chain_certs))


def _atomic_write(path: Path, data: bytes, mode: int):
    """Write `data` to `path` atomically at the given mode: fill a temp file
    (fchmod BEFORE writing so a private key is never briefly world-readable),
    fsync it, then os.replace() into place. os.replace is atomic, so a reader
    (uvicorn at startup) sees either the whole old file or the whole new one —
    never a half-written/truncated file. Writing the cert and key this way means
    a crash / ENOSPC mid-op can't leave a truncated server.crt/server.key that
    wedges the controller's next TLS restart. O_NOFOLLOW: don't follow a symlink
    planted at the temp path."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def _write_key_file(path: Path, data: bytes):
    """Atomically write a private key at 0600 (see _atomic_write)."""
    _atomic_write(path, data, 0o600)


def _backup_if_exists(path: Path):
    """Mirrors install_sysible.sh / _api_storage.py's existing
    `cp file file.bak.$(date +%s)` convention - timestamped, never
    overwritten, so a bad upload is always recoverable by hand."""
    if path.exists():
        shutil.copy2(path, path.with_name(f"{path.name}.bak.{int(time.time())}"))


def install_certificate(cert_pem: bytes, key_pem: bytes, chain_pem: bytes = None) -> dict:
    """Validates, then installs, a new cert/key(/chain) as the
    controller's TLS identity. Backs up whatever was there before.
    Does NOT restart the backend - uvicorn only reads these files once
    at startup, so call restart_backend() once this returns (the route
    that calls this does exactly that)."""

    info = validate_certificate_bundle(cert_pem, key_pem, chain_pem)

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    _backup_if_exists(CERT_FILE)
    _backup_if_exists(KEY_FILE)
    _backup_if_exists(TRUST_FILE)

    # server.crt = leaf + chain concatenated ("fullchain") so uvicorn
    # presents the whole chain to connecting clients - some TLS clients
    # won't successfully verify a PKI-issued leaf without the
    # intermediate(s) being served alongside it.
    fullchain = cert_pem.rstrip(b"\n") + b"\n"
    if chain_pem:
        fullchain += chain_pem.rstrip(b"\n") + b"\n"
    # Key first, then cert — each written atomically (temp+fsync+replace) so a
    # crash/ENOSPC can't leave a truncated file that wedges the TLS restart.
    _write_key_file(KEY_FILE, key_pem)
    _atomic_write(CERT_FILE, fullchain, 0o644)

    # trust.crt = what clients/agents should pin going forward - the
    # issuing CA chain for a PKI cert, or the leaf itself when no chain
    # was supplied (preserves today's self-signed behavior, and also
    # covers a cert signed by a CA already in the OS trust store - the
    # admin can simply not redistribute trust.crt in that case and let
    # the existing default-to-system-trust-store fallback in
    # client/api.py / host_agent/agent.py take over).
    trust_pem = chain_pem if chain_pem else cert_pem
    _atomic_write(TRUST_FILE, trust_pem.rstrip(b"\n") + b"\n", 0o644)

    return info


def current_is_self_signed() -> bool:
    """True if the cert currently in front of uvicorn is self-signed (the default),
    False if it's an imported PKI cert — so callers can regenerate the self-signed
    cert on an address change WITHOUT ever clobbering an admin-installed PKI cert.
    Absent cert counts as 'self-signed' (nothing to protect)."""
    if not CERT_FILE.exists():
        return True
    try:
        leaf = _load_cert(CERT_FILE.read_bytes())
        return leaf.subject == leaf.issuer
    except Exception:
        # Fail CLOSED: an unreadable/corrupt cert must NOT be treated as
        # self-signed, or a transiently-corrupt admin-installed PKI cert could
        # be silently regenerated over on the next address change / regen press.
        # Better to refuse to regenerate than to clobber a PKI cert we can't read.
        return False


def _normalize_san_value(value: str) -> str:
    """An address as a person wrote it, reduced to the name or IP a cert can hold.

    SYSIBLE_CONTROLLER_ADDR is "the address agents dial", and the console shows
    that address as a URL -- so it gets set to one. A SAN entry cannot be a URL:
    `https://10.0.0.5:9000` would be pinned as a DNS NAME, and no agent dialling
    that host will ever match it. The certificate then looks correct in every
    listing and fails every verification, which is the same shape of fault as
    the compose alias that was missing for days.

    Scheme and path go; a :port goes only when what precedes it is unambiguous.
    An IPv6 literal is full of colons, so a port is only stripped when there is
    exactly one and digits follow it, and a bracketed `[::1]:9000` is unwrapped
    first. Anything else is handed back untouched -- a value this cannot parse
    is for x509 to reject loudly, not for this to quietly reshape.
    """
    v = (value or "").strip()
    if not v:
        return ""
    if "://" in v:
        v = v.split("://", 1)[1]
    v = v.split("/", 1)[0]
    if v.startswith("["):                      # [::1]:9000 or [::1]
        host, _, rest = v[1:].partition("]")
        return host.strip()
    if v.count(":") == 1:
        host, _, port = v.partition(":")
        if port.isdigit():
            return host.strip()
    return v


def _san_entries(hostnames=None, ips=None) -> list:
    """SAN list for a server cert: localhost/127.0.0.1 first, then the configured
    names and addresses. An entry that parses as an IP becomes an IPAddress, so a
    numeric 'hostname' is not silently pinned as a DNS name nothing will match."""
    import ipaddress
    san, seen = [], set()

    def _add(value):
        # Normalised HERE, the one funnel every SAN entry passes through --
        # first boot, a reissue, and the console's Regenerate all arrive by it.
        value = _normalize_san_value(value)
        if not value or value in seen:
            return
        seen.add(value)
        try:
            san.append(x509.IPAddress(ipaddress.ip_address(value)))
        except ValueError:
            san.append(x509.DNSName(value))

    _add("localhost")
    _add("127.0.0.1")
    for h in (hostnames or []):
        _add(h)
    for i in (ips or []):
        _add(i)
    return san


def _load_ca_cert():
    """The local CA's CERTIFICATE, or None.

    Separate from _load_ca() because verifying a signature needs only the PUBLIC
    key, and conflating the two was a bug: is_signed_by_local_ca() loaded the
    private key it did not need, so a controller whose ca.key was missing
    reported its OWN certificate as a foreign PKI cert -- and repair() then
    refused with "a custom (PKI) certificate is installed", which is both wrong
    and unactionable.
    """
    if not ca_cert_path().exists():
        return None
    try:
        return _load_cert(ca_cert_path().read_bytes())
    except Exception:    # noqa: BLE001 - unreadable/corrupt
        return None


def _load_ca():
    """(cert, key) for the local CA, or (None, None) if it is not there.

    Both halves. Only SIGNING needs this; use _load_ca_cert() to verify.
    """
    if not (ca_cert_path().exists() and ca_key_path().exists()):
        return None, None
    try:
        cert = _load_cert(ca_cert_path().read_bytes())
        key = _load_key(ca_key_path().read_bytes())
        return cert, key
    except Exception:    # noqa: BLE001 - unreadable/corrupt: treat as absent
        return None, None


def ensure_local_ca() -> bool:
    """Create the local CA if it does not exist. Returns True if it created one.

    Idempotent, and deliberately NOT called at import or at startup: minting the
    CA is harmless, but the reissue that follows it rotates the served
    certificate, and doing that behind an operator's back is how a fleet gets
    stranded. It runs when a reissue is explicitly asked for.
    """
    cert, key = _load_ca()
    if cert is not None and key is not None:
        return False

    # HALF A CA IS NOT A MISSING CA.
    #
    # If ca.crt is there but its key is gone or unreadable, minting a fresh CA
    # would overwrite the certificate the whole fleet is pinned to -- the exact
    # event this design exists to prevent, except silent and with no reissue to
    # blame it on. Every agent would fail at once and nothing would say why.
    #
    # So refuse, and say what the choices are. Losing the CA key is recoverable
    # (restore it, or deliberately re-pin the fleet); losing the fleet's trust
    # without noticing is not.
    if ca_cert_path().exists():
        raise RuntimeError(
            "the local CA certificate at %s exists but its private key at %s "
            "cannot be read. The fleet is pinned to that CA, so issuing a new "
            "one would break every agent at once. Restore the key from a "
            "backup, or -- accepting that every agent must be re-pinned -- "
            "delete %s and run this again."
            % (ca_cert_path(), ca_key_path(), ca_cert_path()))

    from datetime import timedelta
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    # 4096 for the CA: it is minted once and lives ten years, so the one-time
    # cost buys margin the leaf does not need.
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_SUBJECT_CN)])
    now = _utcnow()
    pub = ca_key.public_key()
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=CA_DAYS))
        # path_length=0: this CA may sign leaves and NOT further CAs.
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_cert_sign=True, crl_sign=True,
            content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    # The KEY first and 0600: a cert with no key is recoverable, a key readable
    # by anything in the container is not.
    _write_key_file(ca_key_path(), ca_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    _atomic_write(ca_cert_path(), ca_cert.public_bytes(serialization.Encoding.PEM), 0o644)
    return True


def is_signed_by_local_ca(leaf) -> bool:
    """Did OUR CA actually sign this leaf?

    Both halves matter. The issuer name says who CLAIMS to have signed it, which
    anyone can write; the signature check is what makes it true. Comparing names
    alone would accept a cert from any CA that chose the same common name.
    """
    ca_cert = _load_ca_cert()
    if ca_cert is None or leaf is None:
        return False
    if leaf.issuer != ca_cert.subject:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric import padding
        ca_cert.public_key().verify(
            leaf.signature, leaf.tbs_certificate_bytes,
            padding.PKCS1v15(), leaf.signature_hash_algorithm)
        return True
    except Exception:    # noqa: BLE001 - bad signature, wrong key, odd algorithm
        return False


def current_is_ours_to_reissue() -> bool:
    """May we replace the certificate in front of uvicorn?

    True for one we issued -- a legacy self-signed leaf, or one signed by the
    local CA -- and for no certificate at all. False for an admin's imported PKI
    certificate, which we must never clobber: regenerating over it is a downgrade
    dressed up as a fix, and we cannot mint one their clients would trust.

    This replaces current_is_self_signed() at the four places that were really
    asking this question. Once a leaf comes from the local CA its subject no
    longer equals its issuer, so the old test answered False and would have
    refused every reissue -- turning the CA migration into a dead end.

    Fails CLOSED on a certificate it cannot read, exactly as before: better to
    refuse a reissue than to overwrite a PKI cert that is briefly unreadable.
    """
    if not CERT_FILE.exists():
        return True
    try:
        leaf = _load_cert(CERT_FILE.read_bytes())
    except Exception:    # noqa: BLE001
        return False
    if leaf.subject == leaf.issuer:
        return True          # legacy self-signed: ours
    return is_signed_by_local_ca(leaf)


def anchor_kind() -> str:
    """What the fleet is pinned to: 'local-ca', 'self-signed', 'pki' or 'none'.

    Reported rather than inferred, because the three behave differently: only
    'local-ca' survives a reissue without re-pinning every agent.
    """
    if not TRUST_FILE.exists():
        return "none"
    try:
        anchor = _load_cert(TRUST_FILE.read_bytes())
    except Exception:    # noqa: BLE001
        return "none"
    ca_cert = _load_ca_cert()
    if ca_cert is not None and \
            _sha256_fingerprint(anchor) == _sha256_fingerprint(ca_cert):
        return "local-ca"
    if anchor.subject == anchor.issuer and CERT_FILE.exists():
        try:
            leaf = _load_cert(CERT_FILE.read_bytes())
        except Exception:    # noqa: BLE001
            return "self-signed"
        if leaf.subject == leaf.issuer:
            return "self-signed"
    return "pki"


def reissue_server_cert(hostnames=None, ips=None, days=LEAF_DAYS) -> dict:
    """Issue a fresh server certificate FROM THE LOCAL CA and install it.

    The SAN covers localhost/127.0.0.1 plus the given names and addresses. The CA
    is created on first use.

    WHAT CHANGED, AND WHY IT MATTERS TO EVERY AGENT: this used to mint a
    self-signed leaf and then write `trust.crt = that leaf`. The leaf WAS the
    trust anchor, so the fleet pinned it, and every reissue invalidated every pin
    simultaneously -- by design, not by accident. Widening a SAN meant an outage
    on every host at once; it happened, and enrolment failed 0/4 against a
    mismatch the repair itself had introduced.

    Now trust.crt is the CA. Reissuing the leaf leaves every pin valid, so this
    function stops being dangerous to call.

    One migration cost, once: an install whose agents are pinned to the OLD
    self-signed leaf still has to be re-pinned when it first moves to the CA,
    because the anchor genuinely changes. After that, never again. Callers say so
    -- see the Done message in `sysiblectl certs --fix`.

    Does NOT restart uvicorn; the caller does that once the files are in place.
    """
    from datetime import timedelta
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    ensure_local_ca()
    ca_cert, ca_key = _load_ca()
    if ca_cert is None or ca_key is None:
        raise RuntimeError(
            "the local CA could not be created or read at %s" % ca_cert_path())

    san = _san_entries(hostnames, ips)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = key.public_key()
    now = _utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "sysible-controller")]))
        .issuer_name(ca_cert.subject)
        .public_key(pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        # Spelled out because a leaf with no KeyUsage/EKU is accepted by some
        # clients and refused by others, and "works in curl, fails in the agent"
        # is the worst possible way to find that out.
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_encipherment=True,
            content_commitment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                       critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier
                       .from_issuer_public_key(ca_cert.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    _backup_if_exists(CERT_FILE)
    _backup_if_exists(KEY_FILE)
    _backup_if_exists(TRUST_FILE)
    # Key first, then cert, then the anchor — each atomic (temp+fsync+replace),
    # so a crash mid-reissue cannot leave a truncated pair that fails the restart.
    _write_key_file(KEY_FILE, key_pem)
    # SERVE THE CHAIN, not a bare leaf. install_certificate() has always written
    # leaf+chain here "so uvicorn presents the whole chain to connecting
    # clients"; this path wrote the leaf alone, so a client holding the CA could
    # still verify but a client that had to BUILD the path had nothing to build
    # it from. Sysible Connect reported it exactly:
    #
    #   certificate verify failed: unable to get local issuer certificate
    #
    # Its trust-on-first-use pins the certificate it is served, which worked for
    # years because that certificate was self-signed and so was its own issuer.
    # A CA-signed leaf alone is not verifiable by anything that does not already
    # hold the CA, and nothing on the wire said where to get it.
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    _atomic_write(CERT_FILE, cert_pem.rstrip(b"\n") + b"\n" + ca_pem.rstrip(b"\n") + b"\n", 0o644)
    # THE ANCHOR IS THE CA, not the leaf. This one line is the whole point.
    _atomic_write(TRUST_FILE, ca_pem, 0o644)
    return _cert_metadata(cert)


# The old name. Kept because the standalone Controller repo, the installer and
# several tests call it, and because an alias is cheaper than a rename nobody
# benefits from -- but it no longer produces a self-signed certificate, so new
# code should say reissue_server_cert().
regenerate_self_signed = reissue_server_cert


def bootstrap_first_cert(extra_hosts=()) -> bool:
    """Mint the CA and the first server certificate, if there is none.

    Called from docker/entrypoint.sh on container start. Returns True if it
    issued something, False if a certificate was already there -- it NEVER
    rotates an existing one, because an agent is pinned to what is already in
    this directory.

    This exists so the SAN is decided in exactly ONE place. The entrypoint used
    to mint the first certificate itself with `openssl req -addext
    subjectAltName=...`, building that list in shell, while every later reissue
    built it in Python from required_cert_addresses(). Two lists, maintained
    separately, and they drifted: the shell one did not carry the compose
    service alias `controller`, so Sysible Connect could not reach the
    controller it was co-located with, and the error -- "certificate is not
    valid for 'controller'" -- took days to find because every probe used
    `curl -k`, which skips exactly that check.
    """
    if CERT_FILE.exists() and KEY_FILE.exists():
        # Still make sure an anchor exists; a pre-CA install has one already.
        ensure_trust_file_exists()
        return False

    from backend.agent_bundle import IN_STACK_NAMES, detect_local_ips

    hosts = [socket.gethostname()]
    hosts += [n for n in IN_STACK_NAMES if n not in hosts]
    for h in extra_hosts:
        h = (h or "").strip()
        if h and h not in hosts:
            hosts.append(h)
    try:
        ips = list(detect_local_ips())
    except Exception:    # noqa: BLE001 - never block a first start on this
        ips = []

    reissue_server_cert(hostnames=hosts, ips=ips)
    return True


def ensure_trust_file_exists() -> bool:
    """Make sure trust.crt exists, preferring the CA over the leaf.

    Upgrade path for controllers set up before trust.crt existed. The order
    matters:

      1. The local CA, when there is one. It is the right anchor -- it keeps
         working across every later leaf.
      2. Otherwise the leaf, which is what a pre-CA controller's agents are
         pinned to anyway. Copying it here does not make things worse; it
         records the anchor that is already in force.

    Writing the leaf when a CA exists would QUIETLY DOWNGRADE a migrated
    controller back to leaf-pinning, and the next reissue would strand the fleet
    again -- so the CA is checked first, deliberately.

    No-op once trust.crt exists. Returns True if it created the file.
    """
    if TRUST_FILE.exists():
        return False
    if ca_cert_path().exists():
        shutil.copy2(ca_cert_path(), TRUST_FILE)
        os.chmod(TRUST_FILE, 0o644)
        return True
    if CERT_FILE.exists():
        shutil.copy2(CERT_FILE, TRUST_FILE)
        os.chmod(TRUST_FILE, 0o644)
        return True
    return False


def get_tls_info() -> dict:
    """Metadata about whatever cert is currently in front of uvicorn,
    for the Sysible Settings TLS section to display - never returns key
    material."""
    ensure_trust_file_exists()

    if not CERT_FILE.exists():
        return {"installed": False}

    blocks = _split_pem_blocks(CERT_FILE.read_bytes(), "CERTIFICATE")
    if not blocks:
        return {"installed": False}

    leaf = _load_cert(blocks[0])
    info = _cert_metadata(leaf, chain_length=len(blocks) - 1)
    info["installed"] = True
    info["has_trust_file"] = TRUST_FILE.exists()
    return info


def trust_bundle_bytes() -> bytes:
    """Current trust.crt content, for the "Download Trust Certificate"
    button - the file an admin hands to GUI machines/agents that were
    enrolled before this cert was installed, so they can refresh their
    pinned copy by hand (new agent bundles pick this up automatically -
    see backend/agent_bundle.py)."""
    ensure_trust_file_exists()
    if not TRUST_FILE.exists():
        raise FileNotFoundError("No trust certificate installed yet.")
    return TRUST_FILE.read_bytes()


def restart_backend(delay_seconds: float = 1.5):
    """Restarts the sysible-backend systemd service so uvicorn picks up
    the newly-installed cert/key - it only reads --ssl-certfile/
    --ssl-keyfile once, at process start, there's no dynamic reload.
    The backend runs as root (see install_sysible.sh's systemd unit,
    User=root) so it's allowed to call this on itself.

    The restart is scheduled in a *transient* systemd unit via
    systemd-run, NOT run directly from this process. That matters: a
    plain `systemctl restart sysible-backend` spawned from here runs
    inside sysible-backend's own cgroup, so when systemd tears the
    service down (KillMode=control-group, the default) it kills the
    restarter mid-flight along with everything else in the cgroup. That
    can abort the restart before the start half completes, leaving the
    controller stopped - and because a clean stop doesn't trip
    Restart=always, it stays down (the 'HTTPSConnectionPool / failed to
    establish a new connection' symptom after a cert regen). A
    systemd-run timer fires from PID 1's own scope, outside our cgroup,
    so it survives the teardown and always brings the service back.

    Runs in a background thread after a short delay so the HTTP response
    for the request that triggered this has a chance to flush back to
    the caller before the process serving it gets killed."""

    def _do_restart():
        time.sleep(delay_seconds)
        # Containers have no systemd. When we run under supervisord (the Docker
        # image), bounce the backend via supervisorctl instead — it restarts the
        # program from PID 1's scope, the same "survives our own teardown"
        # property the systemd-run timer gives on a native host. Detected by the
        # SYSIBLE_CONTAINER marker the entrypoint exports (falls back to
        # /.dockerenv). If supervisorctl isn't reachable we fall through to the
        # systemd path below, so a non-supervised container still degrades safely.
        if os.getenv("SYSIBLE_CONTAINER") == "1" or os.path.exists("/.dockerenv"):
            try:
                rc = subprocess.call(
                    ["supervisorctl", "restart", "backend"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if rc == 0:
                    return
            except (FileNotFoundError, OSError):
                pass
        # Transient timer, detached from this service's cgroup, so the
        # restart survives sysible-backend being killed. --collect reaps
        # the unit once it's done; --on-active gives a beat for the
        # response to flush even if delay_seconds was trimmed.
        try:
            rc = subprocess.call(
                [
                    "systemd-run",
                    "--collect",
                    "--on-active=1",
                    "--timer-property=AccuracySec=100ms",
                    "systemctl", "restart", SERVICE_NAME,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if rc == 0:
                return
        except (FileNotFoundError, OSError):
            pass
        # Fallback for hosts without systemd-run: at least detach into a
        # new session so the client isn't a direct child of uvicorn.
        try:
            subprocess.Popen(
                ["systemctl", "restart", SERVICE_NAME],
                start_new_session=True,
            )
        except OSError:
            pass

    # NOT a daemon thread, and that is the whole point.
    #
    # The restart is deferred so the HTTP response for the request that caused it
    # can flush before uvicorn is killed. That is right when this is called from
    # the serving process -- and fatal when it is called from a one-shot one.
    #
    # `sysiblectl certs --fix` runs cert_health.repair() through `docker exec`:
    # a tiny script that calls repair(), prints four lines and exits. A daemon
    # thread is killed the instant the interpreter exits, so the sleep above
    # never finished and `supervisorctl restart backend` was NEVER REACHED. The
    # command reissued the certificate, re-pinned SLEP, announced "the Controller
    # is restarting to serve it" -- and nothing restarted. Its own verification
    # then caught the mismatch and said so, correctly, for twenty seconds of
    # polling, which is how this was found: an honest check in front of a restart
    # that could not happen.
    #
    # Non-daemon costs the serving process nothing: that process is not exiting,
    # so there is nothing to join. In a one-shot process Python joins it at exit,
    # which is exactly the wait that was missing.
    threading.Thread(target=_do_restart, daemon=False).start()


# Where the on-host agent pins the controller's cert (see agent_bundle.py's
# _CERT_INSTALL_PATH / run_agent.sh) and the local self-agent's service name.
_AGENT_PINNED_CERT = "/etc/sysible/controller.crt"
_AGENT_SERVICE = "sysible-agent"


def _local_agent_installed() -> bool:
    """Is this controller's own agent on this box?

    Its own function so a test can answer it without monkeypatching
    os.path.exists, which is a module-wide change: the first attempt at that
    recursed into its own replacement, and the broad `except` below swallowed the
    RecursionError and returned False -- a test that silently exercised nothing.
    """
    if os.path.exists("/opt/sysible-agent/agent.py"):
        return True
    try:
        import subprocess
        return subprocess.run(
            ["systemctl", "is-enabled", f"{_AGENT_SERVICE}.service"],
            capture_output=True, text=True, timeout=5).returncode == 0
    except Exception:    # noqa: BLE001 - no systemd, not installed
        return False


def _bounce_local_agent() -> None:
    """Restart the local agent so it re-handshakes. Best-effort, and detached so
    it is not a child of this service. Separate from the caller so a test does
    not have to spawn systemctl to exercise the pinning."""
    try:
        import subprocess
        subprocess.Popen(["systemctl", "restart", f"{_AGENT_SERVICE}.service"],
                         start_new_session=True)
    except Exception:    # noqa: BLE001 - no systemd, no such unit
        pass


def refresh_local_agent_trust() -> bool:
    """Re-trust the controller's OWN agent after its TLS cert changed.

    Under the old self-signed scheme a leaf could not be rotated without
    invalidating every pin (OpenSSL rejects any depth-0 self-signed cert that is
    not byte-identical to the pinned one), so the instant the controller reissued
    its cert the local self-agent's pinned copy went stale and the controller
    dropped out of its own fleet -- "regenerate killed the controller
    enrollment". Since that agent is on THIS box, it can be fixed in place.

    WHAT IT WRITES IS THE TRUST ANCHOR, NOT THE LEAF. It used to copy
    CERT_FILE, which was right only while the anchor WAS the leaf. Pinning a
    CA-issued leaf as a trust store does not work at all: the leaf is not
    self-signed and cannot anchor itself, so OpenSSL looks for its issuer, does
    not find it, and fails with "unable to get local issuer certificate" -- which
    would have recreated the very bug this function exists to prevent, on the
    controller's own agent, the first time anyone migrated.

    Writing the anchor also makes this idempotent under the CA: the anchor does
    not change when the leaf is reissued, so the copy is a no-op and the agent
    does not need bouncing at all. It is bounced anyway, because the leaf DID
    change and a running agent holding an open connection should re-handshake.

    Best-effort and local-only. Remote agents need nothing after an ordinary
    reissue now; they need re-pinning exactly once, when an install first moves
    off a self-signed leaf onto the CA. Returns True if a local agent was found
    and its trust refreshed.
    """
    agent_here = _local_agent_installed()
    if not agent_here or not CERT_FILE.exists():
        return False
    try:
        anchor = trust_bundle_bytes()        # the CA, or a legacy leaf anchor
    except Exception:    # noqa: BLE001 - no anchor at all; nothing safe to pin
        return False
    if not anchor.strip():
        return False
    try:
        os.makedirs(os.path.dirname(_AGENT_PINNED_CERT), exist_ok=True)
        _atomic_write(Path(_AGENT_PINNED_CERT), anchor, 0o644)
    except Exception:
        return False
    # Bounce the local agent so it reloads the refreshed pin and reconnects. The
    # backend is restarting in parallel; the agent retries until it's back, so a
    # brief overlap is harmless. Detached so this isn't a child of either service.
    _bounce_local_agent()
    return True
