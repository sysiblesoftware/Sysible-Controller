"""CSS that is wrong but not loud.

Reported as "the tiles on the System Administration tools page look wrong
compared to the rest of the platform". Three defects, none of which produce an
error anywhere — a browser drops a declaration it cannot parse and renders on:

  1. `align-items: flashback` in four rules. `baseline` is a CSS keyword, and
     commit 4e9ffc7 ("Flashback is the backup client again") renamed it along
     with the product. The declarations were silently discarded, so those flex
     rows lost their intended alignment.

  2. `var(--ambert)` — a typo'd twin of `--amber`, defined once in the default
     :root. It RESOLVED, so nothing looked broken in the default skin. But
     `--amber` is deliberately re-toned per skin (#e0a83b on brand, #b9791a on
     the light "Porcelain" skin, darkened for contrast on white) and `--ambert`
     never was. Every amber consumer — the Distro Subscription tile icon
     included — stayed on the dark-skin yellow in every skin, which on Porcelain
     is light yellow on a light background.

  3. `var(--accent-line)` used by two rules and defined by none, so their
     border-color was dropped.

A stylesheet cannot fail a build, so these checks are the only thing standing
between a token typo and a tile that looks wrong on one skin for months.
"""
import re
from pathlib import Path

import pytest

CSS_PATH = Path(__file__).resolve().parents[1] / "webgui/frontend/src/styles.css"
CSS = CSS_PATH.read_text(encoding="utf-8")

DEFINED = set(re.findall(r'(--[a-zA-Z0-9_-]+)\s*:', CSS))
USED = set(re.findall(r'var\(\s*(--[a-zA-Z0-9_-]+)', CSS))


def test_every_custom_property_used_is_defined():
    """A var() with no definition and no fallback makes the whole declaration
    invalid, and the browser drops it without a word."""
    missing = sorted(v for v in USED - DEFINED if f"var({v}," not in CSS)
    assert not missing, (
        "these custom properties are used but never defined, so every rule "
        f"using them loses that declaration: {missing}"
    )


# Properties whose values are a closed set of keywords. A product name, a typo
# or a stray word here is invalid and silently discarded.
KEYWORD_PROPS = {
    "align-items": {"normal", "stretch", "center", "start", "end", "flex-start",
                    "flex-end", "baseline", "first baseline", "last baseline",
                    "safe center", "unsafe center", "self-start", "self-end",
                    "inherit", "initial", "unset", "revert"},
    "justify-content": {"normal", "flex-start", "flex-end", "center", "start",
                        "end", "left", "right", "space-between", "space-around",
                        "space-evenly", "stretch", "inherit", "initial", "unset"},
    "vertical-align": {"baseline", "sub", "super", "text-top", "text-bottom",
                       "middle", "top", "bottom", "inherit", "initial", "unset"},
    "text-align": {"left", "right", "center", "justify", "start", "end",
                   "match-parent", "inherit", "initial", "unset"},
}


@pytest.mark.parametrize("prop", sorted(KEYWORD_PROPS))
def test_keyword_properties_only_use_real_keywords(prop):
    bad = []
    for m in re.finditer(rf'\b{re.escape(prop)}\s*:\s*([^;}}]+)', CSS):
        val = m.group(1).strip()
        if val.startswith("var("):
            continue
        if val not in KEYWORD_PROPS[prop]:
            line = CSS[:m.start()].count("\n") + 1
            bad.append(f"line {line}: {prop}: {val}")
    assert not bad, (
        f"invalid {prop} values — the browser discards these declarations "
        f"silently:\n  " + "\n  ".join(bad)
    )


def _series(name):
    """(stem, number) for a token carrying exactly one run of digits, else None.

    --ramp3 -> ("--ramp#", 3) and --ramp3-bg -> ("--ramp#-bg", 3), so the step
    colour and its tint are two SEPARATE series rather than one with each number
    appearing twice. The digit run is matched wherever it sits, not only at the
    end: --ramp3-bg's number is in the middle, and keying off the suffix would
    leave those five tokens unexempted — which is exactly the shape that made
    this function necessary.

    Exactly one run, so a token with two numbers in it is not treated as a step
    of anything; there are none today and guessing which number indexes the
    series would be a worse answer than declining to.
    """
    runs = re.findall(r"[0-9]+", name)
    if len(runs) != 1:
        return None
    return (re.sub(r"[0-9]+", "#", name), int(runs[0]))


