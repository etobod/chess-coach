// The overlays of a board, shared by the game page and the still boards: the last move, the quality mark and the
// coordinates inside the board.
import {Extension, EXTENSION_POINT} from "../vendor/cm-chessboard/src/model/Extension.js"
import {Svg} from "../vendor/cm-chessboard/src/lib/Svg.js"
import {BORDER_TYPE} from "../vendor/cm-chessboard/src/Chessboard.js"
import {Arrows} from "../vendor/cm-chessboard/src/extensions/arrows/Arrows.js"

const GLYPHS = {inaccuracy: "?!", mistake: "?", blunder: "??"}

// Tints the two squares of the last move, under the pieces; redrawn whenever the board is.
export class LastMove extends Extension {
    constructor(chessboard) {
        super(chessboard)
        this.squares = []
        this.group = Svg.addElement(chessboard.view.markersLayer, "g", {class: "last-move"})
        this.registerExtensionPoint(EXTENSION_POINT.afterRedrawBoard, () => this.draw())
        chessboard.setLastMove = (squares) => {
            this.squares = squares || []
            this.draw()
        }
    }

    draw() {
        const view = this.chessboard.view
        while (this.group.firstChild) {
            this.group.removeChild(this.group.firstChild)
        }
        for (const square of this.squares) {
            const point = view.squareToPoint(square)
            Svg.addElement(this.group, "rect", {
                x: point.x, y: point.y, width: view.squareWidth, height: view.squareHeight, class: "last-move__square"
            })
        }
    }
}

// The look of a board without a frame, as in the mockup (Board.dc.html): the pieces at a share of their square,
// centred, and the coordinates with the rank number in the top-left corner of the left-file squares and the
// file letter in the bottom-right corner of the bottom-rank squares, at a fixed size, above the last-move tint
// and under the pieces. Where each label goes comes from
// BoardLookLogic (board_look_logic.js, loaded before the board module), read when it runs.
export class Coordinates extends Extension {
    constructor(chessboard, props = {}) {
        super(chessboard)
        this.insets = props.insets
        this.size = props.size
        this.scale = props.scale
        if (chessboard.props.style.borderType === BORDER_TYPE.frame) return
        const view = chessboard.view
        view.svg.insertBefore(view.coordinatesGroup, view.piecesLayer)
        this.registerExtensionPoint(EXTENSION_POINT.afterRedrawBoard, () => this.place())
    }

    // The pieces stand at `scale` of their square (app.css scales them towards its corner): the offset that
    // centres them follows the board's size. Then each label goes to its corner.
    place() {
        const logic = globalThis.BoardLookLogic
        const view = this.chessboard.view
        const offset = logic.pieceOffset(view.squareWidth, this.scale)
        view.svg.style.setProperty("--cc-board-piece-offset", `${offset}px ${offset}px`)
        const orientation = this.chessboard.state.orientation
        for (const text of view.coordinatesGroup.querySelectorAll(".coordinate")) {
            const kind = text.classList.contains("file") ? "file" : text.classList.contains("rank") ? "rank" : null
            const square = kind && logic.labelSquare(kind, text.textContent, orientation)
            if (!square) continue
            const point = view.squareToPoint(square)
            const at = logic.coordinate(kind, {
                x: point.x, y: point.y, width: view.squareWidth, height: view.squareHeight
            }, this.insets)
            text.setAttribute("x", at.x)
            text.setAttribute("y", at.y)
            text.setAttribute("text-anchor", at.anchor)
            text.setAttribute("dominant-baseline", at.baseline)
            text.style.setProperty("font-size", this.size)
        }
    }
}

// The look of the board from the stylesheet's tokens: the quality mark's share, the coordinates' insets and size,
// the pieces' scale, the ring width of the player's circles.
export function boardLook(styles) {
    const number = (name) => parseFloat(styles.getPropertyValue(name)) || 0
    return {
        share: number("--cc-quality-mark"),
        insets: {
            edge: number("--cc-board-coord-inset-edge"),
            rankX: number("--cc-board-coord-inset-rank-x"),
            fileX: number("--cc-board-coord-inset-file-x")
        },
        size: styles.getPropertyValue("--cc-board-coord-size").trim(),
        scale: number("--cc-board-piece-scale"),
        ring: number("--cc-annotation-ring")
    }
}

