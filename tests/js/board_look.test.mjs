// Board coordinates as in the mockup (plan 042 M1): the shipped board_look_logic.js is loaded into
// globalThis with `vm.runInThisContext` (never a copy), a minimal `document.createElementNS` stub is
// installed, and only then is board_overlays.js imported.
// Assumptions (cm-chessboard's extension API, which the plan builds on):
// - board_overlays.js exports the extension class under the name `Coordinates`;
// - an extension is built as `new Class(chessboard, props)` and registers its callbacks through
//   `chessboard.state.extensionPoints[name]` (cm-chessboard's `registerExtensionPoint`); the board invokes
//   every `afterRedrawBoard` callback after a redraw;
// - the board's orientation is `chessboard.getOrientation()` / `chessboard.state.orientation`, its
//   border type `chessboard.props.style.borderType`; the view's square size is
//   `view.squareWidth` x `view.squareHeight` and `view.squareToPoint(square)` gives the square's
//   top-left corner;
// - the inline font size is the text's inline style `font-size`.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const JS_DIR = new URL("../../src/chess_coach/web/static/js/", import.meta.url);
const LOOK_LOGIC = fileURLToPath(new URL("board_look_logic.js", JS_DIR));
const OVERLAYS = new URL("board_overlays.js", JS_DIR).href;
const SVG_NS = "http://www.w3.org/2000/svg";

// ------------------------------------------------------------------ minimal DOM stub

function kebab(name) {
  return name.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());
}

function makeStyle() {
  const props = new Map();
  const api = {
    setProperty(name, value) {
      if (value === null || value === undefined || value === "") props.delete(name);
      else props.set(name, String(value));
    },
    getPropertyValue(name) {
      return props.get(name) ?? "";
    },
    removeProperty(name) {
      const old = props.get(name) ?? "";
      props.delete(name);
      return old;
    },
  };
  return new Proxy(api, {
    get(target, key) {
      if (key in target) return target[key];
      if (key === "cssText") return [...props].map(([k, v]) => `${k}: ${v};`).join(" ");
      if (typeof key === "string") return props.get(kebab(key)) ?? "";
      return undefined;
    },
    set(target, key, value) {
      if (key === "cssText") {
        props.clear();
        for (const part of String(value).split(";")) {
          const at = part.indexOf(":");
          if (at < 0) continue;
          const name = part.slice(0, at).trim();
          if (name) props.set(name, part.slice(at + 1).trim());
        }
        return true;
      }
      if (typeof key === "string") {
        target.setProperty(key.startsWith("--") ? key : kebab(key), value);
        return true;
      }
      return false;
    },
  });
}

class FakeClassList {
  constructor() {
    this.names = [];
  }
  add(...names) {
    for (const name of names) if (!this.names.includes(name)) this.names.push(name);
  }
  remove(...names) {
    this.names = this.names.filter((name) => !names.includes(name));
  }
  contains(name) {
    return this.names.includes(name);
  }
  toggle(name, force) {
    const on = force === undefined ? !this.contains(name) : force;
    if (on) this.add(name);
    else this.remove(name);
    return on;
  }
  get length() {
    return this.names.length;
  }
  get value() {
    return this.names.join(" ");
  }
  [Symbol.iterator]() {
    return this.names[Symbol.iterator]();
  }
}

function matchesCompound(element, compound) {
  const match = /^([a-zA-Z*][\w-]*)?((?:\.[\w-]+)*)$/.exec(compound);
  if (!match) return false;
  const [, tag, classes] = match;
  if (tag && tag !== "*" && element.tagName.toLowerCase() !== tag.toLowerCase()) return false;
  return classes.split(".").filter(Boolean).every((name) => element.classList.contains(name));
}

function matchesSelector(element, selector, root) {
  const parts = selector.trim().split(/\s+/);
  if (!matchesCompound(element, parts[parts.length - 1])) return false;
  let node = element.parentNode;
  for (let i = parts.length - 2; i >= 0; i--) {
    while (node && node !== root && !matchesCompound(node, parts[i])) node = node.parentNode;
    if (!node || node === root) return false;
    node = node.parentNode;
  }
  return true;
}

