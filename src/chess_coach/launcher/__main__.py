"""`python -m chess_coach.launcher` runs the same `main` as `coach-app`."""

import sys

from chess_coach.launcher import main

if __name__ == "__main__":
    sys.exit(main())