// The extensions every board of the app is built with.
export function boardExtensions(props = {}) {
    return [
        {class: LastMove},
        {class: Arrows},
        {class: QualityMark, props: {share: props.share}},
        {class: Coordinates, props: {insets: props.insets, size: props.size, scale: props.scale}}
    ]
}

// The player's own marks (B-35), on the game page only: arrows through the Arrows extension, each colour its own
// arrow type, and circles drawn here as rings around their square, above the pieces. `setAnnotations(list)` replaces
// every mark on the board and leaves the other arrows (best move, preview) alone. Must come after Arrows.
export const ANNOTATION_COLOURS = ["primary", "alert", "info", "extra"]

export class Annotations extends Extension {
    constructor(chessboard, props = {}) {
        super(chessboard)
        this.share = props.share
        this.circles = []
        this.types = {}
        for (const colour of ANNOTATION_COLOURS) {
            this.types[colour] = {class: "annotation-arrow annotation--" + colour}
        }
        // Arrows and rings go above the quality badge, so the badge never hides an arrow's head.
        const layer = chessboard.view.markersTopLayer
        const arrows = layer.querySelector("g.arrows")
        if (arrows) layer.appendChild(arrows)
        this.group = Svg.addElement(layer, "g", {class: "annotations"})
        this.registerExtensionPoint(EXTENSION_POINT.afterRedrawBoard, () => this.draw())
        chessboard.setAnnotations = (list) => this.set(list || [])
    }

    set(list) {
        const board = this.chessboard
        for (const colour of ANNOTATION_COLOURS) board.removeArrows(this.types[colour])
        this.circles = []
        for (const mark of list) {
            const type = this.types[mark.colour]
            if (!type) continue
            if (mark.kind === "arrow") board.addArrow(type, mark.orig, mark.dest)
            else if (mark.kind === "circle") this.circles.push(mark)
        }
        this.draw()
    }

    draw() {
        const view = this.chessboard.view
        while (this.group.firstChild) {
            this.group.removeChild(this.group.firstChild)
        }
        const half = Math.min(view.squareWidth, view.squareHeight) / 2
        const stroke = half * this.share
        for (const mark of this.circles) {
            const point = view.squareToPoint(mark.orig)
            Svg.addElement(this.group, "circle", {
                cx: point.x + view.squareWidth / 2, cy: point.y + view.squareHeight / 2, r: half - stroke / 2,
                "stroke-width": stroke, class: "annotation-circle annotation--" + mark.colour
            })
        }
    }
}

// The quality glyph of a flagged move (?!, ?, ??) on a disc in the top corner of its destination square,
// above the pieces, as an annotator writes it beside the move.
export class QualityMark extends Extension {
    constructor(chessboard, props = {}) {
        super(chessboard)
        this.mark = null
        this.share = props.share
        this.group = Svg.addElement(chessboard.view.markersTopLayer, "g", {class: "quality-mark"})
        this.registerExtensionPoint(EXTENSION_POINT.afterRedrawBoard, () => this.draw())
        chessboard.setQualityMark = (mark) => {
            this.mark = mark
            this.draw()
        }
    }

    draw() {
        const view = this.chessboard.view
        while (this.group.firstChild) {
            this.group.removeChild(this.group.firstChild)
        }
        if (!this.mark || !GLYPHS[this.mark.quality]) return
        const point = view.squareToPoint(this.mark.square)
        const radius = view.squareWidth * this.share
        const cx = point.x + view.squareWidth - radius
        const cy = point.y + radius
        const badge = Svg.addElement(this.group, "g", {class: "quality-mark__badge quality-mark--" + this.mark.quality})
        Svg.addElement(badge, "circle", {cx: cx, cy: cy, r: radius, class: "quality-mark__disc"})
        const text = Svg.addElement(badge, "text", {
            x: cx, y: cy, "text-anchor": "middle", "dominant-baseline": "central",
            class: "quality-mark__glyph", style: `font-size: ${radius * 1.1}px`
        })
        text.textContent = GLYPHS[this.mark.quality]
    }
}
