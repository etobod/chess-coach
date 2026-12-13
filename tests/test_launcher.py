"""Plan 050 M3: the desktop launcher `coach-app` and its tray icon (AC-03 to AC-09, AC-17).

The tray is replaced: either `chess_coach.launcher.tray.run` as a whole, or the `pystray`
module under the real `tray.run`. The server is real, on 127.0.0.1 and a free port.
"""

import contextlib
import runpy
import socket
import sys
import threading
import time
import tomllib
import types
import webbrowser
from pathlib import Path

import httpx
import pytest

import chess_coach.launcher as launcher
from chess_coach import i18n, instance
from chess_coach.launcher import tray
from chess_coach.settings import Settings
from chess_coach.web import server

ROOT = Path(__file__).resolve().parents[1]
WAIT = 20


def _free_port():
    """A free port with free neighbours above it, so `pick_port` keeps it."""
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port >= 65530:
            continue
        try:
            for candidate in (port, port + 1):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
                    check.bind(("127.0.0.1", candidate))
        except OSError:
            continue
        return port
    raise RuntimeError("no free port")


def _listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _thread_alive(name):
    return any(thread.name == name and thread.is_alive() for thread in threading.enumerate())


@pytest.fixture
def browser(monkeypatch):
    """`webbrowser.open` calls: (url, whether the url's port accepted a connection at that moment)."""
    calls = []

    def fake_open(url, *args, **kwargs):
        port = int(url.rstrip("/").rsplit(":", 1)[1])
        calls.append((url, _listening(port)))
        return True

    monkeypatch.setattr(webbrowser, "open", fake_open)
    return calls


@pytest.fixture
def prepared(monkeypatch):
    """Every `server.prepare` call's result."""
    made = []
    real = server.prepare

    def counting(*args, **kwargs):
        running = real(*args, **kwargs)
        made.append(running)
        return running

    monkeypatch.setattr(server, "prepare", counting)
    return made


def _quit_tray(monkeypatch, data_dir, seen):
    """A tray that records the state it starts in, then quits at once."""

    def run(running, on_open, on_quit):
        seen.append({
            "started": running.started.is_set(),
            "record": instance.read(data_dir),
            "port": running.port,
            "token": running.token,
            "address": running.address,
            "jobs": _thread_alive("coach-jobs"),
        })
        on_quit()

    monkeypatch.setattr(tray, "run", run)


def _start_server(port):
    running = server.prepare(port, open_browser=False)
    thread = threading.Thread(target=server.serve, args=(running,), daemon=True)
    thread.start()
    assert running.started.wait(WAIT)
    return running, thread


# ------------------------------------------- AC-05: the entry points


def test_gui_script_declared():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["gui-scripts"] == {"coach-app": "chess_coach.launcher:main"}


def test_module_runs_main(monkeypatch):
    calls = []

    def fake_main(argv=None):
        calls.append(argv)
        return 7

    monkeypatch.setattr(launcher, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["coach-app"])

    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("chess_coach.launcher", run_name="__main__")

    assert stopped.value.code == 7
    assert calls == [None]


# ------------------------------------------- AC-06, AC-07, AC-09: a start and a Quit


def test_start_opens_browser_then_quit(data_dir, monkeypatch, browser, prepared):
    port = _free_port()
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)

    code = launcher.main(["--port", str(port), "--data", str(data_dir)])

    assert code == 0
    assert len(prepared) == 1
    assert len(seen) == 1
    state = seen[0]
    assert state["started"] is True
    assert state["port"] == port
    assert state["address"] == f"http://127.0.0.1:{port}/"
    assert state["record"]["port"] == port and state["record"]["token"] == state["token"]
    assert state["jobs"] is True
    # Opened once, at the server's address, when it already listened.
    assert browser == [(f"http://127.0.0.1:{port}/", True)]
    # Quit: the server, its thread and the job worker stopped, instance.json removed.
    assert not _listening(port)
    assert not _thread_alive("coach-server")
    assert not _thread_alive("coach-jobs")
    assert not (data_dir / "instance.json").exists()


def test_background_opens_no_browser(data_dir, monkeypatch, browser, prepared):
    port = _free_port()
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)

    code = launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])

    assert code == 0
    assert len(seen) == 1 and seen[0]["started"] is True and seen[0]["port"] == port
    assert browser == []
    assert not (data_dir / "instance.json").exists()