class FakeElement {
  constructor(namespaceURI, tagName) {
    this.namespaceURI = namespaceURI;
    this.tagName = tagName;
    this.nodeName = tagName;
    this.nodeType = 1;
    this.parentNode = null;
    this.childNodes = [];
    this.attributes = new Map();
    this.classList = new FakeClassList();
    this.style = makeStyle();
    this._text = "";
  }
  get children() {
    return this.childNodes;
  }
  get parentElement() {
    return this.parentNode;
  }
  get firstChild() {
    return this.childNodes[0] ?? null;
  }
  get lastChild() {
    return this.childNodes[this.childNodes.length - 1] ?? null;
  }
  get firstElementChild() {
    return this.firstChild;
  }
  get lastElementChild() {
    return this.lastChild;
  }
  _sibling(offset) {
    if (!this.parentNode) return null;
    const siblings = this.parentNode.childNodes;
    return siblings[siblings.indexOf(this) + offset] ?? null;
  }
  get nextSibling() {
    return this._sibling(1);
  }
  get previousSibling() {
    return this._sibling(-1);
  }
  get nextElementSibling() {
    return this._sibling(1);
  }
  get previousElementSibling() {
    return this._sibling(-1);
  }
  setAttribute(name, value) {
    if (name === "class") {
      this.classList.names = String(value).split(/\s+/).filter(Boolean);
    } else if (name === "style") {
      this.style.cssText = String(value);
    } else {
      this.attributes.set(name, String(value));
    }
  }
  getAttribute(name) {
    if (name === "class") return this.classList.length ? this.classList.value : null;
    if (name === "style") return this.style.cssText || null;
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  hasAttribute(name) {
    return this.getAttribute(name) !== null;
  }
  removeAttribute(name) {
    if (name === "class") this.classList.names = [];
    else if (name === "style") this.style.cssText = "";
    else this.attributes.delete(name);
  }
  setAttributeNS(_ns, name, value) {
    this.setAttribute(name, value);
  }
  getAttributeNS(_ns, name) {
    return this.getAttribute(name);
  }
  get textContent() {
    if (this.childNodes.length) return this.childNodes.map((child) => child.textContent).join("");
    return this._text;
  }
  set textContent(value) {
    for (const child of [...this.childNodes]) this.removeChild(child);
    this._text = String(value);
  }
  _detach(child) {
    if (child.parentNode) {
      const siblings = child.parentNode.childNodes;
      siblings.splice(siblings.indexOf(child), 1);
      child.parentNode = null;
    }
  }
  appendChild(child) {
    this._detach(child);
    this.childNodes.push(child);
    child.parentNode = this;
    return child;
  }
  append(...children) {
    for (const child of children) this.appendChild(child);
  }
  removeChild(child) {
    if (child.parentNode !== this) throw new Error("removeChild: not a child");
    this._detach(child);
    return child;
  }
  remove() {
    this._detach(this);
  }
  insertBefore(child, reference) {
    if (reference === null || reference === undefined) return this.appendChild(child);
    if (reference.parentNode !== this) throw new Error("insertBefore: reference is not a child");
    if (child === reference) return child;
    this._detach(child);
    this.childNodes.splice(this.childNodes.indexOf(reference), 0, child);
    child.parentNode = this;
    return child;
  }
  before(...nodes) {
    for (const node of nodes) this.parentNode.insertBefore(node, this);
  }
  after(...nodes) {
    let reference = this.nextSibling;
    for (const node of nodes) this.parentNode.insertBefore(node, reference);
  }
  contains(node) {
    for (let current = node; current; current = current.parentNode) if (current === this) return true;
    return false;
  }
  _descendants() {
    const out = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelectorAll(selectors) {
    const list = selectors.split(",");
    return this._descendants().filter((el) => list.some((selector) => matchesSelector(el, selector, this)));
  }
  querySelector(selectors) {
    return this.querySelectorAll(selectors)[0] ?? null;
  }
  getElementsByClassName(name) {
    return this._descendants().filter((el) => el.classList.contains(name));
  }
  addEventListener() {}
  removeEventListener() {}
}

function installDocument() {
  if (globalThis.document && globalThis.document.__boardLookStub) return;
  globalThis.document = {
    __boardLookStub: true,
    createElementNS: (namespaceURI, tagName) => new FakeElement(namespaceURI, tagName),
    createElement: (tagName) => new FakeElement(null, tagName),
  };
}

// ------------------------------------------------------------------ loading

function loadLookLogic() {
  if (!globalThis.BoardLookLogic) {
    vm.runInThisContext(readFileSync(LOOK_LOGIC, "utf-8"), { filename: LOOK_LOGIC });
  }
  assert.ok(globalThis.BoardLookLogic, "board_look_logic.js puts no BoardLookLogic on globalThis");
  return globalThis.BoardLookLogic;
}

let overlaysModule = null;
async function loadOverlays() {
  loadLookLogic();
  installDocument();
  if (!overlaysModule) overlaysModule = await import(OVERLAYS);
  return overlaysModule;
}

// ------------------------------------------------------------------ fake chessboard

const FILES = "abcdefgh";
const SQUARE = 50;

function svgElement(tagName, attrs = {}) {
  const element = document.createElementNS(SVG_NS, tagName);
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  return element;
}

// A board as cm-chessboard leaves it after drawing: the layers in its order (coordinates, markers,
// pieces) and one `.coordinate` text per file and rank with its own x/y and inline font size.
function fakeBoard({ orientation, borderType }) {
  const svg = svgElement("svg", { class: "cm-chessboard" });
  const boardGroup = svgElement("g", { class: "board" });
  const coordinatesGroup = svgElement("g", { class: "coordinates" });
  const markersLayer = svgElement("g", { class: "markers-layer" });
  const piecesLayer = svgElement("g", { class: "pieces-layer" });
  svg.append(boardGroup, coordinatesGroup, markersLayer, piecesLayer);

  for (let i = 0; i < 8; i++) {
    const file = svgElement("text", {
      class: `coordinate file ${i % 2 ? "white" : "black"}`,
      x: 7 + i * SQUARE,
      y: 397,
      style: "font-size: 5px",
    });
    file.textContent = FILES[i];
    coordinatesGroup.appendChild(file);
    const rank = svgElement("text", {
      class: `coordinate rank ${i % 2 ? "black" : "white"}`,
      x: 2,
      y: 9 + i * SQUARE,
      style: "font-size: 5px",
    });
    rank.textContent = String(i + 1);
    coordinatesGroup.appendChild(rank);
  }

  const view = {
    svg,
    boardGroup,
    coordinatesGroup,
    markersLayer,
    piecesLayer,
    squareWidth: SQUARE,
    squareHeight: SQUARE,
    borderSize: 0,
    // The square's top-left corner, as cm-chessboard computes it.
    squareToPoint(square) {
      const file = FILES.indexOf(square[0]);
      const rank = Number(square[1]) - 1;
      if (orientation === "w") return { x: file * SQUARE, y: (7 - rank) * SQUARE };
      return { x: (7 - file) * SQUARE, y: rank * SQUARE };
    },
  };
  const chessboard = {
    props: { orientation, style: { borderType } },
    // cm-chessboard's Extension.registerExtensionPoint keeps the callbacks in state.extensionPoints.
    state: { orientation, extensionPoints: {} },
    view,
    getOrientation() {
      return orientation;
    },
  };
  chessboard.redraw = () => {
    for (const callback of chessboard.state.extensionPoints.afterRedrawBoard ?? []) callback({});
  };
  return chessboard;
}

function label(board, kind, text) {
  const found = board.view.coordinatesGroup.childNodes.filter(
    (el) => el.classList.contains(kind) && el.textContent === text,
  );
  assert.equal(found.length, 1, `one ${kind} label "${text}"`);
  return found[0];
}

function labelState(element) {
  return {
    x: element.getAttribute("x"),
    y: element.getAttribute("y"),
    anchor: element.getAttribute("text-anchor"),
    baseline: element.getAttribute("dominant-baseline"),
    style: element.style.cssText,
  };
}

function assertNear(actual, expected, what) {
  assert.ok(actual !== null && Number.isFinite(Number(actual)), `${what}: ${actual} is no number`);
  assert.ok(Math.abs(Number(actual) - expected) < 1e-6, `${what}: ${actual}, expected ${expected}`);
}

// ------------------------------------------------------------------ tests

test("Coordinates extension places the labels", async () => {
  const { Coordinates } = await loadOverlays();
  assert.equal(typeof Coordinates, "function", "board_overlays.js exports no Coordinates extension");
  const insets = { edge: 0.04, rankX: 0.05, fileX: 0.06 };
  const size = "11px";

  // A board without a frame, seen from Black.
  const board = fakeBoard({ orientation: "b", borderType: "none" });
  const { svg, coordinatesGroup, markersLayer, piecesLayer } = board.view;
  new Coordinates(board, { insets, size });

  // Built: the coordinates group sits directly before the pieces, after the last-move tint layer.
  assert.equal(coordinatesGroup.parentNode, piecesLayer.parentNode);
  assert.equal(piecesLayer.previousSibling, coordinatesGroup, "coordinatesGroup is not directly before piecesLayer");
  assert.ok(
    svg.childNodes.indexOf(markersLayer) < svg.childNodes.indexOf(coordinatesGroup),
    "coordinatesGroup is not above the markers layer",
  );

  board.redraw();

  // File "c" from Black is on c8: square top-left (250, 350), 50 wide. Bottom-right corner:
  // right edge 0.06 x 50 inside, bottom 0.04 x 50 above the square's bottom.
  const file = label(board, "file", "c");
  assertNear(file.getAttribute("x"), 250 + 50 - 3, 'file "c" x');
  assertNear(file.getAttribute("y"), 350 + 50 - 2, 'file "c" y');
  assert.equal(file.getAttribute("text-anchor"), "end");
  assert.equal(file.getAttribute("dominant-baseline"), "auto");
  assert.equal(file.style.getPropertyValue("font-size"), size);

  // Rank "3" from Black is on h3: square top-left (0, 100). Top-left corner:
  // left edge 0.05 x 50 inside, top 0.04 x 50 below the square's top.
  const rank = label(board, "rank", "3");
  assertNear(rank.getAttribute("x"), 0 + 2.5, 'rank "3" x');
  assertNear(rank.getAttribute("y"), 100 + 2, 'rank "3" y');
  assert.equal(rank.getAttribute("text-anchor"), "start");
  assert.equal(rank.getAttribute("dominant-baseline"), "hanging");
  assert.equal(rank.style.getPropertyValue("font-size"), size);

  // A board with a frame: no label changes.
  const framed = fakeBoard({ orientation: "b", borderType: "frame" });
  const texts = framed.view.coordinatesGroup.childNodes;
  const before = texts.map(labelState);
  new Coordinates(framed, { insets, size });
  framed.redraw();
  assert.deepEqual(texts.map(labelState), before);
});

test("labelSquare maps labels in both orientations", () => {
  const logic = loadLookLogic();
  assert.equal(logic.labelSquare("file", "c", "w"), "c1");
  assert.equal(logic.labelSquare("file", "c", "b"), "c8");
  assert.equal(logic.labelSquare("rank", "3", "w"), "a3");
  assert.equal(logic.labelSquare("rank", "3", "b"), "h3");
  assert.equal(logic.labelSquare("file", "z", "w"), null);
  assert.equal(logic.labelSquare("diagonal", "c", "w"), null);
});

test("coordinate places labels in the mockup corners", () => {
  const logic = loadLookLogic();
  const insets = { edge: 0.04, rankX: 0.05, fileX: 0.06 };
  const plain = (value) => ({ ...value });

  assert.deepEqual(plain(logic.coordinate("file", { x: 0, y: 0, width: 100, height: 100 }, insets)),
    { x: 94, y: 96, anchor: "end", baseline: "auto" });
  assert.deepEqual(plain(logic.coordinate("rank", { x: 200, y: 300, width: 50, height: 50 }, insets)),
    { x: 202.5, y: 302, anchor: "start", baseline: "hanging" });
  // A square of width 400 at x 0: the file letter's right edge 24 inside its right side (400).
  assert.equal(logic.coordinate("file", { x: 0, y: 0, width: 400, height: 400 }, insets).x, 400 - 24);
  assert.equal(logic.coordinate("diagonal", { x: 0, y: 0, width: 100, height: 100 }, insets), null);
});

test("boardExtensions includes Coordinates", async () => {
  const { boardExtensions, LastMove, QualityMark, Coordinates } = await loadOverlays();
  const { Arrows } = await import(new URL("../vendor/cm-chessboard/src/extensions/arrows/Arrows.js", JS_DIR).href);
  const classes = boardExtensions({ share: 0.2, insets: { edge: 0.04, rankX: 0.05, fileX: 0.06 }, size: "11px" })
    .map((entry) => entry.class);
  for (const expected of [LastMove, Arrows, QualityMark, Coordinates]) {
    assert.ok(typeof expected === "function" && classes.includes(expected), `missing ${expected && expected.name}`);
  }
});

// Plan 042 M2 K2, written by the orchestrator: the test-author could not name LastMove's interface without
// reading the code. The existing interface: `chessboard.setLastMove([from, to])` draws one
// `rect.last-move__square` per square in `view.markersLayer`.
test("LastMove leaves coordinates alone", async () => {
  const { LastMove } = await loadOverlays();
  const board = fakeBoard({ orientation: "w", borderType: "none" });
  new LastMove(board);
  board.setLastMove(["c2", "c1"]);

  const tinted = board.view.markersLayer.querySelectorAll(".last-move__square");
  assert.equal(tinted.length, 2);
  // c2 and c1 seen from White: file c is x 100, ranks 2 and 1 are rows 6 and 7.
  assert.deepEqual(tinted.map((rect) => [rect.getAttribute("x"), rect.getAttribute("y")]),
    [["100", "300"], ["100", "350"]]);

  const file = label(board, "file", "c");
  assert.equal(file.classList.contains("coordinate--last-move"), false, 'file "c" took the last-move class');
});

// Plan 042 M3 K2: the extension sets `--cc-board-piece-offset` on `view.svg` (through
// `view.svg.style.setProperty`) to `<offset>px <offset>px`, offset = (1 - scale) / 2 x squareWidth.
test("Coordinates extension sets the piece offset", async () => {
  const { Coordinates } = await loadOverlays();
  assert.equal(typeof Coordinates, "function", "board_overlays.js exports no Coordinates extension");
  const insets = { edge: 0.04, rankX: 0.05, fileX: 0.06 };
  const size = "11px";
  const scale = 0.92;

  // A board without a frame, square width 50: (1 - 0.92) / 2 x 50 = 2.
  const board = fakeBoard({ orientation: "w", borderType: "none" });
  new Coordinates(board, { insets, size, scale });
  board.redraw();
  assert.equal(board.view.svg.style.getPropertyValue("--cc-board-piece-offset"), "2px 2px");

  // A board with a frame: no offset is set.
  const framed = fakeBoard({ orientation: "w", borderType: "frame" });
  new Coordinates(framed, { insets, size, scale });
  framed.redraw();
  assert.equal(framed.view.svg.style.getPropertyValue("--cc-board-piece-offset"), "");
});

test("pieceOffset centres a scaled piece", () => {
  const logic = loadLookLogic();
  assertNear(logic.pieceOffset(100, 0.92), 4, "pieceOffset(100, 0.92)");
  assertNear(logic.pieceOffset(45, 1), 0, "pieceOffset(45, 1)");
  assertNear(logic.pieceOffset(80, 0.92), 3.2, "pieceOffset(80, 0.92)");
});

// Plan 065 AC-16: the player's arrows and circles are drawn above the quality badge, so the badge never hides
// them. In SVG a later sibling paints above an earlier one: inside `view.markersTopLayer` the Arrows group
// (`g.arrows`) and the circles' group come after the badge's group, also once the board is redrawn. The
// extensions are built in the game page's order: boardExtensions, then Annotations.
test("player marks are drawn above the quality badge", async () => {
  const { boardExtensions, Annotations } = await loadOverlays();
  const board = fakeBoard({ orientation: "w", borderType: "none" });
  const markersTopLayer = svgElement("g", { class: "markers-top-layer" });
  board.view.svg.appendChild(markersTopLayer);
  board.view.markersTopLayer = markersTopLayer;
  board.props.assetsUrl = "/static/vendor/cm-chessboard/assets/";
  const insets = { edge: 0.04, rankX: 0.05, fileX: 0.06 };
  for (const entry of [...boardExtensions({ share: 0.2, insets, size: "11px", scale: 0.92 }),
    { class: Annotations, props: { share: 0.1 } }]) {
    new entry.class(board, entry.props);
  }

  board.setQualityMark({ square: "g5", quality: "blunder" });
  board.setAnnotations([
    { kind: "arrow", orig: "f3", dest: "g5", colour: "primary" },
    { kind: "circle", orig: "g5", dest: "g5", colour: "alert" },
  ]);

  const check = (when) => {
    const layers = markersTopLayer.childNodes;
    const badge = layers.findIndex((el) => el.classList.contains("quality-mark"));
    const arrows = layers.findIndex((el) => el.classList.contains("arrows"));
    const circles = layers.findIndex((el) => el.querySelector("circle.annotation-circle"));
    assert.ok(badge >= 0 && layers[badge].querySelector(".quality-mark__badge"), `${when}: no badge drawn`);
    assert.ok(arrows >= 0 && layers[arrows].querySelector("g.annotation-arrow.annotation--primary"),
      `${when}: the player's arrow is not in g.arrows`);
    assert.ok(circles >= 0 && layers[circles].querySelector("circle.annotation--alert"),
      `${when}: the player's circle is not drawn`);
    assert.ok(arrows > badge, `${when}: the arrows are under the quality badge`);
    assert.ok(circles > badge, `${when}: the circles are under the quality badge`);
  };
  check("drawn");
  board.redraw();
  check("redrawn");
});
