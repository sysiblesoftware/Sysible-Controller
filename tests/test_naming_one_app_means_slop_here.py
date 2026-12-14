"""Naming one app on an integrated host does what naming `all` does.

    "I updated but these are still queued"

The update was a no-op. p_all has long collapsed start/stop/restart/update/
rebuild/status to slop on a host where the apps live inside the SLOP project --
so `sysiblectl update all` was right. A NAMED app never went through p_all and got
no such redirect, and on that host there is no per-app checkout to act on, so

    sysiblectl slep update

pulled nothing, built nothing and changed nothing, reporting a product that is
simply not installed here. The console went on running the code it already had,
which is why a fix that had been published, pulled and republished still was not
in front of the operator.

The collapse belongs to the verb and the host, not to how the target was spelled.
"""
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "sysiblectl"
SRC = SCRIPT.read_text(encoding="utf-8")


def _run_slop_covers(cmd: str, product: str, integrated: bool) -> int:
    """Exercise the real function with _apps_are_in_slop stubbed either way."""
    m = re.search(r"^_slop_covers\(\) \{.*?^\}", SRC, re.S | re.M)
    assert m, "_slop_covers is not defined in the script"
    stub = "_apps_are_in_slop() { return %d; }\n" % (0 if integrated else 1)
    prog = stub + m.group(0) + f'\n_slop_covers {cmd} {product}; echo "rc=$?"\n'
    out = subprocess.run(["bash", "-c", prog], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return int(re.search(r"rc=(\d+)", out.stdout).group(1))


# ------------------------------------------------------------ the decision itself

@pytest.mark.parametrize("product", ["controller", "slep", "connect"])
@pytest.mark.parametrize("cmd", ["start", "stop", "restart", "update", "rebuild", "status"])
def test_an_app_verb_on_an_integrated_host_means_slop(product, cmd):
    assert _run_slop_covers(cmd, product, integrated=True) == 0, (cmd, product)


@pytest.mark.parametrize("cmd", ["start", "restart", "update", "status"])
def test_a_split_host_is_left_alone(cmd):
    """Where each app really does have its own checkout, naming it must act on it."""
    assert _run_slop_covers(cmd, "slep", integrated=False) == 1, cmd


@pytest.mark.parametrize("cmd", ["logs", "destroy", "shell", "backup"])
def test_per_app_verbs_are_not_redirected(cmd):
    """logs and destroy still mean something per app -- the same reasoning p_all
    already applies. Redirecting those would make `slep logs` print the gateway's."""
    assert _run_slop_covers(cmd, "slep", integrated=True) == 1, cmd


def test_slop_itself_is_not_redirected():
    """Guards against a redirect that loops or warns about slop meaning slop."""
    assert _run_slop_covers("update", "slop", integrated=True) == 1


# ------------------------------------------------------------ it is actually wired

def test_the_single_product_dispatch_consults_it():
    """p_all had the collapse inline; the named-target branch had nothing. A
    function nobody calls on that branch leaves the original bug in place."""
    # There is more than one `target == all` branch -- destroy has its own, and it
    # is deliberately NOT redirected. Anchor on the general one.
    m = re.search(r'if \[\[ "\$target" == "all" \]\]; then\s*\n\s*p_all "\$cmd"(.*?)\n  fi',
                  SRC, re.S)
    assert m, "the general dispatch no longer has the shape this test reads"
    assert "_slop_covers" in m.group(1), \
        "the named-target branch does not consult _slop_covers:\n" + m.group(1)[:400]


def test_the_redirect_says_what_it_did():
    """Silently acting on something other than what was typed is its own bug."""
    assert "inside the SLOP project, so there is no" in SRC
    assert "Doing '$cmd' on slop instead" in SRC


def test_the_script_still_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


def test_destroy_keeps_its_own_dispatch(client=None):
    """`destroy` has a separate `target == all` branch and must not be redirected:
    destroying slop because somebody typed `slep destroy` would take out the
    gateway, the IdP and the other two apps."""
    m = re.search(r'if \[\[ "\$target" == "all" \]\]; then p_all destroy(.*?)fi', SRC, re.S)
    assert m, "the destroy dispatch changed shape"
    assert "_slop_covers" not in m.group(1), "destroy was redirected to slop"
