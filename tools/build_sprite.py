"""Build a cm-chessboard piece sprite from twelve single-piece SVG files.

Usage: python tools/build_sprite.py <folder with the SVGs> <name pattern> <out.svg> <licence note file>

`<name pattern>` names each file with `{piece}` (k q r b n p) and `{color}`
(the file's own colour word for white and black, e.g. `l`/`d` for the
Wikimedia `Chess_{piece}{color}t45.svg` files: give it as
`Chess_{piece}{color}t45.svg:l:d`). Each piece becomes `<g id="wk">` … in one
SVG whose tile size is the pieces' own view box.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SVG_NS = "http://www.w3.org/2000/svg"
PIECES = "kqrbnp"


def _children(path: Path) -> tuple[list[ET.Element], float]:
    root = ET.parse(path).getroot()
    box = root.get("viewBox")
    size = float(box.split()[2]) if box else float(re.sub(r"[^0-9.]", "", root.get("width", "45")))
    kept = [child for child in root if child.tag.split("}")[-1] not in ("title", "desc", "metadata", "defs")]
    defs = [child for child in root if child.tag.split("}")[-1] == "defs"]
    return defs + kept, size


def build(folder: Path, pattern: str, out: Path, note: str) -> float:
    ET.register_namespace("", SVG_NS)
    name, white, black = pattern.split(":")
    sprite = ET.Element(f"{{{SVG_NS}}}svg")
    tile = None
    for color, word in (("w", white), ("b", black)):
        for piece in PIECES:
            children, size = _children(folder / name.format(piece=piece, color=word))
            tile = size if tile is None else tile
            if size != tile:
                raise ValueError(f"{piece}{word}: view box {size}, expected {tile}")
            group = ET.SubElement(sprite, f"{{{SVG_NS}}}g", {"id": f"{color}{piece}"})
            group.extend(children)
    sprite.set("viewBox", f"0 0 {tile:g} {tile:g}")
    sprite.set("width", f"{tile:g}")
    sprite.set("height", f"{tile:g}")
    body = ET.tostring(sprite, encoding="unicode")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f'<?xml version="1.0" encoding="UTF-8"?>\n<!--\n{note.strip()}\n-->\n{body}\n', encoding="utf-8")
    return tile


if __name__ == "__main__":
    folder, pattern, out, note = sys.argv[1:5]
    tile = build(Path(folder), pattern, Path(out), Path(note).read_text(encoding="utf-8"))
    print(f"wrote {out} (tile {tile:g})")
