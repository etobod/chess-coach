"""Plan 087 (AC-13, AC-16, AC-17, AC-18): the idea of the move, the continuation and the game's fold on /train.

The answer is the real `coach serve` answer of the seeded folder; to show a stored line and a stored game
explanation, and a wrong verdict (the seeded folder's stand-in engine finds most moves fine), the test sets them
in that answer in the browser (the server side is tests/web/test_train_page.py).
The idea answer is the real one (the seeded folder has no Claude key) or a stand-in `{"status", "text"}`.
"""

from __future__ import annotations

import json
import re

import chess

from conftest import _db

WAIT_MS = 15000
IDEA_TEXT = "The best move takes the centre; the reply defends, and the plan is to bring a piece out."
FOLD_TEXT = "The game's own explanation of this mistake."
ANSWER_ROUTE = re.compile(r"/train/\d+/answer$")
IDEA_ROUTE = re.compile(r"/train/\d+/idea$")


def _drills(site):
    """(id, fen, best_move_uci) of every seeded drill."""
    conn = _db(site.folder)
    try:
        rows = conn.execute(
            "SELECT d.id, m.fen_before, d.best_move_uci FROM drills d"
            " JOIN moves m ON m.game_id = d.game_id AND m.ply = d.ply ORDER BY d.id").fetchall()
    finally:
        conn.close()
    return [tuple(row) for row in rows]


def _line(fen, best_uci, length=4):
    """The best move and then legal first moves: a line of `length` moves from `fen`."""
    board = chess.Board(fen)
    san, ucis, fens = [], [], []
    move = chess.Move.from_uci(best_uci)
    for _ in range(length):
        san.append(board.san(move))
        ucis.append(move.uci())
        board.push(move)
        fens.append(board.fen())
        move = sorted(board.legal_moves, key=lambda m: m.uci())[0]
    return {"san": san, "uci": ucis, "fens": fens}


def _wrong_san(site, drill_id):
    """The move the player made in the game: the mistake the drill is about, so a wrong answer."""
    conn = _db(site.folder)
    try:
        fen, uci = conn.execute(
            "SELECT m.fen_before, m.uci FROM drills d JOIN moves m ON m.game_id = d.game_id AND m.ply = d.ply"
            " WHERE d.id = ?", (drill_id,)).fetchone()
    finally:
        conn.close()
    return chess.Board(fen).san(chess.Move.from_uci(uci))


def _add_to_answer(page, extra):
    def handle(route):
        response = route.fetch()
        body = response.json()
        body.update(extra)
        route.fulfill(response=response, body=json.dumps(body), content_type="application/json")

    page.route(ANSWER_ROUTE, handle)


def _idea_answer(page, text, asked):
    def handle(route):
        asked.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "ok", "text": text}))

    page.route(IDEA_ROUTE, handle)


def _open(page, site, drill_id):
    page.goto(f"{site.address.rstrip('/')}/train?drill={drill_id}")
    page.wait_for_selector(f'[data-train-state][data-drill="{drill_id}"]', timeout=WAIT_MS)


def _type_answer(page, san):
    form = page.locator("[data-answer-form]")
    form.locator("[name=move]").fill(san)
    with page.expect_response(ANSWER_ROUTE, timeout=WAIT_MS) as answered:
        form.locator("[name=move]").press("Enter")
    return answered.value.json()


def _pieces(page):
    return sorted(page.locator("g[data-piece][data-square]").evaluate_all(
        "nodes => nodes.map(n => n.dataset.piece + '@' + n.dataset.square)"))


def _expected_pieces(fen):
    board = chess.Board(fen)
    return sorted(("w" if piece.color else "b") + piece.symbol().lower() + "@" + chess.square_name(square)
                  for square, piece in board.piece_map().items())


def _board_shows(page, fen):
    """Wait until the board's pieces are those of `fen` (moves are animated)."""
    expected = _expected_pieces(fen)
    for _ in range(50):
        if _pieces(page) == expected:
            return
        page.wait_for_timeout(100)
    assert _pieces(page) == expected


