"""Plan 073 M2-M3: the PyInstaller spec, tools/build_installer.py, the Inno Setup script and its licence
(AC-04, AC-05, AC-06, AC-07). The real installer is built only by the release workflow."""

import hashlib
import importlib.util
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

import chess_coach

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
SPEC = PACKAGING / "chess-coach.spec"
ISS = PACKAGING / "chess-coach.iss"
LICENCE = PACKAGING / "INSTALLER-LICENSE.txt"
LOGO_ICO = ROOT / "src" / "chess_coach" / "web" / "static" / "img" / "logo.ico"
EXE = r"{app}\Chess Coach.exe"


def _load_tool():
    spec = importlib.util.spec_from_file_location("build_installer", ROOT / "tools" / "build_installer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ the spec (AC-04)


def _run_spec(monkeypatch):
    """Execute the spec with PyInstaller's build classes recorded; returns {name: [kwargs or args]}."""
    calls = {}

    def recorder(name):
        def record(*args, **kwargs):
            calls.setdefault(name, []).append({"args": args, "kwargs": kwargs})
            return types.SimpleNamespace(pure=[], scripts=[], binaries=[], datas=[], name=name)
        return record

    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = lambda package: calls.setdefault("collect_data_files", []).append(package) or []
    hooks.collect_submodules = lambda package: []
    hooks.copy_metadata = lambda distribution: calls.setdefault("copy_metadata", []).append(distribution) or []
    for name, module in (("PyInstaller", types.ModuleType("PyInstaller")),
                         ("PyInstaller.utils", types.ModuleType("PyInstaller.utils")),
                         ("PyInstaller.utils.hooks", hooks)):
        monkeypatch.setitem(sys.modules, name, module)
    namespace = {"SPECPATH": str(PACKAGING), "__file__": str(SPEC)}
    for name in ("Analysis", "PYZ", "EXE", "COLLECT"):
        namespace[name] = recorder(name)
    exec(compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec"), namespace)
    return calls


def test_spec_one_windowed_folder(monkeypatch):
    calls = _run_spec(monkeypatch)

    assert len(calls["EXE"]) == 1 and len(calls["COLLECT"]) == 1
    exe = calls["EXE"][0]["kwargs"]
    assert exe["name"] == "Chess Coach"
    assert exe["console"] is False
    assert Path(exe["icon"]).resolve() == LOGO_ICO.resolve()
    assert calls["COLLECT"][0]["kwargs"]["name"] == "Chess Coach"

    analysis = calls["Analysis"][0]
    entry = [Path(script).resolve() for script in analysis["args"][0]]
    assert entry == [(PACKAGING / "launch.py").resolve()]
    assert analysis["kwargs"]["module_collection_mode"] == {"pystray": "py"}
    assert "chess_coach" in calls["collect_data_files"]


def test_spec_entry_runs_launcher_main(monkeypatch):
    from chess_coach import launcher

    seen = []
    monkeypatch.setattr(launcher, "main", lambda argv=None: seen.append(argv) or 0)

    with pytest.raises(SystemExit) as stopped:
        exec(compile((PACKAGING / "launch.py").read_text(encoding="utf-8"), "launch.py", "exec"),
             {"__name__": "__main__"})

    assert seen == [None]
    assert stopped.value.code == 0


def test_package_data_collected_by_setuptools():
    """`collect_data_files("chess_coach")` takes what the package ships: every AC-02 data kind is there."""
    package = Path(chess_coach.__file__).resolve().parent
    for relative in ("migrations", "locales/en.json", "locales/pl.json", "web/templates", "web/static",
                     "web/static/img/logo.ico", "web/static/img/logo-64.png", "ai_models.json"):
        assert (package / relative).exists(), relative


# ------------------------------------------------------------------ build_installer.py (AC-05)


def test_find_iscc_order(tmp_path):
    tool = _load_tool()
    given = tmp_path / "given" / "ISCC.exe"
    given.parent.mkdir()
    given.write_bytes(b"")
    on_path = tmp_path / "path" / "ISCC.exe"
    x86 = tmp_path / "x86"
    local = tmp_path / "local"
    env = {"ProgramFiles(x86)": str(x86), "ProgramFiles": str(tmp_path / "pf"), "LOCALAPPDATA": str(local)}

    assert tool.find_iscc(env, lambda name: str(on_path), given=str(given)) == given
    assert tool.find_iscc(env, lambda name: None, given=str(tmp_path / "missing.exe")) is None
    assert tool.find_iscc(env, lambda name: str(on_path) if name.upper().startswith("ISCC") else None) == on_path
    assert tool.find_iscc(env, lambda name: None) is None

    in_local = local / "Programs" / "Inno Setup 6" / "ISCC.exe"
    in_local.parent.mkdir(parents=True)
    in_local.write_bytes(b"")
    assert tool.find_iscc(env, lambda name: None) == in_local

    in_x86 = x86 / "Inno Setup 6" / "ISCC.exe"
    in_x86.parent.mkdir(parents=True)
    in_x86.write_bytes(b"")
    assert tool.find_iscc(env, lambda name: None) == in_x86


def test_write_checksums(tmp_path):
    tool = _load_tool()
    first = tmp_path / "ChessCoach-Setup-1.2.0.exe"
    first.write_bytes(b"installer one")
    second = tmp_path / "ChessCoach-Setup-1.3.0.exe"
    second.write_bytes(b"installer two")
    (tmp_path / "notes.txt").write_bytes(b"not an installer")

    path = tool.write_checksums(tmp_path)

    assert path == tmp_path / "SHA256SUMS.txt"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert sorted(lines) == sorted(
        f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}" for file in (first, second))


def test_main_without_inno_setup_skips_installer(tmp_path, monkeypatch, capsys):
    tool = _load_tool()
    monkeypatch.setattr(tool, "DIST", tmp_path)
    monkeypatch.setattr(tool, "build_folder", lambda: tmp_path / "Chess Coach")
    monkeypatch.setattr(tool, "find_iscc", lambda *args, **kwargs: None)

    def no_compiler(*args, **kwargs):
        raise AssertionError(f"nothing else may run: {args}")

    monkeypatch.setattr(tool.subprocess, "run", no_compiler)

    assert tool.main([]) == 0
    assert "skip" in capsys.readouterr().out.lower()
    assert not (tmp_path / "SHA256SUMS.txt").exists()


def test_main_with_inno_setup_writes_installer_and_checksums(tmp_path, monkeypatch):
    tool = _load_tool()
    iscc = tmp_path / "ISCC.exe"
    iscc.write_bytes(b"")
    folder = tmp_path / "Chess Coach"
    monkeypatch.setattr(tool, "DIST", tmp_path)
    monkeypatch.setattr(tool, "build_folder", lambda: folder)
    runs = []

    def fake_run(command, **kwargs):
        runs.append([str(part) for part in command])
        (tmp_path / f"ChessCoach-Setup-{chess_coach.__version__}.exe").write_bytes(b"built installer")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(tool.subprocess, "run", fake_run)

    assert tool.main(["--iscc", str(iscc)]) == 0

    assert len(runs) == 1
    command = runs[0]
    assert Path(command[0]) == iscc
    assert f"/DAppVersion={chess_coach.__version__}" in command
    assert f"/DSourceDir={folder}" in command
    assert Path(command[-1]).resolve() == ISS.resolve()
    installer = tmp_path / f"ChessCoach-Setup-{chess_coach.__version__}.exe"
    latest = tmp_path / "ChessCoach-Setup.exe"
    # The fixed-name copy behind the README's latest-download link has the installer's bytes.
    assert latest.read_bytes() == installer.read_bytes()
    digest = hashlib.sha256(b"built installer").hexdigest()
    assert (tmp_path / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines() == [
        f"{digest}  {installer.name}", f"{digest}  ChessCoach-Setup.exe"]


@pytest.mark.skipif(importlib.util.find_spec("PyInstaller") is None, reason="PyInstaller is not installed")
def test_built_exe_prints_version(tmp_path):
    """Builds the program folder into a temporary folder and runs `Chess Coach.exe --version`."""
    script = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('build_installer', sys.argv[1])\n"
        "tool = importlib.util.module_from_spec(spec); spec.loader.exec_module(tool)\n"
        "tool.DIST = Path(sys.argv[2]) / 'dist'; tool.WORK = Path(sys.argv[2]) / 'work'\n"
        "print(tool.build_folder())\n"
    )
    build = subprocess.run([sys.executable, "-c", script, str(ROOT / "tools" / "build_installer.py"), str(tmp_path)],
                           capture_output=True, text=True, timeout=1800)
    assert build.returncode == 0, build.stderr
    exe = tmp_path / "dist" / "Chess Coach" / "Chess Coach.exe"
    assert exe.is_file()

    run = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=120)

    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == chess_coach.__version__


# ------------------------------------------------------------------ the Inno Setup script (AC-06)


def _iss_sections():
    """{section: [line]} of the script, comments and preprocessor lines left out."""
    sections, current = {}, None
    for raw in ISS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        match = re.fullmatch(r"\[(\w+)\]", line)
        if match:
            current = match.group(1)
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return sections


def _setup():
    values = {}
    for line in _iss_sections()["Setup"]:
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def _entries(section):
    """Each line of an entry section as {parameter: value}."""
    found = []
    for line in _iss_sections().get(section, []):
        entry = {}
        for match in re.finditer(r'(\w+):\s*("(?:[^"]|"")*"|[^;]*)', line):
            value = match.group(2).strip()
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1].replace('""', '"')
            entry[match.group(1)] = value
        found.append(entry)
    return found


