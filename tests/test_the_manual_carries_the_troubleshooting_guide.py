"""The shipped manual carries the troubleshooting guide, and cannot go stale.

The console's left rail opens Sysible_Controller_Documentation.html
(/api/docs/view). That is where an operator who is already stuck looks, and the
troubleshooting guide lived only as Markdown in the repository -- the one place
they will not look.

NOT COPIED BY HAND. Two copies of the same advice drift, and the Markdown is the
one people edit. tools/render_troubleshooting.py owns exactly one section of the
manual, between markers, and `--check` fails when the manual no longer matches
the Markdown. That is what makes this a guard rather than a snapshot: edit the
guide, forget to re-render, and the suite says so instead of the console quietly
describing last month's product.

(The manual's own footer credits "tools/generate_docs.py", which is in neither
repository nor in either repository's history. The rest of the document is
therefore hand-maintained in practice; this script deliberately does not try to
regenerate it, and touches nothing outside its markers.)

Run: pytest tests/test_the_manual_carries_the_troubleshooting_guide.py
"""
import importlib.util
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "render_troubleshooting.py"
MANUAL = ROOT / "Sysible_Controller_Documentation.html"
SOURCE = ROOT / "docs" / "TROUBLESHOOTING.md"


def _module():
    spec = importlib.util.spec_from_file_location("render_troubleshooting", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_renderer_ships():
    assert SCRIPT.exists(), "the manual's troubleshooting section has no generator"


def test_the_manual_matches_the_markdown():
    """The guard. A stale manual is worse than none: it is read as current."""
    r = subprocess.run([sys.executable, str(SCRIPT), "--check"],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert r.returncode == 0, (
        "the shipped manual no longer matches docs/TROUBLESHOOTING.md.\n"
        "Run: python3 tools/render_troubleshooting.py\n" + r.stderr)


def test_the_section_is_in_the_shipped_file():
    html = MANUAL.read_text(encoding="utf-8")
    assert 'id="troubleshooting"' in html, "the manual has no troubleshooting section"
    assert "BEGIN troubleshooting" in html and "END troubleshooting" in html


def test_the_contents_links_to_it():
    """A section nobody can find from the top is a section nobody reads."""
    html = MANUAL.read_text(encoding="utf-8")
    assert '<a href="#troubleshooting">21. Troubleshooting</a>' in html
    toc = html[html.index('<div class="toc">'):]
    assert toc.index("#troubleshooting") < toc.index("</div>"), \
        "the entry is not inside the table of contents"


def test_running_it_again_changes_nothing(tmp_path):
    """It is run by hand, so it has to be safe to run twice.

    ON A COPY. The first version of this invoked the renderer against the real
    checkout, which meant the test REPAIRED a stale manual as a side effect --
    so whether test_the_manual_matches_the_markdown passed depended on which
    test pytest happened to run first. A test that silently fixes the thing it
    is meant to be checking is worse than no test.
    """
    work = tmp_path / "repo"
    (work / "tools").mkdir(parents=True)
    (work / "docs").mkdir()
    (work / "tools" / SCRIPT.name).write_bytes(SCRIPT.read_bytes())
    (work / "docs" / SOURCE.name).write_bytes(SOURCE.read_bytes())
    (work / MANUAL.name).write_bytes(MANUAL.read_bytes())
    script = work / "tools" / SCRIPT.name

    first = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, cwd=str(work))
    assert first.returncode == 0, first.stderr
    once = (work / MANUAL.name).read_bytes()
    second = subprocess.run([sys.executable, str(script)], capture_output=True,
                            text=True, cwd=str(work))
    assert second.returncode == 0, second.stderr
    assert (work / MANUAL.name).read_bytes() == once, "a second run rewrote the manual"
    assert once == MANUAL.read_bytes(), \
        "rendering into a clean copy differs from what is committed"


def test_it_touches_nothing_outside_its_markers():
    """97% of the manual is embedded screenshots and the rest is hand-written.
    The renderer owns one section and must leave every other byte alone."""
    mod = _module()
    html = MANUAL.read_text(encoding="utf-8")
    b, e = mod.BEGIN, mod.END
    outside = html[:html.index(b)] + html[html.index(e) + len(e):]
    rebuilt = mod.splice(html, mod.build_section(SOURCE.read_text(encoding="utf-8")))
    rebuilt_outside = rebuilt[:rebuilt.index(b)] + rebuilt[rebuilt.index(e) + len(e):]
    assert outside == rebuilt_outside


# ------------------------------------------------- the converter's one trap

def test_a_shell_comment_in_a_code_block_is_not_a_heading():
    """The guide contains `# on the managed host, not the Controller` inside a
    bash block. A converter that is not fence-aware turns that comment into a
    chapter -- and this guide has several."""
    mod = _module()
    out = mod.markdown_to_html("```bash\n# not a heading\nls\n```\n")
    assert "<h3>" not in out and "<h4" not in out, out
    assert "# not a heading" in out


def test_the_real_guide_does_not_grow_a_heading_from_a_comment():
    mod = _module()
    out = mod.markdown_to_html(SOURCE.read_text(encoding="utf-8"))
    assert "on the managed host" not in out.replace("<pre><code>", "\x00").split("\x00")[0], \
        "a comment escaped its code block"
    for frag in ("<h3># ", "<h4 class=\"sym\" id=\"ts-\">#"):
        assert frag not in out


def test_markup_in_the_source_cannot_become_markup_in_the_manual():
    """The guide quotes `<cmd>` and `{{.Image}}`; neither may reach the page as
    a tag."""
    mod = _module()
    out = mod.markdown_to_html("Run `docker inspect <c> --format '{{.Image}}'` first.\n")
    assert "&lt;c&gt;" in out and "<c>" not in out


def test_a_repository_link_keeps_its_words_and_loses_its_href():
    """A relative link points at a file in the checkout, which means nothing to
    someone reading this from the console."""
    mod = _module()
    out = mod.markdown_to_html("See [GUIDE.md](GUIDE.md) and [docs](https://example.com).\n")
    assert 'href="GUIDE.md"' not in out and "GUIDE.md" in out
    assert 'href="https://example.com"' in out
