# chess

## Commands
- Setup: `python -m venv .venv`, then `.venv/Scripts/python -m pip install -e ".[dev]"`, then `.venv/Scripts/python -m playwright install chromium` (the browser for `tests/web/browser/`) (Windows; `.venv/bin/python` elsewhere)
- Tests: `.venv/Scripts/python -m pytest -q`
- Fast tests: `.venv/Scripts/python -m pytest -q --ignore=tests/web`

## Invariants
- The engine evaluates each position once; a rerun of analyze skips analysed games (tests/test_cli_analyze.py::test_rerun_skips).
- The AI gets only engine facts and its category comes from the dictionary; a cached explanation makes no new API call (tests/test_ai_explain.py::test_dossier_facts_only, ::test_schema_fixes_category, ::test_cache_hit_no_call).
- A review of a player's note states only facts the engine backs (tests/test_ai_review.py::test_check_note_facts).
- Every UI text exists in English and Polish (tests/test_i18n.py::test_catalogues_match).
- Every POST needs the CSRF token, and requests from a foreign host are refused (tests/web/test_security.py::test_csrf_required, ::test_foreign_host_refused).

## Manual verification / UAT
<!-- How a person checks the result by hand. -->

## Developer notes
<!-- Project conventions the code does not state by itself. A `Generated:` line names files reviews skip, e.g. `Generated: api/client_gen.py, build/`. -->

## Limits
- The app runs only on Windows desktops; never judge or fix the look at phone widths (below 768 px).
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
Widths: 768, 1440 (a Windows desktop app: no phone widths; 768 is a half-screen window)
Pages: http://127.0.0.1:8765/, http://127.0.0.1:8765/games, http://127.0.0.1:8765/games/1, http://127.0.0.1:8765/games/3?ply=6, http://127.0.0.1:8765/openings, http://127.0.0.1:8765/mistakes, http://127.0.0.1:8765/endgames, http://127.0.0.1:8765/train, http://127.0.0.1:8765/report, http://127.0.0.1:8765/settings and http://127.0.0.1:8765/settings/restore; first run .venv/Scripts/python -B tools/seed_ui_data.py loc/tmp/ui-game, then start .venv\Scripts\coach serve --port 8765 --no-browser --data loc/tmp/ui-game
Scene views: none
Design plugin: none

## Project-specific workflow
<!-- Deviations from the plugin's workflow, e.g. which documents a plan must update after a change. -->

## Tests
<!-- How the plugin's tests relate to the project's own checks. -->
- A project `qa-*` skill never checks what the plugin's part and e2e tests (the parts map of `loc/TEST-PLAN.md`) already cover: two tests of one thing cost twice and drift apart.
