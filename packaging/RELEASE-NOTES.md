## What's new in 0.1.3

- **Calm lists**: while an update runs, the Games list no longer blinks — only a game whose analysis finished changes, and new games come in at the top. The spinner in the job line keeps turning.
- **Update** on the Jobs page too: the same one button that fetches your new games and analyses them.
- **Explanations are kept** when you change the AI model or the language; only the missing ones are written.
- **Training ideas are ready** before you play a drill, so "Why this move?" answers at once.
- Small uppercase headings on the tables and sections, as in the design.
- Fixed: "Last 30/90 days" covers exactly 30/90 days; plan-review counts follow the note's text; the empty Games list names **Update**.

Also in this version, from 0.1.2 (never published on its own):

- **Update** on the Games page: one click fetches your new games and analyses them while you stay on the list; new games appear at the top and turn **Analysed** one by one.
- **AI budget**: choose in **Settings › AI** what happens when the monthly budget is reached — nothing, a bar at the top, or pausing the explanations. No more limit of 20 explanations per run.
- **Settings** grouped under six headings, with the rarely changed fields in an **Advanced** fold.
- **Training** explains the idea of the right move after you answer, and **Show the continuation** plays the engine's line on the board.
- **Spinners** show while the engine thinks: a Training answer, **Add to training**, and the job line at the top.
- **Quick install**: the README's download link always gives the newest installer.
- Fixed: no more black console window when the engine runs on Windows.

All changes: [CHANGELOG](https://github.com/etobod/chess-coach/blob/master/CHANGELOG.md).

## Install on Windows

1. Download `ChessCoach-Setup-<version>.exe` below.
2. Run it. The installer is not signed, so Windows SmartScreen may warn you: click **More info**, then **Run anyway**.
3. The installer needs no administrator rights. It puts Chess Coach on your desktop and in the Start menu and starts it; the app lives in the tray and opens in your browser.

`SHA256SUMS.txt` holds the SHA-256 checksum of the installer, if you want to check your download.

## Updating

Already using Chess Coach? You do not need to download anything by hand: open **Settings › App**, click **Check now**, then **Update** and **Install and restart**. Your games, settings and analysis are kept.

## More

Everything else — what Chess Coach does, installing on macOS or Linux, and where your data lives — is in the [README](https://github.com/etobod/chess-coach#readme).
