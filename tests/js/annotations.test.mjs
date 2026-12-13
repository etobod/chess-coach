// Plan 065 M3 (AC-05): the pure logic of the player's own board marks, loaded from the shipped file with `vm`
// (never a copy).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const LOGIC = fileURLToPath(new URL("../../src/chess_coach/web/static/js/annotations_logic.js", import.meta.url));

function loadLogic() {
  const context = vm.createContext({});
  vm.runInContext(readFileSync(LOGIC, "utf-8"), context, { filename: LOGIC });
  const logic = vm.runInContext("AnnotationsLogic", context);
  assert.ok(logic, "annotations_logic.js defines no global AnnotationsLogic");
  return logic;
}

// Objects made inside the `vm` context have another Object prototype: compare plain copies.
const plain = (value) => JSON.parse(JSON.stringify(value));

const arrow = (orig, dest, colour) => ({ kind: "arrow", orig, dest, colour });
const circle = (square, colour) => ({ kind: "circle", orig: square, dest: square, colour });

test("colour from the modifier keys", () => {
  const logic = loadLogic();

  assert.equal(logic.colour({ shiftKey: false, altKey: false }), "primary");
  assert.equal(logic.colour({ shiftKey: true, altKey: false }), "alert");
  assert.equal(logic.colour({ shiftKey: false, altKey: true }), "info");
  assert.equal(logic.colour({ shiftKey: true, altKey: true }), "extra");
});

test("mark from the press and release squares", () => {
  const logic = loadLogic();

  assert.deepEqual(plain(logic.mark("e4", "e4", "alert")), circle("e4", "alert"));
  assert.deepEqual(plain(logic.mark("e2", "e4", "primary")), arrow("e2", "e4", "primary"));
  assert.deepEqual(plain(logic.mark("h8", "a1", "extra")), arrow("h8", "a1", "extra"));
  // A press or a release off the board: no mark.
  assert.equal(logic.mark(null, "e4", "primary"), null);
  assert.equal(logic.mark("e4", null, "primary"), null);
  assert.equal(logic.mark(undefined, undefined, "primary"), null);
  assert.equal(logic.mark("", "e4", "primary"), null);
});

test("toggle adds, recolours and removes", () => {
  const logic = loadLogic();
  const marks = [arrow("e2", "e4", "primary"), circle("d5", "alert")];
  const before = plain(marks);

  // A new mark is added at the end.
  assert.deepEqual(plain(logic.toggle(marks, circle("f6", "alert"))),
    [arrow("e2", "e4", "primary"), circle("d5", "alert"), circle("f6", "alert")]);
  // The same kind, squares and colour: removed.
  assert.deepEqual(plain(logic.toggle(marks, arrow("e2", "e4", "primary"))), [circle("d5", "alert")]);
  assert.deepEqual(plain(logic.toggle(marks, circle("d5", "alert"))), [arrow("e2", "e4", "primary")]);
  // The same kind and squares in another colour: it takes the new colour, in its place.
  assert.deepEqual(plain(logic.toggle(marks, arrow("e2", "e4", "info"))),
    [arrow("e2", "e4", "info"), circle("d5", "alert")]);
  // The reverse arrow and a circle on an arrow's square are other marks.
  assert.deepEqual(plain(logic.toggle(marks, arrow("e4", "e2", "primary"))),
    [arrow("e2", "e4", "primary"), circle("d5", "alert"), arrow("e4", "e2", "primary")]);
  assert.deepEqual(plain(logic.toggle(marks, circle("e2", "primary"))),
    [arrow("e2", "e4", "primary"), circle("d5", "alert"), circle("e2", "primary")]);
  // An empty list.
  assert.deepEqual(plain(logic.toggle([], circle("a1", "extra"))), [circle("a1", "extra")]);

  // The input list and its marks are left unchanged.
  assert.deepEqual(plain(marks), before);
});

test("forPly", () => {
  const logic = loadLogic();
  // As the page's `#game-data` carries them: string keys holding the ply numbers.
  const annotations = { 0: [circle("e4", "info")], 6: [arrow("f3", "g5", "primary"), circle("f7", "alert")] };
  const fromJson = JSON.parse(JSON.stringify(annotations));

  assert.deepEqual(plain(logic.forPly(fromJson, 6)), [arrow("f3", "g5", "primary"), circle("f7", "alert")]);
  assert.deepEqual(plain(logic.forPly(fromJson, 0)), [circle("e4", "info")]);
  assert.deepEqual(plain(logic.forPly(fromJson, 3)), []);
  assert.deepEqual(plain(logic.forPly({}, 1)), []);
});
