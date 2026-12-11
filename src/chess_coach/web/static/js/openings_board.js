// The openings page's board: the selected node's position, still (no moves, no input).

import {Chessboard, COLOR, BORDER_TYPE} from "../vendor/cm-chessboard/src/Chessboard.js"

const ASSETS = "/static/vendor/cm-chessboard/assets/"
const SPRITE_TILE = 45 // the cburnett drawings are 45 units square

const holder = document.querySelector("[data-board][data-fen]")
if (holder) {
    const coordinates = holder.dataset.coordinates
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
        }
    })
    board.view.svg.setAttribute("aria-label", holder.dataset.label)
    // Coordinates inside the board go above the pieces to stay readable, as on the game page.
    board.view.svg.insertBefore(board.view.coordinatesGroup, board.view.markersTopLayer)
}