def _flags(entry):
    return set(entry.get("Flags", "").split())


def test_iss_per_user_install():
    setup = _setup()

    assert setup["PrivilegesRequired"] == "lowest"
    assert setup["DefaultDirName"] == r"{localappdata}\Programs\Chess Coach"
    assert setup["CloseApplications"] == "force"


def test_iss_version_from_build_script():
    setup = _setup()
    text = ISS.read_text(encoding="utf-8")

    assert setup["AppVersion"] == "{#AppVersion}"
    assert re.search(r"^#ifndef\s+AppVersion\b", text, re.MULTILINE)
    version_literal = re.compile(r"\b\d+\.\d+\.\d+\b")
    assert [line for line in _iss_sections()["Setup"] if version_literal.search(line)] == []


def test_iss_icons_and_licence():
    setup = _setup()

    assert (PACKAGING / setup["SetupIconFile"]).resolve() == LOGO_ICO.resolve()
    assert (PACKAGING / setup["LicenseFile"]).resolve() == LICENCE.resolve()
    uninstall_icon = setup["UninstallDisplayIcon"]
    assert uninstall_icon.lower().endswith("logo.ico")
    if uninstall_icon.startswith("{app}"):
        # The icon is copied into the program folder (plan 073 deviation, M3).
        copied = [entry for entry in _entries("Files")
                  if (PACKAGING / entry.get("Source", "")).resolve() == LOGO_ICO.resolve()]
        assert copied and copied[0]["DestDir"] == "{app}"


