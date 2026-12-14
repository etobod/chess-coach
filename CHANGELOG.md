# Changelog

All notable changes to Chess Coach. Versions follow [semantic versioning](https://semver.org/).
The Windows installer of every version is on the [releases page](https://github.com/etobod/chess-coach/releases).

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
