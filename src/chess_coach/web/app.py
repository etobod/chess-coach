"""The local site: `create_app` builds the FastAPI app (D-01).

Pages are Jinja2 templates; htmx does the partial updates. Two guards stand in
front of every route: a request must be addressed to the local host on the
app's port, and every `POST` must carry the CSRF token kept in the session.
"""

from __future__ import annotations

import contextlib
from datetime import date
import logging
import os
import secrets
import shutil
import sqlite3
import threading
import weakref
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

import chess
from fastapi import Depends, FastAPI, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from chess_coach import (annotations, backup, db, drills, exports, games, i18n, jobs, notes, paths, profiles,
                          repertoire, resources, updates)
from chess_coach.ai import idea
from chess_coach.engine.evaluate import EngineFailed, EngineMissing, Evaluator
from chess_coach.engine.setup import find_engine
from chess_coach.launcher import autostart
from chess_coach.web import (accounts, dashboard_view, endgames_view, games_view, jobs_view, mistakes_view,
                             openings_view, report_view, settings_view, train_view)
from chess_coach.settings import Settings, SettingsError

logger = logging.getLogger(__name__)

SECRET_FILE = "web_session.key"


def web_dir() -> Path:
    """The folder of the templates and static files."""
    return resources.package_dir() / "web"


SESSION_COOKIE = "coach_session"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
# The setting whose change writes or removes the start-at-login entry (plan 050).
AUTOSTART_KEY = backup.AUTOSTART_KEY
# The form field of a repertoire upload.
REPERTOIRE_FIELD = "file"
# The form field of a backup zip to restore (plan 077), and the chunk size its copy is written in.
RESTORE_FIELD = "file"
# The field of the restore's second step naming the uploaded copy that waits for the choice of update source.
RESTORE_WAITING_FIELD = "upload"
UPLOAD_CHUNK = 1024 * 1024
# Query values of the Games page that are no part of its address: the whole-block refresh and the poll's state.
GAMES_POLL_KEYS = ("full", "poll", "seen", "seen_count", "seen_pages")

# The navigation: (key, path); its text is the catalogue key `nav.<key>`.
# Pages of later plans show the empty state until then.
NAV = (
    ("dashboard", "/"),
    ("games", "/games"),
    ("mistakes", "/mistakes"),
    ("openings", "/openings"),
    ("endgames", "/endgames"),
    ("train", "/train"),
    ("report", "/report"),
    ("jobs", "/jobs"),
    ("settings", "/settings"),
)


def _session_secret(folder: Path) -> str:
    """The key that signs the session cookie, kept in the data folder so pages survive a restart."""
    path = folder / SECRET_FILE
    try:
        secret = path.read_text(encoding="ascii").strip()
        if secret:
            return secret
    except OSError:
        pass
    secret = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret, encoding="ascii")
    return secret


def profile_key(profile: profiles.Profile) -> str:
    """The value of `profiles.current` for a profile."""
    return profiles.key(profile)


def csrf_token(request: Request) -> str:
    token = request.session.get(CSRF_FIELD)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_FIELD] = token
    return token


async def _csrf_guard(request: Request) -> None:
    """Every POST carries the session's token, in the form or the `X-CSRF-Token` header."""
    if request.method != "POST":
        return
    expected = request.session.get(CSRF_FIELD)
    sent = request.headers.get(CSRF_HEADER)
    if not sent:
        form = await request.form()
        value = form.get(CSRF_FIELD)
        sent = value if isinstance(value, str) else None
    if not expected or not sent or not secrets.compare_digest(str(expected), sent):
        raise _Refused()


def _fen_before(conn: sqlite3.Connection, game_id: int, ply: int) -> str:
    return conn.execute("SELECT fen_before FROM moves WHERE game_id = ? AND ply = ?", (game_id, ply)).fetchone()[0]


class _Refused(Exception):
    """A request the guards refuse."""


def _safe_next(target: str | None) -> str:
    """A local path to go back to; anything else (another site) becomes `/`."""
    if not target:
        return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return "/"
    return target


def _look(settings: Settings) -> dict[str, Any]:
    """What every page needs from the settings: theme, language and its `t`."""
    language = settings.get("ui.language")
    return {"theme": settings.get("ui.theme"), "language": language, "t": i18n.translator(language)}


def _known_profiles() -> list[profiles.Profile]:
    conn = db.connect()
    try:
        return profiles.list_profiles(conn)
    finally:
        conn.close()


def _current_profile(settings: Settings, known: list[profiles.Profile]) -> profiles.Profile | None:
    """The account the pages show: `profiles.current`, else the first one, else None."""
    return profiles.current(settings.get("profiles.current"), known)


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI):
    # Each account's new games are fetched and analysed when the site starts.
    # A busy database (another process holds the write lock) skips this; the
    # site still starts and the user can sync from the Jobs page.
    if Settings.load().get("app.auto_sync_on_start"):
        try:
            for profile in _known_profiles():
                accounts.queue_profile_jobs(profile.id)
        except sqlite3.Error as error:
            logger.warning("Sync on start skipped: %s", error)
    # A new version may change the prompt: mistakes without an explanation for it are explained
    # without waiting for a new analysis; with none waiting, no job is queued.
    jobs.queue_explain_on_start()
    # Analysed games with moves not yet checked for drills (games from before plan 043, or a new
    # engine or training key) get a drills job; it never starts the engine and never raises.
    jobs.queue_drills_on_start()
    yield


