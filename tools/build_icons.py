"""Build the app icons (PNG, ICO, ICNS) from the logo SVG.

Usage: python tools/build_icons.py [--svg <logo.svg>] [--out <folder>]

It understands only what the logo uses: `rect` (with `rx`), `circle` and
`path` with the commands M m h H v V l L a c z, filled or stroked with round
caps and joins. Anything else stops it with an error that names it. Shapes are
drawn with Pillow at 4x the target size and scaled down with LANCZOS.

Rerun it when the logo changes or when the Pillow pin in pyproject.toml moves.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
IMG_DIR = ROOT / "src" / "chess_coach" / "web" / "static" / "img"
LOGO = IMG_DIR / "logo.svg"

PNG_SIZES = (16, 24, 32, 48, 64, 256)
ICO_SIZES = (16, 24, 32, 48, 64, 256)
ICNS_SIZES = (16, 32, 64, 128, 256, 512, 1024)
SUPERSAMPLE = 4
CURVE_STEPS = 24
# Per-channel difference allowed between a fresh render and the committed PNGs:
# anti-aliasing can shift slightly between Pillow releases.
TOLERANCE = 8

_SHAPE_ATTRS = {"fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin"}
_ELEMENT_ATTRS = {
    "rect": {"x", "y", "width", "height", "rx", "ry"} | _SHAPE_ATTRS,
    "circle": {"cx", "cy", "r"} | _SHAPE_ATTRS,
    "path": {"d"} | _SHAPE_ATTRS,
}
_PATH_ARGS = {"m": 2, "l": 2, "h": 1, "v": 1, "c": 6, "a": 7, "z": 0}
_COMMANDS = set("MmhHvVlLaczZ")
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


class SvgError(ValueError):
    """The SVG uses something this builder does not draw."""


def _tag(element: ET.Element) -> str:
    return element.tag.split("}")[-1]


def _tokens(d: str) -> list[tuple[str, list[float]]]:
    """Split path data into (command, numbers) groups; arc flags may be packed."""
    out: list[tuple[str, list[float]]] = []
    i, n = 0, len(d)
    command = None
    while i < n:
        ch = d[i]
        if ch.isspace() or ch == ",":
            i += 1
            continue
        if ch.isalpha():
            if ch not in _COMMANDS:
                raise SvgError(f"path command {ch!r} is not supported")
            command = ch
            out.append((ch, []))
            i += 1
            continue
        if command is None:
            raise SvgError(f"path data starts with a number: {d[:20]!r}")
        numbers = out[-1][1]
        arity = _PATH_ARGS[command.lower()]
        if command.lower() == "a" and arity and len(numbers) % arity in (3, 4):
            if ch not in "01":
                raise SvgError(f"bad arc flag in path data near {d[i:i + 10]!r}")
            numbers.append(float(ch))
            i += 1
            continue
        match = _NUMBER.match(d, i)
        if not match:
            raise SvgError(f"bad path data near {d[i:i + 10]!r}")
        numbers.append(float(match.group()))
        i = match.end()
    return out


def _arc(x1, y1, rx, ry, phi_deg, large, sweep, x2, y2) -> list[tuple[float, float]]:
    """Points along an SVG elliptical arc (endpoint form), without the start point."""
    if rx == 0 or ry == 0 or (x1, y1) == (x2, y2):
        return [(x2, y2)]
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(phi_deg)
    cos_p, sin_p = math.cos(phi), math.sin(phi)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p = cos_p * dx + sin_p * dy
    y1p = -sin_p * dx + cos_p * dy
    scale = (x1p / rx) ** 2 + (y1p / ry) ** 2
    if scale > 1:
        rx, ry = rx * math.sqrt(scale), ry * math.sqrt(scale)
    num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    coef = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        coef = -coef
    cxp, cyp = coef * rx * y1p / ry, -coef * ry * x1p / rx
    cx = cos_p * cxp - sin_p * cyp + (x1 + x2) / 2
    cy = sin_p * cxp + cos_p * cyp + (y1 + y2) / 2

    def angle(ux, uy, vx, vy):
        return math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)

    theta1 = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    delta = angle((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and delta > 0:
        delta -= 2 * math.pi
    elif sweep and delta < 0:
        delta += 2 * math.pi
    points = []
    for k in range(1, CURVE_STEPS + 1):
        t = theta1 + delta * k / CURVE_STEPS
        x = cos_p * rx * math.cos(t) - sin_p * ry * math.sin(t) + cx
        y = sin_p * rx * math.cos(t) + cos_p * ry * math.sin(t) + cy
        points.append((x, y))
    points[-1] = (x2, y2)
    return points


def _cubic(p0, p1, p2, p3) -> list[tuple[float, float]]:
    points = []
    for k in range(1, CURVE_STEPS + 1):
        t = k / CURVE_STEPS
        u = 1 - t
        x = u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0]
        y = u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]
        points.append((x, y))
    return points


def parse_path(d: str) -> list[tuple[list[tuple[float, float]], bool]]:
    """Flatten path data into subpaths: (points, closed)."""
    subpaths: list[tuple[list[tuple[float, float]], bool]] = []
    points: list[tuple[float, float]] = []
    x = y = 0.0
    start = (0.0, 0.0)

    def finish(closed: bool):
        nonlocal points
        if len(points) > 1:
            subpaths.append((points, closed))
        points = []

    for command, numbers in _tokens(d):
        kind = command.lower()
        relative = command.islower()
        arity = _PATH_ARGS[kind]
        if kind == "z":
            if numbers:
                raise SvgError("numbers after z")
            finish(True)
            x, y = start
            continue
        if not numbers or len(numbers) % arity:
            raise SvgError(f"path command {command!r} has {len(numbers)} numbers")
        groups = [numbers[i:i + arity] for i in range(0, len(numbers), arity)]
        for index, args in enumerate(groups):
            ox, oy = (x, y) if relative else (0.0, 0.0)
            if kind == "m" and index == 0:
                finish(False)
                x, y = ox + args[0], oy + args[1]
                start = (x, y)
                points = [(x, y)]
            elif kind in ("m", "l"):
                x, y = ox + args[0], oy + args[1]
                points.append((x, y))
            elif kind == "h":
                x = (x if relative else 0.0) + args[0]
                points.append((x, y))
            elif kind == "v":
                y = (y if relative else 0.0) + args[0]
                points.append((x, y))
            elif kind == "c":
                p1 = (ox + args[0], oy + args[1])
                p2 = (ox + args[2], oy + args[3])
                p3 = (ox + args[4], oy + args[5])
                points.extend(_cubic((x, y), p1, p2, p3))
                x, y = p3
            elif kind == "a":
                end = (ox + args[5], oy + args[6])
                points.extend(_arc(x, y, args[0], args[1], args[2], int(args[3]), int(args[4]), *end))
                x, y = end
    finish(False)
    return subpaths


def _colour(value: str | None, element: str) -> tuple[int, int, int, int] | None:
    if value is None or value == "none":
        return None
    try:
        rgb = ImageColor.getrgb(value)
    except ValueError as error:
        raise SvgError(f"{element}: colour {value!r} is not supported") from error
    return (*rgb[:3], 255)


def _shapes(svg_text: str):
    root = ET.fromstring(svg_text)
    if _tag(root) != "svg":
        raise SvgError(f"root element <{_tag(root)}> is not <svg>")
    box = root.get("viewBox")
    if not box:
        raise SvgError("the svg has no viewBox")
    min_x, min_y, width, height = (float(v) for v in box.replace(",", " ").split())
    if width != height:
        raise SvgError("the viewBox is not square")
    shapes = []
    for element in root:
        name = _tag(element)
        if name not in _ELEMENT_ATTRS:
            raise SvgError(f"element <{name}> is not supported")
        if len(element):
            raise SvgError(f"<{name}> has child elements")
        unknown = set(element.attrib) - _ELEMENT_ATTRS[name]
        if unknown:
            raise SvgError(f"<{name}> attribute {sorted(unknown)[0]!r} is not supported")
        for attr in ("stroke-linecap", "stroke-linejoin"):
            if element.get(attr, "round") != "round":
                raise SvgError(f"<{name}> {attr}={element.get(attr)!r} is not supported")
        shapes.append((name, element))
    return (min_x, min_y, width), shapes


def render(svg_text: str, size: int) -> Image.Image:
    """Draw the SVG as a size x size RGBA image."""
    (min_x, min_y, width), shapes = _shapes(svg_text)
    big = size * SUPERSAMPLE
    scale = big / width
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def pt(px: float, py: float) -> tuple[float, float]:
        return ((px - min_x) * scale, (py - min_y) * scale)

    for name, element in shapes:
        attr = element.attrib
        fill = _colour(attr.get("fill", "#000"), name)
        stroke = _colour(attr.get("stroke"), name)
        stroke_width = float(attr.get("stroke-width", "1")) * scale
        if name == "rect":
            x0, y0 = pt(float(attr.get("x", 0)), float(attr.get("y", 0)))
            w = float(attr["width"]) * scale
            h = float(attr["height"]) * scale
            radius = float(attr.get("rx", attr.get("ry", 0))) * scale
            if attr.get("ry", attr.get("rx")) != attr.get("rx", attr.get("ry")):
                raise SvgError("<rect> with rx different from ry is not supported")
            box = [x0, y0, x0 + w - 1, y0 + h - 1]
            if fill:
                draw.rounded_rectangle(box, radius=radius, fill=fill)
            if stroke:
                draw.rounded_rectangle(box, radius=radius, outline=stroke, width=round(stroke_width))
        elif name == "circle":
            cx, cy = pt(float(attr["cx"]), float(attr["cy"]))
            r = float(attr["r"]) * scale
            box = [cx - r, cy - r, cx + r - 1, cy + r - 1]
            if fill:
                draw.ellipse(box, fill=fill)
            if stroke:
                draw.ellipse(box, outline=stroke, width=round(stroke_width))
        else:
            subpaths = [([pt(*p) for p in points], closed) for points, closed in parse_path(attr["d"])]
            if fill:
                for points, _closed in subpaths:
                    if len(points) > 2:
                        draw.polygon(points, fill=fill)
            if stroke:
                width_px = max(1, round(stroke_width))
                for points, closed in subpaths:
                    line = points + [points[0]] if closed else points
                    draw.line(line, fill=stroke, width=width_px, joint="curve")
                    if not closed:
                        r = stroke_width / 2
                        for ex, ey in (line[0], line[-1]):
                            draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=stroke)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def build(svg: Path = LOGO, out: Path = IMG_DIR) -> list[Path]:
    """Write the PNGs, logo.ico and logo.icns; return the written paths."""
    text = svg.read_text(encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    renders = {size: render(text, size) for size in sorted(set(PNG_SIZES + ICO_SIZES + ICNS_SIZES))}
    written = []
    for size in PNG_SIZES:
        path = out / f"logo-{size}.png"
        renders[size].save(path, format="PNG")
        written.append(path)
    ico = out / "logo.ico"
    largest = max(ICO_SIZES)
    renders[largest].save(
        ico,
        format="ICO",
        sizes=[(s, s) for s in ICO_SIZES],
        append_images=[renders[s] for s in ICO_SIZES if s != largest],
    )
    written.append(ico)
    icns = out / "logo.icns"
    largest = max(ICNS_SIZES)
    renders[largest].save(
        icns,
        format="ICNS",
        append_images=[renders[s] for s in ICNS_SIZES if s != largest],
    )
    written.append(icns)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--svg", type=Path, default=LOGO)
    parser.add_argument("--out", type=Path, default=IMG_DIR)
    args = parser.parse_args(argv)
    try:
        paths = build(args.svg, args.out)
    except (SvgError, ET.ParseError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for path in paths:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