def test_log_file_new_at_each_start(data_dir, monkeypatch, browser):
    log = data_dir / "logs" / "app.log"
    log.parent.mkdir(parents=True)
    log.write_text("LEFT FROM AN EARLIER RUN\n", encoding="utf-8")
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)

    code = launcher.main(["--background", "--port", str(_free_port()), "--data", str(data_dir)])

    assert code == 0
    text = log.read_text(encoding="utf-8")
    assert "LEFT FROM AN EARLIER RUN" not in text
    assert text.strip()


def test_windowed_process_without_streams(data_dir, monkeypatch, browser):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)

    code = launcher.main(["--background", "--port", str(_free_port()), "--data", str(data_dir)])

    assert code == 0
    assert len(seen) == 1
    assert "Traceback" not in (data_dir / "logs" / "app.log").read_text(encoding="utf-8")


def test_tray_failure_stops_everything(data_dir, monkeypatch, browser):
    port = _free_port()

    def broken(running, on_open, on_quit):
        raise RuntimeError("tray-broke-7731")

    monkeypatch.setattr(tray, "run", broken)

    code = launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])

    assert code == 1
    assert "tray-broke-7731" in (data_dir / "logs" / "app.log").read_text(encoding="utf-8")
    assert not _listening(port)
    assert not _thread_alive("coach-server")
    assert not (data_dir / "instance.json").exists()


# ------------------------------------------- AC-03: a running instance or a stale file


def test_running_instance_only_opens_browser(data_dir, monkeypatch, browser, prepared):
    port = _free_port()
    running, thread = _start_server(port)
    started_servers = len(prepared)
    called = []
    monkeypatch.setattr(tray, "run", lambda *args: called.append(args))
    try:
        # With --background too: a click means "show it".
        for argv in ([], ["--background"]):
            browser.clear()
            code = launcher.main([*argv, "--port", str(_free_port()), "--data", str(data_dir)])

            assert code == 0
            assert browser == [(f"http://127.0.0.1:{port}/", True)]
        assert len(prepared) == started_servers
        assert called == []
        assert instance.read(data_dir)["token"] == running.token
    finally:
        running.shutdown()
        thread.join(WAIT)


def _stale_no_answer(data_dir):
    instance.write(data_dir, _free_port(), "stale-token-no-answer")


def _stale_bad_json(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "instance.json").write_text("{broken", encoding="utf-8")


@pytest.mark.parametrize("make_stale", [_stale_no_answer, _stale_bad_json])
def test_stale_file_replaced(data_dir, monkeypatch, browser, prepared, make_stale):
    make_stale(data_dir)
    port = _free_port()
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)

    code = launcher.main(["--port", str(port), "--data", str(data_dir)])

    assert code == 0
    assert len(prepared) == 1
    assert seen[0]["record"]["token"] == seen[0]["token"]
    assert seen[0]["record"]["port"] == seen[0]["port"] == port
    assert browser == [(f"http://127.0.0.1:{port}/", True)]
    assert not (data_dir / "instance.json").exists()


def test_stale_file_with_another_token(data_dir, monkeypatch, browser, prepared):
    other_port = _free_port()
    other, other_thread = _start_server(other_port)
    # The file names a server that answers, but with another token.
    instance.write(data_dir, other_port, "not-the-servers-token")
    seen = []
    _quit_tray(monkeypatch, data_dir, seen)
    try:
        code = launcher.main(["--port", str(other_port), "--data", str(data_dir)])

        assert code == 0
        assert len(prepared) == 2
        # A new server, on a free port: the asked one is taken by the other server.
        assert seen[0]["port"] != other_port
        assert seen[0]["record"]["token"] == seen[0]["token"] != "not-the-servers-token"
        assert browser == [(seen[0]["address"], True)]
    finally:
        other.shutdown()
        other_thread.join(WAIT)