def create_app(
    data_dir: Path | str | None = None,
    port: int | None = None,
    shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    """The site for one data folder (default: the user's), answering on 127.0.0.1:`port`."""
    if data_dir is not None:
        # Every module (profiles, jobs, the engine finder) reads the data folder from here.
        os.environ[paths.ENV_VAR] = str(data_dir)
    folder = paths.data_dir()
    if port is None:
        port = int(Settings.load().get("ui.port"))

    app = FastAPI(dependencies=[Depends(_csrf_guard)], docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    app.state.port = port
    app.state.shutdown = shutdown
    # The token of instance.json while a launcher or `coach serve` runs this app (plan 050).
    app.state.instance_token = None
    # Calls after each POST that succeeded, e.g. the tray refreshing its texts after a language change.
    app.state.after_post = []
    allowed = {f"{host}:{port}" for host in LOCAL_HOSTS}

    @app.exception_handler(_Refused)
    async def _refused(request: Request, exc: _Refused) -> Response:
        return PlainTextResponse("Forbidden", status_code=403)

    @app.middleware("http")
    async def _host_guard(request: Request, call_next):
        # Only requests addressed to this local site: a page of another site that points
        # the browser at 127.0.0.1 (DNS rebinding) sends its own host name.
        if request.headers.get("host", "").lower() not in allowed:
            return PlainTextResponse("Forbidden", status_code=403)
        response = await call_next(request)
        if request.method == "POST" and response.status_code < 400:
            for call in list(app.state.after_post):
                try:
                    call()
                except Exception:
                    logger.exception("An after-POST call failed")
        return response

    # Added last, so it runs first: the guards above read the session.
    app.add_middleware(SessionMiddleware, secret_key=_session_secret(folder), session_cookie=SESSION_COOKIE,
                       same_site="strict", https_only=False)
    web = web_dir()
    app.mount("/static", StaticFiles(directory=web / "static"), name="static")
    templates = Jinja2Templates(directory=web / "templates")

    def page(request: Request, template: str, current: str | None, **context: Any) -> HTMLResponse:
        settings = Settings.load()
        known = _known_profiles()
        current_profile = _current_profile(settings, known)
        chosen = "" if current_profile is None else profile_key(current_profile)
        base = {
            **_look(settings),
            "nav": [{"key": key, "href": href, "label": f"nav.{key}", "current": key == current}
                    for key, href in NAV],
            "profiles": [{"key": profile_key(p), "username": p.username, "source": p.source,
                          "current": profile_key(p) == chosen} for p in known],
            "current_profile": chosen,
            "csrf_token": csrf_token(request),
            "path": request.url.path,
        }
        if not context.get("bare"):
            # The top-bar progress line of the running job, on every page.
            base["jobline"] = jobs_view.view(settings, base["t"])
            # The AI budget bar (D-14), read per request so a saved change shows without a restart.
            base["budget_bar"] = settings_view.budget_bar(settings)
        base.update(context)
        if template == "settings.html":
            # The settings page's sections under their six headings (B-08), for every way it is drawn.
            base["headings"] = settings_view.headings(base["sections"], base["t"])
        return templates.TemplateResponse(request, template, base)

    def board_look(settings: Settings) -> dict[str, Any]:
        """The board's theme, coordinates and piece set, as the settings choose them."""
        return {
            "theme": settings.get("ui.board_theme"),
            "coordinates": settings.get("ui.coordinates"),
            "sprite": f"/static/pieces/{settings.get('ui.piece_set')}.svg",
        }

    def placeholder(key: str) -> Callable[[Request], HTMLResponse]:
        def show(request: Request) -> HTMLResponse:
            return page(request, "empty.html", key)

        show.__name__ = f"page_{key}"
        return show

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> Response:
        # The first visit, with no account yet, starts on the welcome screen.
        if not Settings.load().get("app.first_run_done") and not _known_profiles():
            return RedirectResponse("/welcome", status_code=303)
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "dashboard")
        conn = db.connect()
        try:
            view = dashboard_view.view(conn, profile.id, request.query_params, settings,
                                       i18n.translator(settings.get("ui.language")))
            view["training"] = train_view.training_block(conn, profile.id, settings)
        finally:
            conn.close()
        return page(request, "dashboard.html", "dashboard", view=view)

    def games_update_context(request: Request, settings: Settings, profile: profiles.Profile,
                             query: str) -> dict[str, Any]:
        """What the Update button of the Games page needs: busy state, engine state and the page's query."""
        return {
            "update": {
                "busy": jobs.profile_busy(profile.id),
                "engine_found": accounts.engine_found(settings),
                "query": query,
            },
            "csrf_token": csrf_token(request),
        }

    @app.get("/games", response_class=HTMLResponse)
    def games_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "games")
        conn = db.connect()
        try:
            listing = games_view.view(conn, profile.id, request.query_params, settings)
        finally:
            conn.close()
        # `full=1` asks for the whole games block (a refresh of a page that had no games yet); the poll's own
        # values (`poll`, `seen`, `seen_count`, `seen_pages`) are no part of the page's query.
        params = request.query_params
        full = params.get("full") == "1"
        query = urlencode([(k, v) for k, v in params.multi_items() if k not in GAMES_POLL_KEYS])
        context = {"listing": listing, "poll_seconds": settings.get("ui.poll_seconds"),
                   **games_update_context(request, settings, profile, f"?{query}" if query else "")}
        fragment = (request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"
                    and request.headers.get("HX-History-Restore-Request") != "true" and not full)
        changes = None
        if fragment and params.get("poll") == "1" and listing["everything"] > 0:
            changes = games_view.poll_changes(listing, params.get("seen", ""), params.get("seen_count", ""),
                                              params.get("seen_pages", ""))
        if changes is not None:
            # A poll of a page whose rows can follow on their own: only what changed goes out of band, so the
            # other rows stay the same nodes; nothing changed while the jobs run is no answer at all.
            busy = context["update"]["busy"]
            if busy and not (changes["new"] or changes["dropped"] or changes["changed"] or changes["count"]):
                response = Response(status_code=204)
            else:
                response = templates.TemplateResponse(request, "_games_poll.html",
                                                      {**_look(settings), **context, "changes": changes})
                response.headers["HX-Reswap"] = "none"
        elif fragment:
            # A filter or page change swaps only the results; a history restore needs the whole page.
            response = templates.TemplateResponse(request, "games_results.html",
                                                  {**_look(settings), **context})
        else:
            response = page(request, "games.html", "games", **context)
        # The same URL answers a fragment or a page, so caches must keep them apart.
        response.headers["Vary"] = "HX-Request, HX-History-Restore-Request"
        return response

    def queue_update(settings: Settings, profile: profiles.Profile) -> None:
        """The Update of an account, shared by the Games and Jobs pages: a sync, then a full analysis after it."""
        # Without the engine only the games are fetched; the button's note says why.
        kinds = accounts.FIRST_JOBS if accounts.engine_found(settings) else ("sync",)
        params = {"profile_id": profile.id}
        # A sync of this account already queued or running, with any params, is not doubled.
        syncs = jobs.profile_jobs(profile.id, kinds=("sync",))
        sync_id = syncs[-1] if syncs else jobs.queue_new("sync", params)[0]
        if "analyze" in kinds:
            # The games that sync fetches need a full analysis queued after it: an older one, or one
            # with other params (`--last 5`), chose its games before the sync ran (AC-12). One queued
            # after the sync is not doubled (AC-20).
            jobs.queue_new("analyze", params, after_id=sync_id)

    def games_update_sync(request: Request, form: Mapping[str, str]) -> Response:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("No account", status_code=400)
        queue_update(settings, profile)
        query = form.get("query", "")
        if not (query.startswith("?") and "/" not in query and ":" not in query and "\\" not in query):
            query = ""
        if request.headers.get("HX-Request") != "true":
            return RedirectResponse(f"/games{query}", status_code=303)
        response = templates.TemplateResponse(request, "_games_update.html", {
            **_look(settings), **games_update_context(request, settings, profile, query)})
        # The games list refreshes itself on this event.
        response.headers["HX-Trigger"] = "games-update"
        return response

    @app.post("/games/update")
    async def games_update(request: Request) -> Response:
        form = await request.form()
        return await run_in_threadpool(games_update_sync, request, {k: str(v) for k, v in form.items()})

    def game_response(request: Request, settings: Settings, game_id: int, query: Mapping[str, str],
                      note_error: dict[str, Any] | None = None) -> HTMLResponse:
        """The game page on the position `query` names; `note_error` keeps a refused note's text and message."""
        conn = db.connect()
        try:
            view = games.game_view(conn, game_id, settings)
        finally:
            conn.close()
        back = games_view.back_href(request.query_params.get("back"))
        if view is None:
            response = page(request, "game_missing.html", "games", back_href=back)
            response.status_code = 404
            return response
        board = {**board_look(settings), "sounds": games_view.SOUNDS if settings.get("ui.sounds") else None}
        graph = games_view.graph(games.graph_points(view["plies"]), games_view.GRAPH_WIDTH, games_view.GRAPH_HEIGHT)
        response = page(request, "game.html", "games", view=view, board=board, graph=graph,
                        step=games_view.read_ply(query, len(view["plies"])), back_href=back,
                        note_error=note_error, note_max_chars=int(settings.get("notes.max_chars")))
        # The page carries the stored board marks: Back/Forward must not bring an old copy whose next
        # toggle would save over newer marks.
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/games/{game_id}", response_class=HTMLResponse)
    def game_page(request: Request, game_id: int) -> HTMLResponse:
        return game_response(request, Settings.load(), game_id, request.query_params)

    def note_response(request: Request, settings: Settings, game_id: int, ply: int, text: str,
                      saved: bool = False, error: str | None = None) -> HTMLResponse:
        """The `_note.html` partial of one move's note, with the coach review of the stored note."""
        conn = db.connect()
        try:
            stored = notes.notes_of(conn, game_id).get(ply, "")
            note_review = games.note_review(conn, game_id, ply, stored, settings)
        finally:
            conn.close()
        note = {"game_id": game_id, "ply": ply, "text": text, "saved": saved, "error": error,
                "max_chars": int(settings.get("notes.max_chars")), "review": note_review}
        return templates.TemplateResponse(
            request, "_note.html", {**_look(settings), "csrf_token": csrf_token(request), "note": note})

    @app.post("/games/{game_id}/notes/{ply}")
    async def save_note(request: Request, game_id: int, ply: int) -> Response:
        form = await request.form()
        value = form.get("text")
        # The save builds the game's facts and may wait on a job's write lock: off the event loop.
        return await run_in_threadpool(save_note_sync, request, game_id, ply, value if isinstance(value, str) else "")

    def save_note_sync(request: Request, game_id: int, ply: int, text: str) -> Response:
        """Store one move's note; answer the `_note.html` partial (htmx) or the game page."""
        settings = Settings.load()
        failure: notes.NoteError | None = None
        conn = db.connect()
        try:
            if conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None:
                return PlainTextResponse("Not Found", status_code=404)
            try:
                notes.save_note(conn, game_id, ply, text, settings)
            except notes.NoteError as error:
                failure = error
        finally:
            conn.close()
        if failure is None and text.strip():
            # The note waits for its coach review, which the explain job writes (no key: nothing queued).
            jobs.queue_explain()
        fragment = request.headers.get("hx-request") == "true"
        if failure is not None:
            t = i18n.translator(settings.get("ui.language"))
            message = t(f"game.note.error.{failure.reason}", limit=settings.get("notes.max_chars"))
            if fragment:
                response = note_response(request, settings, game_id, ply, text, error=message)
            else:
                response = game_response(request, settings, game_id, {"ply": str(ply)},
                                         note_error={"ply": ply, "text": text, "message": message})
            response.status_code = 400
            return response
        if fragment:
            return note_response(request, settings, game_id, ply, text.strip(), saved=True)
        return RedirectResponse(f"/games/{game_id}?ply={ply}", status_code=303)

    @app.post("/games/{game_id}/annotations/{ply}")
    async def save_annotations(request: Request, game_id: int, ply: int) -> Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        marks = body.get("marks") if isinstance(body, dict) else None
        seq = body.get("seq") if isinstance(body, dict) else None
        page_id = body.get("page") if isinstance(body, dict) else None
        # The save may wait on a job's write lock: off the event loop.
        return await run_in_threadpool(save_annotations_sync, game_id, ply, marks, seq, page_id)

    # Each page names itself and numbers its saves; a save older than one the same page already had applied to
    # the same position is skipped, so a save sent as the page leaves cannot be overwritten by an earlier one
    # still on its way. Saves of other pages never skip each other: the last one to arrive wins.
    marks_lock = threading.Lock()
    marks_seq: dict[tuple[str, int, int], int] = {}

    def save_annotations_sync(game_id: int, ply: int, marks: Any, seq: Any = None,
                              page_id: Any = None) -> Response:
        """Replace the board marks of one position; answer the stored list as JSON."""
        settings = Settings.load()
        with marks_lock:
            conn = db.connect()
            try:
                if conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None:
                    return JSONResponse({"error": "Not Found"}, status_code=404)
                try:
                    if not isinstance(marks, list) or (seq is not None and (
                            isinstance(seq, bool) or not isinstance(seq, int))) or (
                            page_id is not None and not isinstance(page_id, str)):
                        raise annotations.MarkError("bad_body")
                    key = (page_id, game_id, ply) if seq is not None and page_id else None
                    if key is not None and seq <= marks_seq.get(key, seq - 1):
                        stored = annotations.marks_of(conn, game_id).get(ply, [])
                    else:
                        stored = annotations.save_marks(conn, game_id, ply, marks, settings)
                        if key is not None:
                            marks_seq[key] = seq
                except annotations.MarkError as error:
                    t = i18n.translator(settings.get("ui.language"))
                    return JSONResponse({"error": t(error.key, limit=settings.get("notes.max_marks"))},
                                        status_code=400)
            finally:
                conn.close()
        return JSONResponse({"marks": stored})

    @app.get("/openings", response_class=HTMLResponse)
    def openings_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "openings")
        conn = db.connect()
        try:
            view = openings_view.view(conn, profile.id, request.query_params, settings,
                                      i18n.translator(settings.get("ui.language")))
        finally:
            conn.close()
        if view is None:
            return page(request, "empty.html", "openings")
        return page(request, "openings.html", "openings", view=view, board=board_look(settings))

    @app.get("/mistakes", response_class=HTMLResponse)
    def mistakes_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "mistakes")
        conn = db.connect()
        try:
            view = mistakes_view.view(conn, profile.id, request.query_params, settings,
                                      i18n.translator(settings.get("ui.language")))
        finally:
            conn.close()
        fragment = (request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"
                    and request.headers.get("HX-History-Restore-Request") != "true")
        if fragment:
            # An item link swaps only the selected panel; the list follows out of band.
            response = templates.TemplateResponse(request, "mistakes_fragment.html",
                                                  {**_look(settings), "view": view, "board": board_look(settings),
                                                   "csrf_token": csrf_token(request)})
        else:
            response = page(request, "mistakes.html", "mistakes", view=view, board=board_look(settings))
        # The same URL answers a fragment or a page, so caches must keep them apart.
        response.headers["Vary"] = "HX-Request, HX-History-Restore-Request"
        return response

    @app.post("/mistakes/train")
    async def mistakes_train(request: Request) -> Response:
        form = await request.form()
        try:
            game_id = int(str(form.get("game_id", "")).strip())
            ply = int(str(form.get("ply", "")).strip())
        except ValueError:
            return PlainTextResponse("Bad Request", status_code=400)
        # An undecided position may start the engine: off the event loop.
        return await run_in_threadpool(mistakes_train_sync, request, game_id, ply)

    def mistakes_train_sync(request: Request, game_id: int, ply: int) -> Response:
        """Add the selected mistake to the drills when it is eligible; the panel for htmx, else a 303."""
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("Not Found", status_code=404)
        conn = db.connect()
        try:
            if mistakes_view.panel(conn, profile.id, settings, game_id, ply) is None:
                return PlainTextResponse("Not Found", status_code=404)
            add_to_training(conn, settings, game_id, ply)
            selected = mistakes_view.panel(conn, profile.id, settings, game_id, ply)
        finally:
            conn.close()
        if request.headers.get("HX-Request") == "true":
            return templates.TemplateResponse(request, "_mistakes_panel.html", {
                **_look(settings), "view": {"selected": selected}, "board": board_look(settings),
                "csrf_token": csrf_token(request)})
        return RedirectResponse(f"/mistakes?item={game_id}-{ply}", status_code=303)

    def add_to_training(conn: sqlite3.Connection, settings: Settings, game_id: int, ply: int) -> str:
        """The move's eligibility, deciding an `unknown` one with the engine when it is found;
        an `ok` move becomes a `manual` drill."""
        result = drills.eligibility(conn, game_id, ply, settings)
        best = None
        if result == "ok":
            stored = drills.stored_lines(conn, _fen_before(conn, game_id, ply))
            best = stored["lines"][0][0] if stored else None
        elif result == "unknown":
            engine_path = find_engine(settings)
            if engine_path is None:
                return result
            fen = _fen_before(conn, game_id, ply)
            try:
                with Evaluator(settings, conn, engine_path=engine_path,
                               multipv=int(settings.get("training.drill_multipv"))) as evaluator:
                    found = evaluator.evaluate_lines(chess.Board(fen))
            except (EngineMissing, EngineFailed):
                logger.exception("add to training: game %s ply %s could not be evaluated", game_id, ply)
                return result
            result = drills.decide(fen, found.lines, found.line_scores, settings)
            best = found.lines[0][0] if result == "ok" else None
        if result == "ok" and best:
            # The local date, as the drills job uses for `due_on`.
            drills.add_drill(conn, game_id, ply, "manual", best, date.today())
            # Its idea is written ahead by the next AI pass, queued now (D-17); a running one takes it in.
            jobs.queue_explain()
        return result

    @app.post("/train/{drill_id}/answer")
    async def train_answer(request: Request, drill_id: int) -> Response:
        form = await request.form()
        move = form.get("move")
        hints = form.get("hints", "0")
        # The check may start the engine and search two positions: off the event loop.
        return await run_in_threadpool(train_answer_sync, request, drill_id, move if isinstance(move, str) else "",
                                       hints if isinstance(hints, str) else "")

    def train_answer_sync(request: Request, drill_id: int, move: str, hints_text: str) -> Response:
        """Check one answer to a drill and schedule the drill; JSON for the page script, else the page."""
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("Not Found", status_code=404)
        try:
            hints = int(hints_text.strip())
        except ValueError:
            return PlainTextResponse("Bad Request", status_code=400)
        if not 0 <= hints <= 3:
            return PlainTextResponse("Bad Request", status_code=400)
        conn = db.connect()
        try:
            drill = drills.get_drill(conn, drill_id, profile.id)
            if drill is None:
                return PlainTextResponse("Not Found", status_code=404)
            engine_path = find_engine(settings)
            evaluator = None if engine_path is None else Evaluator(settings, conn, engine_path=engine_path)
            try:
                result = drills.check_answer(conn, drill, move, settings, evaluator)
            except ValueError:
                return PlainTextResponse("Bad Request", status_code=400)
            finally:
                if evaluator is not None:
                    evaluator.close()
            # The local date, as the drills job and seed use for `due_on`.
            today = date.today()
            result.update(drills.record_answer(conn, drill_id, result["correct"], hints, settings, today))
            result["idea_url"] = f"/train/{drill_id}/idea"
            # The game's stored explanation of this mistake, shown in a closed fold (B-16); no Claude call.
            result["game_explanation"] = games.stored_explanation(conn, settings, int(drill["game_id"]),
                                                                  int(drill["ply"]))
            # The drill's own stored line from its best move, to step on the board (B-17); no key, no AI.
            line = games._line(drill["fen"], idea.drill_line(conn, drill))
            result["continuation"] = line if line is not None and len(line["san"]) >= 2 else None
        finally:
            conn.close()
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse(result)
        return train_response(request, settings, profile.id, answer=result, drill_id=drill_id)

    @app.post("/train/{drill_id}/idea")
    async def train_idea(request: Request, drill_id: int) -> Response:
        form = await request.form()
        # Reading the stored idea builds the game's facts: off the event loop, as the answer check is.
        return await run_in_threadpool(train_idea_sync, drill_id, form.get("poll") == "1")

    def train_idea_sync(drill_id: int, poll: bool = False) -> Response:
        """The idea of the drill's best move (B-12) as JSON `{"status", "text"}`, from storage only: the
        background AI pass writes it ahead (D-17), so this never calls Claude.

        `ok` with a stored text; `failed` for a stored failed check or refusal, or when its call failed under
        this prompt version and model (`idea.failed_drills`); with nothing stored, `no_key`, `budget` or
        `no_line`, else `pending`. A first ask queues an AI pass (a running or queued one is reused), so a drill
        a stopped pass left behind gets another. A `poll` (the page asking again while pending) queues nothing:
        with no pass queued or running it answers `failed`, since the pass ended without writing it (a network,
        rate-limit or key error), and the page stops asking."""
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("Not Found", status_code=404)
        conn = db.connect()
        try:
            drill = drills.get_drill(conn, drill_id, profile.id)
            if drill is None:
                return PlainTextResponse("Not Found", status_code=404)
            # A stored text costs nothing: it shows even without a key or with Stop reached, whatever model or
            # language wrote it (D-16).
            kept = idea.stored_idea(conn, settings, drill)
            if kept is not None:
                if kept["status"] == "ok" and kept["text"]:
                    return JSONResponse({"status": "ok", "text": kept["text"]})
                return JSONResponse({"status": "failed", "text": None})
            status = idea.idea_status(conn, settings, drill)
            # Its call failed: not "being prepared", and no new pass from a click.
            if status is None and drill_id in idea.failed_drills(conn, settings):
                status = "failed"
        finally:
            conn.close()
        if status is not None:
            return JSONResponse({"status": status, "text": None})
        if jobs.active("explain") is None:
            if poll:
                # The pass may have stored the idea and ended between the first look and this one.
                conn = db.connect()
                try:
                    kept = idea.stored_idea(conn, settings, drill)
                finally:
                    conn.close()
                if kept is not None and kept["status"] == "ok" and kept["text"]:
                    return JSONResponse({"status": "ok", "text": kept["text"]})
                return JSONResponse({"status": "failed", "text": None})
            jobs.queue_explain()
        return JSONResponse({"status": "pending", "text": None})

    def train_response(request: Request, settings: Settings, profile_id: int,
                       answer: dict[str, Any] | None = None, drill_id: int | None = None) -> HTMLResponse:
        """The /train page; after a form answer, with that drill's result."""
        conn = db.connect()
        try:
            view = train_view.view(conn, profile_id, request.query_params, settings,
                                   i18n.translator(settings.get("ui.language")), answer=answer, drill_id=drill_id)
        finally:
            conn.close()
        return page(request, "train.html", "train", view=view, board=board_look(settings),
                    idea_poll_seconds=settings.get("ui.poll_seconds"))

    @app.get("/endgames", response_class=HTMLResponse)
    def endgames_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "endgames")
        conn = db.connect()
        try:
            view = endgames_view.view(conn, profile.id, request.query_params, settings,
                                      i18n.translator(settings.get("ui.language")))
        finally:
            conn.close()
        return page(request, "endgames.html", "endgames", view=view)

    @app.get("/report", response_class=HTMLResponse)
    def report_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "report")
        conn = db.connect()
        try:
            view = report_view.view(conn, profile.id, request.query_params, settings,
                                    i18n.translator(settings.get("ui.language")))
        finally:
            conn.close()
        return page(request, "report.html", "report", view=view)

    @app.get("/train", response_class=HTMLResponse)
    def train_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return page(request, "empty.html", "train")
        return train_response(request, settings, profile.id)

    for key, href in NAV:
        if key not in ("settings", "dashboard", "jobs", "games", "openings", "mistakes", "endgames", "train",
                       "report"):
            app.add_api_route(href, placeholder(key), methods=["GET"], response_class=HTMLResponse)

    def profile_choices() -> list[tuple[str, str]]:
        return [(profile_key(p), f"{p.username} · {p.source}") for p in _known_profiles()]

    def accounts_view(t: settings_view.Translate, message: str | None = None, error: str | None = None,
                      submitted: dict[str, str] | None = None) -> dict[str, Any]:
        """The Accounts section of the settings page."""
        conn = db.connect()
        try:
            counts = accounts.game_counts(conn)
            known = profiles.list_profiles(conn)
        finally:
            conn.close()
        current = Settings.load().get("profiles.current")
        return {
            "kind": "accounts",
            "id": "group-accounts",
            "title": t("settings.group.accounts"),
            "accounts": [{"id": p.id, "key": profile_key(p), "username": p.username, "source": p.source,
                          "source_label": t(f"source.{p.source}"),
                          "games": counts.get(p.id, 0), "current": profile_key(p) == current}
                         for p in known],
            "sources": [(source, t(f"source.{source}")) for source in profiles.SOURCES],
            "submitted": submitted or {"source": profiles.SOURCES[0], "nick": ""},
            "message": message,
            "error": error,
        }

    def current_account(settings: Settings, t: settings_view.Translate) -> dict[str, str] | None:
        """The account the Exports block downloads for: its `source:nick` key, nick and source name."""
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return None
        return {"key": profile_key(profile), "username": profile.username,
                "source_label": t(f"source.{profile.source}")}

    def data_view(settings: Settings, t: settings_view.Translate) -> dict[str, Any]:
        """The Data group of the settings page: backup, reset and the exports of the current account."""
        return settings_view.data_view(current_account(settings, t), t)

    def settings_sections(settings: Settings, t: settings_view.Translate,
                          accounts_section: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every section of the settings page in heading order (`settings_view.HEADINGS`); Accounts and
        Data are page sections of their own headings."""
        choices = profile_choices()
        sections = [settings_view.group_view(settings, group, t, profile_keys=choices)
                    for group in settings_view.groups(settings)]
        sections += [accounts_section or accounts_view(t), data_view(settings, t)]
        order = [f"group-{name}" for _, names in settings_view.HEADINGS for name in names]
        sections.sort(key=lambda s: order.index(s["id"]) if s["id"] in order else len(order))
        return sections

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        return page(request, "settings.html", "settings", sections=settings_sections(settings, t))

    def group_response(request: Request, settings: Settings, section: dict[str, Any],
                       refresh: bool = False, bar_changed: bool = False) -> Response:
        """The saved or refused group: the section alone for htmx, else the whole page.

        `bar_changed`: the save changed the AI budget bar, so the htmx answer also carries the bar
        out of band and it appears or goes at once."""
        if request.headers.get("hx-request") == "true":
            extra: dict[str, Any] = {}
            if bar_changed:
                extra = {"bar_oob": True, "budget_bar": settings_view.budget_bar(settings)}
            response = templates.TemplateResponse(
                request, "settings_group.html",
                {**_look(settings), "section": section, "csrf_token": csrf_token(request), **extra})
            if refresh:
                response.headers["HX-Refresh"] = "true"
            return response
        if section["failed"]:
            t = i18n.translator(settings.get("ui.language"))
            sections = [section if s.get("name") == section["name"] else s
                        for s in settings_sections(Settings.load(), t)]
            return page(request, "settings.html", "settings", sections=sections, refused=section["id"])
        return RedirectResponse(f"/settings#{section['id']}", status_code=303)

    def reset_page(request: Request, error: str | None = None, status_code: int = 200,
                   left: list[str] | None = None, autostart_left: bool = False) -> HTMLResponse:
        """The confirmation page of the reset; `error` is `confirm` (box not ticked), `jobs` (a job queued
        or running), `busy` (the reset waited too long for a backup or another reset), `backup_busy` (the same
        for a backup download) or `left` (the data is deleted, but the files in `left` could not be, or the
        start-at-login entry could not be removed when `autostart_left`)."""
        response = page(request, "settings_reset.html", "settings",
                        reset={"error": error, "left": left or [], "autostart_left": autostart_left})
        response.status_code = status_code
        return response

    # Registered before POST /settings/{group}, which would answer 404 for the unknown group "reset".
    @app.get("/settings/reset", response_class=HTMLResponse)
    def settings_reset(request: Request) -> HTMLResponse:
        return reset_page(request)

    @app.post("/settings/reset")
    async def settings_reset_confirm(request: Request) -> Response:
        form = await request.form()
        if not form.get("confirm"):
            return reset_page(request, "confirm", 400)
        try:
            # Deleting every row may wait on a job's write lock: off the event loop.
            left = await run_in_threadpool(backup.reset_all)
        except backup.ResetRefused as refused:
            # `busy`: a backup or another reset held the data lock past `app.data_lock_seconds`.
            return reset_page(request, "busy" if refused.reason == "busy" else "jobs", 409)
        if left:
            return reset_page(request, "left", left=left.files, autostart_left=left.autostart)
        return RedirectResponse("/", status_code=303)

    def restore_page(request: Request, error: str | None = None, status_code: int = 200,
                     left: list[str] | None = None, limit_mb: int | None = None,
                     detail: str | None = None, choice: dict | None = None) -> HTMLResponse:
        """The restore page (plan 077); `error` is `file` (no file chosen), `confirm` (box not ticked), `too_large`
        (over `limit_mb`), a `RestoreRefused` reason (`not_backup`, `newer`, `damaged`, `settings`, `jobs`, `busy`),
        `failed` (the restore failed on a file or database error, `detail`), `left` (the rows are restored, the
        files in `left` could not be written), `backup_busy` (a backup download waited too long for the lock) or
        `expired` (the uploaded copy is no longer waiting for a choice). `choice` (`local`, `backup`, `upload`):
        the two update sources to choose between and the name of the copy waiting for the choice (plan 081)."""
        response = page(request, "settings_restore.html", "settings",
                        restore={"error": error, "left": left or [], "limit_mb": limit_mb, "detail": detail,
                                 "choice": choice})
        response.status_code = status_code
        return response

    def copy_upload(upload: Any, target: Path) -> None:
        """Copy the spooled upload to `target` in chunks."""
        upload.file.seek(0)
        with open(target, "wb") as out:
            shutil.copyfileobj(upload.file, out, UPLOAD_CHUNK)

    # Registered before POST /settings/{group}, which would answer 404 for the unknown group "restore".
    @app.get("/settings/restore", response_class=HTMLResponse)
    def settings_restore(request: Request) -> HTMLResponse:
        return restore_page(request)

    @app.post("/settings/restore")
    async def settings_restore_confirm(request: Request) -> Response:
        form = await request.form()
        upload = form.get(RESTORE_FIELD)
        no_file = upload is None or isinstance(upload, str) or not upload.filename or upload.size == 0
        waiting = form.get(RESTORE_WAITING_FIELD)
        if no_file and isinstance(waiting, str) and waiting:
            # The second step (plan 081): the copy kept by the first step, restored with the chosen update source.
            # Its confirmation and size were checked in the first step.
            target = backup.take_upload(waiting)
            if target is None:
                return restore_page(request, "expired", 400)
            take_update_repo = form.get("update_source") == "backup"
            try:
                left = await run_in_threadpool(backup.restore, target, take_update_repo=take_update_repo)
            except backup.RestoreRefused as refused:
                if refused.reason in ("jobs", "busy"):
                    return restore_page(request, refused.reason, 409)
                return restore_page(request, refused.reason, 400,
                                    limit_mb=int(Settings.load().get("app.restore_max_mb")))
            except (OSError, sqlite3.Error) as error:
                logger.exception("the backup could not be restored")
                return restore_page(request, "failed", 400, detail=str(error))
            finally:
                backup.release(target)
            if left:
                return restore_page(request, "left", left=left.files)
            return RedirectResponse("/", status_code=303)
        if no_file:
            return restore_page(request, "file", 400)
        if not form.get("confirm"):
            return restore_page(request, "confirm", 400)
        limit_mb = int(Settings.load().get("app.restore_max_mb"))
        if upload.size is not None and upload.size > limit_mb * 1024 * 1024:
            return restore_page(request, "too_large", 400, limit_mb=limit_mb)
        target = backup.claim_upload()
        kept = False
        try:
            # Copying the upload and replacing the rows may take a while, or wait on a job's write lock: off the
            # event loop.
            await run_in_threadpool(copy_upload, upload, target)
            sources = await run_in_threadpool(backup.update_sources, target)
            if sources is not None:
                # The update sources differ: the copy waits for the player's choice (plan 081).
                backup.keep_upload(target)
                kept = True
                local, theirs = sources
                return restore_page(request, choice={"local": local, "backup": theirs, "upload": target.name})
            left = await run_in_threadpool(backup.restore, target)
        except backup.RestoreRefused as refused:
            if refused.reason in ("jobs", "busy"):
                return restore_page(request, refused.reason, 409)
            return restore_page(request, refused.reason, 400, limit_mb=limit_mb)
        except (OSError, sqlite3.Error) as error:
            logger.exception("the backup could not be restored")
            return restore_page(request, "failed", 400, detail=str(error))
        finally:
            if not kept:
                backup.release(target)
        if left:
            return restore_page(request, "left", left=left.files)
        return RedirectResponse("/", status_code=303)

    # The update controls of Settings › App (plan 073); registered before POST /settings/{group} too.
    def app_section(request: Request, error: str | None = None, poll: bool = False) -> Response:
        """The App section after an update action; `error` is the catalogue key of a refusal; `poll`:
        the answer of the status poll, whose action forms come out of band."""
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        section = settings_view.group_view(settings, "app", t, profile_keys=profile_choices(),
                                           update_error=t(error) if error else None)
        section["update"]["poll"] = poll
        if error and request.headers.get("hx-request") != "true":
            # A plain form POST would be redirected and lose the error: the whole page shows it.
            sections = [section if s.get("name") == "app" else s for s in settings_sections(settings, t)]
            response = page(request, "settings.html", "settings", sections=sections, refused=section["id"])
            response.status_code = 400
            return response
        return group_response(request, settings, section)

    @app.get("/settings/app/status")
    def settings_app_status(request: Request) -> Response:
        # The App section polled while an `update_app` job runs (htmx), else the page at the App group.
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/settings#group-app", status_code=303)
        # The poll swaps the Version row alone (hx-select), so unsaved edits of the App fields survive;
        # the row's action forms come out of band, so a button the row gains when the job ends works.
        return app_section(request, poll=True)

    @app.post("/settings/app/check")
    async def settings_app_check(request: Request) -> Response:
        settings = Settings.load()
        # A network request: off the event loop.
        await run_in_threadpool(updates.check, settings, None, True)
        return app_section(request)

    @app.post("/settings/app/update")
    def settings_app_update(request: Request) -> Response:
        if not resources.frozen():
            return app_section(request, "settings.update.error.not_frozen")
        stored = updates.state()
        if not updates.result(stored)["available"]:
            return app_section(request, "settings.update.error.no_update")
        if not updates.downloadable(stored):
            return app_section(request, "settings.update.error.no_asset")
        if jobs.active("update_app") is None:
            jobs.queue("update_app", {"version": stored.get("latest")})
        return app_section(request)

    @app.post("/settings/app/install")
    def settings_app_install(request: Request) -> Response:
        # Not while a download runs: it may replace the file between the check and the start.
        busy = jobs.active("update_app") is not None
        installer = updates.verified_installer() if resources.frozen() and not busy else None
        if installer is None:
            return app_section(request, "settings.update.error.no_installer")
        try:
            updates.launch(installer)
        except OSError:
            logger.exception("The installer %s could not be started", installer)
            return app_section(request, "settings.update.error.launch")
        hook = app.state.shutdown
        if hook is not None:
            hook()
        response = templates.TemplateResponse(request, "quit.html", {**_look(Settings.load()), "updating": True})
        if request.headers.get("hx-request") == "true":
            # The app has stopped: the quit page replaces the whole page, not only the App section.
            response.headers["HX-Retarget"] = "body"
            response.headers["HX-Reswap"] = "innerHTML"
        return response

    @app.post("/settings/{group}")
    async def save_settings_group(request: Request, group: str) -> Response:
        settings = Settings.load()
        if group not in settings_view.groups(settings):
            return PlainTextResponse("Not Found", status_code=404)
        before = (settings.get("ui.theme"), settings.get("ui.language"))
        lenses_before = jobs.lenses_values(settings)
        explain_before = jobs.explain_values(settings)
        training_before = jobs.training_values(settings)
        autostart_before = settings.get(AUTOSTART_KEY)
        bar_before = settings_view.budget_bar(settings)
        t = i18n.translator(settings.get("ui.language"))
        form = await request.form()
        choices = profile_choices()
        submitted, errors = settings_view.save_group(settings, group, form, t, {key for key, _ in choices})
        if not errors and settings.get(AUTOSTART_KEY) != autostart_before:
            # The login entry is written before the setting is saved: a failed write saves nothing.
            try:
                autostart.apply(bool(settings.get(AUTOSTART_KEY)))
            except OSError as error:
                errors = {AUTOSTART_KEY: t("settings.app.autostart_failed", error=str(error))}
        if errors:
            section = settings_view.group_view(Settings.load(), group, t, submitted=submitted, errors=errors,
                                 profile_keys=choices)
            return group_response(request, settings, section)
        settings.save()
        # Changed thresholds or lenses settings recompute the mistake categories (no engine).
        jobs.queue_lenses_if_changed(lenses_before, settings)
        # A new key, a raised budget or a changed budget action starts an AI pass for what is still unwritten.
        jobs.queue_explain_if_changed(explain_before, settings)
        # A changed training setting checks the candidate moves again, when an engine is found.
        jobs.queue_drills_if_changed(training_before, settings)
        t = i18n.translator(settings.get("ui.language"))
        section = settings_view.group_view(settings, group, t, profile_keys=choices, saved=True)
        changed_look = before != (settings.get("ui.theme"), settings.get("ui.language"))
        bar_changed = settings_view.budget_bar(settings) != bar_before
        return group_response(request, settings, section, refresh=changed_look, bar_changed=bar_changed)

    def repertoire_response(request: Request, color: str, kind: str, text: str) -> Response:
        """The Repertoire section after an upload or a removal; an error keeps the old file.

        htmx gets the section (200 even for an error: htmx 2 does not swap 4xx answers);
        a plain form POST is redirected back, or gets the whole page with status 400.
        """
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        section = settings_view.group_view(settings, "repertoire", t, profile_keys=profile_choices(),
                             repertoire_notes={color: (kind, text)})
        if request.headers.get("hx-request") == "true":
            return templates.TemplateResponse(
                request, "settings_group.html",
                {**_look(settings), "section": section, "csrf_token": csrf_token(request)})
        if kind == "error":
            sections = [section if s.get("name") == "repertoire" else s for s in settings_sections(settings, t)]
            response = page(request, "settings.html", "settings", sections=sections, refused=section["id"])
            response.status_code = 400
            return response
        return RedirectResponse(f"/settings#{section['id']}", status_code=303)

    @app.post("/settings/repertoire/{color}")
    async def upload_repertoire(request: Request, color: str) -> Response:
        if color not in repertoire.COLORS:
            return PlainTextResponse("Not Found", status_code=404)
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        form = await request.form()
        upload = form.get(REPERTOIRE_FIELD)
        data = b"" if upload is None or isinstance(upload, str) else await upload.read()
        if not data:
            return repertoire_response(request, color, "error", t("settings.repertoire.error.no_file"))
        try:
            await run_in_threadpool(repertoire.save, color, data, settings)
        except repertoire.RepertoireTooLarge as error:
            return repertoire_response(request, color, "error",
                                       t("settings.repertoire.error.too_large", limit=error.limit_kb))
        except repertoire.RepertoireError as error:
            return repertoire_response(request, color, "error", t("settings.repertoire.error.bad_file", error=error))
        except OSError as error:
            logger.exception("the %s repertoire file could not be written", color)
            return repertoire_response(request, color, "error",
                                       t("settings.repertoire.error.write", error=error.strerror or error))
        jobs.queue_new("lenses", {})
        return repertoire_response(request, color, "saved", t("settings.repertoire.uploaded"))

    @app.post("/settings/repertoire/{color}/clear")
    def clear_repertoire(request: Request, color: str) -> Response:
        if color not in repertoire.COLORS:
            return PlainTextResponse("Not Found", status_code=404)
        t = i18n.translator(Settings.load().get("ui.language"))
        try:
            removed = repertoire.clear(color)
        except OSError as error:
            logger.exception("the %s repertoire file could not be removed", color)
            return repertoire_response(request, color, "error",
                                       t("settings.repertoire.error.write", error=error.strerror or error))
        if removed:
            jobs.queue_new("lenses", {})
        return repertoire_response(request, color, "saved", t("settings.repertoire.removed"))

    @app.post("/settings/clear/{key}")
    def clear_secret(request: Request, key: str) -> Response:
        settings = Settings.load()
        try:
            field = settings.field(key)
        except SettingsError:
            return PlainTextResponse("Not Found", status_code=404)
        if field.type != "secret":
            return PlainTextResponse("Not Found", status_code=404)
        settings.set(key, "")
        settings.save()
        t = i18n.translator(settings.get("ui.language"))
        section = settings_view.group_view(settings, field.group, t, profile_keys=profile_choices(), saved=True)
        return group_response(request, settings, section)

    class TemporaryFileResponse(FileResponse):
        """A file response that deletes its file once sending ends, also when the browser goes away or the
        server stops mid-send (a background task is skipped then), and when the response is dropped unsent."""

        def __init__(self, path: Path, **kwargs: Any) -> None:
            super().__init__(path, **kwargs)
            # Release runs once: at the end of sending, or when a response never sent is collected. The
            # collection may run on any thread, even one holding a backup lock: safe, `release` takes no lock.
            self._release = weakref.finalize(self, backup.release, Path(path))

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                self._release()

    @app.post("/data/backup")
    async def download_backup(request: Request) -> Response:
        target = backup.start_download()
        try:
            # Copying the database and zipping it may take a while: off the event loop. A request cancelled
            # meanwhile releases the file, so the next download or a reset deletes it.
            await run_in_threadpool(backup.write_backup, target)
        except TimeoutError:
            # A reset, a restore or another backup held the data lock past `app.data_lock_seconds`: the page the
            # backup button was on (the restore page sends `back=restore`, else the reset page) shows why.
            backup.release(target)
            form = await request.form()
            if form.get("back") == "restore":
                return restore_page(request, "backup_busy", 409)
            return reset_page(request, "backup_busy", 409)
        except BaseException:
            backup.release(target)
            raise
        name = f"chess-coach-backup-{date.today().isoformat()}.zip"
        return TemporaryFileResponse(target, media_type="application/zip", filename=name)

    def export_sync(kind: str) -> Response:
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("No account", status_code=409)
        found = exports.KINDS[kind]
        conn = db.connect()
        try:
            text = found.render(conn, profile.id, settings)
        finally:
            conn.close()
        name = exports.file_name(kind, profile, date.today())
        return Response(text.encode("utf-8"), media_type=f"{found.media_type}; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.post("/data/export/{kind}")
    async def download_export(request: Request, kind: str) -> Response:
        if kind not in exports.KINDS:
            return PlainTextResponse("Not Found", status_code=404)
        # The Anki deck builds every game's facts: off the event loop.
        return await run_in_threadpool(export_sync, kind)

    def accounts_response(request: Request, section: dict[str, Any]) -> Response:
        """The Accounts section after a change: the section alone for htmx, else the whole page."""
        settings = Settings.load()
        if request.headers.get("hx-request") == "true":
            # The top-bar switcher lists the accounts too, so the page reloads after a change.
            response = templates.TemplateResponse(
                request, "settings_accounts.html",
                {**_look(settings), "section": section, "csrf_token": csrf_token(request)})
            if section["message"]:
                response.headers["HX-Refresh"] = "true"
            return response
        if section["error"]:
            t = i18n.translator(settings.get("ui.language"))
            return page(request, "settings.html", "settings", sections=settings_sections(settings, t, section),
                        refused=section["id"])
        return RedirectResponse(f"/settings#{section['id']}", status_code=303)

    def save_choice(changes: dict[str, Any], only_if_empty: tuple[str, ...] = ()) -> None:
        """Write a few keys over the settings as they are now on disk, not as they were read.

        The account checks are slow; a form saved meanwhile must not be reverted.
        A key in `only_if_empty` is written only when it has no value yet.
        """
        fresh = Settings.load()
        for key, value in changes.items():
            if key not in only_if_empty or not fresh.get(key):
                fresh.set(key, value)
        fresh.save()

    def add_account_sync(request: Request, form: dict[str, str]) -> Response:
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        source = form.get("source", "").strip().lower()
        nick = form.get("nick", "").strip()
        conn = db.connect()
        try:
            name = accounts.check(settings, source, nick, conn)
            profile, _ = accounts.add(source, name, conn)
        except accounts.AccountError as error:
            message = t(error.key, source=t(f"source.{source}") if source in profiles.SOURCES else source,
                        nick=nick)
            return accounts_response(request, accounts_view(t, error=message,
                                                            submitted={"source": source, "nick": nick}))
        finally:
            conn.close()
        try:
            save_choice({"profiles.current": profile_key(profile)}, only_if_empty=("profiles.current",))
        except SettingsError:
            pass  # The switcher falls back to the first account.
        return accounts_response(request, accounts_view(t, message=t("accounts.added")))

    @app.post("/accounts/add")
    async def add_account(request: Request) -> Response:
        form = await request.form()
        # The account check waits on the network: off the event loop.
        return await run_in_threadpool(add_account_sync, request, {k: str(v) for k, v in form.items()})

    def remove_account_sync(request: Request, profile_id: int, delete_games: bool) -> Response:
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        conn = db.connect()
        try:
            gone = profiles.get_profile(profile_id, conn)
            if gone is None:
                return accounts_response(request, accounts_view(t, error=t("accounts.error.missing")))
            games = accounts.game_counts(conn).get(profile_id, 0)
            if games and not delete_games:
                return accounts_response(request, accounts_view(t, error=t("accounts.error.has_games", count=games)))
            # A running job would keep writing under this id, which a new account can reuse.
            # The check, the cancel and the removal are one write transaction, so the worker
            # cannot claim a job of the account between them; a refused removal cancels nothing.
            try:
                removed = jobs.withdraw_for_profile(
                    profile_id, conn,
                    then=lambda: profiles.remove_profile(profile_id, delete_games=delete_games, conn=conn))
            except profiles.ProfileError:
                # Removed by a second click meanwhile, or a game arrived since the count.
                games = accounts.game_counts(conn).get(profile_id, 0)
                key = "accounts.error.missing" if profiles.get_profile(profile_id, conn) is None else "accounts.error.has_games"
                return accounts_response(request, accounts_view(t, error=t(key, count=games)))
            if not removed:
                return accounts_response(request, accounts_view(t, error=t("accounts.error.busy")))
        finally:
            conn.close()
        try:
            fresh = Settings.load()
            if fresh.get("profiles.current") == profile_key(gone):
                fresh.set("profiles.current", "")
                fresh.save()
        except SettingsError:
            pass  # A current value naming a removed account is ignored by every page.
        return accounts_response(request, accounts_view(t, message=t("accounts.removed")))

    @app.post("/accounts/{profile_id}/remove")
    async def remove_account(request: Request, profile_id: int) -> Response:
        form = await request.form()
        return await run_in_threadpool(remove_account_sync, request, profile_id, bool(form.get("delete_games")))

    def welcome_page(request: Request, values: dict[str, str] | None = None,
                     errors: dict[str, str] | None = None) -> HTMLResponse:
        settings = Settings.load()
        values = values or {"chesscom": "", "lichess": "", "import.contact": settings.get("import.contact")}
        return page(request, "welcome.html", None, bare=True, values=values, errors=errors or {})

    @app.get("/welcome", response_class=HTMLResponse)
    def welcome(request: Request) -> HTMLResponse:
        return welcome_page(request)

    def welcome_start_sync(request: Request, form: dict[str, str]) -> Response:
        settings = Settings.load()
        t = i18n.translator(settings.get("ui.language"))
        values = {name: form.get(name, "").strip() for name in ("chesscom", "lichess", "import.contact")}
        nicks = [(source, values[source]) for source in profiles.SOURCES if values[source]]
        errors: dict[str, str] = {}
        if not nicks:
            errors["chesscom"] = t("welcome.error.none")
        if values["import.contact"]:
            # In memory only until every nick is accepted: the check sends it to chess.com.
            settings.set("import.contact", values["import.contact"])
        conn = db.connect()
        try:
            names = {}
            # One source after another, never in parallel (CLAUDE.md Limits).
            for source, nick in nicks:
                try:
                    names[source] = accounts.check(settings, source, nick, conn)
                except accounts.AccountError as error:
                    field = "import.contact" if error.key == "accounts.error.contact" else source
                    errors[field] = t(error.key, source=t(f"source.{source}"), nick=nick)
            if errors:
                return welcome_page(request, values, errors)
            try:
                # The contact first: the sync jobs queued below send it.
                save_choice({"import.contact": settings.get("import.contact")})
            except SettingsError:
                return welcome_page(request, values, {"chesscom": t("accounts.error.not_saved")})
            job_ids = [] if (engine := accounts.queue_engine(settings)) is None else [engine]
            added = []
            for source, name in names.items():
                try:
                    profile, ids = accounts.add(source, name, conn)
                except accounts.AccountError as error:
                    errors[source] = t(error.key, source=t(f"source.{source}"), nick=values[source])
                    continue
                added.append(profile)
                job_ids += ids
            if errors and not added:
                return welcome_page(request, values, errors)
        finally:
            conn.close()
        changes: dict[str, Any] = {"app.first_run_done": True}
        if added:
            changes["profiles.current"] = profile_key(added[0])
        try:
            save_choice(changes, only_if_empty=("profiles.current",))
        except SettingsError:
            return welcome_page(request, values, {"chesscom": t("accounts.error.not_saved")})
        request.session["welcome_jobs"] = job_ids
        # An account that was not added beside one that was: the progress page says so.
        request.session["welcome_errors"] = list(errors.values())
        return RedirectResponse("/welcome/progress", status_code=303)

    @app.post("/welcome")
    async def welcome_start(request: Request) -> Response:
        form = await request.form()
        # The account checks wait on the network: off the event loop.
        return await run_in_threadpool(welcome_start_sync, request, {k: str(v) for k, v in form.items()})

    @app.post("/welcome/skip")
    def welcome_skip(request: Request) -> Response:
        settings = Settings.load()
        settings.set("app.first_run_done", True)
        try:
            settings.save()
        except SettingsError:
            t = i18n.translator(settings.get("ui.language"))
            return welcome_page(request, errors={"chesscom": t("accounts.error.not_saved")})
        engine = accounts.queue_engine(settings)
        request.session["welcome_jobs"] = [] if engine is None else [engine]
        request.session["welcome_errors"] = []
        return RedirectResponse("/", status_code=303)

    def progress_steps(job_ids: list[int]) -> list[dict[str, Any]]:
        by_id = {p.id: p for p in _known_profiles()}
        t = i18n.translator(Settings.load().get("ui.language"))
        steps = []
        for job in jobs.get_many(job_ids):
            profile = by_id.get(job["params"].get("profile_id"))
            account = f"{profile.username} · {profile.source}" if profile else ""
            total, done = job["total"] or 0, job["done"] or 0
            finished = job["state"] == "done"
            steps.append({
                "kind": job["kind"], "account": account, "state": job["state"],
                "done": done, "total": total,
                "percent": 100 if finished else (round(100 * done / total) if total else 0),
                # What the player can do about a failed step: the Jobs page's advice.
                "advice": jobs_view.next_step(job, t) if job["state"] == "failed" else "",
            })
        return steps

    @app.get("/welcome/progress", response_class=HTMLResponse)
    def welcome_progress(request: Request) -> HTMLResponse:
        settings = Settings.load()
        steps = progress_steps(list(request.session.get("welcome_jobs", [])))
        working = any(s["state"] in ("queued", "running") for s in steps)
        # The heading: still working, all done, done with failed or cancelled steps, or nothing to do.
        if working:
            outcome = "title"
        elif not steps:
            outcome = "empty"
        elif all(s["state"] == "done" for s in steps):
            outcome = "ready"
        else:
            outcome = "problems"
        context = {"steps": steps, "poll_seconds": settings.get("ui.poll_seconds"), "working": working,
                   "outcome": outcome, "errors": list(request.session.get("welcome_errors", []))}
        if request.headers.get("hx-request") == "true":
            return templates.TemplateResponse(
                request, "welcome_progress.html", {**_look(settings), **context})
        return page(request, "welcome.html", None, bare=True, progress=context)

    @app.post("/profile")
    async def switch_profile(request: Request) -> Response:
        form = await request.form()
        wanted = str(form.get("profiles.current", ""))
        keys = {profile_key(p) for p in _known_profiles()}
        if wanted not in keys:
            return PlainTextResponse("Unknown profile", status_code=400)
        settings = Settings.load()
        try:
            settings.set("profiles.current", wanted)
            settings.save()
        except SettingsError as error:
            return PlainTextResponse(str(error), status_code=400)
        return RedirectResponse(_safe_next(str(form.get("next", "")) or None), status_code=303)

    def jobs_context(settings: Settings) -> dict[str, Any]:
        t = i18n.translator(settings.get("ui.language"))
        known = _known_profiles()
        return {
            **jobs_view.view(settings, t),
            "profile": _current_profile(settings, known),
            "engine_found": accounts.engine_found(settings),
        }

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request) -> HTMLResponse:
        return page(request, "jobs.html", "jobs", jobs=jobs_context(Settings.load()))

    @app.get("/jobs/fragment", response_class=HTMLResponse)
    def jobs_fragment(request: Request) -> HTMLResponse:
        settings = Settings.load()
        return templates.TemplateResponse(request, "jobs_live.html", {
            **_look(settings), "jobs": jobs_context(settings), "csrf_token": csrf_token(request)})

    @app.get("/jobs/line", response_class=HTMLResponse)
    def jobs_line(request: Request) -> Response:
        settings = Settings.load()
        line = jobs_view.view(settings, i18n.translator(settings.get("ui.language")))
        context = {**_look(settings), "jobline": line}
        seen = request.query_params.get("seen")
        if seen is None:
            return templates.TemplateResponse(request, "jobline.html", context)
        # The line's own poll: nothing changed is no answer; the same running job changes only its text and bar,
        # so the spinner keeps turning; anything else redraws the whole line.
        if seen == line["signature"]:
            return Response(status_code=204)
        seen_fields = seen.split(".")
        if line["active"] is not None and ".".join(seen_fields[:4]) == line["shape"]:
            progress = f"{line['active']['done']}.{line['active']['total']}"
            response = templates.TemplateResponse(request, "_jobline_parts.html", {
                **context, "progress_changed": ".".join(seen_fields[4:6]) != progress})
            response.headers["HX-Reswap"] = "none"
            return response
        response = templates.TemplateResponse(request, "jobline.html", context)
        response.headers["HX-Retarget"] = "#jobline"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    @app.post("/jobs/update")
    def jobs_update(request: Request) -> Response:
        # The same Update as on the Games page: one button, no separate sync and analysis.
        settings = Settings.load()
        profile = _current_profile(settings, _known_profiles())
        if profile is None:
            return PlainTextResponse("No account", status_code=400)
        queue_update(settings, profile)
        return RedirectResponse("/jobs", status_code=303)

    @app.post("/jobs/lenses")
    def recompute_lenses(request: Request) -> Response:
        # Every analysed game of every account, without the engine; a queued one is reused.
        jobs.queue_new("lenses", {})
        return RedirectResponse("/jobs", status_code=303)

    @app.post("/jobs/engine")
    def setup_engine(request: Request) -> Response:
        # Also when an engine is found: the button then reinstalls it.
        jobs.queue("setup_engine", {})
        return RedirectResponse("/jobs", status_code=303)

    @app.post("/jobs/{job_id}/cancel")
    def cancel_job(request: Request, job_id: int) -> Response:
        jobs.cancel(job_id)
        return RedirectResponse("/jobs", status_code=303)

    @app.get("/instance")
    def instance_token(request: Request) -> Response:
        # A launcher asks this to tell a live server from a stale instance.json.
        token = app.state.instance_token
        if token is None:
            return PlainTextResponse("Not Found", status_code=404)
        return JSONResponse({"token": token})

    @app.post("/quit")
    def quit_app(request: Request) -> HTMLResponse:
        hook = app.state.shutdown
        if hook is not None:
            hook()
        return templates.TemplateResponse(request, "quit.html", _look(Settings.load()))

    return app
