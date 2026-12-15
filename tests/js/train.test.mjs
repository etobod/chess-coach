// The pure logic of the /train page (plan 043 M5 K5), loaded from the shipped file with `vm` (never a copy).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const LOGIC = fileURLToPath(new URL("../../src/chess_coach/web/static/js/train_logic.js", import.meta.url));

function loadLogic() {
  const context = vm.createContext({});
  vm.runInContext(readFileSync(LOGIC, "utf-8"), context, { filename: LOGIC });
  const logic = vm.runInContext("TrainLogic", context);
  assert.ok(logic, "train_logic.js defines no global TrainLogic");
  return logic;
}

// Values from the vm realm are copied into this realm before a deep comparison.
const plain = (value) => JSON.parse(JSON.stringify(value));

test("train logic", () => {
  const logic = loadLogic();

  assert.equal(logic.moveText("e7", "e8", "wP"), "e7e8q");
  assert.equal(logic.moveText("e2", "e1", "bP"), "e2e1q");
  assert.equal(logic.moveText("g1", "f3", "wN"), "g1f3");
  assert.equal(logic.moveText("a7", "a8", "wR"), "a7a8");

  assert.equal(logic.nextHint(0, 3), 1);
  assert.equal(logic.nextHint(2, 3), 3);
  assert.equal(logic.nextHint(3, 3), null);

  const wrong = plain(logic.resultState({
    correct: false, reply_uci: "d8h4", reply_san: "Qh4#", fen_after: "rnbqkbnr/ppppp2p/8/5pp1/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 3",
    checked_with_engine: false, scheduled: true, interval_days: 1,
  }));
  assert.equal(wrong.state, "wrong");
  assert.deepEqual(wrong.arrow, ["d8", "h4"]);
  assert.equal(wrong.fen, "rnbqkbnr/ppppp2p/8/5pp1/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 3");
  assert.equal(wrong.replySan, "Qh4#");
  assert.equal(wrong.checkedWithEngine, false);

  const right = plain(logic.resultState({ correct: true, reply_uci: "e7e5", fen_after: "x", interval_days: 3 }));
  assert.equal(right.state, "right");
  assert.equal(right.arrow, null);
  assert.equal(right.intervalDays, 3);

  assert.deepEqual(plain(logic.hintArrow(3, "c6c8")), { kind: "arrow", from: "c6", to: "c8" });
  assert.deepEqual(plain(logic.hintArrow(2, "c6c8")), { kind: "square", square: "c6" });
  assert.equal(logic.hintArrow(1, "c6c8"), null);
});

// Plan 087 M9/M10: the idea's answer, the continuation and the game's fold.
const GAME_VIEW = fileURLToPath(new URL("../../src/chess_coach/web/static/js/game_view_logic.js", import.meta.url));

function loadWithGameView() {
  const context = vm.createContext({});
  context.globalThis = context;
  vm.runInContext(readFileSync(GAME_VIEW, "utf-8"), context, { filename: GAME_VIEW });
  vm.runInContext(readFileSync(LOGIC, "utf-8"), context, { filename: LOGIC });
  return vm.runInContext("TrainLogic", context);
}

test("idea answer: the text, or one note per cause", () => {
  const logic = loadLogic();

  const ok = plain(logic.ideaResult({ status: "ok", text: "  The knight takes the centre.  " }));
  assert.equal(ok.text, "The knight takes the centre.");
  assert.equal(ok.note, null);

  const noKey = plain(logic.ideaResult({ status: "no_key", text: null }));
  const budget = plain(logic.ideaResult({ status: "budget", text: null }));
  assert.equal(noKey.text, null);
  assert.equal(budget.text, null);
  assert.ok(noKey.note && budget.note);
  assert.notEqual(noKey.note, budget.note);
  // Failed, error, no line, an empty ok text and no answer at all share the "could not be written" note.
  const failed = plain(logic.ideaResult({ status: "failed", text: null })).note;
  assert.ok(failed && failed !== noKey.note && failed !== budget.note);
  for (const json of [{ status: "error" }, { status: "no_line" }, { status: "ok", text: "  " }, null]) {
    assert.deepEqual(plain(logic.ideaResult(json)), { text: null, note: failed });
  }
});

// Plan 093 AC-10: an idea not stored yet answers `pending`, which has its own "being prepared" note.
test("idea answer: pending has its own note", () => {
  const logic = loadLogic();

  const pending = plain(logic.ideaResult({ status: "pending", text: null }));
  assert.deepEqual(pending, { text: null, note: "ideaPending" });
  for (const status of ["no_key", "budget", "failed"]) {
    assert.notEqual(plain(logic.ideaResult({ status, text: null })).note, pending.note, status);
  }
});

test("answer: game explanation and continuation", () => {
  const logic = loadLogic();
  const line = {
    san: ["e4", "e5", "Nf3"], uci: ["e2e4", "e7e5", "g1f3"],
    fens: [
      "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1",
      "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
      "rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2",
    ],
  };
  const withBoth = plain(logic.resultState({ correct: true, game_explanation: " Text. ", continuation: line }));
  assert.equal(withBoth.gameExplanation, "Text.");
  assert.deepEqual(withBoth.continuation, line);

  const without = plain(logic.resultState({ correct: false, game_explanation: null, continuation: null }));
  assert.equal(without.gameExplanation, null);
  assert.equal(without.continuation, null);
  assert.equal(plain(logic.resultState({ correct: true, game_explanation: "   " })).gameExplanation, null);
});

test("continuation steps", () => {
  const logic = loadWithGameView();
  const start = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";
  const line = { san: ["e4", "e5"], uci: ["e2e4", "e7e5"], fens: ["fen-after-e4", "fen-after-e5"] };

  assert.deepEqual(plain(logic.lineShown(line, start, 0)), { fen: start, lastMove: null });
  assert.deepEqual(plain(logic.lineShown(line, start, 1)), { fen: "fen-after-e4", lastMove: ["e2", "e4"] });
  assert.deepEqual(plain(logic.lineShown(line, start, 2)), { fen: "fen-after-e5", lastMove: ["e7", "e5"] });

  assert.equal(logic.lineStep("next", 0, 2), 1);
  assert.equal(logic.lineStep("next", 2, 2), 2);
  assert.equal(logic.lineStep("prev", 1, 2), 0);
  assert.equal(logic.lineStep("prev", 0, 2), 0);
  assert.equal(logic.lineStep("first", 2, 2), 0);
  assert.equal(logic.lineStep("last", 0, 2), 2);

  assert.deepEqual(plain(logic.lineNumbers(start, 3)), ["1.", "", "2."]);
  assert.deepEqual(plain(logic.lineNumbers("8/8/8/8/8/8/8/8 b - - 0 12", 3)), ["12…", "13.", ""]);
});
