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
