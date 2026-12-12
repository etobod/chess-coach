// The pure logic of the board's look: where the coordinates inside the board go, as in the mockup
// (loc/design/mockup/Board.dc.html): the rank number in the top-left corner of the left-file squares,
// the file letter in the bottom-right corner of the bottom-rank squares.
// A classic script with no imports, so the browser and the tests (Node `vm`) load the same file.
var BoardLookLogic = (function () {
  var FILES = "abcdefgh";
  var RANKS = "12345678";

  return {
    // The square a coordinate label belongs to, as the board is shown: a file letter on the bottom rank
    // (rank 1 seen from White, rank 8 from Black), a rank number on the left file (a from White, h from
    // Black); null for anything else.
    labelSquare: function (kind, label, orientation) {
      var white = orientation === "w";
      var text = String(label);
      if (text.length !== 1) return null;
      if (kind === "file" && FILES.indexOf(text) >= 0) return text + (white ? "1" : "8");
      if (kind === "rank" && RANKS.indexOf(text) >= 0) return (white ? "a" : "h") + text;
      return null;
    },

    // Where a label goes inside its square {x, y, width, height}, in board units. `insets` {edge, rankX,
    // fileX} are shares of the square: a file letter's right edge fileX inside the right side and its
    // bottom edge above the bottom; a rank number's left edge rankX inside the left side and its top edge
    // below the top. Returns {x, y, anchor, baseline} for the SVG text, or null for an unknown kind.
    coordinate: function (kind, square, insets) {
      if (kind === "file") {
        return {
          x: square.x + square.width - insets.fileX * square.width,
          y: square.y + square.height - insets.edge * square.height,
          anchor: "end",
          baseline: "auto",
        };
      }
      if (kind === "rank") {
        return {
          x: square.x + insets.rankX * square.width,
          y: square.y + insets.edge * square.height,
          anchor: "start",
          baseline: "hanging",
        };
      }
      return null;
    },

    // How far a piece drawn at `scale` of its square, shrunk towards the square's top-left corner, moves
    // right and down to stand in the middle again: half of what the scale takes away.
    pieceOffset: function (squareWidth, scale) {
      return (squareWidth - squareWidth * scale) / 2;
    },
  };
})();
