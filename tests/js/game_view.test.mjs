// The pure logic of the game page, loaded from the shipped file with `vm` (never a copy).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const LOGIC = fileURLToPath(new URL("../../src/chess_coach/web/static/js/game_view_logic.js", import.meta.url));

function loadLogic() {
  const context = vm.createContext({});
  vm.runInContext(readFileSync(LOGIC, "utf-8"), context, { filename: LOGIC });
  const logic = vm.runInContext("GameViewLogic", context);
  assert.ok(logic, "game_view_logic.js defines no global GameViewLogic");
  return logic;
}

// 1. e4 e5 2. Nf3: three plies, as games.game_view gives them.
const START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
const AFTER_E4 = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1";
const AFTER_E5 = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2";
const AFTER_NF3 = "rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2";
const PLIES = [
  { ply: 1, uci: "e2e4", fen_before: START, fen_after: AFTER_E4 },
  { ply: 2, uci: "e7e5", fen_before: AFTER_E4, fen_after: AFTER_E5 },
  { ply: 3, uci: "g1f3", fen_before: AFTER_E5, fen_after: AFTER_NF3 },
];

test("navigation", () => {
  const logic = loadLogic();
  const count = PLIES.length;

  // The position index: 0 is the start, `count` the final position.
  assert.equal(logic.initial(count), count);
  assert.equal(logic.step("first", 2, count), 0);
  assert.equal(logic.step("last", 0, count), count);
  assert.equal(logic.step("next", 1, count), 2);
  assert.equal(logic.step("prev", 2, count), 1);
  // Never below the start or past the end.
  assert.equal(logic.step("prev", 0, count), 0);
  assert.equal(logic.step("next", count, count), count);
  // A click on a move shows the position after it.
  assert.equal(logic.select(2, count), 2);
  assert.equal(logic.select(0, count), 0);
  assert.equal(logic.select(count + 5, count), count);
  assert.equal(logic.select(-1, count), 0);

  // The start: the first ply's position before, no last move.
  assert.deepEqual({ ...logic.shown(PLIES, 0) }, { fen: START, lastMove: null });
  // After each ply: its fen_after, its move as the last move.
  for (const [index, ply] of PLIES.entries()) {
    const shown = logic.shown(PLIES, index + 1);
    assert.equal(shown.fen, ply.fen_after);
    assert.deepEqual([...shown.lastMove], [ply.uci.slice(0, 2), ply.uci.slice(2, 4)]);
  }
  // A game without moves shows the standard start.
  assert.equal(logic.shown([], 0).fen, START);
});


// Engine lines of the start position (the first ply's fen_before), as games.game_view gives them.
const AFTER_D4 = "rnbqkbnr/pppppppp/8/8/3P4/8/PPP1PPPP/RNBQKBNR b KQkq - 0 1";
const AFTER_D4_D5 = "rnbqkbnr/ppp1pppp/8/3p4/3P4/8/PPP1PPPP/RNBQKBNR w KQkq - 0 2";
const LINE_E4 = { san: ["e4", "e5"], uci: ["e2e4", "e7e5"], fens: [AFTER_E4, AFTER_E5] };
const LINE_D4 = { san: ["d4", "d5"], uci: ["d2d4", "d7d5"], fens: [AFTER_D4, AFTER_D4_D5] };
const ANALYSED = [
  { ply: 1, uci: "e2e4", fen_before: START, fen_after: AFTER_E4, quality: null, best_uci: "e2e4", lines: [LINE_E4, LINE_D4] },
  { ply: 2, uci: "e7e5", fen_before: AFTER_E4, fen_after: AFTER_E5, quality: "blunder", best_uci: "c7c5", lines: [] },
  { ply: 3, uci: "g1f3", fen_before: AFTER_E5, fen_after: AFTER_NF3, quality: null, best_uci: "g1f3", lines: [] },
];

