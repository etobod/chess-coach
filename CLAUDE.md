# chess

## Commands
- Setup: `python -m venv .venv`, then `.venv/Scripts/python -m pip install -e ".[dev]"` (Windows; `.venv/bin/python` elsewhere)
- Tests: `.venv/Scripts/python -m pytest -q`

## Invariants
<!-- Correctness rules that every review checks. -->

## Manual verification / UAT
<!-- How a person checks the result by hand. -->

## Developer notes
<!-- Project conventions the code does not state by itself. A `Generated:` line names files reviews skip, e.g. `Generated: api/client_gen.py, build/`. -->

## Limits
- The Claude API key lives in the user's data folder (entered in settings), never in the repository.
- chess.com PubAPI requests go one after another, never in parallel; handle `429 Too Many Requests`; send a User-Agent with contact details.
- No hard-coded thresholds or limits: they belong in the config file.

## User language
Polish

## Diagrams
<!-- Topics whose diagram `loc-diagram` keeps up to date in `loc/diagrams/` besides the project overview, one per line, e.g. "saving an entry". Empty: only the overview. -->

## Frontend
<!-- Only for a project with a user interface; empty: none. The UI check command (masterskills scripts/ui_check.py, which fails on a defect and takes the screenshot), Screenshots: on or declined, References: on or off, the tokens file, the pages and the widths, e.g. 375, 768, 1440; Scene views: the project's own screenshot command for states an address cannot reach, or none; an optional design plugin and its review command. Plans prove UI milestones with them, loc-review runs the design review. -->
UI check: sh "${CLAUDE_PLUGIN_ROOT}/scripts/py.sh" scripts/ui_check.py
Screenshots: on
References: on
Tokens: src/chess_coach/web/static/css/tokens.css
Widths: 375, 768, 1440
Pages: http://127.0.0.1:8765/, http://127.0.0.1:8765/games, http://127.0.0.1:8765/games/1, http://127.0.0.1:8765/games/3?ply=6, http://127.0.0.1:8765/openings, http://127.0.0.1:8765/mistakes, http://127.0.0.1:8765/endgames and http://127.0.0.1:8765/train; first run .venv/Scripts/python -B tools/seed_ui_data.py loc/tmp/ui-game, then start .venv\Scripts\coach serve --port 8765 --no-browser --data loc/tmp/ui-game
Scene views: none
Design plugin: none

## Project-specific workflow
<!-- Deviations from the plugin's workflow, e.g. which documents a plan must update after a change. -->
