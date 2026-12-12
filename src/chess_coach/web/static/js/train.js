// The /train page: the drill board with move input, the typed answer, the result states and the hints.
// The pure logic (move text, hint steps, result state, hint overlays) is TrainLogic (train_logic.js), read at
// call time; the board extensions come from board_overlays.js, as on every board of the app.
import {Chessboard, COLOR, BORDER_TYPE, INPUT_EVENT_TYPE} from "../vendor/cm-chessboard/src/Chessboard.js"
import {Extension, EXTENSION_POINT} from "../vendor/cm-chessboard/src/model/Extension.js"
import {Svg} from "../vendor/cm-chessboard/src/lib/Svg.js"
import {boardExtensions, boardLook} from "./board_overlays.js"

const ASSETS = "/static/vendor/cm-chessboard/assets/"
const SPRITE_TILE = 45 // the cburnett drawings are 45 units square
const BEST = {class: "arrow-best"}
const REPLY = {class: "arrow-preview"}
const MAX_HINTS = 3

const logic = () => globalThis.TrainLogic

// The picked-up piece's square and the hinted square, under the pieces; redrawn whenever the board is.
class TrainSquares extends Extension {
    constructor(chessboard, props = {}) {
        super(chessboard)
        this.share = props.share || 0
        this.selected = null
        this.hinted = null
        this.group = Svg.addElement(chessboard.view.markersLayer, "g", {class: "train-squares"})
        this.registerExtensionPoint(EXTENSION_POINT.afterRedrawBoard, () => this.draw())
        chessboard.setSelected = (square) => {
            this.selected = square || null
            this.draw()
        }
        chessboard.setHinted = (square) => {
            this.hinted = square || null
            this.draw()
        }
    }

    draw() {
        const view = this.chessboard.view
        while (this.group.firstChild) {
            this.group.removeChild(this.group.firstChild)
        }
        if (this.selected) {
            const point = view.squareToPoint(this.selected)
            Svg.addElement(this.group, "rect", {
                x: point.x, y: point.y, width: view.squareWidth, height: view.squareHeight, class: "train-squares__selected"
            })
        }
        if (this.hinted) {
            const point = view.squareToPoint(this.hinted)
            const stroke = view.squareWidth * this.share
            Svg.addElement(this.group, "rect", {
                x: point.x + stroke / 2, y: point.y + stroke / 2,
                width: view.squareWidth - stroke, height: view.squareHeight - stroke,
                class: "train-squares__hint", "stroke-width": stroke
            })
        }
    }
}

function fill(template, values) {
    return String(template || "").replace(/\{(\w+)\}/g, (whole, name) => (name in values ? values[name] : whole))
}

function squaresOf(uci) {
    const found = /^([a-h][1-8])([a-h][1-8])/.exec(uci || "")
    return found ? [found[1], found[2]] : null
}

