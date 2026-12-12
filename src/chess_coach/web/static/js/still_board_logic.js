// The pure logic of the still boards (openings and mistakes pages): the overlays a holder asks for and
// which holders to build or destroy after a swap.
// A classic script with no imports, so the browser and the tests (Node `vm`) load the same file.
var StillBoardLogic = (function () {
  var SQUARE = "[a-h][1-8]";
  var MOVE = new RegExp("^(" + SQUARE + ")(" + SQUARE + ")$");
  var MARK = new RegExp("^(" + SQUARE + "):(inaccuracy|mistake|blunder)$");

  function move(value) {
    var found = MOVE.exec(value || "");
    return found ? [found[1], found[2]] : null;
  }

  return {
    // {lastMove, arrow, marker} from a holder's data-last-move ("e2e4"), data-arrow ("d2d4") and
    // data-mark ("e4:blunder"); null for each absent or malformed value.
    overlays: function (dataset) {
      var data = dataset || {};
      var mark = MARK.exec(data.mark || "");
      return {
        lastMove: move(data.lastMove),
        arrow: move(data.arrow),
        marker: mark ? { square: mark[1], quality: mark[2] } : null,
      };
    },

    // The holders to build (in the page, not built yet) and to destroy (built, gone from the page).
    plan: function (built, current) {
      var before = built || [];
      var now = current || [];
      return {
        build: now.filter(function (holder) { return before.indexOf(holder) < 0; }),
        destroy: before.filter(function (holder) { return now.indexOf(holder) < 0; }),
      };
    },
  };
})();