test("preview and arrows", () => {
  const logic = loadLogic();

  // The lines shown at a position are those of the next ply's position before; none at the end.
  assert.deepEqual([...logic.linesAt(ANALYSED, 0)].map((line) => line.uci[0]), ["e2e4", "d2d4"]);
  assert.equal(logic.linesAt(ANALYSED, ANALYSED.length).length, 0);

  // Previewing line 1 (d4 d5) at the start: after k moves, that FEN and the arrow of the next move.
  const zero = logic.preview(ANALYSED, 0, 1, 0);
  assert.equal(zero.fen, START);
  assert.deepEqual([...zero.arrow], ["d2", "d4"]);
  const one = logic.preview(ANALYSED, 0, 1, 1);
  assert.equal(one.fen, AFTER_D4);
  assert.deepEqual([...one.arrow], ["d7", "d5"]);
  const two = logic.preview(ANALYSED, 0, 1, 2);
  assert.equal(two.fen, AFTER_D4_D5);
  assert.equal(two.arrow, null);
  // Past the line's end it stays on its last position.
  assert.equal(logic.preview(ANALYSED, 0, 1, 9).fen, AFTER_D4_D5);
  // A line that does not exist gives no preview.
  assert.equal(logic.preview(ANALYSED, 0, 5, 1), null);

  // Ending the preview gives back the current position: what `shown` gives.
  assert.equal(logic.shown(ANALYSED, 0).fen, START);

  // Best-move arrow and quality marker: only after a flagged ply, with arrows on.
  const flagged = logic.marks(ANALYSED, 2, true);
  assert.deepEqual([...flagged.arrow], ["c7", "c5"]);
  assert.deepEqual({ ...flagged.marker }, { square: "e5", quality: "blunder" });
  const hidden = logic.marks(ANALYSED, 2, false);
  assert.equal(hidden.arrow, null);
  assert.deepEqual({ ...hidden.marker }, { square: "e5", quality: "blunder" });
  for (const index of [0, 1, 3]) {
    const plain = logic.marks(ANALYSED, index, true);
    assert.equal(plain.arrow, null);
    assert.equal(plain.marker, null);
  }
});

test("keys", () => {
  const logic = loadLogic();
  // Five plies; the player is White, whose flagged moves are plies 1 and 5 (ply 2 is Black's, not the player's).
  const flagged = [
    { ply: 1, color: "white", quality: "mistake" },
    { ply: 2, color: "black", quality: "blunder" },
    { ply: 3, color: "white", quality: null },
    { ply: 4, color: "black", quality: null },
    { ply: 5, color: "white", quality: "blunder" },
  ];
  const body = { tagName: "BODY" };
  const go = (key, index, plies = flagged, player = "white") => {
    const result = logic.key(key, body, index, plies, player);
    return result && result.action === "go" ? result.index : result;
  };

  // Left/right step, Home/End jump, never outside 0..count.
  assert.equal(go("ArrowRight", 2), 3);
  assert.equal(go("ArrowLeft", 2), 1);
  assert.equal(go("ArrowLeft", 0), 0);
  assert.equal(go("ArrowRight", 5), 5);
  assert.equal(go("Home", 3), 0);
  assert.equal(go("End", 1), 5);

  // Up/down: the previous/next flagged move of the player, shown after it; Black's blunder is skipped.
  assert.equal(go("ArrowDown", 0), 1);
  assert.equal(go("ArrowDown", 1), 5);
  assert.equal(go("ArrowDown", 5), 5);
  assert.equal(go("ArrowUp", 5), 1);
  assert.equal(go("ArrowUp", 1), 1);
  assert.equal(go("ArrowUp", 4), 1);
  // Playing Black, only ply 2 counts.
  assert.equal(go("ArrowDown", 0, flagged, "black"), 2);
  assert.equal(go("ArrowDown", 2, flagged, "black"), 2);
  // No flagged moves: stay put.
  const clean = flagged.map((ply) => ({ ...ply, quality: null }));
  assert.equal(go("ArrowDown", 2, clean), 2);
  assert.equal(go("ArrowUp", 2, clean), 2);

  // The toggles and the dialog.
  assert.equal(logic.key("f", body, 2, flagged, "white").action, "flip");
  assert.equal(logic.key("a", body, 2, flagged, "white").action, "arrows");
  assert.equal(logic.key("z", body, 2, flagged, "white").action, "analysis");
  assert.equal(logic.key("?", body, 2, flagged, "white").action, "help");
  // Other keys do nothing.
  assert.equal(logic.key("q", body, 2, flagged, "white"), null);

  // Keys typed into a form field are ignored.
  for (const tagName of ["INPUT", "TEXTAREA", "SELECT"]) {
    assert.equal(logic.key("ArrowRight", { tagName }, 2, flagged, "white"), null);
    assert.equal(logic.key("f", { tagName }, 2, flagged, "white"), null);
  }
  assert.equal(logic.key("f", { tagName: "DIV", isContentEditable: true }, 2, flagged, "white"), null);
});

