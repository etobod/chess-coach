"""The per-user data folder."""

import os
from pathlib import Path

import platformdirs

APP_NAME = "chess-coach"
ENV_VAR = "CHESS_COACH_DATA"


def data_dir() -> Path:
    """The folder for the user's data, created when missing.

    `CHESS_COACH_DATA` overrides the per-user default (on Windows under
    `%LOCALAPPDATA%`).
    """
    override = os.environ.get(ENV_VAR)
    if override:
        folder = Path(override)
    else:
        folder = Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))
    folder.mkdir(parents=True, exist_ok=True)
    return folder
