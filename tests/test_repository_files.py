"""The public repository files of plan 073: version source, licence, README, AGENTS and third-party notices."""

import importlib.metadata
import re
import tomllib
from pathlib import Path

import click
import typer

import chess_coach
from chess_coach.cli import app

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/etobod/chess-coach"
PUBLIC_FILES = ("README.md", "AGENTS.md", "packaging/RELEASE-NOTES.md")


def _read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def _pyproject():
    return tomllib.loads(_read("pyproject.toml"))


def _sections(text):
    """{heading text: body} of every Markdown heading."""
    parts = re.split(r"^(#{1,6} .+)$", text, flags=re.MULTILINE)
    return {parts[i].lstrip("#").strip(): parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def _section(text, *words):
    """The body of the first heading that holds every word, compared without case."""
    for heading, body in _sections(text).items():
        if all(word.lower() in heading.lower() for word in words):
            return body
    raise AssertionError(f"no heading with {words}")


def _anchor(heading):
    """The GitHub anchor of a Markdown heading."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


# ------------------------------------------------------------ AC-01: one version source


def test_version_from_package():
    project = _pyproject()
    assert "version" not in project["project"]
    assert "version" in project["project"]["dynamic"]
    assert project["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "chess_coach.__version__"}
    assert not re.search(r"^\s*version\s*=\s*[\"']", _read("pyproject.toml"), flags=re.MULTILINE)
    assert importlib.metadata.version("chess-coach") == chess_coach.__version__


# ------------------------------------------------------------ AC-17: licence


def test_licence():
    text = _read("LICENSE")
    assert text.startswith("MIT License")
    assert "Copyright (c) 2026 etobod" in text
    assert "Permission is hereby granted, free of charge" in text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text
    project = _pyproject()["project"]
    assert project["license"] == "MIT"
    assert REPOSITORY in project["urls"].values()


# ------------------------------------------------------------ AC-18: README


def test_readme_sections():
    text = _read("README.md")
    # The project description comes before the roadmap: the four lenses, AI explanations, local and private.
    description = text[:text.lower().index("roadmap")]
    lowered = description.lower()
    for word in ("four lenses", "explanation", "local", "private"):
        assert word in lowered, word
    assert re.search(r"\bAI\b", description)
    _section(text, "roadmap")
    windows = _section(text, "install", "windows")
    assert "releases" in windows.lower()
    assert windows.index("More info") < windows.index("Run anyway")
    assert _section(text, "updat")
    assert _section(text, "data")
    licence = _section(text, "licen")
    for word in ("MIT", "GPL-3.0", "Stockfish"):
        assert word in licence, word


def test_readme_agent_install():
    agent = _section(_read("README.md"), "install", "agent")
    for system in ("Windows", "macOS", "Linux"):
        assert system in agent, system
    order = ["uv tool install", "coach doctor", "coach setup", "coach shortcut", "coach-app"]
    # Each command appears after the one before it (a command may also be named earlier in passing).
    position = 0
    for command in order:
        position = agent.find(command, position)
        assert position != -1, command
    assert f"uv tool install git+{REPOSITORY}" in agent
    # Python with venv is the fallback, after uv.
    assert "3.11" in agent and "venv" in agent
    assert agent.find("uv tool install") < agent.find("venv")
    # What to do when a step fails: a subsection of the agent install, with a fix per step.
    headings = list(_sections(_read("README.md")))
    agent_at = next(i for i, h in enumerate(headings) if "agent" in h.lower())
    failing = [h for h in headings[agent_at + 1:agent_at + 3] if "fail" in h.lower()]
    assert failing, headings
    assert _section(_read("README.md"), *failing[0].split()).count("\n- ") >= 3


def _windows_line(text):
    """The `- Windows …` bullet of a README passage, with its continuation lines."""
    match = re.search(r"^\s*- Windows\b.*?(?=^\s*- |\n\n|\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert match, text
    return match.group(0)


def test_readme_windows_fallback_is_powershell():
    """AC-22: the Windows fallback commands run in step 1's PowerShell: no `%VAR%`, a quoted program called with `&`."""
    agent = _section(_read("README.md"), "install", "agent")
    step_1 = agent[:agent.index("2.")]
    assert "PowerShell" in _windows_line(step_1)
    fallback = agent[agent.lower().index("fallback"):]
    fallback = fallback[:fallback.index("\n\n", fallback.index("- Windows"))]
    commands = re.findall(r"`([^`]+)`", _windows_line(fallback))
    assert commands
    for command in commands:
        assert not re.search(r"%\w+%", command), command
        if command.lstrip()[:1] in ('"', "'"):
            raise AssertionError(f"a quoted program path without &: {command}")
        if command.lstrip().startswith("&"):
            assert command.lstrip()[1:].lstrip()[:1] in ('"', "'"), command


def test_readme_commands_exist():
    names = set(re.findall(r"`coach ([a-z][a-z-]*)", _read("README.md")))
    assert names
    # The registered commands themselves: parsing `--help` breaks where rich
    # forces colour codes (it does on GitHub Actions).
    click_app = typer.main.get_command(app)
    commands = set(click_app.list_commands(click.Context(click_app)))
    assert names <= commands, names - commands


# ------------------------------------------------------------ AC-19, AC-20: AGENTS and public texts


def test_agents_points_to_readme():
    agents = _read("AGENTS.md")
    readme = _read("README.md")
    heading = next(h for h in _sections(readme) if "agent" in h.lower() and "install" in h.lower())
    assert f"README.md#{_anchor(heading)}" in agents
    for step in ("uv tool install", "coach setup", "coach shortcut", "python -m venv", "pip install"):
        assert step not in agents, step


def test_public_files_private():
    for name in PUBLIC_FILES:
        text = _read(name)
        assert not re.search(r"(?<![\w.])loc/", text), name
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text), name


