# PyInstaller spec of the Windows program folder `dist/Chess Coach/` (run by tools/build_installer.py).
#
# One windowed executable, `Chess Coach.exe`, runs the desktop launcher
# (chess_coach.launcher.main); with `--background` it is the start-at-login entry.
# The package data (migrations, locales, templates, static files, icons,
# ai_models.json) lands under `chess_coach/` in the bundle, where
# chess_coach.resources.package_dir() finds it.
# pystray stays as source files outside the PYZ archive (LGPL-3.0, D-11).

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent  # noqa: F821 (SPECPATH is set by PyInstaller)
ICON = str(ROOT / "src" / "chess_coach" / "web" / "static" / "img" / "logo.ico")

datas = collect_data_files("chess_coach")
for distribution in ("chess", "chess-detect", "anthropic"):
    datas += copy_metadata(distribution)

hiddenimports = (
    collect_submodules("chess_coach")
    + collect_submodules("uvicorn.loops")
    + collect_submodules("uvicorn.protocols")
    + collect_submodules("uvicorn.lifespan")
    + ["pystray._win32"]
)

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launch.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    hiddenimports=hiddenimports,
    module_collection_mode={"pystray": "py"},
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Chess Coach",
    console=False,
    icon=ICON,
    upx=False,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    name="Chess Coach",
    upx=False,
)