# The ordered steps a scale's names can end in, smallest first. A SCALE is a
# deliberate series exactly as --ramp1..5 is -- its members are MEANT to be
# spelled alike -- but its steps are words, so _series (which keys on digits)
# cannot see them. Without this, --fs-xl and --fs-xs read as a one-character
# typo of each other, which is the one thing a type scale guarantees.
_STEPS = ("xs", "sm", "md", "lg", "xl", "2xl", "3xl", "pill")


def _scale_step(name):
    """(stem, step index) for a token ending in a scale step, else None."""
    stem, _, suffix = name.rpartition("-")
    if not stem or suffix not in _STEPS:
        return None
    return (stem, _STEPS.index(suffix))


# A pair that is deliberate and cannot be spelled apart. --accent2 is what all
# five of the platform's surfaces call the second brand colour; renaming it
# here alone would trade a test failure for a real inconsistency.
_DELIBERATE_PAIRS = {("--accent", "--accent2")}


def test_no_custom_property_is_a_typo_of_another():
    """--ambert vs --amber. The typo RESOLVED, which is why it survived: it was
    defined once in the default scope and simply never re-toned per skin, so it
    pinned every consumer to one skin's colour.

    A deliberate numbered series is exempt: --ramp1 and --ramp2 differ by one
    character BY DESIGN, and the whole point of a ramp is that its steps are
    spelled alike. The exemption is narrow — same stem, both ending in digits —
    so --ambert/--amber, which carry no number, are still caught. The gap check
    below is what keeps the exemption from becoming a hole.
    """
    names = sorted(DEFINED)

    def edit1(a, b):
        if abs(len(a) - len(b)) > 1:
            return False
        if len(a) == len(b):
            return sum(x != y for x, y in zip(a, b)) == 1
        short, long = (a, b) if len(a) < len(b) else (b, a)
        return any(long[:i] + long[i + 1:] == short for i in range(len(long)))

    def same_series(a, b):
        sa, sb = _series(a), _series(b)
        if sa is not None and sb is not None and sa[0] == sb[0]:
            return True
        ca, cb = _scale_step(a), _scale_step(b)
        return ca is not None and cb is not None and ca[0] == cb[0]

    pairs = [(a, b) for i, a in enumerate(names) for b in names[i + 1:]
             if edit1(a, b) and not same_series(a, b)
             and (a, b) not in _DELIBERATE_PAIRS]
    assert not pairs, (
        "these custom properties differ by one character, which is how --ambert "
        f"shadowed --amber for months: {pairs}"
    )


def test_a_numbered_series_has_no_gap():
    """The other half of the exemption above.

    --ramp1..--ramp5 are allowed to differ by one character because they are a
    ramp. That same leniency would wave through --ramp4 when the stylesheet only
    ever defines 1, 2, 3 and 5 — a consumer asking for the missing step gets an
    invalid declaration, dropped in silence, which is the exact failure mode this
    file exists for. A series is only exempt while it is complete.
    """
    series = {}
    for name in DEFINED:
        s = _series(name)
        if s:
            series.setdefault(s[0], set()).add(s[1])
    gaps = {}
    for stem, nums in series.items():
        if len(nums) < 2:
            continue  # --panel-2 beside --panel is a pair of names, not a ramp
        missing = sorted(set(range(min(nums), max(nums) + 1)) - nums)
        if missing:
            gaps[stem] = missing
    assert not gaps, (
        "these numbered token series skip a step, so var() for the missing one "
        f"resolves to nothing and its declaration is dropped: {gaps}"
    )


def test_the_flashback_rename_did_not_reach_css_values():
    """Pinned by name. `baseline` is a CSS keyword and a product name, and a
    global rename of the product hit the keyword in four places."""
    hits = [f"line {CSS[:m.start()].count(chr(10)) + 1}"
            for m in re.finditer(r':\s*flashback\s*[;}]', CSS)]
    assert not hits, (
        f"'flashback' is being used as a CSS value at {hits} — the rename hit "
        "the 'baseline' keyword, not just the product name"
    )