def test_running_instance_keeps_its_log(data_dir, monkeypatch, browser, prepared):
    # AC-18: a launcher that only opens the browser leaves the running instance's app.log as it is.
    port = _free_port()
    running, thread = _start_server(port)
    log = data_dir / "logs" / "app.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("LOG OF THE RUNNING INSTANCE 4417\n", encoding="utf-8")
    monkeypatch.setattr(tray, "run", lambda *args: None)
    try:
        code = launcher.main(["--port", str(_free_port()), "--data", str(data_dir)])

        assert code == 0
        assert browser == [(f"http://127.0.0.1:{port}/", True)]
        assert len(prepared) == 1
        assert log.read_text(encoding="utf-8") == "LOG OF THE RUNNING INSTANCE 4417\n"
    finally:
        running.shutdown()
        thread.join(WAIT)


def _fail_in_read(data_dir, monkeypatch):
    """The launcher fails while it checks instance.json, before it starts a server."""

    def broken(folder):
        raise RuntimeError("launcher-broke-6083")

    monkeypatch.setattr(instance, "read", broken)
    return contextlib.nullcontext(), "launcher-broke-6083"


def _fail_on_lock(data_dir, monkeypatch):
    """Another launcher holds the start lock longer than this one waits."""
    settings = Settings.load()
    settings.set("app.start_lock_seconds", 1)
    settings.save()
    return instance.start_lock(data_dir, 5), "launcher.lock"


@pytest.mark.parametrize("make_failure", [_fail_in_read, _fail_on_lock])
def test_failure_before_server_is_logged(data_dir, monkeypatch, browser, prepared, make_failure):
    # AC-22: the error is in a file under <data>/logs; the running instance's app.log stays as it is.
    log = data_dir / "logs" / "app.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("LOG OF THE RUNNING INSTANCE 9152\n", encoding="utf-8")
    holding, marker = make_failure(data_dir, monkeypatch)
    monkeypatch.setattr(tray, "run", lambda *args: pytest.fail("the tray ran after a failure"))

    with holding:
        code = launcher.main(["--port", str(_free_port()), "--data", str(data_dir)])

    assert code == 1
    assert prepared == []
    assert browser == []
    assert log.read_text(encoding="utf-8") == "LOG OF THE RUNNING INSTANCE 9152\n"
    others = [path for path in (data_dir / "logs").iterdir() if path.name != "app.log"]
    assert any(marker in path.read_text(encoding="utf-8") for path in others), \
        f"no log file under logs/ holds the error: {[path.name for path in others]}"


# ------------------------------------------- AC-04: two launchers and a slow start


def test_slow_start_one_server(data_dir, monkeypatch, browser, prepared):
    starting = threading.Event()
    real_startup = server._Server.startup

    async def slow_startup(self, sockets=None):
        starting.set()
        time.sleep(1.5)
        await real_startup(self, sockets=sockets)

    monkeypatch.setattr(server._Server, "startup", slow_startup)
    quit_first = threading.Event()
    trays = []

    def first_tray(running, on_open, on_quit):
        trays.append(running)
        quit_first.wait(WAIT)
        on_quit()

    monkeypatch.setattr(tray, "run", first_tray)
    port = _free_port()
    codes = {}

    def run(name, argv):
        codes[name] = launcher.main([*argv, "--port", str(port), "--data", str(data_dir)])

    first = threading.Thread(target=run, args=("first", ["--background"]))
    first.start()
    try:
        assert starting.wait(WAIT)
        # The first launcher holds the lock while its server starts.
        with pytest.raises(TimeoutError):
            with instance.start_lock(data_dir, 0.2):
                pass
        second = threading.Thread(target=run, args=("second", []))
        second.start()
        second.join(WAIT)
        assert not second.is_alive()

        assert codes["second"] == 0
        assert len(prepared) == 1
        assert len(trays) == 1
        assert browser == [(f"http://127.0.0.1:{port}/", True)]
    finally:
        quit_first.set()
        first.join(WAIT)
    assert codes["first"] == 0
    assert not (data_dir / "instance.json").exists()


# ------------------------------------------- AC-07, AC-17: the real tray.run with pystray replaced


class _FakeItem:
    def __init__(self, text, action, default=False):
        self.text, self.action, self.default = text, action, default


class _FakeIcon:
    made = []
    on_init = None

    def __init__(self, name, image, title=None, menu=None):
        self.name, self.image, self.title, self.menu = name, image, title, menu
        self.ran = False
        self.stopped = threading.Event()
        self.visible = False
        self.menu_updates = 0
        _FakeIcon.made.append(self)
        if _FakeIcon.on_init is not None:
            _FakeIcon.on_init(self)

    def run(self, setup=None):
        self.ran = True
        if setup is not None:
            setup(self)
        if _FakeIcon.while_running is not None:
            _FakeIcon.while_running(self)
        self.stopped.wait(WAIT)

    def stop(self):
        self.stopped.set()

    def update_menu(self):
        self.menu_updates += 1


