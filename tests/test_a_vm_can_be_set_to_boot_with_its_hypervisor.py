"""The VM panel could power a VM up and down but not make it come back.

    "This menu needs an option to make the VMs boot at the hypervisor boot"

Reboot the hypervisor and every VM stayed off until somebody pressed start,
because nothing in the panel set libvirt's autostart flag. `virsh autostart` is
the whole mechanism; the panel just had no way to reach it.

It is the first action here that is NOT a power action. The other six do
something to the VM now; this one marks the domain so libvirt starts it at host
boot and changes nothing about the VM today. It is also the first whose virsh
form is two words -- `virsh autostart --disable` -- so the verb sent to the host
and the word printed in the output stop being the same string.

Two things it relies on, both checked elsewhere and worth naming here:
libvirt's own service must be enabled at boot for the flag to mean anything
(the prepare-host step does that), and terraform must not undo it -- the
provider's `autostart` is Optional+Computed and SLEP's generator never sets it,
so an apply records what the host has rather than putting it back.

Run: pytest tests/test_a_vm_can_be_set_to_boot_with_its_hypervisor.py
"""
import re

import pytest

from client import _api_containers as api
from webgui import actions


def _virsh_calls(cmd: str):
    return re.findall(r'virsh ([a-z-]+(?: --[a-z-]+)?) "\$vm"', cmd)


# ---------------------------------------------------- it reaches virsh

def test_turning_autostart_on_runs_virsh_autostart():
    assert _virsh_calls(api.cmd_vm_action("autostart", "arch-lab-1")) == ["autostart"]


def test_turning_it_off_passes_disable():
    """`virsh autostart --disable`. Not a different subcommand -- a flag, which
    is why the verb cannot just be the action's own name."""
    assert _virsh_calls(api.cmd_vm_action("autostart-off", "arch-lab-1")) \
        == ["autostart --disable"]


def test_it_works_across_the_whole_fleet():
    """'all' is the point of the panel: eight VMs, one click, not eight."""
    assert _virsh_calls(api.cmd_vm_action("autostart", "all")) == ["autostart"]


@pytest.mark.parametrize("action,verb", [("autostart", "autostart"),
                                         ("autostart-off", "autostart --disable")])
def test_the_vm_name_reaches_virsh_quoted(action, verb):
    """Unchanged from every other action: the name is shlex-quoted into the loop
    list and reaches virsh only as "$vm", an argument.

    THIS TEST WAS WRONG TWICE before it was right, both times by scanning the
    whole script with a regex:

      * looking for "rm -rf /" anywhere failed on correct code -- a hostile name
        splits into four separate loop VALUES ('a-1;' rm -rf /) that the shell
        iterates and hands to virsh one at a time, executing nothing;
      * looking for every "$vm" also matched the one inside
        echo "== autostart $vm ==", which its own surrounding quotes protect.

    Checking shell quoting by pattern-matching a whole script is the wrong tool.
    Check the call that carries the name."""
    import shlex
    hostile = "a-1; rm -rf /"
    cmd = api.cmd_vm_action(action, hostile)
    listed = re.search(r"for vm in (.*?); do", cmd).group(1)
    assert listed == " ".join(shlex.quote(t) for t in api._split_targets(hostile)), listed
    assert f'virsh {verb} "$vm"' in cmd, cmd
    assert f"virsh {verb} $vm" not in cmd, "the name is unquoted at the virsh call"


def test_an_action_outside_the_allowlist_is_still_refused():
    """The verb is interpolated into the shell, so the allowlist is what keeps
    it safe. Adding a two-word verb must not open a door."""
    for bad in ("autostart --disable; rm -rf /", "autostart;id", "undefine"):
        with pytest.raises(ValueError):
            api.cmd_vm_action(bad, "x")


# -------------------------------------------- it says what it did, readably

@pytest.mark.parametrize("action,word", [("autostart", "autostart"),
                                         ("autostart-off", "autostart off")])
def test_the_summary_says_the_action_not_the_flag(action, word):
    """The output would otherwise read "autostart --disable: 8 VM(s)", which is
    a command line, not a sentence."""
    cmd = api.cmd_vm_action(action, "all")
    assert f'echo "{word}: $n VM(s)' in cmd, cmd[-300:]
    assert "--disable:" not in cmd


def test_a_failure_still_fails_the_run():
    """A transient domain cannot be autostarted and virsh says so. That is a
    real error, not an "already there" -- it must stay red."""
    cmd = api.cmd_vm_action("autostart", "arch-lab-1")
    assert 'rc=1' in cmd and '[ "$st" -eq 0 ]' in cmd


# ------------------------------------------------------- it is in the menu

def test_the_panel_offers_it():
    act = actions._ACTIONS["vm_action"]
    opts = next(p for p in act.params if p.name == "action").options
    assert "autostart" in opts and "autostart-off" in opts, opts


def test_the_option_says_what_it_actually_does():
    """"autostart" alone does not say autostart of WHAT, or when. It is the one
    action here that changes what happens LATER rather than now."""
    act = actions._ACTIONS["vm_action"]
    labels = next(p for p in act.params if p.name == "action").option_labels
    assert "hypervisor boot" in labels["autostart"], labels
    assert "autostart off" in labels["autostart-off"], labels


def test_it_is_not_marked_dangerous():
    """Nothing is destroyed and nothing stops. Warning on it would train the
    operator to click through the warnings that matter -- force-off and reboot."""
    act = actions._ACTIONS["vm_action"]
    danger = next(p for p in act.params if p.name == "action").danger_values or {}
    assert "autostart" not in danger and "autostart-off" not in danger
    assert "destroy" in danger, "the dangerous one must still be marked"
