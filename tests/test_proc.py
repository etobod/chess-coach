"""Plan 088 M3 (AC-26): console programs the app starts open no window on Windows (D-15).

`sys.platform` is set to "win32" and `subprocess.CREATE_NO_WINDOW` to the Windows value 0x08000000, so the
tests run on every system; the programs themselves are replaced (no Stockfish, no PowerShell).
"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chess_coach import proc
from chess_coach.cli import app
from chess_coach.engine import evaluate
from chess_coach.launcher import shortcut
from chess_coach.settings import Settings

SRC = Path(__file__).resolve().parents[1] / "src" / "chess_coach"
# The Windows process creation flag that starts a console program without a console window.
CREATE_NO_WINDOW = 0x08000000
runner = CliRunner()


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW, raising=False)


def _popen_uci(monkeypatch, calls, fails=True):
    import chess.engine

    def popen_uci(command, *args, **kwargs):
        calls.append(kwargs)
        if fails:
            raise OSError("not started in the test")

        class _Engine:
            def quit(self):
                pass

        return _Engine()

    monkeypatch.setattr(chess.engine.SimpleEngine, "popen_uci", popen_uci)


def test_hidden_flags(windows, monkeypatch):
    assert proc.hidden() == {"creationflags": CREATE_NO_WINDOW}
    monkeypatch.setattr(sys, "platform", "linux")
    assert proc.hidden() == {}


def test_engine_start_hidden(data_dir, windows, monkeypatch, tmp_path):
    calls = []
    _popen_uci(monkeypatch, calls)
    evaluator = evaluate.Evaluator(Settings.load(), None, engine_path=tmp_path / "stockfish.exe")

    with pytest.raises(evaluate.EngineFailed):
        evaluator._start()

    assert len(calls) == 1
    assert calls[0].get("creationflags") == CREATE_NO_WINDOW


def test_doctor_engine_start_hidden(data_dir, windows, monkeypatch, tmp_path):
    from chess_coach import cli

    engine = tmp_path / "stockfish.exe"
    engine.write_bytes(b"")
    calls = []
    _popen_uci(monkeypatch, calls, fails=False)
    monkeypatch.setattr(cli, "find_engine", lambda settings: engine)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0].get("creationflags") == CREATE_NO_WINDOW


def test_shortcut_powershell_hidden(windows, monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0, b"a.lnk\r\n", b"")

    # The real `subprocess.run` is the runner the app uses; it is replaced so no PowerShell starts.
    monkeypatch.setattr(subprocess, "run", run)

    shortcut.create(platform="win32", command=["coach-app.exe"], runner=subprocess.run, environ={})

    assert len(calls) == 1
    assert calls[0].get("creationflags") == CREATE_NO_WINDOW


def _hidden_call(call):
    """Whether a call passes `**proc.hidden()` or a `creationflags` keyword."""
    for keyword in call.keywords:
        if keyword.arg == "creationflags":
            return True
        if keyword.arg is None and isinstance(keyword.value, ast.Call):
            func = keyword.value.func
            if isinstance(func, ast.Attribute) and func.attr == "hidden":
                return True
            if isinstance(func, ast.Name) and func.id == "hidden":
                return True
    return False


def _name(func):
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def test_every_engine_start_hidden():
    """A new `popen_uci` start (or a `subprocess.Popen`) in the app without the hidden flags fails here."""
    starts, bare = [], []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name(node.func) in ("popen_uci", "Popen"):
                where = f"{path.relative_to(SRC)}:{node.lineno}"
                starts.append(where)
                if not _hidden_call(node):
                    bare.append(where)

    assert len(starts) >= 2, starts
    assert bare == []
