<div align="center">

<img src="src/chess_coach/web/static/img/logo-256.png" alt="Chess Coach logo" width="112">

# Chess Coach

**Find out which kinds of mistakes cost you the most rating points, and fix those first.**<br>
Your chess.com and Lichess games, checked move by move by Stockfish and explained in plain words.

[![release](https://img.shields.io/github/v/release/etobod/chess-coach?label=release&color=blue)](https://github.com/etobod/chess-coach/releases/latest)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![platform](https://img.shields.io/badge/platform-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-555)](#install-on-windows)
[![python](https://img.shields.io/badge/python-3.11%2B-3776ab)](#install-with-an-ai-agent)
[![languages](https://img.shields.io/badge/UI-English%20%C2%B7%20Polski-c8963e)](#what-it-shows-you)

[Screenshots](#screenshots) · [Quick install](#quick-install) · [Install](#install-on-windows) · [Install with an AI agent](#install-with-an-ai-agent) · [Updating](#updating) · [Changelog](CHANGELOG.md)

</div>

---

## Screenshots

Click any picture to see it full size. The pictures show the app with demo games.

<table>
  <tr>
    <td align="center" width="25%"><a href="docs/screenshots/dashboard.png"><img src="docs/screenshots/dashboard.png" alt="Dashboard: what costs you rating"></a><br><b>Dashboard</b><br><sub>what costs you rating</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/game.png"><img src="docs/screenshots/game.png" alt="Game view: board, eval graph and the coach's explanation"></a><br><b>Game view</b><br><sub>board, eval graph and the coach's explanation</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/mistakes.png"><img src="docs/screenshots/mistakes.png" alt="Mistakes: every mistake, grouped by what went wrong"></a><br><b>Mistakes</b><br><sub>every mistake, grouped by what went wrong</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/openings.png"><img src="docs/screenshots/openings.png" alt="Openings: your opening tree against your repertoire"></a><br><b>Openings</b><br><sub>your opening tree against your repertoire</sub></td>
  </tr>
  <tr>
    <td align="center" width="25%"><a href="docs/screenshots/train.png"><img src="docs/screenshots/train.png" alt="Train: drills from your own games"></a><br><b>Train</b><br><sub>drills from your own games</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/report.png"><img src="docs/screenshots/report.png" alt="Weekly report: what got better and what to train next"></a><br><b>Weekly report</b><br><sub>what got better and what to train next</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/games.png"><img src="docs/screenshots/games.png" alt="Games: all your games with filters"></a><br><b>Games</b><br><sub>all your games with filters</sub></td>
    <td align="center" width="25%"><a href="docs/screenshots/endgames.png"><img src="docs/screenshots/endgames.png" alt="Endgames: conversion and thrown wins"></a><br><b>Endgames</b><br><sub>conversion and thrown wins</sub></td>
  </tr>
  <tr>
    <td align="center" width="25%"><a href="docs/screenshots/settings.png"><img src="docs/screenshots/settings.png" alt="Settings: grouped by what they change"></a><br><b>Settings</b><br><sub>grouped by what they change</sub></td>
  </tr>
</table>

## Quick install

On Windows, download the installer and run it; it always gives you the newest version.

**[Download the installer for Windows](https://github.com/etobod/chess-coach/releases/latest/download/ChessCoach-Setup.exe)**

Windows may warn about an unknown app: click More info, then Run anyway.

What the installer does, and the checksum, are under [Install on Windows](#install-on-windows).

## About

Chess Coach reads your games from chess.com and Lichess, has Stockfish check every move, and shows you
where your points really go: not "you blundered 14 times", but "missed forks cost you about 40 rating
points this month, endgames with rooks another 25". It runs on your own computer, opens in your
browser, and keeps your games and notes private.

## What it shows you

- **Four lenses on your mistakes**: tactics (the motif you missed: fork, pin, skewer…), openings (where
  you leave your repertoire and what it costs), plans and ideas (the quiet moves that turned a position),
  and endgames (checked against the tablebase).
- **Cost in rating points**: every mistake category is ranked by what it costs you, with its trend over
  time, so you know what to train next.
- **Explanations you can trust**: an optional Claude AI explanation names the mistake and says why it was
  one in plain words, in English or Polish. It only states facts the engine backs; the engine decides what
  a mistake is.
- **Your own notes**: write what you were thinking at the key moments of a game; the coach checks your
  note against the engine.
- **Drills** built from your own mistakes, and a **weekly report** of what got better and what did not.
- **Game view** with an evaluation bar and graph, the clock, arrows and circles on the board, and a PGN
  export.
- **Local and private**: everything lives in a folder on your computer. No account, no login, no server
  of ours. English and Polish interface.

## Roadmap

- One-click installers for macOS and Linux (today they install as below, with `uv`).

## Install on Windows

1. Open the [latest release](https://github.com/etobod/chess-coach/releases/latest) and download
   `ChessCoach-Setup-<version>.exe`.
2. Run it. The installer is not signed, so Windows SmartScreen may warn you: click **More info**, then
   **Run anyway**.
3. It installs for your user only (no admin rights), puts a Chess Coach icon on the desktop and in the
   Start menu, and starts the app. Chess Coach sits in the tray and opens in your browser; on the first
   run it downloads Stockfish with a progress bar.

`SHA256SUMS.txt` in the same release holds the installer's checksum.

## Install with an AI agent

These steps are written for an AI coding agent (or a patient human) installing Chess Coach on Windows,
macOS or Linux. Run them in order; run each command alone and check its output before the next.

1. **Install `uv`** with its official user-level installer (no admin rights):
   - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
   - macOS and Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`

   Then open a new terminal so that `uv` is on `PATH`, and check it with `uv --version`.
2. **Install Chess Coach**: `uv tool install git+https://github.com/etobod/chess-coach`
   (`uv` brings a suitable Python 3.11+ itself). Then run `uv tool update-shell` and open a new terminal,
   so that `coach` and `coach-app` are on `PATH`.
3. **Check the install**: `coach doctor`. Every line should say ok except Stockfish, which is not
   installed yet.
4. **Install Stockfish**: `coach setup`. It downloads the engine into the data folder.
5. **Check again**: `coach doctor`. Every line should now say ok and the command should exit 0.
6. **Add the icon**: `coach shortcut` puts a Chess Coach icon on the desktop and in the Start menu
   (or the applications menu).
7. **Start it**: `coach-app`. It starts in the tray and opens the browser; next time the icon does the
   same.

**Fallback without `uv`**: install Python 3.11 or newer from [python.org](https://www.python.org/downloads/)
as a user install (on Windows tick "Add python.exe to PATH"), then:

- Windows (PowerShell, as in step 1): `py -m venv "$env:LOCALAPPDATA\chess-coach-venv"`, then
  `& "$env:LOCALAPPDATA\chess-coach-venv\Scripts\python.exe" -m pip install git+https://github.com/etobod/chess-coach`
- macOS and Linux: `python3 -m venv ~/.chess-coach-venv`, then
  `~/.chess-coach-venv/bin/python -m pip install git+https://github.com/etobod/chess-coach`

and continue from step 3 with the `coach` and `coach-app` programs in the venv's `Scripts` (Windows) or
`bin` folder.

### When a step fails

- **Step 1, `uv` is not found after installing**: open a new terminal; on Windows sign out and in again
  if a new terminal does not help.
- **Step 2, `git` is not found**: install from the archive instead:
  `uv tool install https://github.com/etobod/chess-coach/archive/HEAD.zip`
- **Step 2, `coach` is not found afterwards**: run `uv tool update-shell` and open a new terminal.
- **Step 3, the data folder or database line fails**: the data folder is not writable; check its
  permissions and free disk space (the path is on that line).
- **Step 4, the download fails**: check the internet connection and run `coach setup` again; behind a
  proxy, download Stockfish from [stockfishchess.org](https://stockfishchess.org/download/) and give its
  path with `coach settings set engine.path <path to the stockfish program>`.
- **Step 5, Stockfish is found but does not answer**: the downloaded build does not suit this processor;
  download another build from stockfishchess.org and set `engine.path` as above.
- **Step 7, the browser does not open**: open `http://127.0.0.1:8765/` yourself; `coach serve` starts the
  site in the terminal and prints its address.

## Updating

- **Windows installer**: in the app open **Settings › App**, click **Check now**, then **Update** and
  **Install and restart**. The app also checks once a day while "Check for updates" is on.
- **Installed with `uv`**: `uv tool upgrade chess-coach`
- **Installed with pip in a venv**: run the same `pip install` command again with `--upgrade`.

## Your data

Games, analyses, notes, settings, the Claude API key you enter and the downloaded engine live in a
per-user data folder, never in the program folder:

- Windows: `%LOCALAPPDATA%\chess-coach`
- macOS: `~/Library/Application Support/chess-coach`
- Linux: `~/.local/share/chess-coach`

Uninstalling or updating keeps this folder. **Settings › Data** writes a backup zip, restores one
and can reset everything; `coach restore <zip>` restores a backup from the command line.

## Licence

- The code of this repository is under the [MIT licence](LICENSE).
- The Windows installer bundles GPL-3.0 components (python-chess), so the installer as a whole is
  distributed under GPL-3.0; its source is this repository. See `packaging/INSTALLER-LICENSE.txt`.
- Stockfish (GPL-3.0) is not part of the repository or the installer; it is downloaded on the first run.
- Third-party files and their licences are listed in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