# ---------------------------------------------------------------------------
# A token re-toned for one theme and not the other
# ---------------------------------------------------------------------------
#
# The same shape as defect 2 above, found again and the expensive way -- by
# rendering a report rather than by reading the file.
#
# The light theme darkens --red, --green, --amber and the whole icon ramp "so
# status text/dots read on white". It never darkened --error-text, which is the
# colour EVERY .error-box in this console writes its message in. So the dark
# theme's #f3a9a3 -- a pale pink picked to sit on #1b1f27 -- was being written
# on the pale pink fill of the box, and every failure the Controller reported
# in light mode was close to unreadable. The one message that has to be read.
#
# Checked as contrast rather than as "is it overridden", because the question
# is whether somebody can read it, and a token overridden with another pale
# value would pass the weaker test.

_BOXES = [
    (".error-box", "--error-text"),
    (".ok-box", "--text"),
    (".warn-box", "--text"),
]


# COMMENTS OUT FIRST. The block that defines the dark tokens is introduced by a
# comment explaining the two axes, and that comment names `data-theme="light"`.
# Parsed with the comments in, the dark block reads as a light one and the dark
# theme comes out missing nine tokens -- including the one this is here to
# check. The same class of mistake as a `*/` inside a comment ending it early,
# which has cost this platform a whole stylesheet once already.
_NO_COMMENTS = re.sub(r"/\*.*?\*/", " ", CSS, flags=re.S)


def _theme_tokens(theme):
    """Every --token the given theme resolves to, dark values then light."""
    out = {}
    # Default :root blocks first, then the light overrides on top.
    blocks = []
    for m in re.finditer(r"(:root[^{]*)\{([^}]*)\}", _NO_COMMENTS):
        sel, body = m.group(1), m.group(2)
        is_light = 'data-theme="light"' in sel
        if theme == "light" or not is_light:
            blocks.append((is_light, body))
    for is_light, body in sorted(blocks, key=lambda b: b[0]):
        for name, val in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body):
            out[name] = val.strip()
    return out


def _rgb(value, tokens, depth=0):
    """A colour literal or a var() chain, as (r, g, b) plus alpha."""
    value = value.strip()
    m = re.match(r"var\((--[\w-]+)\)", value)
    if m and depth < 8:
        return _rgb(tokens[m.group(1)], tokens, depth + 1)
    m = re.match(r"#([0-9a-fA-F]{6})$", value)
    if m:
        n = int(m.group(1), 16)
        return (n >> 16 & 255, n >> 8 & 255, n & 255), 1.0
    m = re.match(r"rgba?\(([^)]*)\)", value)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]
        rgb = tuple(int(float(p)) for p in parts[:3])
        return rgb, (float(parts[3]) if len(parts) > 3 else 1.0)
    raise AssertionError(f"cannot read the colour {value!r}")


def _over(fg, alpha, bg):
    return tuple(round(f * alpha + b * (1 - alpha)) for f, b in zip(fg, bg))


def _luminance(rgb):
    def chan(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (chan(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("selector,text_token", _BOXES)
def test_a_report_box_can_be_read_in_both_themes(theme, selector, text_token):
    tokens = _theme_tokens(theme)
    rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", _NO_COMMENTS)
    assert rule, f"{selector} is not defined at all"
    body = rule.group(1)
    fill = re.search(r"background:\s*([^;]+);", body)
    assert fill, f"{selector} has no background"
    panel, _ = _rgb(tokens["--panel"], tokens)
    tint, alpha = _rgb(fill.group(1), tokens)
    behind = _over(tint, alpha, panel)
    ink, _ = _rgb(tokens[text_token], tokens)
    ratio = _contrast(ink, behind)
    assert ratio >= 4.5, (
        f"{theme}: {selector} writes {tokens[text_token]} on "
        f"{'#%02x%02x%02x' % behind} -- {ratio:.1f}:1, under AA. "
        f"--error-text sat at 1.6:1 on white for months this way.")
