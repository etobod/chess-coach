import os
import socket

import pytest

from chess_coach.web.server import pick_port


def _free_pair() -> int:
    """A port that is free, with its next port free too."""
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port >= 65535:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as first, socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        ) as second:
            try:
                first.bind(("127.0.0.1", port))
                second.bind(("127.0.0.1", port + 1))
            except OSError:
                continue
        return port
    raise RuntimeError("no two free neighbouring ports")


def test_next_free_port():
    port = _free_pair()
    assert pick_port(port) == port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", port))
        taken.listen()
        assert pick_port(port) == port + 1


# ------------------------------------------- plan 050 M2: the running instance (AC-02)


def _start(port):
    """`server.prepare` and `server.serve` on a thread, as the launcher runs them; wait until it listens."""
    import threading

    from chess_coach.web import server

    running = server.prepare(port, open_browser=False)
    thread = threading.Thread(target=server.serve, args=(running,), name="test-server", daemon=True)
    thread.start()
    assert running.started.wait(20), "the server did not start"
    return running, thread


def test_instance_while_running(data_dir):
    import httpx

    from chess_coach import instance

    port = _free_pair()
    running, thread = _start(port)
    try:
        record = instance.read(data_dir)
        assert record is not None
        assert (record["pid"], record["port"]) == (os.getpid(), port)
        assert record["token"] == running.token

        answer = httpx.get(f"http://127.0.0.1:{port}/instance", timeout=5)
        assert answer.status_code == 200
        assert answer.json() == {"token": record["token"]}
        assert instance.alive(record, 5) is True
        assert instance.alive(dict(record, token="another"), 5) is False

        foreign = httpx.get(f"http://127.0.0.1:{port}/instance", headers={"Host": "evil.example"}, timeout=5)
        assert foreign.status_code == 403
        assert record["token"] not in foreign.text

        # The app's calls after a POST are the Running's, where the tray adds its refresh.
        assert running.server.config.app.state.after_post is running.after_post
    finally:
        running.shutdown()
        thread.join(20)
    assert not thread.is_alive()
    assert not (data_dir / "instance.json").exists()


def _run_serve(monkeypatch, port):
    """`server.run` (what `coach serve` calls) on a thread; its `Running` once it listens."""
    import threading

    from chess_coach.web import server

    made = []
    real = server.prepare

    def recording(*args, **kwargs):
        running = real(*args, **kwargs)
        made.append(running)
        return running

    monkeypatch.setattr(server, "prepare", recording)
    lines = []
    thread = threading.Thread(target=server.run, args=(port,),
                              kwargs={"open_browser": False, "echo": lines.append}, name="test-serve", daemon=True)
    thread.start()
    for _ in range(200):
        if made:
            break
        thread.join(0.1)
    assert made, "coach serve built no server"
    assert made[0].started.wait(20), "coach serve did not start"
    return made[0], thread


def test_serve_registers_its_instance(data_dir, monkeypatch):
    # AC-02 through `coach serve`: with no other instance, it writes and then removes its own file.
    from chess_coach import instance

    port = _free_pair()
    running, thread = _run_serve(monkeypatch, port)
    try:
        record = instance.read(data_dir)
        assert record is not None
        assert (record["port"], record["token"]) == (port, running.token)
    finally:
        running.shutdown()
        thread.join(20)
    assert not thread.is_alive()
    assert not (data_dir / "instance.json").exists()


def test_serve_keeps_running_instance_file(data_dir, monkeypatch):
    # AC-21: while the instance of instance.json answers, `coach serve` neither overwrites nor removes it.
    from chess_coach import instance

    other, other_thread = _start(_free_pair())
    try:
        before = instance.read(data_dir)
        assert before is not None and before["token"] == other.token

        running, thread = _run_serve(monkeypatch, _free_pair())
        try:
            assert running.token != other.token
            assert instance.read(data_dir) == before
        finally:
            running.shutdown()
            thread.join(20)
        assert not thread.is_alive()
        assert instance.read(data_dir) == before
    finally:
        other.shutdown()
        other_thread.join(20)


def test_serve_waits_for_starting_launcher(data_dir, monkeypatch):
    # AC-21 with a launcher starting at the same moment: `coach serve` waits for the
    # start lock it holds, then leaves that launcher's instance.json as it is.
    import threading

    from chess_coach import instance
    from chess_coach.web import server

    made = []
    real = server.prepare

    def recording(*args, **kwargs):
        running = real(*args, **kwargs)
        made.append(running)
        return running

    monkeypatch.setattr(server, "prepare", recording)
    port = _free_pair()
    with instance.start_lock(data_dir, 5):
        thread = threading.Thread(target=server.run, args=(port,),
                                  kwargs={"open_browser": False, "echo": lambda line: None},
                                  name="test-serve", daemon=True)
        thread.start()
        for _ in range(200):
            if made and _accepts(port):
                break
            thread.join(0.1)
        assert made and _accepts(port), "coach serve did not listen"
        running = made[0]
        # It listens, but registers only once it has the lock.
        assert not running.started.is_set()
        assert not (data_dir / "instance.json").exists()
        # The launcher's server comes up and writes its file while it holds the lock.
        other, other_thread = _start(_free_pair())
    try:
        launchers = instance.read(data_dir)
        assert launchers is not None and launchers["token"] == other.token
        assert running.started.wait(20), "coach serve did not finish starting"
        assert instance.read(data_dir) == launchers
        running.shutdown()
        thread.join(20)
        assert not thread.is_alive()
        assert instance.read(data_dir) == launchers
    finally:
        running.shutdown()
        other.shutdown()
        other_thread.join(20)


