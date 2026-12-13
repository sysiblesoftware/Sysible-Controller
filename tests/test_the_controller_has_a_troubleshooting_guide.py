"""The Controller documents the faults it is known to produce.

The symptoms were recorded all along, in the docstrings of this suite, because
each fix was written against the report that caused it -- "Reported as 'I have
turned on the firewall multiple times but it's still...'", "Fleet Query says a
package is absent on Arch whatever is installed". Authoritative, because a test
fails when the behaviour regresses; and invisible, because nobody reading a
console goes looking in `tests/`.

docs/TROUBLESHOOTING.md is keyed on the MESSAGE rather than on the fix. This
guards that it exists, stays reachable from the guide, and does not rot into a
set of headings with nothing to run.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "TROUBLESHOOTING.md"


def test_it_exists():
    assert GUIDE.exists(), "the Controller ships no troubleshooting guide"


def test_it_is_substantial_and_has_commands_to_run():
    text = GUIDE.read_text(encoding="utf-8")
    assert len(text) > 2000, "too thin to be a troubleshooting guide"
    assert text.count("###") >= 8, f"only {text.count('###')} entries"
    assert text.count("```") >= 4, "almost nothing to run"


def test_it_leads_with_the_command_that_explains_the_most():
    """A certificate the agents do not trust looks like twenty different
    problems, so `certs` comes before anything about enrollment."""
    text = GUIDE.read_text(encoding="utf-8")
    assert "sysiblectl certs" in text
    assert text.index("sysiblectl certs") < text.index("## Firewall")


def test_the_guide_points_at_it():
    assert "TROUBLESHOOTING" in (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8"), \
        "docs/GUIDE.md never mentions it, so nobody finds it"


def test_every_link_resolves():
    """A broken link here is read by someone who is already stuck."""
    broken = [m.group(1) for m in
              re.finditer(r"\[[^\]]+\]\(([^)]+)\)", GUIDE.read_text(encoding="utf-8"))
              if not m.group(1).startswith(("http://", "https://", "#", "mailto:"))
              and not (GUIDE.parent / m.group(1).split("#")[0]).resolve().exists()]
    assert not broken, broken
