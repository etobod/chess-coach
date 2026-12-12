// The pure logic of the /train page: the answer's move text, the hint steps, the result state and the
// hint overlays. A classic script with no imports, so the browser and the tests (Node `vm`) load the same file.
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

    // What the answer route's JSON shows: `right` or `wrong`, the position after the move, and for a wrong
    // answer the punishing reply's arrow and SAN.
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
      };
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
