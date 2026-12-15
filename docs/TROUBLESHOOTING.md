# Troubleshooting Sysible Controller

Keyed on what you saw, because that is what you have when something goes wrong.
Every entry is a fault that happened on a real fleet.

See also: [GUIDE.md](GUIDE.md) · [BACKUP_RESTORE.md](BACKUP_RESTORE.md) ·
[platform-wide troubleshooting](https://github.com/sysiblesoftware/sysible-linux-operations-platform/blob/main/docs/TROUBLESHOOTING.md)

---

## Triage

```bash
sysiblectl status controller     # container + console probe
sysiblectl certs                 # run this FIRST when hosts enrol and never register
sysiblectl logs controller 400
journalctl -u sysible-agent -n 200    # on the managed host, not the Controller
```

`sysiblectl certs` is the first command for anything involving agents, because a
certificate the agents do not trust produces symptoms that look like twenty
different problems.

---

## Agents and enrollment

### A host enrols and never registers

Almost always the certificate. The Controller serves a cert that must cover
**every address the platform publishes**, including the compose service alias
the stack dials internally — not just the address you typed.

```bash
sysiblectl certs            # audits the wire, not just the files on disk
sysiblectl certs --fix      # reissue and re-pin all three copies
```

`--fix` re-pins the new agent bundle, SLEP, and this host's own agent, and then
proves the new certificate is actually on the wire — a reissue that did not
reach the listener is the failure mode this exists to catch.

### "The audit says my pin is broken and it is not"

A pin that **is the CA** is correct. An older audit called that broken, forever,
because it compared the pinned bytes with the served leaf. If the audit is
current and still complains, read which of the three pinned copies it names.

### Rotating the certificate used to break every agent at once

It does not any more: the Controller has a local CA, so a leaf rotation does not
strand agents that pinned the previous leaf. If you are on an older build and
all agents dropped at once after a reissue, that is this, and `certs --fix` is
the repair.

### The agent loops on a traceback, or restarts forever

An agent nobody can fix by restarting must stop rather than restart forever. An
agent that cannot connect says so **once**. If you see a restart loop:

```bash
journalctl -u sysible-agent -n 200
```

An **enrollment the Controller refuses** is not retried forever either — if the
agent gave up, the message says why it was refused, and retrying the same
credentials will not change it.

### The agent's output is not in `journalctl`

It is now. On older builds the agent's output did not reach the unit's journal
at all, so `journalctl -u sysible-agent` looked healthy while the agent was
failing. If the journal is empty but the agent is clearly misbehaving, you are
on such a build.

### Every agent went unreachable at once after the controller's host rebooted

A reboot can hand the Controller's host a new DHCP lease. Every agent already
enrolled has **one** address written into `/opt/sysible-agent/sysible_agent.env`
as `SYSIBLE_CONTROLLER=`, and no second candidate to fall back to, so when that
address stops answering they all fail at TCP at once. All of them going quiet
together is the signature: one change on the Controller, not many failures on
the hosts.

Confirm it on any one host:

```
grep SYSIBLE_CONTROLLER /opt/sysible-agent/sysible_agent.env
journalctl -u sysible-agent -n 50
```

**The fastest fix is to give the Controller's host that address back** — a static
address or a DHCP reservation. The whole fleet returns on its own with no
per-host work, and the pinned certificates still match, because they were issued
for that address. Check with `sysiblectl certs`.

**Two things that look like they fix this and do not.** *Migrate* queues a
re-point task per host, and an agent collects tasks by polling the Controller —
these agents cannot poll, so the tasks are never read. *Repair agent trust* does
go over SSH, but it pushes the trust anchor and restarts the service; it never
rewrites `SYSIBLE_CONTROLLER`. If you must keep the new address, the working
route is `sudo ./migrate_agent.sh https://NEW-IP:9000` on each host, from the
enrollment bundle, over SSH or Ansible — identity is kept and they re-attach —
or re-enrolling each host from the console, which SSHes in and rewrites the env.

**What the Controller does on its own, and what it cannot.** It watches which
address the fleet actually dials it at, and once an address has been reached
enough times, by enough different hosts, over a long enough window, it reissues
its TLS certificate for that address and rewrites its own configuration.
**Settings → Controller** then says so, naming both addresses.

That cannot help the case above. The evidence it needs can only come from agents
that can still reach it, and when the whole fleet is pinned to one dead literal
IP, none can. So it has nothing to move to — and in that case the panel says
exactly that: *Nothing is reaching this controller at `<address>`*, with how many
agents are pointed at it. Treat that as the signal to do one of the two things
above; it will not clear by itself, and it does not mean the Controller is down.

Half of a repair that *does* happen is still not automatic. Agents enrolled
before a move keep dialling the old address: the move changes what the
Controller advertises to the next host, not what is already installed on the
ones you have. Repoint them with `migrate_agent.sh`, or pin the address.

If the panel says the Controller **could not** move itself, the certificate
reissue failed and it deliberately left the address alone — a Controller that is
unreachable can be recovered, one that is reachable but untrusted looks like an
attack. It is still advertising the old address, so new enrollments will be given
an address nobody can reach. Fix the certificate (**Settings → TLS / Certificates**,
or `sysiblectl certs --fix`) or set the address by hand.

The same panel lists every address the fleet is reaching this Controller at, with
the request and peer counts behind each, so the address to pin is the one with
the traffic rather than a guess.

Self-repair can be switched off with `SYSIBLE_ADDRESS_SELF_REPAIR=0`; with it off
the Controller reports the unexpected address, with the evidence, and changes
nothing.

### "An unreachable controller" with no reason

An unreachable Controller must say **why**, once. The reason distinguishes DNS,
TLS and refused-connection, which need three different things done about them.

### A name the rest of the machine resolves, that the Controller does not

The Controller runs in a container and does not share the host's resolver.
`/etc/resolv.conf` on a systemd-resolved host points at a stub on `127.0.0.53`,
which inside the container is the container. The Controller reads
`/run/systemd/resolve/resolv.conf` — the real upstreams — for exactly this
reason. A name only the host resolves is this.

You can also give the Controller names it cannot resolve, rather than fighting
DNS.

---

## Firewall

### "I have turned on the firewall multiple times but it's still off"

Reported in those words. Two separate faults produced it:

- **A firewall that failed to start was reported as "no firewall"** — so the
  Enable button appeared to do nothing, when in fact the service had tried and
  failed. The error is now reported instead of the absence.
- **A host carrying both firewalld and ufw.** They must not both be enabled on
  one host. If both are installed, enabling one can leave the other reporting.

```bash
systemctl status firewalld ufw     # on the managed host
```

### Hosts shown in red as "enabled but …" that were up the whole time

A reporting fault, not a firewall fault. Check the host directly before
changing anything.

### A firewall rule changed the tool's configuration

A rule spec may describe a rule. It may not reconfigure the tool. If a spec
appears to have changed the backend's own settings, that is out of contract.

---

## Patching and Fleet Query

### Fleet Query says a package is absent on Arch whatever is installed

Arch hosts answered `—` because the query knew `dpkg`, `rpm` and `zypper` and
not `pacman`. Fixed; if you still see it, the host's Controller is older than
the fix.

### A Fleet Query answered for a host it could not ask

A host nobody could scan must never be counted as a host with nothing to
install. A query that could not reach a host now says so rather than folding it
into the negative answer — which read as "6 of 9 match" when the real answer was
"6 of 7 match and 2 were unreachable".

### "Select all with updates" skipped SUSE hosts that had security patches

zypper's informational exit codes are not failures. An older build read them as
such and dropped those hosts from the selection.

### The patch screen and the dashboard disagree

They must not. If they do, one of them is reading a cached sweep that describes
a different fleet than the one you are looking at.

### An install is running and the host's row cannot be opened

It can now. Open a host while it is still installing and the pane tails what
the command has printed so far, refreshed every few seconds.

This never worked before: the agent ran the command with a single buffered call
and posted the output once, at the end, so there was nothing for the row to
show until the host had finished. On a months-behind machine that is twenty
minutes of spinner with no way to tell a slow transaction from a wedged one.
The agent now reports the tail of each stream while the command runs, over the
outbound channel it already uses.

If the pane says it is waiting and nothing ever appears, that host's agent
predates the feature and will report everything at once when the command
finishes. Agents self-update: a host reporting an older build is sent the
update on its own heartbeat, so this resolves itself without anyone pressing
anything.

What you see while it runs is a TAIL — the last 64 KB of each stream, which is
what fits on a screen and what bounds the cost of reporting it. The full output
replaces it the moment the command finishes, so nothing is lost; the Copy button
on a finished host copies everything.

### A nightly patch run reached 14 of 16 hosts and reported failure

That is not a failed run. Partial reach is reported as partial reach.

---

## Services, processes and the console

### The service picker is empty

An empty service picker must mean "no services", not "I never asked". The
command that lists services now guards on `command -v systemctl` properly — the
old pipeline's `|| echo` never fired, because the exit status belonged to
`sort`, not to `systemctl`.

If a host genuinely has no systemd, the picker says that rather than showing an
empty list.

### A port that was never published looks like a dead app

Check whether the port is published at all before treating a non-answer as a
crashed service.

### Output on screen cannot be copied

Any output the Controller puts on screen has to be copyable; every log and
output pane has a copy button.

### The console does not scroll on a short screen

Fixed — the console scrolls as one window.

---

## Virtual machines

### A VM powers up and down but will not come back

The VM panel could do the first two and not the third. Fixed.

### "Could not open ubuntu-base.qcow2: Permission denied"

Disk permissions on the image. See the SLEP guide's hypervisor section — SLEP
owns provisioning.

### A destroyed VM is still listed

Destroyed VMs are disenrolled from the Controller now. A stale entry from before
that change can be removed by hand.

### `virsh autostart` failed but reported "set to start on boot"

A failed `virsh` call must not report success, and a failed listing is not an
empty hypervisor. Both fixed; both look like "it worked and then did not".

---

## Backup

### `sysiblectl <product> backup` skipped a store

A product can own more than one volume. Verify the archive rather than the exit
code:

```bash
tar tzf <file> | head -40
ls -l <file>          # and check it is not world-readable
```

### Config backup named the wrong fault

A backup that failed for one reason reported another. If the message does not
match what you find, check the volume permissions and free space directly.

---

## Identity

### SLOP SSO dead-ends on a name the Controller already knows

It should not — an SSO identity that matches an existing local account is
reconciled rather than refused.

### `/api/whoami` does not match what you can do

`/api/whoami` reports the identity the guards actually enforce. If it disagrees
with the console, trust `whoami`.

### A managed host refusing an SSH password ended the console session

A host refusing a password is a host problem, not a session problem, and must
not log you out. Fixed.

---

## What to attach when asking for help

```bash
sysiblectl status controller  > status.txt 2>&1
sysiblectl certs              > certs.txt  2>&1
sysiblectl logs controller 500 > logs.txt  2>&1
# on the managed host, if the problem involves one:
journalctl -u sysible-agent -n 500 > agent.txt 2>&1
```

Say which host, and whether it is enrolled, revoked or never registered — those
three produce different symptoms from the same screen.