function start(root) {
    const holder = root.querySelector("[data-board][data-fen]")
    const panel = root.querySelector("[data-train-state]")
    const form = root.querySelector("[data-answer-form]")
    const textsNode = root.querySelector("[data-train-texts]")
    if (!holder || !panel || !form || !textsNode) return
    const texts = JSON.parse(textsNode.textContent)
    const message = form.querySelector("[data-answer-message]")
    const moveField = form.querySelector("[name=move]")
    const hintsField = form.querySelector("[data-hints-field]")
    const hintButton = root.querySelector("[data-hint-next]")
    const hintsUsed = root.querySelector("[data-hints-used]")
    const engineOff = panel.querySelector("[data-engine-off]")
    const part = (name) => panel.querySelector(`[data-state-part="${name}"]`)
    const slot = (name, scope) => scope.querySelector(`[data-slot="${name}"]`)

    const styles = getComputedStyle(holder)
    const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches
    const duration = still ? 0 : parseFloat(styles.getPropertyValue("--cc-board-move-duration")) || 0
    const coordinates = holder.dataset.coordinates
    const side = holder.dataset.side === "black" ? COLOR.black : COLOR.white
    const drillFen = holder.dataset.drillFen
    const hint = holder.dataset.hint

    const board = new Chessboard(holder.querySelector(".board__surface"), {
        position: holder.dataset.fen,
        orientation: holder.dataset.orientation === "black" ? COLOR.black : COLOR.white,
        assetsUrl: ASSETS,
        style: {
            cssClass: "cc-board",
            showCoordinates: coordinates !== "off",
            borderType: coordinates === "outside" ? BORDER_TYPE.frame : BORDER_TYPE.none,
            pieces: {file: holder.dataset.sprite, tileSize: SPRITE_TILE},
            animationDuration: duration
        },
        extensions: boardExtensions(boardLook(styles)).concat([
            {class: TrainSquares, props: {share: parseFloat(styles.getPropertyValue("--cc-train-hint-square")) || 0}}
        ])
    })
    board.view.svg.setAttribute("aria-label", holder.dataset.label)

    let mode = panel.dataset.trainState
    let used = 0
    let busy = false

    // ---- hints

    function drawHints() {
        board.removeArrows(BEST)
        board.setHinted(null)
        if (mode !== "idle") return
        for (let level = 1; level <= used; level++) {
            const overlay = logic().hintArrow(level, hint)
            if (!overlay) continue
            if (overlay.kind === "square") board.setHinted(overlay.square)
            if (overlay.kind === "arrow") board.addArrow(BEST, overlay.from, overlay.to)
        }
    }

    function showHints() {
        hintsUsed.textContent = fill(texts.hintsUsed, {used: used, max: MAX_HINTS})
        hintsField.value = String(used)
        root.querySelectorAll("[data-hint-level]").forEach((item) => {
            item.hidden = Number(item.dataset.hintLevel) > used
        })
        const next = logic().nextHint(used, MAX_HINTS)
        hintButton.hidden = next === null || mode !== "idle"
        if (next !== null) hintButton.textContent = texts.hintLabels[next - 1]
        drawHints()
    }

    hintButton.addEventListener("click", () => {
        const next = logic().nextHint(used, MAX_HINTS)
        if (next === null) return
        used = next
        showHints()
        // the button hides after the last hint: keep the keyboard on the answer field
        if (hintButton.hidden) moveField.focus()
    })

    // ---- states

    function show(name) {
        mode = name
        panel.dataset.trainState = name
        panel.classList.remove("train-state--idle", "train-state--wrong", "train-state--right")
        panel.classList.add("train-state--" + name)
        for (const each of ["idle", "wrong", "right"]) part(each).hidden = each !== name
        form.hidden = name === "right"
        if (name === "idle") board.enableMoveInput(onInput, side)
        else if (board.isMoveInputEnabled()) board.disableMoveInput()
        showHints()
    }

    function reviewText(result) {
        if (!result.scheduled || result.intervalDays === null) return texts.notScheduled
        const days = texts.days[String(result.intervalDays)] || String(result.intervalDays)
        const when = new Date()
        when.setDate(when.getDate() + result.intervalDays)
        const date = `${when.getDate()} ${texts.months[when.getMonth()]} ${when.getFullYear()}`
        return fill(texts.nextReview, {days: days, date: date})
    }

    function showResult(json) {
        const result = logic().resultState(json)
        if (result.fen) board.setPosition(result.fen, false)
        board.setLastMove(squaresOf(json.played_uci))
        board.removeArrows()
        board.setHinted(null)
        engineOff.hidden = result.checkedWithEngine
        if (result.state === "wrong") {
            const wrong = part("wrong")
            slot("played", wrong).textContent = (result.playedSan || "") + "?"
            slot("reply", wrong).textContent = result.replySan || ""
            slot("reply-line", wrong).hidden = !result.replySan
            slot("no-reply", wrong).hidden = Boolean(result.replySan)
            show("wrong")
            if (result.arrow) board.addArrow(REPLY, result.arrow[0], result.arrow[1])
            panel.querySelector("[data-retry]").focus()
        } else {
            const right = part("right")
            slot("played", right).textContent = (result.playedSan || "") + "!"
            const other = result.bestSan && result.bestSan !== result.playedSan
            slot("first-choice", right).hidden = !other
            if (other) slot("first-choice", right).textContent = fill(texts.firstChoice, {move: result.bestSan})
            slot("schedule", right).textContent = reviewText(result)
            show("right")
            panel.querySelector("[data-next]").focus()
        }
    }

    function retry() {
        board.setPosition(drillFen, false)
        board.setLastMove(null)
        board.removeArrows()
        engineOff.hidden = true
        message.textContent = ""
        show("idle")
    }

    panel.querySelector("[data-retry]").addEventListener("click", (event) => {
        event.preventDefault()
        retry()
    })

    // ---- answering

    async function answer(move) {
        if (busy) return
        busy = true
        if (board.isMoveInputEnabled()) board.disableMoveInput()
        message.textContent = texts.checking
        const data = new FormData(form)
        data.set("move", move)
        data.set("hints", String(used))
        const token = document.querySelector('meta[name="csrf-token"]')
        let failure = null
        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: data,
                headers: {"Accept": "application/json", "X-CSRF-Token": token ? token.content : ""},
                credentials: "same-origin"
            })
            if (response.ok) {
                message.textContent = ""
                moveField.value = ""
                showResult(await response.json())
            } else {
                failure = response.status === 400 ? texts.illegal : texts.failed
            }
        } catch (error) {
            failure = texts.failed
        }
        busy = false
        if (failure) {
            message.textContent = failure
            board.setPosition(drillFen, false)
            board.setLastMove(null)
            if (mode === "idle") {
                board.enableMoveInput(onInput, side)
                drawHints()
            }
        }
    }

    function onInput(event) {
        switch (event.type) {
            case INPUT_EVENT_TYPE.moveInputStarted:
                if (busy || mode !== "idle") return false
                board.setSelected(event.squareFrom)
                return true
            case INPUT_EVENT_TYPE.validateMoveInput:
                board.setSelected(null)
                answer(logic().moveText(event.squareFrom, event.squareTo, event.piece))
                return true
            case INPUT_EVENT_TYPE.moveInputCanceled:
                board.setSelected(null)
                return undefined
            default:
                return undefined
        }
    }

    form.addEventListener("submit", (event) => {
        event.preventDefault()
        const move = moveField.value.trim()
        if (!move) return
        answer(move)
    })

    // ---- the state the page was rendered in

    const last = squaresOf(holder.dataset.lastMove)
    if (last) board.setLastMove(last)
    if (mode === "wrong") {
        const reply = squaresOf(holder.dataset.reply)
        if (reply) board.addArrow(REPLY, reply[0], reply[1])
    }
    show(mode)
}

const root = document.querySelector("[data-train]")
if (root) start(root)