// 1. e4 d5 2. exd5: the third ply is a capture.
const CAPTURES = [
  { ply: 1, san: "e4", uci: "e2e4" },
  { ply: 2, san: "d5", uci: "d7d5" },
  { ply: 3, san: "exd5", uci: "e4d5" },
];

test("sounds", () => {
  const logic = loadLogic();
  // Forward one move: the move sound, or the capture sound for a capture.
  assert.equal(logic.sound(CAPTURES, 0, 1, true), "move");
  assert.equal(logic.sound(CAPTURES, 2, 3, true), "capture");
  // A jump forward sounds the move it lands on.
  assert.equal(logic.sound(CAPTURES, 0, 3, true), "capture");
  assert.equal(logic.sound(CAPTURES, 0, 2, true), "move");
  // Back, standing still, or sounds off: nothing.
  assert.equal(logic.sound(CAPTURES, 3, 2, true), null);
  assert.equal(logic.sound(CAPTURES, 3, 0, true), null);
  assert.equal(logic.sound(CAPTURES, 2, 2, true), null);
  assert.equal(logic.sound(CAPTURES, 2, 3, false), null);
  assert.equal(logic.sound(CAPTURES, 0, 1, false), null);
});

test("key moment link jumps to its ply", () => {
  const logic = loadLogic();
  // A link element as the click handler sees it: only its attributes matter.
  const link = (attributes) => ({ getAttribute: (name) => (name in attributes ? attributes[name] : null) });

  // A key-moment link: the board goes to the position after its ply, and the navigation is prevented.
  assert.deepEqual({ ...logic.moment(link({ "data-moment-ply": "6", href: "?ply=6" }), 40) },
    { action: "go", index: 6, prevent: true });
  assert.deepEqual({ ...logic.moment(link({ "data-moment-ply": "1", href: "?ply=1" }), 40) },
    { action: "go", index: 1, prevent: true });
  // Never past the end.
  assert.deepEqual({ ...logic.moment(link({ "data-moment-ply": "50", href: "?ply=50" }), 40) },
    { action: "go", index: 40, prevent: true });

  // Any other link, a broken ply, or no link at all: no jump, no prevented navigation.
  assert.equal(logic.moment(link({ href: "/games" }), 40), null);
  assert.equal(logic.moment(link({ href: "?ply=6" }), 40), null);
  assert.equal(logic.moment(link({ "data-moment-ply": "x", href: "?ply=x" }), 40), null);
  assert.equal(logic.moment(null, 40), null);
});

test("x clears the marks of the position", () => {
  // Plan 065 M4 (AC-08): `x` is the action `clear`, also on a game without analysis, never in a form field.
  const logic = loadLogic();
  const body = { tagName: "BODY" };
  const plain = [{ ply: 1, color: "white", quality: null }, { ply: 2, color: "black", quality: null }];

  assert.equal(logic.key("x", body, 1, plain, "white").action, "clear");
  assert.equal(logic.key("x", body, 0, [], "black").action, "clear");
  for (const tagName of ["INPUT", "TEXTAREA", "SELECT"]) {
    assert.equal(logic.key("x", { tagName }, 1, plain, "white"), null);
  }
  assert.equal(logic.key("x", { tagName: "DIV", isContentEditable: true }, 1, plain, "white"), null);
});