def test_right_answer_shows_idea_without_click(page, site):
    """AC-13, AC-16: after a right answer the idea is asked and shown with no click; the game's explanation
    is in a closed fold under it."""
    drill_id, fen, best = _drills(site)[0]
    asked = []
    _idea_answer(page, IDEA_TEXT, asked)
    _add_to_answer(page, {"game_explanation": FOLD_TEXT, "continuation": _line(fen, best)})
    _open(page, site, drill_id)

    _type_answer(page, chess.Board(fen).san(chess.Move.from_uci(best)))

    right = page.locator('[data-state-part="right"]')
    right.wait_for(state="visible", timeout=WAIT_MS)
    text = right.locator("[data-idea-text]")
    text.wait_for(state="visible", timeout=WAIT_MS)
    assert text.inner_text().strip() == IDEA_TEXT
    assert len(asked) == 1
    assert right.locator("[data-idea-title]").is_visible()
    assert right.locator("[data-idea-ask]").count() == 0
    fold = right.locator("[data-game-fold]")
    assert fold.is_visible()
    assert fold.evaluate("node => node.open") is False
    assert not fold.locator("[data-game-fold-text]").is_visible()
    fold.locator("summary").click()
    assert fold.locator("[data-game-fold-text]").inner_text().strip() == FOLD_TEXT


