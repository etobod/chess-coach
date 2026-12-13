// The pure logic of the player's own board marks (B-35): arrows and circles drawn with the right mouse button,
// as on the Lichess analysis board. A classic script with no imports, so the browser and the tests (Node `vm`)
// load the same file. A mark is {kind: "arrow" | "circle", orig, dest, colour}; a circle has dest === orig.
var AnnotationsLogic = (function () {
  function same(a, b) {
    return a.kind === b.kind && a.orig === b.orig && a.dest === b.dest;
  }

  return {
    // The colour of a mark from the modifier keys held: none, Shift, Alt, or Shift+Alt.
    colour: function (event) {
      var shift = Boolean(event && event.shiftKey);
      var alt = Boolean(event && event.altKey);
      if (shift && alt) return "extra";
      if (shift) return "alert";
      if (alt) return "info";
      return "primary";
    },

    // The mark of a right press on `start` and release on `end`: a circle on one square, an arrow between two;
    // null when either square is missing.
    mark: function (start, end, colour) {
      if (!start || !end) return null;
      if (start === end) return { kind: "circle", orig: start, dest: start, colour: colour };
      return { kind: "arrow", orig: start, dest: end, colour: colour };
    },

    // A new list with `mark` toggled: the same mark in the same colour goes, in another colour it takes the new
    // colour, a new one is added at the end. The input list is left unchanged.
    toggle: function (marks, mark) {
      var list = (marks || []).slice();
      if (!mark) return list;
      for (var i = 0; i < list.length; i++) {
        if (!same(list[i], mark)) continue;
        if (list[i].colour === mark.colour) {
          list.splice(i, 1);
        } else {
          list[i] = { kind: mark.kind, orig: mark.orig, dest: mark.dest, colour: mark.colour };
        }
        return list;
      }
      list.push({ kind: mark.kind, orig: mark.orig, dest: mark.dest, colour: mark.colour });
      return list;
    },

    // The marks of position `ply` from the page's annotations (keys are ply numbers as strings), or [].
    forPly: function (annotations, ply) {
      var list = annotations ? annotations[String(ply)] : null;
      return list || [];
    },
  };
})();
