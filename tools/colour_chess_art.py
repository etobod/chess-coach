"""Colour the maurimo/chess-art piece templates into twelve standalone SVGs for build_sprite.py.

Usage: python tools/colour_chess_art.py <chess-art set folder> <out folder> <tile>

The templates (k.svg ... p.svg) take their colours from <style> rules and a shared gradient, as the
project's configure.html sets them; this writes `w<piece>.svg` and `b<piece>.svg` with its default
colours, the class rules written into each element's style, ids prefixed per piece (so twelve pieces
can share one sprite), no drop shadow, and a `tile`-unit view box.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SVG_NS = "http://www.w3.org/2000/svg"
XLINK = "{http://www.w3.org/1999/xlink}href"
PIECES = "kqrbnp"
# configure.html's defaults: gradient start, gradient end, stroke.
COLOURS = {
    "w": ("#ffffff", "#bfd3d7", "#000000"),
    "b": ("#7f899b", "#1c1c2f", "#000000"),
}
DROPPED = ("metadata", "namedview", "title", "desc", "style")


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _rules(root: ET.Element) -> dict[str, str]:
    rules = {}
    for style in root.iter(f"{{{SVG_NS}}}style"):
        for name, body in re.findall(r"\.([\w-]+)\s*\{([^}]*)\}", style.text or ""):
            rules[name] = " ".join(body.split())
    return rules


def _inline_stops(root: ET.Element) -> None:
    """Copy the stops a gradient takes through xlink:href into it, and drop the link.

    cm-chessboard inserts the sprite with the HTML parser, which does not read a namespaced href,
    so a gradient that only links its stops would paint nothing.
    """
    by_id = {element.get("id"): element for element in root.iter() if element.get("id")}
    for element in root.iter():
        if _local(element.tag) not in ("linearGradient", "radialGradient"):
            continue
        source = element
        seen = set()
        while not any(_local(child.tag) == "stop" for child in source) and (source.get(XLINK) or "").startswith("#"):
            target = source.get(XLINK)[1:]
            if target in seen or target not in by_id:
                break
            seen.add(target)
            source = by_id[target]
        if source is not element:
            for stop in source:
                if _local(stop.tag) == "stop":
                    copy = ET.SubElement(element, stop.tag, dict(stop.attrib))
                    copy.attrib.pop("id", None)
        element.attrib.pop(XLINK, None)


def colour(template: Path, color: str, piece: str, tile: float) -> str:
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    root = ET.parse(template).getroot()
    start, end, stroke = COLOURS[color]
    rules = _rules(root)
    rules["fill-color"] = f"fill:{start}"
    rules["stroke-color"] = f"stroke:{stroke}"
    prefix = f"{color}{piece}-"
    for parent in list(root.iter()):
        for child in list(parent):
            if _local(child.tag) in DROPPED or child.get("id") == "shadow":
                parent.remove(child)
    for element in root.iter():
        classes = (element.get("class") or "").split()
        if classes:
            merged = ";".join(rules[name].rstrip(";") for name in classes if name in rules)
            own = element.get("style") or ""
            element.set("style", ";".join(part for part in (merged, own) if part))
            del element.attrib["class"]
        if element.get("id") in ("stop0", "stop1"):
            stop = start if element.get("id") == "stop0" else end
            element.set("style", f"stop-color:{stop};stop-opacity:1")
        for key in list(element.attrib):
            if "}" in key and not key.startswith("{http://www.w3.org/1999/xlink}"):
                del element.attrib[key]  # inkscape: and sodipodi: attributes
        if element.get("id"):
            element.set("id", prefix + element.get("id"))
        for key in ("style", "fill", "stroke", "filter"):
            if element.get(key):
                element.set(key, re.sub(r"url\(#([^)]+)\)", lambda m: f"url(#{prefix}{m.group(1)})", element.get(key)))
        if (element.get(XLINK) or "").startswith("#"):
            element.set(XLINK, "#" + prefix + element.get(XLINK)[1:])
    _inline_stops(root)
    size = float(root.get("viewBox").split()[2])
    out = ET.Element(f"{{{SVG_NS}}}svg", {"viewBox": f"0 0 {tile:g} {tile:g}"})
    group = ET.SubElement(out, f"{{{SVG_NS}}}g", {"transform": f"scale({tile / size:.6f})"})
    group.extend(list(root))
    return ET.tostring(out, encoding="unicode")


if __name__ == "__main__":
    folder, out, tile = Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
    out.mkdir(parents=True, exist_ok=True)
    for color in COLOURS:
        for piece in PIECES:
            (out / f"{color}{piece}.svg").write_text(colour(folder / f"{piece}.svg", color, piece, tile), encoding="utf-8")
    print(f"wrote 12 pieces to {out}")