@pytest.fixture
def fake_pystray(monkeypatch):
    module = types.ModuleType("pystray")
    module.Icon = _FakeIcon
    module.MenuItem = _FakeItem
    module.Menu = lambda *items: list(items)
    _FakeIcon.made = []
    _FakeIcon.on_init = None
    _FakeIcon.while_running = None
    monkeypatch.setitem(sys.modules, "pystray", module)
    return _FakeIcon


def _running():
    return types.SimpleNamespace(stopping=False, on_stop=[], after_post=[], address="http://127.0.0.1:1/")


def test_tray_menu(data_dir, fake_pystray):
    opened, quit_calls = [], []
    running = _running()

    def click_through(icon):
        assert icon.visible is True
        open_item, quit_item = icon.menu
        assert open_item.default is True and not quit_item.default
        assert open_item.text(open_item) == i18n.t("tray.open", "en")
        assert quit_item.text(quit_item) == i18n.t("tray.quit", "en")
        # A language change shows in the next menu, with no restart.
        settings = Settings.load()
        settings.set("ui.language", "pl")
        settings.save()
        assert open_item.text(open_item) == i18n.t("tray.open", "pl")
        assert quit_item.text(quit_item) == i18n.t("tray.quit", "pl")
        assert i18n.t("tray.open", "pl") != i18n.t("tray.open", "en")
        open_item.action(icon, open_item)
        quit_item.action(icon, quit_item)
        icon.stop()

    fake_pystray.while_running = click_through

    tray.run(running, lambda: opened.append(1), lambda: quit_calls.append(1))

    assert len(fake_pystray.made) == 1
    icon = fake_pystray.made[0]
    assert icon.ran and icon.stopped.is_set()
    assert (opened, quit_calls) == ([1], [1])
    assert icon.stop in running.on_stop


def test_tray_texts_follow_language_after_post(data_dir, fake_pystray):
    # Windows and macOS build the native menu once: after a POST that changed
    # `ui.language`, the title and the menu are rebuilt, with no restart.
    running = _running()
    seen = {}

    def change_language(icon):
        assert icon.title == i18n.t("tray.title", "en")
        assert len(running.after_post) == 1
        refresh = running.after_post[0]
        refresh()
        seen["unchanged"] = (icon.title, icon.menu_updates)
        settings = Settings.load()
        settings.set("ui.language", "pl")
        settings.save()
        refresh()
        seen["changed"] = (icon.title, icon.menu_updates)
        refresh()
        seen["again"] = (icon.title, icon.menu_updates)
        icon.stop()

    fake_pystray.while_running = change_language

    tray.run(running, lambda: None, lambda: None)

    assert seen["unchanged"] == (i18n.t("tray.title", "en"), 0)
    assert seen["changed"] == (i18n.t("tray.title", "pl"), 1)
    assert seen["again"] == (i18n.t("tray.title", "pl"), 1)


WM_RBUTTONUP = 0x0205


class _FakeWin32Icon(_FakeIcon):
    """pystray's win32 icon as far as the menu goes.

    The native menu is built by `update_menu`, which destroys the previous one, and
    is shown on a right click by `_on_notify` until the player clicks an item, which
    then runs that item's action. A menu destroyed while shown is a crash.
    """

    pick = None

    def __init__(self, *args, **kwargs):
        self.handle = None
        self.shown = []
        self.crashes = []
        super().__init__(*args, **kwargs)
        self.update_menu()

    def update_menu(self):
        self.menu_updates += 1
        if self.handle is not None:
            self.handle["destroyed"] = True
        self.handle = {
            "destroyed": False,
            "labels": [item.text(item) for item in self.menu],
            "actions": [item.action for item in self.menu],
        }

    def _on_notify(self, wparam, lparam):
        if lparam != WM_RBUTTONUP:
            return
        handle = self.handle
        self.shown.append(list(handle["labels"]))
        index = _FakeWin32Icon.pick(self)
        if handle["destroyed"]:
            self.crashes.append("menu destroyed while shown")
            return
        if index is not None:
            handle["actions"][index](self, self.menu[index])


