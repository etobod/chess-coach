"""A fake UCI engine for tests, run with the current Python.

Usage:
    python fake_engine.py --count <file> [--scores <json file>]

- Every `go` command appends one line to the `--count` file, so a test counts
  how many positions reached the engine.
- `--scores` is a JSON object mapping a FEN key (the first four FEN fields:
  placement, side to move, castling, en passant) to a list of lines, best
  first. Each line is `{"cp": <int>, "pv": [<uci>, ...]}` or
  `{"mate": <int>, "pv": [...]}`, with the score from the side to move's
  view, as UCI reports it.
- A position missing from the table gets deterministic lines: the legal moves
  sorted by UCI text, each followed by the first sorted reply, scored
  cp 20, 10, 0, ... for the side to move.
- `id name` is `FakeEngine 1.0`. Options Threads, Hash and MultiPV are
  declared; only MultiPV changes the answers.
"""

import argparse
import json
import sys

import chess

NAME = "FakeEngine 1.0"


def fen_key(board):
    return " ".join(board.fen().split()[:4])


def default_lines(board):
    lines = []
    for index, uci in enumerate(sorted(move.uci() for move in board.legal_moves)):
        after = board.copy()
        after.push_uci(uci)
        replies = sorted(move.uci() for move in after.legal_moves)
        lines.append({"cp": 20 - 10 * index, "pv": [uci] + replies[:1]})
    return lines


def parse_position(tokens):
    if not tokens:
        return chess.Board()
    if tokens[0] == "startpos":
        board = chess.Board()
        rest = tokens[1:]
    elif tokens[0] == "fen":
        end = tokens.index("moves") if "moves" in tokens else len(tokens)
        board = chess.Board(" ".join(tokens[1:end]))
        rest = tokens[end:]
    else:
        return chess.Board()
    if rest and rest[0] == "moves":
        for uci in rest[1:]:
            board.push_uci(uci)
    return board


def send(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", required=True)
    parser.add_argument("--scores")
    args = parser.parse_args()

    table = {}
    if args.scores:
        with open(args.scores, encoding="utf-8") as handle:
            table = json.load(handle)

    board = chess.Board()
    multipv = 1

    while True:
        raw = sys.stdin.readline()
        if not raw:
            break
        tokens = raw.split()
        if not tokens:
            continue
        command = tokens[0]

        if command == "uci":
            send(f"id name {NAME}")
            send("id author chess-coach tests")
            send("option name Threads type spin default 1 min 1 max 512")
            send("option name Hash type spin default 16 min 1 max 33554432")
            send("option name MultiPV type spin default 1 min 1 max 500")
            send("uciok")
        elif command == "isready":
            send("readyok")
        elif command == "setoption":
            if "name" in tokens and "value" in tokens:
                name = " ".join(tokens[tokens.index("name") + 1 : tokens.index("value")])
                value = " ".join(tokens[tokens.index("value") + 1 :])
                if name.lower() == "multipv":
                    multipv = max(1, int(value))
        elif command == "position":
            board = parse_position(tokens[1:])
        elif command == "go":
            with open(args.count, "a", encoding="utf-8") as handle:
                handle.write(fen_key(board) + "\n")
            depth = 1
            if "depth" in tokens:
                depth = int(tokens[tokens.index("depth") + 1])
            lines = table.get(fen_key(board))
            if lines is None:
                lines = default_lines(board)
            lines = lines[:multipv]
            for number, line in enumerate(lines, start=1):
                if "mate" in line:
                    score = f"mate {line['mate']}"
                else:
                    score = f"cp {line['cp']}"
                send(
                    f"info depth {depth} seldepth {depth} multipv {number} "
                    f"score {score} nodes 1000 nps 100000 time 10 "
                    f"pv {' '.join(line['pv'])}"
                )
            if lines:
                send(f"bestmove {lines[0]['pv'][0]}")
            else:
                send("bestmove (none)")
        elif command == "quit":
            break
        # ucinewgame, stop, debug, ponderhit and anything else: no answer.


if __name__ == "__main__":
    main()
