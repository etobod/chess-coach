"""Plan 073 M4: the release workflow, its tag check (tools/check_tag.py) and the release notes (AC-08)."""

import importlib.util
import re
from pathlib import Path

import chess_coach

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
NOTES = ROOT / "packaging" / "RELEASE-NOTES.md"


def _load_tool():
    spec = importlib.util.spec_from_file_location("check_tag", ROOT / "tools" / "check_tag.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _higher(version):
    parts = version.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def test_tag_matches_version(capsys):
    tool = _load_tool()
    version = chess_coach.__version__

    assert tool.main([f"v{version}"]) == 0
    assert tool.main([f"refs/tags/v{version}"]) == 0
    assert tool.main([f"v{_higher(version)}"]) == 1
    assert capsys.readouterr().err.strip() != ""


def _steps():
    """The `run:` text of each workflow step, folded scalars joined, in order."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    steps, current, block_indent = [], None, None
    for line in lines:
        stripped = line.strip()
        if re.match(r"^\s*- (uses|name|run|shell|env):", line) and line.lstrip().startswith("- "):
            current = {"text": ""}
            steps.append(current)
            block_indent = None
        if current is None:
            continue
        if block_indent is not None:
            if stripped and len(line) - len(line.lstrip()) >= block_indent:
                current["text"] += " " + stripped
                continue
            block_indent = None
        match = re.match(r"^(\s*)(?:- )?run:\s*(.*)$", line)
        if match:
            value = match.group(2).strip()
            if value in (">", "|", ">-", "|-"):
                block_indent = len(match.group(1)) + 2
            else:
                current["text"] += " " + value
    return [" ".join(step["text"].split()) for step in steps if step["text"].strip()]


def test_workflow_trigger_and_runner():
    text = WORKFLOW.read_text(encoding="utf-8")

    assert re.search(r"^on:\s*\n\s+push:\s*\n\s+tags:\s*\[\s*[\"']v\*[\"']\s*\]", text, re.MULTILINE)
    assert re.search(r"^\s+runs-on:\s*windows-latest\s*$", text, re.MULTILINE)
    assert re.search(r"^\s+contents:\s*write\s*$", text, re.MULTILINE)


def test_workflow_steps_in_order():
    steps = _steps()

    def index(pattern):
        found = [number for number, step in enumerate(steps) if re.search(pattern, step)]
        assert found, f"no step runs {pattern!r}: {steps}"
        return found[0]

    check = index(r"tools/check_tag\.py \"?\$GITHUB_REF_NAME")
    tests = index(r"pytest -q --ignore=tests/web")
    build = index(r"tools/build_installer\.py")
    release = index(r"gh release create")
    assert check < build and tests < build < release

    create = steps[release]
    assert re.search(r"ChessCoach-Setup-\$\{GITHUB_REF_NAME#v\}\.exe|ChessCoach-Setup-\*\.exe", create)
    assert "dist/SHA256SUMS.txt" in create
    assert "--notes-file packaging/RELEASE-NOTES.md" in create


def test_release_notes():
    text = NOTES.read_text(encoding="utf-8")

    assert "More info" in text and "Run anyway" in text
    assert text.index("More info") < text.index("Run anyway")
    assert re.search(r"\]\(https://github\.com/etobod/chess-coach(#readme|/blob/[^)]*README\.md)?\)", text)


def test_workflow_uploads_fixed_name_installer():
    """Plan 088 AC-29: the release also carries `ChessCoach-Setup.exe`, checked before the upload."""
    steps = _steps()
    release = [step for step in steps if "gh release create" in step]
    assert len(release) == 1, steps
    assert re.search(r"(^|\s)\"?dist/ChessCoach-Setup\.exe\"?(\s|$)", release[0]), release[0]
    checks = [step for step in steps[:steps.index(release[0])]
              if re.search(r"test -f \"?dist/ChessCoach-Setup\.exe", step)]
    assert checks, steps