# ------------------------------------------------------------ AC-21: build tools in the third-party notices


def test_build_tools_listed():
    text = _read("THIRD_PARTY_LICENSES.md")
    rows = [line for line in text.splitlines() if line.startswith("|")]
    pyinstaller = [row for row in rows if "PyInstaller" in row]
    inno = [row for row in rows if "Inno Setup" in row]
    assert len(pyinstaller) == 1 and "GPL-2.0" in pyinstaller[0] and "bootloader" in pyinstaller[0].lower()
    assert len(inno) == 1 and re.search(r"Inno Setup licen[cs]e", inno[0], flags=re.IGNORECASE)
    section = _section(text, "installer")
    assert "PyInstaller" in section and "Inno Setup" in section
    assert "not shipped" in section.lower() or "not shipped" in text.lower()


# ------------------------------------------------------------ plan 088 AC-29, AC-30: quick install and release 0.1.2

LATEST_INSTALLER = f"{REPOSITORY}/releases/latest/download/ChessCoach-Setup.exe"


def test_readme_quick_install():
    text = _read("README.md")
    headings = [heading for heading in _sections(text)]
    quick = next(i for i, heading in enumerate(headings) if heading.lower() == "quick install")
    screenshots = next(i for i, heading in enumerate(headings) if heading.lower() == "screenshots")
    about = next(i for i, heading in enumerate(headings) if heading.lower() == "about")
    assert screenshots < quick < about, headings
    body = _section(text, "quick", "install")
    assert re.search(r"\]\(" + re.escape(LATEST_INSTALLER) + r"\)", body), body
    assert body.index("More info") < body.index("Run anyway")
    windows = next(heading for heading in headings if "install" in heading.lower() and "windows" in heading.lower())
    assert f"(#{_anchor(windows)})" in body
    assert "(#quick-install)" in text[:text.index("## ")]


def test_release_texts_match_version():
    """The newest CHANGELOG section and the release notes are those of the package version.

    Plan 093 AC-14 (M7 deviation): one leading `## Unreleased` section, the changes not released yet, is
    skipped; the newest released section after it must still be the package version's."""
    version = chess_coach.__version__
    changelog = _read("CHANGELOG.md")
    versions = re.findall(r"^## (\d+\.\d+\.\d+)\b", changelog, flags=re.MULTILINE)
    assert versions and versions[0] == version, versions[:3]
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]
    if sections and sections[0].startswith("Unreleased"):
        sections = sections[1:]
    assert sections and not any(section.startswith("Unreleased") for section in sections), \
        [section.splitlines()[0] for section in sections[:3]]
    newest = sections[0]
    assert newest.startswith(version)
    assert "### New" in newest and "### Fixed" in newest
    notes = _read("packaging/RELEASE-NOTES.md")
    assert re.match(rf"## What's new in {re.escape(version)}\s*$", notes.splitlines()[0])


def test_readme_gallery_files_exist():
    text = _read("README.md")
    shots = set(re.findall(r"docs/screenshots/[\w-]+\.png", _section(text, "screenshots")))
    assert "docs/screenshots/settings.png" in shots, shots
    for shot in shots:
        assert (ROOT / shot).is_file(), shot
