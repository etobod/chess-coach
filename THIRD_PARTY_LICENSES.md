# Third-party licences

Files shipped with Chess Coach that come from other projects.

## Fonts

| Component | Files | Licence | Source |
|---|---|---|---|
| IBM Plex Sans 2.0.0 | `src/chess_coach/web/static/fonts/IBMPlexSans-*.woff2` | SIL Open Font License 1.1 | https://github.com/IBM/plex |
| IBM Plex Mono 1.1.0 | `src/chess_coach/web/static/fonts/IBMPlexMono-*.woff2` | SIL Open Font License 1.1 | https://github.com/IBM/plex |

Copyright © 2017 IBM Corp. with Reserved Font Name "Plex". The full licence
text is in `src/chess_coach/web/static/fonts/OFL.txt`.

## JavaScript

| Component | Files | Licence | Source |
|---|---|---|---|
| htmx 2.0.11 | `src/chess_coach/web/static/vendor/htmx.min.js` | Zero-Clause BSD (0BSD) | https://github.com/bigskysoftware/htmx |
| cm-chessboard 8.15.8 | `src/chess_coach/web/static/vendor/cm-chessboard/` (ES modules of the board, the Markers and Arrows extensions, their CSS and marker/arrow sprites; not its piece sprites) | MIT | https://github.com/shaack/cm-chessboard |

The htmx licence text is in `src/chess_coach/web/static/vendor/htmx.LICENSE.txt`.

The cm-chessboard licence text is in `src/chess_coach/web/static/vendor/cm-chessboard/LICENSE`.

## Chess pieces

| Component | Files | Licence | Source |
|---|---|---|---|
| cburnett pieces by Colin M.L. Burnett | `src/chess_coach/web/static/pieces/cburnett.svg` (packed into one sprite by `tools/build_sprite.py`, drawings unchanged; the BSD 3-Clause text is in the sprite's leading comment) | BSD 3-Clause (the author also offers GFDL and GPL) | https://commons.wikimedia.org/wiki/Category:SVG_chess_pieces |
| fantasy pieces by Maurizio Monge (maurimo/chess-art, commit 18baed27e8a2a721f1d60e7e27452166b3e20c1b) | `src/chess_coach/web/static/pieces/fantasy.svg` (coloured with the project's default colours by `tools/colour_chess_art.py`, drop shadow left out, packed by `tools/build_sprite.py`; the MIT notice is kept at the top of the sprite) | MIT | https://github.com/maurimo/chess-art |
| spatial pieces by Maurizio Monge (maurimo/chess-art, commit 18baed27e8a2a721f1d60e7e27452166b3e20c1b) | `src/chess_coach/web/static/pieces/spatial.svg` (coloured with the project's default colours by `tools/colour_chess_art.py`, drop shadow left out, packed by `tools/build_sprite.py`; the MIT notice is kept at the top of the sprite) | MIT | https://github.com/maurimo/chess-art |

## Sounds: Kenney Impact Sounds

| Component | Files | Licence | Source |
|---|---|---|---|
| Impact Sounds by Kenney (kenney.nl), unchanged | `src/chess_coach/web/static/sounds/impactWood_light_000.ogg` (move), `src/chess_coach/web/static/sounds/impactWood_heavy_000.ogg` (capture) | CC0 1.0 | https://kenney.nl/assets/impact-sounds (files taken from the copy in https://github.com/drwhut/tabletop-club, `game/Sounds/`, which credits this pack as CC0) |

## Python packages installed by pip

Packages the app needs that pip installs from PyPI as separate packages. None
of their code is copied into this repository or shipped with it.

| Component | Used for | Licence | Source |
|---|---|---|---|
| pystray | the tray icon of the desktop launcher (`coach-app`) | LGPL-3.0 (installed as a separate package, never copied into the repository) | https://github.com/moses-palmer/pystray |
| Pillow | the tray icon image and the icon builder `tools/build_icons.py` | HPND (MIT-CMU) | https://github.com/python-pillow/Pillow |
| chess-detect | the tactical motif tags of mistakes (`src/chess_coach/lenses/motifs.py`) | MIT | https://github.com/aslyamov/chess_detect |

## Tools used to build the Windows installer (not shipped in the repository)

`tools/build_installer.py` uses these tools to build `ChessCoach-Setup-<version>.exe`.
They are not part of this repository and are not shipped in it.

| Component | Used for | Licence | Source |
|---|---|---|---|
| PyInstaller | packs the app and its own Python into the program folder `Chess Coach` | GPL-2.0 with the bootloader exception (the built program is not covered by the GPL) | https://github.com/pyinstaller/pyinstaller |
| Inno Setup | builds the installer and uninstaller from `packaging/chess-coach.iss` | Inno Setup License (modified BSD) | https://jrsoftware.org/isinfo.php |

The Windows installer bundles the Python packages of `pyproject.toml`, among them
python-chess (GPL-3.0), so the installer is distributed under GPL-3.0; its notice
is in `packaging/INSTALLER-LICENSE.txt`.