def test_iss_desktop_and_start_menu_icons():
    targets = {entry["Name"]: entry["Filename"] for entry in _entries("Icons")}

    assert targets[r"{userdesktop}\Chess Coach"] == EXE
    assert targets[r"{userprograms}\Chess Coach"] == EXE


def test_iss_starts_app_after_install():
    runs = [entry for entry in _entries("Run") if entry.get("Filename") == EXE]

    interactive = [entry for entry in runs if "postinstall" in _flags(entry)]
    silent = [entry for entry in runs if "skipifsilent" not in _flags(entry) and "postinstall" not in _flags(entry)
              and entry.get("Check") == "WizardSilent"]
    assert interactive, "no start after an interactive install"
    assert silent, "no start after a /SILENT install"


def test_iss_uninstall_removes_run_value_keeps_data():
    registry = _entries("Registry")

    run_values = [entry for entry in registry
                  if entry.get("Root") == "HKCU"
                  and entry.get("Subkey") == r"Software\Microsoft\Windows\CurrentVersion\Run"
                  and entry.get("ValueName") == "Chess Coach"]
    assert run_values and "uninsdeletevalue" in _flags(run_values[0])
    assert "UninstallDelete" not in _iss_sections()
    for entry in _entries("InstallDelete"):
        assert entry["Name"].startswith("{app}\\"), entry


# ------------------------------------------------------------------ the installer licence (AC-07)


def test_installer_licence_notice():
    text = LICENCE.read_text(encoding="utf-8")
    notice = text.split("GNU GENERAL PUBLIC LICENSE", 1)[0]

    assert "GPL-3.0" in notice
    assert "python-chess" in notice
    assert "https://github.com/etobod/chess-coach" in notice
    assert "MIT" in notice
    assert "GNU GENERAL PUBLIC LICENSE" in text and "Version 3" in text
