"""Check that a release tag matches the package version.

Usage: python tools/check_tag.py <tag>

Exit 0 when the tag without its leading `v` equals `chess_coach.__version__`,
1 with a message otherwise. The release workflow runs it before building.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def version() -> str:
    sys.path.insert(0, str(ROOT / "src"))
    try:
        import chess_coach
    finally:
        sys.path.pop(0)
    return chess_coach.__version__


def check(tag: str, expected: str) -> str | None:
    """None when the tag names `expected`; else the message to print."""
    name = tag.strip()
    if name.startswith("refs/tags/"):
        name = name[len("refs/tags/"):]
    number = name[1:] if name.startswith("v") else name
    if number == expected:
        return None
    return f"The tag {tag!r} names version {number!r}, but chess_coach.__version__ is {expected!r}."


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("Usage: python tools/check_tag.py <tag>", file=sys.stderr)
        return 2
    message = check(args[0], version())
    if message:
        print(message, file=sys.stderr)
        return 1
    print(f"Tag {args[0]} matches version {version()}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