def _short_lock_wait():
    from chess_coach.settings import Settings

    settings = Settings.load()
    settings.set("app.start_lock_seconds", 1)
    settings.save()


def test_serve_runs_unregistered_when_lock_stays_busy(data_dir, monkeypatch, caplog):
    # AC-21 and AC-24: a start lock held past both of `coach serve`'s waits (a slow but live
    # launcher) is never bypassed: no instance.json is written without it. The error is
    # reported and `coach serve` finishes starting without the file.
    import logging

    import httpx

    from chess_coach import instance
    from chess_coach.web import server

    _short_lock_wait()
    caplog.set_level(logging.WARNING)
    with instance.start_lock(data_dir, 5):
        running, thread = _run_serve(monkeypatch, _free_pair())
        try:
            assert running.started.is_set()
            answer = httpx.get(f"http://127.0.0.1:{running.port}/instance", timeout=5)
            assert answer.status_code == 200
            assert answer.json() == {"token": running.token}
            assert not (data_dir / "instance.json").exists()
            errors = [record for record in caplog.records
                      if record.name == server.logger.name and record.levelno >= logging.ERROR]
            assert errors, "running without instance.json was not reported"
        finally:
            running.shutdown()
            thread.join(20)
    assert not thread.is_alive()
    assert not (data_dir / "instance.json").exists()


def test_serve_registers_after_second_wait(data_dir, monkeypatch, caplog):
    # A start lock freed during `coach serve`'s second wait: it registers its own instance
    # under the lock, and reports no error.
    import logging
    import threading

    from chess_coach import instance
    from chess_coach.web import server

    _short_lock_wait()
    held = threading.Event()
    release = threading.Event()

    def holder():
        with instance.start_lock(data_dir, 5):
            held.set()
            release.wait(20)

    class FirstWaitOver(logging.Handler):
        # Frees the lock only once the first wait has run out.
        def emit(self, record):
            if record.levelno == logging.WARNING:
                release.set()

    handler = FirstWaitOver()
    server.logger.addHandler(handler)
    caplog.set_level(logging.WARNING)
    lock_thread = threading.Thread(target=holder, name="test-lock-holder", daemon=True)
    lock_thread.start()
    try:
        assert held.wait(5), "the test could not take the start lock"
        running, thread = _run_serve(monkeypatch, _free_pair())
        try:
            assert release.is_set(), "coach serve did not wait for the lock"
            record = instance.read(data_dir)
            assert record is not None
            assert (record["port"], record["token"]) == (running.port, running.token)
            errors = [entry for entry in caplog.records
                      if entry.name == server.logger.name and entry.levelno >= logging.ERROR]
            assert errors == []
        finally:
            running.shutdown()
            thread.join(20)
        assert not thread.is_alive()
        assert not (data_dir / "instance.json").exists()
    finally:
        release.set()
        lock_thread.join(20)
        server.logger.removeHandler(handler)


def test_serve_busy_lock_keeps_running_instance_file(data_dir, monkeypatch):
    # AC-21 when the lock stays busy: an answering instance's file stays as it is.
    from chess_coach import instance

    _short_lock_wait()
    other, other_thread = _start(_free_pair())
    try:
        before = instance.read(data_dir)
        assert before is not None and before["token"] == other.token
        with instance.start_lock(data_dir, 5):
            running, thread = _run_serve(monkeypatch, _free_pair())
            try:
                assert instance.read(data_dir) == before
            finally:
                running.shutdown()
                thread.join(20)
        assert not thread.is_alive()
        assert instance.read(data_dir) == before
    finally:
        other.shutdown()
        other_thread.join(20)


