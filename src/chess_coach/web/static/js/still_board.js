// The still boards of the openings and mistakes pages: a position with optional overlays, no moves, no input.
// Which holders to build or destroy comes from StillBoardLogic (still_board_logic.js, loaded before this module).
import {Chessboard, COLOR, BORDER_TYPE} from "../vendor/cm-chessboard/src/Chessboard.js"
import {Arrows} from "../vendor/cm-chessboard/src/extensions/arrows/Arrows.js"
import {LastMove, QualityMark} from "./board_overlays.js"

const ASSETS = "/static/vendor/cm-chessboard/assets/"
const SPRITE_TILE = 45 // the cburnett drawings are 45 units square
const ARROW = {class: "arrow-best"}
const Logic = window.StillBoardLogic

const boards = new Map() // holder -> Chessboard

function build(holder) {
    const coordinates = holder.dataset.coordinates
    const styles = getComputedStyle(holder)
    const board = new Chessboard(holder.querySelector(".board__surface"), {
        position: holder.dataset.fen,
        orientation: holder.dataset.orientation === "black" ? COLOR.black : COLOR.white,
        assetsUrl: ASSETS,
        style: {
            cssClass: "cc-board",
            showCoordinates: coordinates !== "off",
            borderType: coordinates === "outside" ? BORDER_TYPE.frame : BORDER_TYPE.none,
            pieces: {file: holder.dataset.sprite, tileSize: SPRITE_TILE},
            animationDuration: 0
        },
        extensions: [
            {class: LastMove},
            {class: Arrows},
            {class: QualityMark, props: {share: parseFloat(styles.getPropertyValue("--cc-quality-mark")) || 0}}
        ]
    })
    board.view.svg.setAttribute("aria-label", holder.dataset.label)
    // Coordinates inside the board go above the pieces to stay readable, as on the game page.
    board.view.svg.insertBefore(board.view.coordinatesGroup, board.view.markersTopLayer)
    const shown = Logic.overlays(holder.dataset)
    board.setLastMove(shown.lastMove)
    if (shown.arrow) board.addArrow(ARROW, shown.arrow[0], shown.arrow[1])
    board.setQualityMark(shown.marker)
    boards.set(holder, board)
}

function refresh() {
    const current = Array.from(document.querySelectorAll("[data-board][data-fen]"))
    const steps = Logic.plan(Array.from(boards.keys()), current)
    for (const holder of steps.destroy) {
        boards.get(holder).destroy()
        boards.delete(holder)
    }
    steps.build.forEach(build)
}

// On a narrow screen the selected panel sits above the list: after a pick further down, bring it back into
// view, so the board that changed is the one the player sees. A panel already on screen stays where it is.
function revealPanel(event) {
    // an outerHTML swap leaves the old element as the event's target: find the new one by its id
    const panel = document.getElementById("mistakes-panel")
    if (!panel || event.target !== panel) return
    const box = panel.getBoundingClientRect()
    if (box.top >= 0 && box.top < window.innerHeight) return
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches
    panel.scrollIntoView({block: "start", behavior: still ? "auto" : "smooth"})
}

refresh()
document.body.addEventListener("htmx:afterSwap", refresh)
document.body.addEventListener("htmx:afterSettle", revealPanel)
