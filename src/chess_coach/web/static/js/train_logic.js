// The pure logic of the /train page: the answer's move text, the hint steps, the result state, the idea's
// text or note, the continuation's steps and the hint overlays. A classic script with no imports, so the browser and the tests (Node `vm`) load the same file.
var TrainLogic = (function () {
  var MOVE = /^([a-h][1-8])([a-h][1-8])[qrbn]?$/;

  function squares(uci) {
    var found = MOVE.exec(uci || "");
    return found ? [found[1], found[2]] : null;
  }

  return {
    // The UCI of a board move; a pawn reaching the last rank promotes to a queen.
    moveText: function (from, to, piece) {
      var pawn = typeof piece === "string" && piece.charAt(1).toLowerCase() === "p";
      var rank = to.charAt(1);
      var promotes = pawn && ((piece.charAt(0) === "w" && rank === "8") || (piece.charAt(0) === "b" && rank === "1"));
      return from + to + (promotes ? "q" : "");
    },

    // The next hint level after `used` hints, or null when all `max` are used.
    nextHint: function (used, max) {
      var count = Number(used) || 0;
      return count < max ? count + 1 : null;
    },

    // What the answer route's JSON shows: `right` or `wrong`, the position after the move, for a wrong
    // answer the punishing reply's arrow and SAN, and the game's stored explanation of the played move or null.
    resultState: function (json) {
      var data = json || {};
      var right = data.correct === true;
      return {
        state: right ? "right" : "wrong",
        fen: data.fen_after || null,
        arrow: right ? null : squares(data.reply_uci),
        replySan: right ? null : data.reply_san || null,
        playedSan: data.played_san || null,
        bestSan: data.best_san || null,
        checkedWithEngine: data.checked_with_engine !== false,
        scheduled: data.scheduled === true,
        intervalDays: typeof data.interval_days === "number" ? data.interval_days : null,
        gameExplanation: typeof data.game_explanation === "string" && data.game_explanation.trim()
          ? data.game_explanation.trim() : null,
        continuation: data.continuation && Array.isArray(data.continuation.fens) && data.continuation.fens.length >= 2
          ? data.continuation : null,
      };
    },

    // What the idea route's JSON shows: the text, or the key of its one-line note (no key, budget reached,
    // being prepared by the background pass, or could not be written: failed, no line and anything unknown).
    ideaResult: function (json) {
      var data = json || {};
      if (data.status === "ok" && typeof data.text === "string" && data.text.trim()) {
        return { text: data.text.trim(), note: null };
      }
      if (data.status === "no_key") return { text: null, note: "ideaNoKey" };
      if (data.status === "budget") return { text: null, note: "ideaBudget" };
      if (data.status === "pending") return { text: null, note: "ideaPending" };
      return { text: null, note: "ideaFailed" };
    },

    // The continuation's index after an action ("prev", "next", "first", "last"): the game page's step
    // (GameViewLogic, game_view_logic.js, loaded before this file), read at call time. Index 0 is the drill's
    // position, index k the position after the line's k-th move.
    lineStep: function (action, current, count) {
      return globalThis.GameViewLogic.step(action, current, count);
    },

    // The board at continuation index `index` of `line` ({san, uci, fens}) from the drill's `startFen`: the
    // position and the move that led to it as [from, to], or null at the start.
    lineShown: function (line, startFen, index) {
      var count = line && line.fens ? line.fens.length : 0;
      if (index <= 0 || !count) return { fen: startFen, lastMove: null };
      var at = Math.min(index, count) - 1;
      return { fen: line.fens[at], lastMove: squares(line.uci[at]) };
    },

    // The move numbers before each SAN of a line starting from `fen`, as a score writes them: "12." before
    // a White move, "12…" before a first Black move, "" before the other Black moves.
    lineNumbers: function (fen, count) {
      var fields = String(fen || "").split(" ");
      var white = fields[1] !== "b";
      var number = parseInt(fields[5], 10) || 1;
      var out = [];
      for (var i = 0; i < count; i++) {
        if (white) out.push(number + ".");
        else out.push(i === 0 ? number + "…" : "");
        if (!white) number++;
        white = !white;
      }
      return out;
    },

    // The board overlay of a hint level, from the best move's UCI: level 2 marks its from-square, level 3
    // draws its arrow; other levels draw nothing.
    hintArrow: function (level, hint) {
      var move = squares(hint);
      if (!move) return null;
      if (level === 3) return { kind: "arrow", from: move[0], to: move[1] };
      if (level === 2) return { kind: "square", square: move[0] };
      return null;
    },
  };
})();