def _fail_write(monkeypatch):
    from chess_coach import instance

    def failing(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(instance, "write", failing)


def _fail_read(monkeypatch):
    # Only the first read (the registration's) fails; the removal at the stop reads normally.
    from chess_coach import instance

    real = instance.read
    calls = []

    def failing(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise PermissionError("instance.json is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(instance, "read", failing)


def _fail_settings(monkeypatch):
    # Only the registration's settings read fails; the job worker reads them normally.
    import sys

    from chess_coach.settings import Settings

    real = Settings.load.__func__

    def failing(cls, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_register_guarded":
            raise ValueError("settings.json is broken")
        return real(cls, *args, **kwargs)

    monkeypatch.setattr(Settings, "load", classmethod(failing))


def _fail_lock(monkeypatch):
    from chess_coach import instance

    def failing(*args, **kwargs):
        raise OSError("launcher.lock cannot be opened")

    monkeypatch.setattr(instance, "start_lock", failing)


@pytest.mark.parametrize("make_failure", [_fail_write, _fail_read, _fail_settings, _fail_lock])
def test_serve_registration_failure_still_starts(data_dir, monkeypatch, caplog, make_failure):
    # AC-24: a failing registration is reported and `coach serve` finishes starting
    # (browser opened, `started` set, the site answers); it then stops cleanly.
    import logging
    import threading

    import httpx

    from chess_coach.web import server

    data_dir.mkdir(parents=True)
    opened = []
    monkeypatch.setattr(server.webbrowser, "open", lambda url, *args, **kwargs: opened.append(url))
    made = []
    real = server.prepare

    def recording(*args, **kwargs):
        running = real(*args, **kwargs)
        made.append(running)
        # The failure starts once the app is built, so only the registration meets it.
        make_failure(monkeypatch)
        return running

    monkeypatch.setattr(server, "prepare", recording)
    port = _free_pair()
    caplog.set_level(logging.WARNING)
    thread = threading.Thread(target=server.run, args=(port,),
                              kwargs={"open_browser": True, "echo": lambda line: None},
                              name="test-serve", daemon=True)
    thread.start()
    try:
        for _ in range(200):
            if made:
                break
            thread.join(0.1)
        assert made, "coach serve built no server"
        running = made[0]
        assert running.started.wait(20), "coach serve stayed half-started"
        assert opened == [running.address]
        answer = httpx.get(f"http://127.0.0.1:{running.port}/instance", timeout=5)
        assert answer.status_code == 200
        assert answer.json() == {"token": running.token}
        assert not (data_dir / "instance.json").exists()
        errors = [record for record in caplog.records
                  if record.name == server.logger.name and record.levelno >= logging.ERROR]
        assert errors, "the registration failure was not reported"
    finally:
        for running in made:
            running.shutdown()
        thread.join(20)
    assert not thread.is_alive()


def _accepts(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def test_instance_route_without_token(data_dir):
    from fastapi.testclient import TestClient

    from chess_coach.web.app import create_app

    data_dir.mkdir(parents=True)
    client = TestClient(create_app(data_dir), base_url="http://127.0.0.1:8765")

    assert client.get("/instance").status_code == 404


# ------------------------------------------- plan 073 M5: the update check at start (AC-10)


def test_update_check_runs_in_background(data_dir, monkeypatch, caplog):
    import threading

    from chess_coach import updates
    from chess_coach.settings import Settings

    release = threading.Event()
    called = threading.Event()
    threads = []

    def slow_failing_check(settings, *args, **kwargs):
        threads.append(threading.current_thread())
        called.set()
        release.wait(20)
        raise RuntimeError("the update check broke")

    monkeypatch.setattr(updates, "check", slow_failing_check)
    assert updates.due(Settings.load())

    port = _free_pair()
    running, thread = _run_serve(monkeypatch, port)
    try:
        # The server listens while the check still waits: the start did not wait for it.
        assert called.wait(20), "no update check ran"
        assert not release.is_set()
        assert _accepts(running.port)
        assert threads[0] is not threading.main_thread() and threads[0] is not thread
        assert threads[0].daemon

        release.set()
        threads[0].join(20)
        assert not threads[0].is_alive()
        assert thread.is_alive()
        assert _accepts(running.port)
    finally:
        release.set()
        running.shutdown()
        thread.join(20)
    assert not thread.is_alive()


def test_no_update_check_when_not_due(data_dir, monkeypatch):
    from chess_coach import updates
    from chess_coach.settings import Settings

    settings = Settings.load()
    settings.set("app.check_updates", False)
    settings.save()
    calls = []
    monkeypatch.setattr(updates, "check", lambda *args, **kwargs: calls.append(args))

    port = _free_pair()
    running, thread = _run_serve(monkeypatch, port)
    try:
        assert _accepts(running.port)
    finally:
        running.shutdown()
        thread.join(20)
    assert calls == []


def test_seeded_ui_folder_makes_no_update_check(data_dir, monkeypatch):
    """Plan 099 AC-13: `coach serve` on a folder seeded by `tools/seed_ui_data.py` (the browser layer's folder)
    never calls the update check: the seeded settings have `app.check_updates` off and no `update.json` appears."""
    import json
    import sys
    from pathlib import Path

    from chess_coach import updates

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from support import seed_ui_folder

    seed_ui_folder(data_dir)
    assert json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))["app.check_updates"] is False
    calls = []
    monkeypatch.setattr(updates, "check", lambda *args, **kwargs: calls.append(args))

    port = _free_pair()
    running, thread = _run_serve(monkeypatch, port)
    try:
        assert _accepts(running.port)
    finally:
        running.shutdown()
        thread.join(20)
    assert calls == []
    assert not (data_dir / "update.json").exists()
