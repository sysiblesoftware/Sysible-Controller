import re
from typing import List, Optional

from pydantic import BaseModel, field_validator

# A host record's `user`/`username` and `ip` flow straight into the SSH command
# line (`user@ip` as the ssh destination). A value starting with '-' (or carrying
# shell/option metacharacters) would be parsed by ssh as an option — e.g.
# `-oProxyCommand=...` runs code on THIS controller as root. Validate at ingest so
# such a record can never be stored. `name` is a host key used in URLs/paths.
_SSH_LOGIN_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*\Z")      # no leading '-'
_HOST_ADDR_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._:-]*)?\Z")   # IPv4/IPv6/hostname chars, no leading '-'
_HOST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")

# Public aliases. backend/hosts_file.py reads a hosts file and OFFERS names and
# addresses for enrollment, and every one it offers is posted straight back to
# the route these validators guard. Two independent ideas of "a usable name"
# would mean a screen that proposes a host and an API that then refuses it, with
# nothing to tell the operator which of the two was wrong.
HOST_NAME_RE = _HOST_NAME_RE
HOST_ADDR_RE = _HOST_ADDR_RE


def _validate(pattern, value, field):
    v = (value or "").strip()
    if not pattern.match(v):
        raise ValueError(f"invalid {field}: must match {pattern.pattern}")
    return v


# `relay` is the per-host opt-in for the bastion transport: set it and this host is
# reached THROUGH the jump box (backend.relay.resolve_ssh_proxy) instead of directly.
# Optional because the auto-route allowlist covers the common case — this is for a
# host that needs the relay but doesn't match it.
class AddHostRequest(BaseModel):
    name: str
    ip: str
    user: str = "root"
    environment: str = ""
    relay: Optional[str] = None      # relay opt-in; route this host via the jump box

    @field_validator("name")
    @classmethod
    def _v_name(cls, v): return _validate(_HOST_NAME_RE, v, "name")

    @field_validator("ip")
    @classmethod
    def _v_ip(cls, v):
        # Empty is allowed and means "use the name". Anything else still has to
        # look like an address or a hostname -- the pattern is what keeps a
        # value with shell metacharacters or a leading dash out of an ssh argv.
        v = (v or "").strip()
        return v if not v else _validate(_HOST_ADDR_RE, v, "ip/host")

    @field_validator("user")
    @classmethod
    def _v_user(cls, v): return _validate(_SSH_LOGIN_RE, v, "user")


class ExecRequest(BaseModel):
    cmd: str
    description: Optional[str] = None  # human label for the activity log
    log: bool = True  # False for background/internal reads (e.g. user-list sync)
    become_password: Optional[str] = None  # admin's sudo password for password-sudo hosts (RAM only)
    # An unattended run the controller's own scheduler started. It carries no
    # operator token by design, and the tokenless branch of this route used to
    # write no activity row at all — so a nightly fleet patch left no trace in
    # the feed. Only reachable tokenless from a controller-internal caller
    # (_authorize_exec refuses any other tokenless request), so this cannot be
    # used by a key-holder off the network to forge a schedule.
    scheduled: bool = False


class RepairTrustRequest(BaseModel):
    """One set of credentials, every stranded agent put back on the air.

    Asked for as "there should be a way to do this with a button click since I
    have ssh credentials to all hosts. 1 button click with creds to get
    everything back online", after a cert rotation left a fleet unable to verify
    the controller and the only documented cure was to copy a file onto each
    host by hand.
    """
    username: str = "root"
    password: str
    # Empty means EVERY enrolled agent. Named hosts (host_id or hostname) let an
    # operator retry just the ones that failed, without touching the rest.
    hosts: List[str] = []
    relay: Optional[str] = None      # reach the fleet through a jump box
    # Restarting an agent is a visible act on someone's machine, so it is the
    # caller's choice. Off still rewrites the anchor, which the agent picks up on
    # its own next restart.
    restart_agent: bool = True

    @field_validator("username")
    @classmethod
    def _v_user(cls, v): return _validate(_SSH_LOGIN_RE, v, "username")


class EnrollSSHRequest(BaseModel):
    name: str
    # OPTIONAL. Left empty, the controller connects to the NAME and resolves it
    # the way everything else on the host does -- /etc/hosts, DNS, whatever is
    # configured. Requiring an address meant typing a machine's identity twice
    # on every fleet that already has its names written down somewhere.
    ip: str = ""
    username: str = "root"
    password: str
    environment: str = ""
    relay: Optional[str] = None      # relay opt-in; enroll + manage via the jump box
    # Put the AGENT on the host too, not just the controller's SSH key.
    #
    # Default on, because that is what the console's one-click "Enroll host"
    # has always claimed to do and what an operator means by an enrolled host:
    # health, terminals, updates and config backup all ride the agent, and a
    # host with only a key has none of them. Off is the older behaviour and
    # still a real case -- a box deliberately managed over SSH alone, or one
    # whose agent is installed some other way.
    install_agent: bool = True

    @field_validator("name")
    @classmethod
    def _v_name(cls, v): return _validate(_HOST_NAME_RE, v, "name")

    @field_validator("ip")
    @classmethod
    def _v_ip(cls, v):
        # Empty is allowed and means "use the name". Anything else still has to
        # look like an address or a hostname -- the pattern is what keeps a
        # value with shell metacharacters or a leading dash out of an ssh argv.
        v = (v or "").strip()
        return v if not v else _validate(_HOST_ADDR_RE, v, "ip/host")

    @field_validator("username")
    @classmethod
    def _v_username(cls, v): return _validate(_SSH_LOGIN_RE, v, "username")


class TerminalWriteRequest(BaseModel):
    data: str


class TerminalResizeRequest(BaseModel):
    cols: int
    rows: int
