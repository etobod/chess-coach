"""Plan 060: tactical motif tags of a move (`lenses/motifs.py`, AC-01 to AC-03, AC-15)."""

import re
from pathlib import Path

import chess
import pytest

from chess_coach.lenses import motifs

ROOT = Path(__file__).resolve().parents[1]

THEMES = ("mate", "doubleCheck", "discoveredAttack", "fork", "pin", "skewer", "trappedPiece", "hangingPiece",
          "capturingDefender")
START = chess.STARTING_FEN

# (FEN, move, motif the list must hold), from AC-02 and AC-03.
POSITIONS = [
    ("q3k3/8/8/1N6/8/8/8/4K3 w - - 0 1", "b5c7", "fork"),
    ("6k1/8/4n3/8/8/1B6/8/4K3 w - - 0 1", "b3c4", "pin"),
    ("4k3/8/8/5p2/4n3/8/3P4/4R1K1 w - - 0 1", "d2d3", "pin"),
    ("4q3/8/8/4k3/8/8/8/R5K1 w - - 0 1", "a1e1", "skewer"),
    ("3k4/8/8/8/3N4/8/8/3RK3 w - - 0 1", "d4c6", "doubleCheck"),
    ("3k4/8/4p3/8/3N4/8/8/3RK3 w - - 0 1", "d4e6", "discoveredAttack"),
    ("4k2n/4P3/5R2/5BP1/8/8/8/4K2Q w - - 0 1", "g5g6", "trappedPiece"),
    ("4k3/8/8/R3n3/8/8/8/4K3 w - - 0 1", "a5e5", "hangingPiece"),
    ("4k3/8/8/8/4b3/Q1n5/8/1B2K3 w - - 0 1", "a3c3", "capturingDefender"),
]
MATE = ("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "a1a8")


def _detect(fen, uci):
    return motifs.detect(chess.Board(fen), chess.Move.from_uci(uci))


def _in_order(found):
    """True when `found` holds only theme keys, in the themes' order, each once."""
    return all(key in THEMES for key in found) and found == sorted(set(found), key=THEMES.index)


def test_motif_keys():
    assert tuple(motifs.MOTIFS) == THEMES


def test_detect_mate_and_quiet_move():
    assert _detect(*MATE) == ["mate"]
    assert _detect(START, "e2e4") == []


@pytest.mark.parametrize("fen, uci, motif", POSITIONS)
def test_detect_finds_motif(fen, uci, motif):
    found = _detect(fen, uci)
    assert motif in found, found
    assert _in_order(found), found


@pytest.mark.parametrize("fen, uci", [(fen, uci) for fen, uci, _ in POSITIONS] + [MATE, (START, "e2e4")])
def test_detect_leaves_board_unchanged(fen, uci):
    board = chess.Board(fen)
    before = (board.fen(), list(board.move_stack))
    motifs.detect(board, chess.Move.from_uci(uci))
    assert (board.fen(), list(board.move_stack)) == before


def test_detect_survives_a_raising_detector(monkeypatch):
    from chess_detect import detectors

    def broken(self, context):
        raise RuntimeError("detector fault")

    monkeypatch.setattr(detectors.ForkDetector, "detect", broken)

    # The other detectors still answer.
    assert "skewer" in _detect("4q3/8/8/4k3/8/8/8/R5K1 w - - 0 1", "a1e1")
    assert "doubleCheck" in _detect("3k4/8/8/8/3N4/8/8/3RK3 w - - 0 1", "d4c6")
    # The fork position gives a list, not an error.
    found = _detect("q3k3/8/8/1N6/8/8/8/4K3 w - - 0 1", "b5c7")
    assert isinstance(found, list) and _in_order(found), found


# ------------------------------------------------------------------ AC-15: the package


def test_package_pinned_and_licensed():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pins = re.findall(r"""["']chess-detect\s*([^"']*)["']""", pyproject)
    assert pins == ["==0.2.1"], pins

    licences = (ROOT / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8")
    match = re.search(r"^(#+)[^\n]*pip[^\n]*\n(.*?)(?=^#{1,2} |\Z)", licences, re.M | re.S)
    assert match, "THIRD_PARTY_LICENSES.md has no section of packages installed by pip"
    rows = {cells[0].strip(): [cell.strip() for cell in cells] for cells in
            (line.strip().strip("|").split("|") for line in match.group(2).splitlines() if line.startswith("|"))}
    assert "chess-detect" in rows, sorted(rows)
    assert "MIT" in rows["chess-detect"], rows["chess-detect"]


def test_package_not_copied_and_imported_once():
    src = ROOT / "src"
    assert not [path for path in src.rglob("*") if path.name in ("chess_detect", "chess-detect")]
    importing = sorted(
        path.relative_to(src).as_posix() for path in src.rglob("*.py")
        if re.search(r"^\s*(?:from|import)\s+chess_detect\b", path.read_text(encoding="utf-8"), re.M)
    )
    assert importing == ["chess_coach/lenses/motifs.py"], importing


# ------------------------------------------------------------------ plan 083 AC-07: hanging piece by SEE

# The queen takes the e5 knight, which chess-detect calls hanging (the d4 pawn could take it), but the
# d6 pawn takes the queen back: 3 - 9 + 1, the exchange loses material.
LOSING_HANGING = ("4k3/8/3p4/4n3/3P4/8/8/4QK2 w - - 0 1", "e1e5")
# The rook takes an undefended knight: the exchange wins it.
WINNING_HANGING = ("4k3/8/8/R3n3/8/8/8/4K3 w - - 0 1", "a5e5")


def _raw_hanging(fen, uci):
    from chess_detect.context import MoveContext
    from chess_detect.detectors import HangingCaptureDetector

    return bool(HangingCaptureDetector().detect(MoveContext(chess.Board(fen), chess.Move.from_uci(uci))))


@pytest.mark.parametrize("see_on", [True, False])
def test_hanging_piece_needs_winning_exchange(data_dir, see_on):
    from chess_coach.settings import Settings

    settings = Settings.load()
    settings.set("thresholds.tension_see", see_on)
    settings.save()

    # chess-detect tags both captures as hanging.
    assert _raw_hanging(*LOSING_HANGING) and _raw_hanging(*WINNING_HANGING)
    assert "hangingPiece" in _detect(*WINNING_HANGING)
    found = _detect(*LOSING_HANGING)
    assert "hangingPiece" not in found, found
    assert _in_order(found), found


def test_hanging_piece_rule_keeps_other_motifs(monkeypatch):
    from chess_coach import see

    found = _detect(*LOSING_HANGING)
    # With an exchange that wins, the same move keeps every motif and gains only the hanging piece.
    monkeypatch.setattr(see, "see", lambda board, move: 1)
    winning = _detect(*LOSING_HANGING)
    assert winning == sorted(set(found) | {"hangingPiece"}, key=THEMES.index), (found, winning)
