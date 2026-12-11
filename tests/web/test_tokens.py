"""Plan 029 M3: the blunder marks are readable in both themes."""

import re
from pathlib import Path

CSS = Path(__file__).resolve().parents[2] / "src" / "chess_coach" / "web" / "static" / "css"
THEMES = {"dark": r'\[data-theme="dark"\]\s*\{', "light": r'\[data-theme="light"\]\s*\{'}
AA = 4.5


def _block(text, opener):
    """The declarations of the first rule whose selector ends with `opener`."""
    start = re.search(opener, text)
    assert start is not None, opener
    end = text.index("}", start.end())
    return text[start.end():end]


def _theme(name):
    text = (CSS / "tokens.css").read_text(encoding="utf-8")
    block = _block(text, THEMES[name])
    return dict(re.findall(r"(--cc-[\w-]+)\s*:\s*([^;]+);", block))


def _colour(value):
    """(r, g, b, alpha) of a `#rrggbb` or `rgba(...)` value."""
    value = value.strip()
    if value.startswith("#"):
        return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5)) + (1.0,)
    parts = re.fullmatch(r"rgba?\(([^)]*)\)", value)
    assert parts is not None, value
    numbers = [float(part) for part in parts.group(1).split(",")]
    return tuple(numbers[:3]) + ((numbers[3],) if len(numbers) == 4 else (1.0,))


def _over(colour, base):
    """`colour` composited over the opaque `base` by its alpha."""
    alpha = colour[3]
    return tuple(c * alpha + b * (1 - alpha) for c, b in zip(colour[:3], base[:3]))


def _luminance(rgb):
    def channel(value):
        value /= 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(value) for value in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(one, two):
    high, low = sorted((_luminance(one), _luminance(two)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_blunder_text_contrast():
    low = []
    for theme in sorted(THEMES):
        tokens = _theme(theme)
        assert "--cc-blunder-text" in tokens, f"--cc-blunder-text missing in the {theme} theme"
        surface = _colour(tokens["--cc-surface"])
        text = _over(_colour(tokens["--cc-blunder-text"]), surface)
        for background in ("--cc-blunder-soft", "--cc-accent-soft"):
            ratio = _ratio(text, _over(_colour(tokens[background]), surface))
            if ratio < AA:
                low.append(f"{theme}: --cc-blunder-text on {background} is {ratio:.2f}:1")
    assert low == []


def test_blunder_rules_use_text_token():
    text = (CSS / "app.css").read_text(encoding="utf-8")
    for selector in (".facts--blunder .facts__quality", ".moves__move--blunder .moves__badge"):
        rules = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", text)
        assert rules, f"no rule for {selector}"
        colours = [value.strip() for rule in rules
                   for value in re.findall(r"(?<![\w-])color\s*:\s*([^;]+);", rule)]
        assert colours, f"{selector} sets no colour"
        assert colours[-1] == "var(--cc-blunder-text)", (selector, colours)
