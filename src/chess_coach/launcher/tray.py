"""The tray icon (pystray): Open, the default item, and Quit.

The menu texts are read from the catalogues, and the menu and the title are
rebuilt after a POST that changed `ui.language`, so a language change in
Settings needs no restart.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

from chess_coach import i18n, resources

ICON_NAME = "chess-coach"


def icon_file() -> Path:
    """The tray picture."""
    return resources.package_dir() / "web" / "static" / "img" / "logo-64.png"


def _language() -> str:
    from chess_coach.settings import Settings

    return str(Settings.load().get("ui.language"))


def text(key: str) -> Callable[..., str]:
    """A menu text that follows `ui.language` when the menu is shown."""

    def read(*_item) -> str:
        return i18n.t(key, _language())

    return read


def _on_main_thread(call: Callable[[], None]) -> None:
    """Run `call` where the tray's toolkit wants it: AppKit only on its main thread."""
    if sys.platform == "darwin":
        from Foundation import NSOperationQueue  # PyObjC, a pystray dependency on macOS

        NSOperationQueue.mainQueue().addOperationWithBlock_(call)
    else:
        call()


def _icon_class(pystray):
    """pystray's icon; on Windows one that rebuilds a stale menu on its own thread.

    The win32 backend shows the native menu on the tray's message-loop thread, so a
    rebuild from the server thread could destroy a menu being shown. This class
    rebuilds it there instead, right before the menu opens, never while it is open.
    """
    base = pystray.Icon
    if sys.platform != "win32" or not hasattr(base, "_on_notify"):
        return base
    from pystray._util import win32

    class _Icon(base):
        menu_stale = False
        _showing = False

        def _on_notify(self, wparam, lparam):
            if lparam == win32.WM_RBUTTONUP:
                if self._showing:
                    return
                if self.menu_stale:
                    self.menu_stale = False
                    self.update_menu()
                self._showing = True
                try:
                    return super()._on_notify(wparam, lparam)
                finally:
                    self._showing = False
            return super()._on_notify(wparam, lparam)

    return _Icon


def _refresher(icon) -> Callable[[], None]:
    """A call that rebuilds the menu and the title when `ui.language` changed since the last one.

    Windows and macOS build the native menu once, so a callable text alone is not
    read again until `update_menu`. On Windows the menu is only marked stale here and
    rebuilt on the tray's thread when it next opens.
    """
    shown = [_language()]

    def refresh() -> None:
        language = _language()
        if language == shown[0]:
            return
        shown[0] = language

        def apply() -> None:
            icon.title = i18n.t("tray.title", language)
            if hasattr(icon, "menu_stale"):
                icon.menu_stale = True
            else:
                icon.update_menu()

        _on_main_thread(apply)

    return refresh


def run(running, on_open: Callable[[], None], on_quit: Callable[[], None]) -> None:
    """Show the tray icon until it stops; return at once when the app is already stopping."""
    if running.stopping:
        return
    import pystray
    from PIL import Image

    menu = pystray.Menu(
        pystray.MenuItem(text("tray.open"), lambda icon, item: on_open(), default=True),
        pystray.MenuItem(text("tray.quit"), lambda icon, item: on_quit()),
    )
    with Image.open(icon_file()) as image:
        image.load()
        icon = _icon_class(pystray)(ICON_NAME, image.copy(), i18n.t("tray.title", _language()), menu)
    running.on_stop.append(icon.stop)
    running.after_post.append(_refresher(icon))
    if running.stopping:
        return

    def setup(icon) -> None:
        icon.visible = True
        # A Quit that came while the icon was starting: stop it at once.
        if running.stopping:
            icon.stop()

    icon.run(setup=setup)
