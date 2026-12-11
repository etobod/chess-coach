"""Plan 029 M4 review: blind mode hides the analysis but keeps a key moment's note box."""

import re
from pathlib import Path

CSS = Path(__file__).resolve().parents[2] / "src" / "chess_coach" / "web" / "static" / "css"


def _split(selector_list):
    """The comma-separated parts of a selector list, commas inside brackets left alone."""
    parts, depth, current = [], 0, ""
    for char in selector_list:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    return parts + [current.strip()]


def _selectors(selector_list):
    """The selectors of a list, with each `:is(...)` group spread into its own entries."""
    found = []
    for part in _split(selector_list):
        group = re.fullmatch(r"(.*?):is\((.*)\)", part, re.DOTALL)
        found += [group.group(1) + inner for inner in _split(group.group(2))] if group else [part]
    return found


def test_blind_keeps_note():
    """Plan 029 M4 review: with the analysis hidden the note box of a flagged key moment stays visible."""
    text = re.sub(r"/\*.*?\*/", "", (CSS / "app.css").read_text(encoding="utf-8"), flags=re.DOTALL)
    hidden = [selector for selectors, body in re.findall(r"([^{}]+)\{([^}]*)\}", text)
              if re.search(r"display\s*:\s*none", body)
              for selector in _selectors(selectors.strip()) if ".game--blind" in selector]
    assert hidden, "no rule hides the analysis in blind mode"
    # Hiding a whole facts section would hide the note inside it.
    whole = [selector for selector in hidden if re.search(r"\.facts(?![\w-])(?!:not\(:has\(> \.note\)\))", selector)
             and not selector.endswith(":not(.note)")]
    assert whole == [], whole
    # In a section with a note, everything but the note is hidden.
    assert ".game--blind .facts:has(> .note) > :not(.note)" in hidden, hidden
