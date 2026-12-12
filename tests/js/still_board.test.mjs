// The pure logic of the still board (plan 038 M4), loaded from the shipped file with `vm` (never a copy).
// Assumption: the classic logic file defines the global `StillBoardLogic` (named after the file,
// as game_view_logic.js defines `GameViewLogic`), and `plan` returns `{build, destroy}`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const LOGIC = fileURLToPath(new URL("../../src/chess_coach/web/static/js/still_board_logic.js", import.meta.url));

function loadLogic() {
  const context = vm.createContext({});
  vm.runInContext(readFileSync(LOGIC, "utf-8"), context, { filename: LOGIC });
  const logic = vm.runInContext("StillBoardLogic", context);
  assert.ok(logic, "still_board_logic.js defines no global StillBoardLogic");
  return logic;
}

// Values from the vm realm are copied into this realm before a deep comparison.
function plain(overlays) {
  return {
    lastMove: overlays.lastMove === null ? null : [...overlays.lastMove],
    arrow: overlays.arrow === null ? null : [...overlays.arrow],
    marker: overlays.marker === null ? null : { ...overlays.marker },
  };
}

test("overlays", () => {
  const logic = loadLogic();

  // All three attributes given (as an element's dataset gives them).
  assert.deepEqual(
    plain(logic.overlays({ lastMove: "e2e4", arrow: "d2d4", mark: "e4:blunder" })),
    { lastMove: ["e2", "e4"], arrow: ["d2", "d4"], marker: { square: "e4", quality: "blunder" } },
  );

  // An empty dataset: three nulls.
  assert.deepEqual(plain(logic.overlays({})), { lastMove: null, arrow: null, marker: null });

  // A malformed square nulls only that part.
  assert.deepEqual(
    plain(logic.overlays({ lastMove: "e9e4", arrow: "d2d4", mark: "e4:blunder" })),
    { lastMove: null, arrow: ["d2", "d4"], marker: { square: "e4", quality: "blunder" } },
  );
  assert.deepEqual(
    plain(logic.overlays({ lastMove: "e2e4", arrow: "e9e4", mark: "e4:blunder" })),
    { lastMove: ["e2", "e4"], arrow: null, marker: { square: "e4", quality: "blunder" } },
  );

  // An unknown quality nulls only the marker.
  assert.deepEqual(
    plain(logic.overlays({ lastMove: "e2e4", arrow: "d2d4", mark: "e4:great" })),
    { lastMove: ["e2", "e4"], arrow: ["d2", "d4"], marker: null },
  );
});

test("plan", () => {
  const logic = loadLogic();
  // Holders stand in for elements: compared by identity.
  const A = { name: "A" };
  const B = { name: "B" };
  const C = { name: "C" };
  const result = (built, current) => {
    const out = logic.plan(built, current);
    return { build: [...out.build], destroy: [...out.destroy] };
  };

  // B stays, C is new, A was replaced.
  const swapped = result([A, B], [B, C]);
  assert.equal(swapped.build.length, 1);
  assert.equal(swapped.build[0], C);
  assert.equal(swapped.destroy.length, 1);
  assert.equal(swapped.destroy[0], A);

  // Nothing built yet: build every current holder.
  const fresh = result([], [A, B, C]);
  assert.equal(fresh.build.length, 3);
  assert.equal(fresh.build[0], A);
  assert.equal(fresh.build[1], B);
  assert.equal(fresh.build[2], C);
  assert.equal(fresh.destroy.length, 0);

  // The same holders: nothing to do.
  assert.deepEqual(result([A, B], [A, B]), { build: [], destroy: [] });
});