@pytest.fixture
def fake_win32_pystray(monkeypatch, fake_pystray):
    monkeypatch.setattr(sys, "platform", "win32")
    fake_pystray_module = sys.modules["pystray"]
    fake_pystray_module.Icon = _FakeWin32Icon
    util = types.ModuleType("pystray._util")
    win32 = types.ModuleType("pystray._util.win32")
    win32.WM_RBUTTONUP = WM_RBUTTONUP
    util.win32 = win32
    fake_pystray_module._util = util
    monkeypatch.setitem(sys.modules, "pystray._util", util)
    monkeypatch.setitem(sys.modules, "pystray._util.win32", win32)
    _FakeWin32Icon.pick = None
    return _FakeWin32Icon


def test_language_change_while_menu_open(data_dir, fake_win32_pystray):
    # AC-23: a language change while the menu is open neither crashes the tray
    # nor runs an action other than the one clicked.
    running = _running()
    opened, quit_calls = [], []
    seen = {}

    def change_language_then_click_open(icon):
        settings = Settings.load()
        settings.set("ui.language", "pl")
        settings.save()
        for refresh in running.after_post:
            refresh()
        # A second right click while the menu is open opens no second menu.
        _FakeWin32Icon.pick = lambda icon: None
        icon._on_notify(0, WM_RBUTTONUP)
        return 0

    def right_click_twice(icon):
        _FakeWin32Icon.pick = change_language_then_click_open
        icon._on_notify(0, WM_RBUTTONUP)
        seen["after_first"] = (list(opened), list(quit_calls))
        _FakeWin32Icon.pick = lambda icon: None
        icon._on_notify(0, WM_RBUTTONUP)
        icon.stop()

    _FakeIcon.while_running = right_click_twice

    tray.run(running, lambda: opened.append(1), lambda: quit_calls.append(1))

    icon = fake_win32_pystray.made[0]
    assert icon.crashes == []
    assert seen["after_first"] == ([1], [])
    assert (opened, quit_calls) == ([1], [])
    english = [i18n.t("tray.open", "en"), i18n.t("tray.quit", "en")]
    polish = [i18n.t("tray.open", "pl"), i18n.t("tray.quit", "pl")]
    # The open menu stays English; the next one is Polish, with no restart.
    assert icon.shown == [english, polish]
    assert icon.title == i18n.t("tray.title", "pl")


def test_tray_not_run_when_already_stopping(data_dir, fake_pystray):
    running = _running()
    running.stopping = True

    tray.run(running, lambda: None, lambda: None)

    assert all(not icon.ran for icon in fake_pystray.made)


def test_tray_quit_while_icon_is_built(data_dir, fake_pystray):
    running = _running()

    def quit_now(icon):
        running.stopping = True

    fake_pystray.on_init = quit_now
    finished = threading.Event()

    def call():
        tray.run(running, lambda: None, lambda: None)
        finished.set()

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(5)

    assert finished.is_set(), "the tray kept running after an early Quit"


def test_tray_quit_before_setup(data_dir, fake_pystray):
    running = _running()
    real_run = _FakeIcon.run

    def run_after_quit(self, setup=None):
        # Quit comes after the icon was made, before pystray calls `setup`.
        running.stopping = True
        real_run(self, setup)

    finished = threading.Event()

    def call():
        tray.run(running, lambda: None, lambda: None)
        finished.set()

    original = _FakeIcon.run
    _FakeIcon.run = run_after_quit
    try:
        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        thread.join(5)
    finally:
        _FakeIcon.run = original

    assert finished.is_set(), "the tray kept running after an early Quit"


def test_tray_quit_ends_launcher(data_dir, monkeypatch, browser, fake_pystray):
    port = _free_port()

    def click_quit(icon):
        icon.menu[1].action(icon, icon.menu[1])

    fake_pystray.while_running = click_quit

    code = launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])

    assert code == 0
    icon = fake_pystray.made[0]
    assert icon.stopped.is_set()
    assert not _listening(port)
    assert not _thread_alive("coach-server")
    assert not _thread_alive("coach-jobs")
    assert not (data_dir / "instance.json").exists()


