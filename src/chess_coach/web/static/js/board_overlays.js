// The overlays of a board, shared by the game page and the still boards: the last move and the quality mark.
import {Extension, EXTENSION_POINT} from "../vendor/cm-chessboard/src/model/Extension.js"
import {Svg} from "../vendor/cm-chessboard/src/lib/Svg.js"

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
        this.markCoordinates()
    }

    // A coordinate drawn inside a tinted square gets a class, so its halo takes the tint instead of the bare
    // square's colour. File letters sit on the bottom rank, rank numbers on the left file.
    markCoordinates() {
        const group = this.chessboard.view.coordinatesGroup
        if (!group) return
        const white = this.chessboard.state.orientation === "w"
        for (const text of group.querySelectorAll(".coordinate")) {
            const label = text.textContent
            const square = text.classList.contains("file")
                ? label + (white ? "1" : "8")
                : (white ? "a" : "h") + label
            text.classList.toggle("coordinate--last-move", this.squares.includes(square))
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
