// The game page: draws the board with cm-chessboard and wires the buttons, the move list and the analysis panels.
// Which position to show comes from GameViewLogic (game_view_logic.js, loaded before this module); the player's
// own arrows and circles from AnnotationsLogic (annotations_logic.js, also loaded before).
import {Chessboard, COLOR, BORDER_TYPE} from "../vendor/cm-chessboard/src/Chessboard.js"
import {Annotations, boardExtensions, boardLook} from "./board_overlays.js"

const ASSETS = "/static/vendor/cm-chessboard/assets/"
const SPRITE_TILE = 45 // the cburnett drawings are 45 units square
const ARROW = {best: {class: "arrow-best"}, preview: {class: "arrow-preview"}}

function milliseconds(value) {
    const number = parseFloat(value)
    if (isNaN(number)) return 0
    return /ms\s*$/.test(value) ? number : number * 1000
}

// An engine score as shown: a real minus sign, a dash when there is none.
function scoreText(text) {
    if (!text) return "–"
    return text.replace(/^#-/, "#−").replace(/^-/, "−")
}

function fill(template, values) {
    return template.replace(/\{(\w+)\}/g, (whole, name) => (name in values ? String(values[name]) : whole))
}

// White's win% after the position at `index`: a mate counts as 0 or 100, a ply without analysis keeps the last one.
function winAt(plies, index) {
    for (let k = Math.min(index, plies.length) - 1; k >= 0; k--) {
        const ply = plies[k]
        if (ply.win_after === null || ply.win_after === undefined) continue
        const text = ply.eval || ""
        if (text.startsWith("#-") || text === "0-1") return 0
        if (text.startsWith("#") || text === "1-0") return 100
        return Math.max(0, Math.min(100, ply.win_after))
    }
    return 50
}

const FILES = "abcdefgh"
const PIECE_ORDER = ["k", "q", "r", "b", "n", "p"]

// A SAN move in words, as a screen reader should say it: "knight takes e4, check".
function sanWords(san, words) {
    let text
    if (/^O-O-O/.test(san)) {
        text = words.long
    } else if (/^O-O/.test(san)) {
        text = words.short
    } else {
        const found = san.match(/^([KQRBN])?([a-h]?[1-8]?)(x)?([a-h][1-8])(?:=([QRBN]))?/)
        if (!found) return san
        const parts = [words.pieces[(found[1] || "P").toLowerCase()]]
        if (found[2]) parts.push(found[2])
        if (found[3]) parts.push(words.takes)
        parts.push(found[4])
        text = parts.join(" ")
        if (found[5]) text += ", " + fill(words.promotes, {piece: words.pieces[found[5].toLowerCase()]})
    }
    if (san.includes("#")) text += ", " + words.mate
    else if (san.includes("+")) text += ", " + words.check
    return text
}

// The position of a FEN in words: whose move it is, then each side's pieces and their squares.
function positionWords(fen, words) {
    const [placement, turn] = fen.split(" ")
    const found = {w: {}, b: {}}
    placement.split("/").forEach((row, rank) => {
        let file = 0
        for (const char of row) {
            if (/\d/.test(char)) {
                file += Number(char)
                continue
            }
            const side = char === char.toUpperCase() ? "w" : "b"
            const kind = char.toLowerCase()
            const squares = found[side][kind] || (found[side][kind] = [])
            squares.push(FILES[file] + (8 - rank))
            file += 1
        }
    })
    const pieces = (side) => PIECE_ORDER.filter((kind) => found[side][kind])
        .map((kind) => words.pieces[kind] + " " + found[side][kind].join(", ")).join("; ")
    return [
        turn === "b" ? words.black_to_move : words.white_to_move,
        fill(words.side, {side: words.white, pieces: pieces("w")}),
        fill(words.side, {side: words.black, pieces: pieces("b")})
    ].join(" ")
}

function start(root) {
    const Logic = window.GameViewLogic
    const Marks = window.AnnotationsLogic
    const data = JSON.parse(document.getElementById("game-data").textContent)
    const plies = data.plies || []
    // The player's marks per position, {"<ply>": [{kind, orig, dest, colour}]}, as stored.
    const annotations = data.annotations || {}
    const wordsData = document.getElementById("game-words")
    const words = wordsData ? JSON.parse(wordsData.textContent) : null
    const count = plies.length
    const player = root.dataset.player || "white"
    const holder = root.querySelector("[data-board]")
    const surface = holder.querySelector(".board__surface")
    const where = root.querySelector("[data-where]")
    const sheet = root.querySelector("[data-sheet]")
    const moves = Array.from(root.querySelectorAll(".moves__move[data-index]"))
    const buttons = Array.from(root.querySelectorAll("[data-action]"))
    const still = window.matchMedia("(prefers-reduced-motion: reduce)")
    const styles = getComputedStyle(holder)
    const coordinates = holder.dataset.coordinates
    // ui.sounds: the move and capture sounds, or null when the setting is off (the page then names no file).
    const sounds = holder.dataset.sounds === "true"
        ? {move: new Audio(holder.dataset.soundMove), capture: new Audio(holder.dataset.soundCapture)}
        : null

    // Analysis panels; all absent on a game that has not been analysed.
    const bar = root.querySelector("[data-eval-bar]")
    const barWhite = bar && bar.querySelector(".evalbar__white")
    const graph = root.querySelector("[data-eval-graph]")
    const graphWidth = graph ? Number(graph.dataset.width) : 0
    const cursor = root.querySelector("[data-graph-cursor]")
    const now = root.querySelector("[data-graph-now]")
    const hits = Array.from(root.querySelectorAll(".graph__hit[data-step]"))
    const evalText = root.querySelector("[data-eval-text]")
    const evalDepth = root.querySelector("[data-eval-depth]")
    const evalWin = root.querySelector("[data-eval-win]")
    const linesList = root.querySelector("[data-lines]")
    const linesNone = root.querySelector("[data-lines-none]")
    const linesHint = root.querySelector("[data-lines-hint]")
    const badge = root.querySelector("[data-preview]")
    const facts = Array.from(root.querySelectorAll("[data-engine-facts][data-step]"))
    const factsNone = root.querySelector("[data-facts-none]")
    // A key moment's own note section (a move without a badge): shown only on its position.
    const momentSections = Array.from(root.querySelectorAll("[data-moment-section][data-step]"))
    const momentsList = root.querySelector("[data-key-moments]")
    const analysed = Boolean(graph)

    // Keys, toggles, the shortcuts list and the words read out.
    const arrowsButton = root.querySelector('[data-toggle="arrows"]')
    const analysisButton = root.querySelector('[data-toggle="analysis"]')
    const keysButton = root.querySelector("[data-open-keys]")
    const clearButton = root.querySelector("[data-clear-marks]")
    const keysDialog = root.querySelector("[data-shortcuts]")
    const announcer = root.querySelector("[data-announce]")
    const description = root.querySelector("[data-board-description]")

    // The page opens where its ?ply= link points (the server has already clamped it).
    const asked = parseInt(root.dataset.current, 10)
    let index = isNaN(asked) ? Logic.initial(count) : Logic.select(asked, count)
    let previewing = null // {line, depth} while an engine line is shown on the board
    let arrowsOn = true
    let blind = false // "z": the analysis is hidden, to replay the game without hints

    const look = boardLook(styles)
    const board = new Chessboard(surface, {
        position: Logic.shown(plies, index).fen,
        orientation: holder.dataset.orientation === "black" ? COLOR.black : COLOR.white,
        assetsUrl: ASSETS,
        style: {
            cssClass: "cc-board",
            showCoordinates: coordinates !== "off",
            borderType: coordinates === "outside" ? BORDER_TYPE.frame : BORDER_TYPE.none,
            pieces: {file: holder.dataset.sprite, tileSize: SPRITE_TILE},
            animationDuration: milliseconds(styles.getPropertyValue("--cc-board-move-duration"))
        },
        extensions: [...boardExtensions(look), {class: Annotations, props: {share: look.ring}}]
    })
    board.view.svg.setAttribute("aria-label", holder.dataset.label)
    if (description) board.view.svg.setAttribute("aria-describedby", description.id)

    function animate() {
        return !still.matches
    }

    // Keep the current move in view inside the scoresheet, without scrolling the page.
    function reveal(element) {
        if (!sheet || !element) return
        const top = element.offsetTop
        const bottom = top + element.offsetHeight
        if (top < sheet.scrollTop) {
            sheet.scrollTop = top
        } else if (bottom > sheet.scrollTop + sheet.clientHeight) {
            sheet.scrollTop = bottom - sheet.clientHeight
        }
    }

    // The board's overlays for the current position: last move, best-move arrow, quality marker.
    // The player's own marks are not touched here: they have their own arrow types (setAnnotations).
    function decorate() {
        board.removeArrows(ARROW.best)
        board.removeArrows(ARROW.preview)
        if (previewing) {
            const shown = Logic.preview(plies, index, previewing.line, previewing.depth)
            board.setLastMove(null)
            board.setQualityMark(null)
            if (shown && shown.arrow) board.addArrow(ARROW.preview, shown.arrow[0], shown.arrow[1])
            return
        }
        board.setLastMove(Logic.shown(plies, index).lastMove)
        const marks = analysed && !blind ? Logic.marks(plies, index, arrowsOn) : {arrow: null, marker: null}
        if (marks.arrow) board.addArrow(ARROW.best, marks.arrow[0], marks.arrow[1])
        board.setQualityMark(marks.marker)
    }

    // The move number and side to move of a FEN, for writing a line out as a scoresheet does.
    function lineText(line, fen) {
        const fields = fen.split(" ")
        let number = parseInt(fields[5], 10) || 1
        let white = fields[1] !== "b"
        const words = []
        line.san.forEach((san, k) => {
            const lead = white ? number + "." : (k === 0 ? number + "…" : "")
            words.push({lead: lead, san: san, depth: k + 1})
            if (!white) number += 1
            white = !white
        })
        return words
    }

    function drawLines() {
        if (!linesList) return
        const lines = Logic.linesAt(plies, index)
        const fen = Logic.shown(plies, index).fen
        linesList.replaceChildren()
        lines.forEach((line, n) => {
            const item = document.createElement("li")
            const button = document.createElement("button")
            button.type = "button"
            button.className = "engine__line"
            button.dataset.line = String(n)
            lineText(line, fen).forEach((word, k) => {
                const part = document.createElement("span")
                part.className = k === 0 ? "engine__first" : "engine__move"
                part.dataset.depth = String(word.depth)
                part.textContent = word.lead ? word.lead + " " + word.san : word.san
                button.append(part)
                if (k < line.san.length - 1) button.append(" ")
            })
            item.append(button)
            linesList.append(item)
        })
        linesList.hidden = lines.length === 0
        linesNone.hidden = lines.length > 0
        // why there is nothing to list: the game is over here, or the engine kept only its score
        linesNone.textContent = index >= count ? linesNone.dataset.end : linesNone.dataset.kept
        if (linesHint) linesHint.hidden = lines.length === 0
    }

    // Eval bar, eval header, graph cursor, engine lines and the engine-facts card of the current move.
    function panels() {
        if (!analysed) return
        const ply = index > 0 ? plies[index - 1] : null
        const win = Math.round(winAt(plies, index))
        if (barWhite) {
            barWhite.setAttribute("y", String(100 - win))
            barWhite.setAttribute("height", String(win))
            bar.setAttribute("aria-label", fill(bar.dataset.template, {win: win}))
        }
        evalText.textContent = ply ? scoreText(ply.eval) : "–"
        if (evalDepth) {
            evalDepth.hidden = !(ply && ply.depth)
            evalDepth.textContent = ply && ply.depth ? fill(evalDepth.dataset.template, {depth: ply.depth}) : ""
        }
        evalWin.textContent = fill(evalWin.dataset.template, {win: win})
        if (cursor) {
            const x = count ? (index / count) * graphWidth : 0
            cursor.setAttribute("x1", String(x))
            cursor.setAttribute("x2", String(x))
        }
        if (now) {
            const current = moves.find((move) => Number(move.dataset.index) === index)
            now.textContent = current ? current.dataset.label + " " + scoreText(ply.eval) : where.dataset.start
        }
        const focusable = hits[Math.max(0, index - 1)]
        for (const hit of hits) {
            const step = Number(hit.dataset.step)
            if (step === index) hit.setAttribute("aria-current", "step")
            else hit.removeAttribute("aria-current")
            hit.tabIndex = hit === focusable ? 0 : -1
        }
        let shown = false
        for (const card of facts) {
            const mine = Number(card.dataset.step) === index
            card.hidden = !mine
            shown = shown || mine
        }
        if (factsNone) factsNone.hidden = shown
        for (const section of momentSections) section.hidden = Number(section.dataset.step) !== index
        drawLines()
    }

    function mark() {
        let current = null
        for (const move of moves) {
            if (Number(move.dataset.index) === index) {
                move.setAttribute("aria-current", "step")
                current = move
            } else {
                move.removeAttribute("aria-current")
            }
        }
        where.textContent = current ? current.dataset.label : where.dataset.start
        for (const button of buttons) {
            const action = button.dataset.action
            const stuck = (action === "first" || action === "prev") ? index <= 0
                : (action === "next" || action === "last") ? index >= count : false
            if (stuck) button.setAttribute("aria-disabled", "true")
            else button.removeAttribute("aria-disabled")
        }
        reveal(current)
    }

    // The board's description for screen readers: the position on it, in words.
    function describe(fen) {
        if (description && words) description.textContent = positionWords(fen, words)
    }

    function say(text) {
        if (announcer) announcer.textContent = text
    }

    // The move just reached, in words: "12. Black: knight takes e4, check, blunder".
    function sayMove() {
        if (!words) return
        if (index <= 0) {
            say(words.start)
            return
        }
        const ply = plies[index - 1]
        const fields = (ply.fen_before || "").split(" ")
        const number = parseInt(fields[5], 10) || Math.ceil(index / 2)
        let text = fill(words.move, {
            number: number,
            side: ply.color === "black" ? words.black : words.white,
            move: sanWords(ply.san, words)
        })
        if (analysed && !blind && ply.quality && words.quality[ply.quality]) text += ", " + words.quality[ply.quality]
        say(text)
    }

    // The address keeps the move on the board, so it can be linked; no reload, no new history entry.
    function remember() {
        const url = new URL(window.location.href)
        url.searchParams.set("ply", String(index))
        window.history.replaceState(window.history.state, "", url)
    }

    function preview(line, depth) {
        const shown = Logic.preview(plies, index, line, depth)
        if (!shown) return
        previewing = {line: line, depth: depth}
        board.setPosition(shown.fen, false)
        board.setAnnotations([]) // the player's marks belong to the game's position, not the line's
        if (badge) badge.hidden = false
        describe(shown.fen)
        decorate()
    }

    function endPreview() {
        if (!previewing) return
        previewing = null
        if (badge) badge.hidden = true
        const fen = Logic.shown(plies, index).fen
        board.setPosition(fen, false)
        describe(fen)
        decorate()
        drawMarks()
    }

    // Played from the start each time, so quick steps do not wait for the last sound to end.
    function play(kind) {
        const sound = kind && sounds && sounds[kind]
        if (!sound) return
        sound.currentTime = 0
        sound.play().catch(() => {}) // a browser may refuse sound before the first click; stepping goes on
    }

    function show(next) {
        if (next === index) return
        if (previewing) endPreview()
        const step = Math.abs(next - index) === 1
        play(Logic.sound(plies, index, next, Boolean(sounds)))
        index = next
        const fen = Logic.shown(plies, index).fen
        board.setPosition(fen, step && animate())
        describe(fen)
        decorate()
        drawMarks()
        mark()
        panels()
        remember()
        sayMove()
    }

    function flip() {
        // cm-chessboard ignores a turn asked for during another; the bar follows the board once it has turned.
        if (board.boardTurning) return
        const turned = board.getOrientation() === COLOR.white ? COLOR.black : COLOR.white
        board.setOrientation(turned, animate()).then(() => {
            const white = board.getOrientation() === COLOR.white
            if (bar) bar.dataset.orientation = white ? "white" : "black"
            if (words) say(fill(words.bottom, {side: white ? words.white : words.black}))
        })
    }

    function setArrows(on) {
        if (!analysed) return
        arrowsOn = on
        arrowsButton.setAttribute("aria-pressed", String(on))
        decorate()
        if (words) say(on ? words.arrows_on : words.arrows_off)
    }

    function setBlind(on) {
        if (!analysed) return
        if (on) endPreview()
        blind = on
        root.classList.toggle("game--blind", on)
        analysisButton.setAttribute("aria-pressed", String(!on))
        decorate()
        if (words) say(on ? words.analysis_off : words.analysis_on)
    }

    // The player's marks of the shown position, drawn on the board.
    function drawMarks() {
        const list = Marks.forPly(annotations, index)
        board.setAnnotations(list)
        if (clearButton) {
            if (list.length) clearButton.removeAttribute("aria-disabled")
            else clearButton.setAttribute("aria-disabled", "true")
        }
    }

    // Saves go one at a time, so two quick changes cannot commit out of order; while one is on its way, only the
    // latest list of each changed position waits, and it goes next. The page leaving sends what still waits; each
    // save carries the page's id and a rising number, so the server skips one older than a save of this page it
    // already applied to the position.
    const gameId = root.dataset.gameId
    const tokenMeta = document.querySelector('meta[name="csrf-token"]')
    const waiting = new Map()
    let sending = false
    let seq = 0
    const pageId = window.crypto && crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2)

    function post(ply, entry) {
        return fetch(`/games/${gameId}/annotations/${ply}`, {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-CSRF-Token": tokenMeta ? tokenMeta.content : ""},
            body: JSON.stringify({marks: entry.list, seq: entry.seq, page: pageId}),
            credentials: "same-origin",
            keepalive: true
        })
    }

    function saveFailed() {
        if (words) say(words.marks_failed)
    }

    function sameMarks(one, other) {
        const keys = (list) => list.map((m) => [m.kind, m.orig, m.dest, m.colour].join(" ")).sort().join("|")
        return keys(one) === keys(other)
    }

    // The server answers the list it really stored; when no newer list of that position waits and the two
    // differ, the board takes the stored list and the player hears that the save failed.
    function checkStored(ply, stored) {
        if (waiting.has(ply) || !Array.isArray(stored)) return
        if (sameMarks(Marks.forPly(annotations, ply), stored)) return
        if (stored.length) annotations[String(ply)] = stored
        else delete annotations[String(ply)]
        if (ply === index) drawMarks()
        saveFailed()
    }

    // A list whose save has not answered yet is also kept in the tab's sessionStorage: a reload can be served
    // before an in-flight save commits, so the reloaded page takes these lists over and saves them again. Once
    // the page starts to leave, an answer no longer drops its list: the next page's request may already have
    // been served before that save committed.
    const unsavedKey = `marks-unsaved:${gameId}`
    let leaving = false
    window.addEventListener("beforeunload", () => {
        leaving = true
    })

    function readUnsaved() {
        try {
            const found = JSON.parse(window.sessionStorage.getItem(unsavedKey) || "{}")
            return found && typeof found === "object" && !Array.isArray(found) ? found : {}
        } catch (error) {
            return {}
        }
    }

    function writeUnsaved(unsaved) {
        try {
            if (Object.keys(unsaved).length) window.sessionStorage.setItem(unsavedKey, JSON.stringify(unsaved))
            else window.sessionStorage.removeItem(unsavedKey)
        } catch (error) {
            // No sessionStorage (private mode, quota): saves still go, only a reload cannot take them over.
        }
    }

    function answered(ply, entry) {
        if (leaving) return
        const unsaved = readUnsaved()
        const kept = unsaved[String(ply)]
        if (kept && kept.page === pageId && kept.seq === entry.seq) {
            delete unsaved[String(ply)]
            writeUnsaved(unsaved)
        }
    }

    function pump() {
        if (sending || waiting.size === 0) return
        const [ply, entry] = waiting.entries().next().value
        waiting.delete(ply)
        sending = true
        post(ply, entry)
            .then((response) => {
                answered(ply, entry)
                if (response.status !== 200) return saveFailed()
                return response.json().then((body) => checkStored(ply, body && body.marks), () => {})
            }, () => {
                answered(ply, entry)
                saveFailed()
            })
            .finally(() => {
                sending = false
                pump()
            })
    }

    function saveMarks(ply, list) {
        waiting.delete(ply) // a position's latest list goes after the others still waiting
        seq += 1
        waiting.set(ply, {list, seq})
        const unsaved = readUnsaved()
        unsaved[String(ply)] = {list, seq, page: pageId}
        writeUnsaved(unsaved)
        pump()
    }

    // Lists an earlier page of this tab left unanswered: shown and saved again.
    const leftOver = readUnsaved()
    writeUnsaved({})
    for (const [key, kept] of Object.entries(leftOver)) {
        const ply = Number(key)
        if (!Number.isInteger(ply) || ply < 0 || ply >= count || !kept || !Array.isArray(kept.list)) continue
        if (kept.list.length) annotations[key] = kept.list
        else delete annotations[key]
        saveMarks(ply, kept.list)
    }

    window.addEventListener("pagehide", () => {
        leaving = true
        for (const [ply, entry] of waiting) post(ply, entry).catch(() => {})
        waiting.clear()
    })

    // Replace the marks of the shown position: kept for the page, drawn and saved.
    function setMarks(list) {
        if (list.length) annotations[String(index)] = list
        else delete annotations[String(index)]
        drawMarks()
        saveMarks(index, list)
    }

    // A right press and release on board squares toggles a circle (one square) or an arrow (two); the colour
    // comes from Shift and Alt. A press or a release off the board draws nothing.
    function squareOf(target) {
        const square = target && target.closest ? target.closest("[data-square]") : null
        return square && surface.contains(square) ? square.getAttribute("data-square") : null
    }

    // Every right press anywhere first forgets an earlier start, so a press off the board never reuses a square
    // whose release was lost; a press on the board then records its square.
    let pressed = null
    document.addEventListener("pointerdown", (event) => {
        if (event.button === 2) pressed = null
    }, true)
    surface.addEventListener("pointerdown", (event) => {
        if (event.button === 2) pressed = squareOf(event.target)
    })
    document.addEventListener("pointerup", (event) => {
        if (event.button !== 2) return
        const start = pressed
        pressed = null
        const mark = Marks.mark(start, squareOf(event.target), Marks.colour(event))
        if (!mark) return
        if (previewing) endPreview()
        setMarks(Marks.toggle(Marks.forPly(annotations, index), mark))
    })
    document.addEventListener("pointercancel", () => {
        pressed = null
    })

    // "x" and the Clear marks button: every mark of the shown position goes.
    function clearMarks() {
        if (previewing) endPreview()
        setMarks([])
        if (words) say(words.marks_cleared)
    }
    if (clearButton) clearButton.addEventListener("click", clearMarks)

    function openKeys() {
        if (keysDialog && !keysDialog.open) keysDialog.showModal()
    }

    for (const button of buttons) {
        button.addEventListener("click", () => {
            const action = button.dataset.action
            if (action === "flip") {
                flip()
                return
            }
            show(Logic.step(action, index, count))
        })
    }
    if (arrowsButton) arrowsButton.addEventListener("click", () => setArrows(!arrowsOn))
    if (analysisButton) analysisButton.addEventListener("click", () => setBlind(!blind))
    if (keysButton) keysButton.addEventListener("click", openKeys)
    if (keysDialog) {
        // A click on the dimmed page around the list closes it; Esc closes it natively.
        keysDialog.addEventListener("click", (event) => {
            if (event.target === keysDialog) keysDialog.close()
        })
    }

    // The keys of the page; GameViewLogic leaves out keys typed into a form field.
    document.addEventListener("keydown", (event) => {
        if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return
        if (keysDialog && keysDialog.open) return
        const result = Logic.key(event.key, event.target, index, plies, player)
        if (!result) return
        event.preventDefault()
        if (result.action === "go") show(result.index)
        else if (result.action === "flip") flip()
        else if (result.action === "arrows") setArrows(!arrowsOn)
        else if (result.action === "analysis") setBlind(!blind)
        else if (result.action === "clear") clearMarks()
        else if (result.action === "help") openKeys()
    })
    for (const move of moves) {
        move.addEventListener("click", () => show(Logic.select(Number(move.dataset.index), count)))
    }
    for (const hit of hits) {
        hit.addEventListener("click", () => show(Logic.select(Number(hit.dataset.step), count)))
    }
    // Key moments: a click jumps the board there without a reload; the link still works without JavaScript.
    if (momentsList) {
        momentsList.addEventListener("click", (event) => {
            if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
            const result = Logic.moment(event.target.closest("a"), count)
            if (!result) return
            if (result.prevent) event.preventDefault()
            show(result.index)
        })
    }

    // Engine lines: pointing at a line shows it played out; pointing at one of its moves stops there.
    if (linesList) {
        const full = (button) => (Logic.linesAt(plies, index)[Number(button.dataset.line)] || {san: []}).san.length
        linesList.addEventListener("pointerover", (event) => {
            const button = event.target.closest(".engine__line")
            if (!button) return
            const move = event.target.closest("[data-depth]")
            preview(Number(button.dataset.line), move ? Number(move.dataset.depth) : full(button))
        })
        linesList.addEventListener("pointerleave", () => {
            if (!linesList.contains(document.activeElement)) endPreview()
        })
        linesList.addEventListener("focusin", (event) => {
            const button = event.target.closest(".engine__line")
            if (button) preview(Number(button.dataset.line), full(button))
        })
        linesList.addEventListener("focusout", (event) => {
            if (!linesList.contains(event.relatedTarget)) endPreview()
        })
    }

    describe(Logic.shown(plies, index).fen)
    decorate()
    drawMarks()
    mark()
    panels()
}

// htmx 2 swaps no 4xx answer by default; a refused note (400) brings its box back with the typed text
// and the message, so it is swapped like a saved one.
document.addEventListener("htmx:beforeSwap", (event) => {
    const source = event.detail.elt
    if (event.detail.xhr.status === 400 && source && source.closest && source.closest("[data-note]")) {
        event.detail.shouldSwap = true
        event.detail.isError = false
    }
})

const root = document.querySelector("[data-game]")
if (root && window.GameViewLogic && window.AnnotationsLogic) {
    start(root)
}
