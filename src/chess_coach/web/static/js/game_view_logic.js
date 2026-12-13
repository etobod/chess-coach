// The pure logic of the game page: which position to show after an action.
// A classic script with no imports, so the browser and the tests (Node `vm`) load the same file.
// A position index runs from 0 (the start) to the number of plies (the final position).
var GameViewLogic = (function () {
  var START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1";

  // Keys typed into these fields belong to the field.
  var FIELDS = ["INPUT", "TEXTAREA", "SELECT"];
  var MOVES = { ArrowLeft: "prev", ArrowRight: "next", Home: "first", End: "last" };
  var TOGGLES = { f: "flip", a: "arrows", z: "analysis", x: "clear", "?": "help" };

  function clamp(index, count) {
    return Math.max(0, Math.min(count, index));
  }

  return {
    START_FEN: START_FEN,

    // The page opens on the final position.
    initial: function (count) {
      return count;
    },

    // "first", "prev", "next" or "last" from `current`; never below the start or past the end.
    step: function (action, current, count) {
      if (action === "first") return 0;
      if (action === "last") return count;
      if (action === "prev") return clamp(current - 1, count);
      if (action === "next") return clamp(current + 1, count);
      return clamp(current, count);
    },

    // A click on the move of ply `ply` shows the position after it.
    select: function (ply, count) {
      return clamp(ply, count);
    },

    // The position at `index` and the move that led to it, as [from, to], or null at the start.
    shown: function (plies, index) {
      if (index <= 0 || !plies.length) {
        return { fen: plies.length ? plies[0].fen_before : START_FEN, lastMove: null };
      }
      var ply = plies[Math.min(index, plies.length) - 1];
      return { fen: ply.fen_after, lastMove: [ply.uci.slice(0, 2), ply.uci.slice(2, 4)] };
    },

    // The engine lines of the position at `index`: those of the next ply's position before; none at the end.
    linesAt: function (plies, index) {
      if (index < 0 || index >= plies.length) return [];
      return plies[index].lines || [];
    },

    // Line `line` of the position at `index`, previewed `moves` moves deep: that FEN and the arrow of its
    // next move (null past the end); null when the line does not exist.
    preview: function (plies, index, line, moves) {
      var lines = this.linesAt(plies, index);
      var chosen = lines[line];
      if (!chosen || !chosen.uci.length) return null;
      var depth = Math.max(0, Math.min(chosen.fens.length, moves));
      var fen = depth === 0 ? this.shown(plies, index).fen : chosen.fens[depth - 1];
      var next = chosen.uci[depth];
      return { fen: fen, arrow: next ? [next.slice(0, 2), next.slice(2, 4)] : null };
    },

    // The best-move arrow (when `arrows` is on) and the quality marker on the destination square,
    // only after a flagged ply.
    marks: function (plies, index, arrows) {
      var ply = index > 0 && index <= plies.length ? plies[index - 1] : null;
      if (!ply || !ply.quality) return { arrow: null, marker: null };
      var best = arrows && ply.best_uci ? [ply.best_uci.slice(0, 2), ply.best_uci.slice(2, 4)] : null;
      return { arrow: best, marker: { square: ply.uci.slice(2, 4), quality: ply.quality } };
    },

    // What a key does at position `index`: {action: "go", index} or a toggle ("flip", "arrows",
    // "analysis", "clear", "help"); null for other keys and for keys typed into a form field.
    key: function (key, target, index, plies, player) {
      if (target && (FIELDS.indexOf(String(target.tagName).toUpperCase()) >= 0 || target.isContentEditable)) {
        return null;
      }
      var count = plies.length;
      if (MOVES[key]) return { action: "go", index: this.step(MOVES[key], index, count) };
      if (key === "ArrowUp" || key === "ArrowDown") {
        var found = index;
        for (var i = 0; i < count; i++) {
          var ply = plies[i];
          if (!ply.quality || ply.color !== player) continue;
          var after = i + 1;
          if (key === "ArrowDown" && after > index) { found = after; break; }
          if (key === "ArrowUp" && after < index) found = after;
        }
        return { action: "go", index: found };
      }
      return TOGGLES[key] ? { action: TOGGLES[key] } : null;
    },

    // A click on `link`: a key-moment link jumps the board; anything else is left alone (null).
    // The link carries its ply in `data-moment-ply`; the board shows the position after it, never past the end.
    moment: function (link, count) {
      var raw = link ? link.getAttribute("data-moment-ply") : null;
      if (raw === null || !/^\d+$/.test(raw)) return null;
      return { action: "go", index: clamp(parseInt(raw, 10), count), prevent: true };
    },

    // The sound of a step from position `from` to `to`: "capture", "move" or null.
    // Only a step forward sounds, with the move it lands on; SAN marks every capture (en passant too) with "x".
    sound: function (plies, from, to, on) {
      if (!on || to <= from || to < 1 || to > plies.length) return null;
      return String(plies[to - 1].san || "").indexOf("x") >= 0 ? "capture" : "move";
    },
  };
})();
