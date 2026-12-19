# Changelog

All notable changes to Chess Coach. Versions follow [semantic versioning](https://semver.org/).
The Windows installer of every version is on the [releases page](https://github.com/etobod/chess-coach/releases).

## 0.1.3 — 2026-12-19

### New

- **One Update on the Jobs page**: the Sync and Analyse buttons are replaced by the same **Update** as on the
  Games page, which downloads the account's new games and analyses them.
- **Training ideas are ready**: the idea of the right move is written in the background, before you play the
  drill, so "Why this move?" shows it at once instead of waiting.

### Changed

- **Explanations are kept**: changing the AI model or the language keeps every explanation already written;
  only the ones still missing are written, in the new setting.
- **The AI job picks up new work itself**: games analysed or drills added while explanations are being written
  join the same job, with no new start needed.
- **Small uppercase headings**: table heads and section headings on Games, the game page, Openings, the
  Dashboard and the Weekly report are small, uppercase and muted again, as in the approved design.

### Fixed

- The Games list no longer blinks while an update runs: only a game whose analysis finished changes its row,
  and new games come in at the top.
- The spinner in the job line no longer restarts on every refresh; its step text and bar follow the job.
- The empty Games list now names the **Update** button.
- The counts of plan reviews follow the note's text: a note changed and changed back keeps its review.
- "Last 30 days" and "Last 90 days" on Games cover exactly 30 and 90 days, as on the Dashboard.

## 0.1.2 — 2026-12-14

Not published; its changes ship in 0.1.3.

### New

- **Update on the Games page**: one **Update** button downloads the account's new games and analyses them,
  and you stay on the page. The list refreshes itself while it works, shows the new games first and marks
  each one **Analysed** as it is done; the button is disabled meanwhile. Without the engine, Update fetches
  the games only and says that the analysis needs the engine, with a link to Settings.
- **AI budget action**: **Settings › AI** lets you choose what happens when the monthly budget is reached:
  Nothing, Info (a bar at the top of every page) or Stop (explanations pause, with the same bar). The amount,
  the choice and "spent this month" sit together right after the key and the model.
- **No per-run cap**: one explanation run writes every mistake that waits; only the budget limits it.
- **Grouped settings**: the settings page is grouped under six headings, keeps its section list in view
  while you scroll, has denser rows and hides rarely changed technical fields in a closed **Advanced** fold.
- **The idea of the right move in Training**: after a right answer the coach explains in simple words what
  the engine's best move does, the opponent's best reply and the plan; after a wrong answer **Why this
  move?** shows the same text. It is written once per position and kept.
- **Show the continuation** plays the engine's best line on the Training board forward and back, without a
  key; the game's own explanation of the move, when there is one, is in a fold under the text.
- **Spinners where the engine thinks**: while a Training answer is checked, while **Add to training** makes a
  drill, and in the header job line while an analysis, lenses or drills job runs.
- **Quick install**: the README starts with a download link that always gives the newest installer; the
  release now also carries it under the fixed name `ChessCoach-Setup.exe`.

### Fixed

- Stockfish, and every other console program the app starts, no longer opens a black console window on
  Windows.

## 0.1.1 — 2026-12-14

### New

- **Restore from a backup**: **Settings › Data › Restore** reads a backup zip written by Chess Coach and
  puts your games, analyses, notes, drills and settings back; `coach restore <zip>` does the same from the
  command line. Your Claude API key, the engine path, the port, start at login and this month's AI spend
  stay as they are on this computer.
- When the backup comes from a computer with a different update source, the restore asks which one to keep.
- **Exchange-checked tension**: a capture counts as tension only when the whole exchange on that square does
  not lose material (static exchange evaluation), so "Rushed move" no longer flags positions where the
  capture was simply bad. **Settings › Thresholds** has a switch to go back to the old rule; games analysed
  earlier are recomputed once in the background.
- The **Hanging piece** tag is kept only when taking the piece really wins material after the whole exchange.

### Fixed

- The release build's README check no longer fails on coloured command-line help.

## 0.1.0 — 2026-12-13

The first public version.

- Game import from chess.com and Lichess, Stockfish analysis of every move with a cached evaluation and the
  endgame tablebase.
- Four lenses on your mistakes (tactics with motif tags, openings against your repertoire, plans and ideas,
  endgames), each mistake category ranked by its cost in rating points.
- Optional Claude AI explanations of mistakes and reviews of your own notes, backed only by engine facts.
- Dashboard, games list and game view with eval bar and graph, clock, board arrows and circles, PGN export.
- Mistakes explorer, opening tree, endgames page, drills from your own mistakes and a weekly report.
- English and Polish interface.
- Windows installer without admin rights, tray app, start at login, updates from the app, `coach doctor`,
  data exports, backup zip and reset.
