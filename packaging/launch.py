"""The entry script of the frozen Windows build: `Chess Coach.exe` runs the desktop launcher."""

import sys

from chess_coach.launcher import main

if __name__ == "__main__":
    sys.exit(main())
