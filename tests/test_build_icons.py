"""Plan 050 M1: the app icons drawn from `logo.svg` by `tools/build_icons.py` (AC-01)."""

import importlib.util
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "build_icons.py"
IMG_DIR = ROOT / "src" / "chess_coach" / "web" / "static" / "img"
PNG_SIZES = (16, 24, 32, 48, 64, 256)
ICO_SIZES = {(size, size) for size in (16, 24, 32, 48, 64, 256)}


def _module():
    spec = importlib.util.spec_from_file_location("build_icons", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _largest_difference(first, second):
    difference = ImageChops.difference(first, second)
    return max(high for _low, high in difference.getextrema())


def test_script_writes_all_icons(tmp_path):
    module = _module()
    assert Path(module.IMG_DIR).resolve() == IMG_DIR.resolve()

    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--out", str(tmp_path)], capture_output=True,
                            text=True, timeout=300)

    assert result.returncode == 0, result.stderr
    names = {f"logo-{size}.png" for size in PNG_SIZES} | {"logo.ico", "logo.icns"}
    assert names <= {path.name for path in tmp_path.iterdir()}
    for size in PNG_SIZES:
        with Image.open(tmp_path / f"logo-{size}.png") as image:
            assert (image.format, image.size, image.mode) == ("PNG", (size, size), "RGBA")
    with Image.open(tmp_path / "logo.ico") as ico:
        assert ico.format == "ICO"
        assert set(ico.info["sizes"]) == ICO_SIZES
    with Image.open(tmp_path / "logo.icns") as icns:
        assert icns.format == "ICNS"


def test_render_repeatable():
    module = _module()
    svg = (IMG_DIR / "logo.svg").read_text(encoding="utf-8")

    first, second = module.render(svg, 48), module.render(svg, 48)

    assert first.tobytes() == second.tobytes()


def test_committed_icons_match_render():
    module = _module()
    svg = (IMG_DIR / "logo.svg").read_text(encoding="utf-8")
    assert 0 < module.TOLERANCE < 64
    for size in PNG_SIZES:
        drawn = module.render(svg, size)
        with Image.open(IMG_DIR / f"logo-{size}.png") as committed:
            committed.load()
            assert (committed.size, committed.mode) == ((size, size), "RGBA")
            assert (drawn.size, drawn.mode) == ((size, size), "RGBA")
            assert _largest_difference(drawn, committed) <= module.TOLERANCE, size
    with Image.open(IMG_DIR / "logo.ico") as ico:
        assert set(ico.info["sizes"]) == ICO_SIZES


def test_other_colour_other_pixels():
    module = _module()
    svg = (IMG_DIR / "logo.svg").read_text(encoding="utf-8")
    assert "#262421" in svg
    recoloured = svg.replace("#262421", "#1f6feb")

    assert module.render(recoloured, 64).tobytes() != module.render(svg, 64).tobytes()