def test_wrong_answer_idea_after_why_button(page, site):
    """AC-13, AC-16: after a wrong answer the idea waits for "Why this move?"; no game explanation, no fold."""
    drill_id, fen, best = _drills(site)[1]
    asked = []
    _idea_answer(page, IDEA_TEXT, asked)
    _add_to_answer(page, {"correct": False, "game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)

    _type_answer(page, _wrong_san(site, drill_id))

    wrong = page.locator('[data-state-part="wrong"]')
    wrong.wait_for(state="visible", timeout=WAIT_MS)
    ask = wrong.locator("[data-idea-ask]")
    ask.wait_for(state="visible", timeout=WAIT_MS)
    page.wait_for_timeout(500)
    assert asked == []
    assert not wrong.locator("[data-idea-text]").is_visible()
    assert not wrong.locator("[data-game-fold]").is_visible()

    ask.click()

    text = wrong.locator("[data-idea-text]")
    text.wait_for(state="visible", timeout=WAIT_MS)
    assert text.inner_text().strip() == IDEA_TEXT
    assert len(asked) == 1
    assert not ask.is_visible()


def test_continuation_steps_forward_and_back(page, site):
    """AC-17: "Show the continuation" plays the line on the board forward and back, marking the current move."""
    drill_id, fen, best = _drills(site)[1]
    line = _line(fen, best)
    _idea_answer(page, IDEA_TEXT, [])
    _add_to_answer(page, {"correct": False, "game_explanation": None, "continuation": line})
    _open(page, site, drill_id)
    _type_answer(page, _wrong_san(site, drill_id))
    wrong = page.locator('[data-state-part="wrong"]')
    wrong.wait_for(state="visible", timeout=WAIT_MS)
    show = wrong.locator("[data-line-show]")
    show.wait_for(state="visible", timeout=WAIT_MS)
    page.wait_for_timeout(500)

    show.click()

    strip = wrong.locator("[data-line-strip]")
    strip.wait_for(state="visible", timeout=WAIT_MS)
    moves = strip.locator("[data-line-move]")
    assert moves.all_inner_texts() == line["san"]
    forward = strip.locator('[data-line-step="next"]')
    back = strip.locator('[data-line-step="prev"]')
    # Step 0 is the drill's position; step n the position after the line's n-th move.
    _board_shows(page, fen)
    assert back.get_attribute("aria-disabled") == "true"

    forward.click()
    _board_shows(page, line["fens"][0])
    assert moves.nth(0).get_attribute("aria-current") == "step"
    forward.click()
    _board_shows(page, line["fens"][1])
    assert moves.nth(1).get_attribute("aria-current") == "step"
    assert moves.nth(0).get_attribute("aria-current") is None

    back.click()
    _board_shows(page, line["fens"][0])
    assert moves.nth(0).get_attribute("aria-current") == "step"
    back.click()
    _board_shows(page, fen)
    assert back.get_attribute("aria-disabled") == "true"


def test_no_key_note_and_continuation(page, site):
    """AC-18: with no key (the seeded folder has none) the idea shows its one-line note, the continuation
    button still works, and a game explanation-less answer has no fold."""
    drill_id, fen, best = _drills(site)[0]
    _add_to_answer(page, {"game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)

    _type_answer(page, chess.Board(fen).san(chess.Move.from_uci(best)))

    right = page.locator('[data-state-part="right"]')
    right.wait_for(state="visible", timeout=WAIT_MS)
    status = right.locator("[data-idea-status]")
    page.wait_for_function(
        "node => node.textContent.trim().length > 0 && !node.textContent.includes('…')",
        arg=status.element_handle(), timeout=WAIT_MS)
    note = status.inner_text().strip()
    assert "\n" not in note and note
    assert not right.locator("[data-idea-text]").is_visible()
    assert not right.locator("[data-game-fold]").is_visible()
    show = right.locator("[data-line-show]")
    assert show.is_visible()
    show.click()
    assert right.locator("[data-line-strip]").is_visible()


def _held_answer(page, held):
    """Hold every answer request until the test lets it go (`continue_`) or fails it (`abort`)."""
    page.route(ANSWER_ROUTE, lambda route: held.append(route))


def _wait_held(page, held):
    for _ in range(int(WAIT_MS / 50)):
        if held:
            return held[-1]
        page.wait_for_timeout(50)
    raise AssertionError("the answer was never sent")


def _spinners(page):
    """The visible spinners of the Training page, each with its accessible text."""
    found = page.locator("main .spinner")
    return [found.nth(i).text_content().strip() for i in range(found.count()) if found.nth(i).is_visible()]


def _working_label(page):
    from chess_coach import i18n

    return i18n.translator(page.locator("html").get_attribute("lang") or "en")("common.working")


def test_answer_spinner_until_verdict(page, site):
    """Plan 088 AC-27: from the click on an answer until the verdict a labelled spinner shows; it goes when the
    answer arrives."""
    drill_id, fen, best = _drills(site)[0]
    held = []
    _held_answer(page, held)
    _open(page, site, drill_id)
    assert _spinners(page) == []

    form = page.locator("[data-answer-form]")
    form.locator("[name=move]").fill(chess.Board(fen).san(chess.Move.from_uci(best)))
    form.locator("[name=move]").press("Enter")
    route = _wait_held(page, held)

    assert _spinners(page) == [_working_label(page)]
    with page.expect_response(ANSWER_ROUTE, timeout=WAIT_MS):
        route.continue_()
    page.locator('[data-state-part="right"]:visible, [data-state-part="wrong"]:visible').first.wait_for(
        state="visible", timeout=WAIT_MS)
    assert _spinners(page) == []


def test_answer_spinner_goes_on_failure(page, site):
    """Plan 088 AC-27: a failed answer request removes the spinner too."""
    drill_id, fen, best = _drills(site)[1]
    held = []
    _held_answer(page, held)
    _open(page, site, drill_id)
    message = page.locator("[data-answer-message]")

    form = page.locator("[data-answer-form]")
    form.locator("[name=move]").fill(chess.Board(fen).san(chess.Move.from_uci(best)))
    form.locator("[name=move]").press("Enter")
    route = _wait_held(page, held)
    assert _spinners(page) == [_working_label(page)]
    checking = message.text_content()

    route.abort()
    page.wait_for_function("([node, before]) => node.textContent !== before",
                           arg=[message.element_handle(), checking], timeout=WAIT_MS)
    assert _spinners(page) == []


HIDDEN_ON_THE_WAY_UP = """node => {
    const found = [];
    for (let el = node; el && !el.matches('[data-answer-form]'); el = el.parentElement) {
        const style = getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || el.hidden
                || el.getAttribute('aria-hidden') === 'true') {
            found.push(el.className || el.tagName);
        }
    }
    return found;
}"""


def test_empty_answer_message_stays_in_tree(page, site):
    """Plan 088 AC-31: the empty answer message (`role="status"`) and its wrapper are never `display: none`
    (nor hidden in another way), so a screen reader announces each new message."""
    drill_id, _fen, _best = _drills(site)[0]
    for width in (768, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        _open(page, site, drill_id)
        message = page.locator("[data-answer-message]")
        assert message.get_attribute("role") == "status"
        assert message.text_content().strip() == ""
        assert message.evaluate(HIDDEN_ON_THE_WAY_UP) == [], width


def _pending_idea(page, asked):
    def handle(route):
        asked.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "pending", "text": None}))

    page.route(IDEA_ROUTE, handle)


def _pending_text(page):
    from chess_coach import i18n

    return i18n.translator(page.locator("html").get_attribute("lang") or "en")("train.idea.pending")


def test_pending_idea_note_after_right_answer_and_why(page, site):
    """Plan 093 AC-10: an idea not written yet shows its own pending note after a right answer and after
    "Why this move?"; no idea text, the continuation still works."""
    drill_id, fen, best = _drills(site)[0]
    asked = []
    _pending_idea(page, asked)
    _add_to_answer(page, {"game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)
    _type_answer(page, chess.Board(fen).san(chess.Move.from_uci(best)))

    right = page.locator('[data-state-part="right"]')
    right.wait_for(state="visible", timeout=WAIT_MS)
    status = right.locator("[data-idea-status]")
    expected = _pending_text(page)
    page.wait_for_function("([node, text]) => node.textContent.trim() === text",
                           arg=[status.element_handle(), expected], timeout=WAIT_MS)
    assert len(asked) == 1
    assert not right.locator("[data-idea-text]").is_visible()
    assert right.locator("[data-line-show]").is_visible()

    drill_id, fen, best = _drills(site)[1]
    _add_to_answer(page, {"correct": False, "game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)
    _type_answer(page, _wrong_san(site, drill_id))
    wrong = page.locator('[data-state-part="wrong"]')
    ask = wrong.locator("[data-idea-ask]")
    ask.wait_for(state="visible", timeout=WAIT_MS)
    ask.click()
    status = wrong.locator("[data-idea-status]")
    page.wait_for_function("([node, text]) => node.textContent.trim() === text",
                           arg=[status.element_handle(), expected], timeout=WAIT_MS)
    assert len(asked) == 2
    assert not wrong.locator("[data-idea-text]").is_visible()


def _idea_after_pending(page, asked, pending_answers):
    """The idea route answers `pending` for the first `pending_answers` asks, then the text."""
    def handle(route):
        asked.append(route.request.url)
        if len(asked) <= pending_answers:
            body = {"status": "pending", "text": None}
        else:
            body = {"status": "ok", "text": IDEA_TEXT}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route(IDEA_ROUTE, handle)


def test_idea_polls_send_the_poll_flag(page, site):
    """Plan 093 AC-16 (QA round 4): the first ask of the idea route is a plain ask, which may queue an AI pass;
    every ask the page repeats while the idea is `pending` says it is a poll (`poll=1`), which queues none."""
    from email.parser import BytesParser
    from email.policy import HTTP

    drill_id, fen, best = _drills(site)[0]
    bodies = []

    def fields(request):
        """The fields of the page's multipart form body, `{name: value}`."""
        head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        message = BytesParser(policy=HTTP).parsebytes(head + (request.post_data_buffer or b""))
        return {part.get_param("name", header="content-disposition"): part.get_content().strip()
                for part in message.iter_parts()}

    def handle(route):
        bodies.append(fields(route.request))
        body = {"status": "pending", "text": None} if len(bodies) <= 2 else {"status": "ok", "text": IDEA_TEXT}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route(IDEA_ROUTE, handle)
    _add_to_answer(page, {"game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)
    _type_answer(page, chess.Board(fen).san(chess.Move.from_uci(best)))

    right = page.locator('[data-state-part="right"]')
    right.locator("[data-idea-text]").wait_for(state="visible", timeout=WAIT_MS)
    assert len(bodies) == 3
    assert "poll" not in bodies[0]
    assert [body.get("poll") for body in bodies[1:]] == ["1", "1"]


def test_pending_idea_appears_without_leaving_the_drill(page, site):
    """Plan 093 AC-15: after the "being prepared" note the idea appears on the same drill once the background
    pass has written it, with no click and no new page; then the page stops asking."""
    drill_id, fen, best = _drills(site)[0]
    asked = []
    _idea_after_pending(page, asked, pending_answers=1)
    _add_to_answer(page, {"game_explanation": None, "continuation": _line(fen, best)})
    _open(page, site, drill_id)
    url = page.url
    _type_answer(page, chess.Board(fen).san(chess.Move.from_uci(best)))

    right = page.locator('[data-state-part="right"]')
    right.wait_for(state="visible", timeout=WAIT_MS)
    status = right.locator("[data-idea-status]")
    page.wait_for_function("([node, text]) => node.textContent.trim() === text",
                           arg=[status.element_handle(), _pending_text(page)], timeout=WAIT_MS)

    text = right.locator("[data-idea-text]")
    text.wait_for(state="visible", timeout=WAIT_MS)
    assert text.inner_text().strip() == IDEA_TEXT
    assert status.inner_text().strip() == ""
    assert page.url == url
    assert page.locator(f'[data-train-state][data-drill="{drill_id}"]').count() == 1
    assert len(asked) == 2
    # The text is there: no more asks after a few polling intervals (`ui.poll_seconds`, 2 s by default).
    page.wait_for_timeout(5000)
    assert len(asked) == 2