def test_tray_open_opens_running_address(data_dir, monkeypatch, browser, fake_pystray):
    port = _free_port()

    def click_open_then_quit(icon):
        icon.menu[0].action(icon, icon.menu[0])
        icon.menu[1].action(icon, icon.menu[1])

    fake_pystray.while_running = click_open_then_quit

    code = launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])

    assert code == 0
    assert browser == [(f"http://127.0.0.1:{port}/", True)]


# ------------------------------------------- AC-08: POST /quit stops the tray


def _post_quit(port):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, follow_redirects=True) as client:
        page = client.get("/")
        import re

        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
        return client.post("/quit", data={"csrf_token": token}, headers={"X-CSRF-Token": token})


def test_post_quit_stops_tray(data_dir, monkeypatch, browser, fake_pystray):
    port = _free_port()
    answers = []

    def quit_from_page(icon):
        thread = threading.Thread(target=lambda: answers.append(_post_quit(port)), daemon=True)
        thread.start()

    fake_pystray.while_running = quit_from_page
    finished = []
    runner = threading.Thread(
        target=lambda: finished.append(launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])),
        daemon=True)
    started = time.monotonic()
    runner.start()
    runner.join(WAIT + 10)

    assert finished == [0]
    assert answers and answers[0].status_code == 200
    icon = fake_pystray.made[0]
    assert icon.stopped.is_set()
    # Ended by the Quit, not by the fake icon's own time limit.
    assert time.monotonic() - started < WAIT
    assert not _thread_alive("coach-server")
    assert not (data_dir / "instance.json").exists()


def test_quit_before_tray_ends_process(data_dir, monkeypatch, browser, fake_pystray):
    port = _free_port()
    real_run = tray.run

    def quit_first(running, on_open, on_quit):
        on_quit()
        real_run(running, on_open, on_quit)

    monkeypatch.setattr(tray, "run", quit_first)
    finished = []
    runner = threading.Thread(
        target=lambda: finished.append(launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])),
        daemon=True)
    runner.start()
    runner.join(WAIT)

    assert finished == [0]
    assert all(not icon.ran or icon.stopped.is_set() for icon in fake_pystray.made)
    assert not _thread_alive("coach-server")
    assert not (data_dir / "instance.json").exists()


# ------------------------------------------- AC-19: the server ends, the tray goes


@pytest.mark.parametrize("crash", [False, True], ids=["server_stops", "server_raises"])
def test_server_end_removes_tray(data_dir, monkeypatch, browser, prepared, fake_pystray, crash):
    port = _free_port()
    if crash:
        real_serve = server.serve

        def serve_then_raise(running):
            real_serve(running)
            raise RuntimeError("server-crash-5521")

        monkeypatch.setattr(server, "serve", serve_then_raise)

    def end_server_only(icon):
        # The server ends on its own: no Quit, no running.shutdown().
        prepared[0].server.should_exit = True

    fake_pystray.while_running = end_server_only
    finished = []
    runner = threading.Thread(
        target=lambda: finished.append(launcher.main(["--background", "--port", str(port), "--data", str(data_dir)])),
        daemon=True)
    started = time.monotonic()
    runner.start()
    runner.join(WAIT + 10)

    assert len(finished) == 1, "the launcher process did not end"
    icon = fake_pystray.made[0]
    assert icon.stopped.is_set()
    # Ended by the server's end, not by the fake icon's own time limit.
    assert time.monotonic() - started < WAIT
    assert not _listening(port)
    assert not _thread_alive("coach-server")
    assert not (data_dir / "instance.json").exists()


# ------------------------------------------- AC-16: the pip packages in the licence list


def test_pip_packages_licensed():
    import re

    licences = (ROOT / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8")
    match = re.search(r"^(#+)[^\n]*pip[^\n]*\n(.*?)(?=^#{1,2} |\Z)", licences, re.M | re.S)
    assert match, "THIRD_PARTY_LICENSES.md has no section of packages installed by pip"
    rows = {cells[0].strip(): cells for cells in
            (line.strip().strip("|").split("|") for line in match.group(2).splitlines() if line.startswith("|"))}
    assert "LGPL-3.0" in "|".join(rows["pystray"])
    assert "HPND" in "|".join(rows["Pillow"])
    for name in ("pystray", "Pillow"):
        # Installed by pip, not shipped: no copy of the package in the repository.
        assert not list((ROOT / "src").rglob(f"{name.lower()}/__init__.py")), name
