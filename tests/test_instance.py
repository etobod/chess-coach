"""Plan 050 M2: `instance.json` and the launcher's start lock (AC-02, AC-03, AC-04)."""

import json
import os
import threading
import time

import pytest

from chess_coach import instance


def test_write_read_remove(data_dir):
    first = instance.write(data_dir, 8765)
    record = instance.read(data_dir)

    assert record == {"pid": os.getpid(), "port": 8765, "token": first}
    assert json.loads((data_dir / "instance.json").read_text(encoding="utf-8")) == record
    # A random token for each run.
    second = instance.write(data_dir, 8766)
    assert second != first and len(second) >= 16

    # Only the run that wrote the file removes it.
    assert instance.remove(data_dir, first) is False
    assert (data_dir / "instance.json").exists()
    assert instance.remove(data_dir, second) is True
    assert not (data_dir / "instance.json").exists()
    assert instance.read(data_dir) is None


@pytest.mark.parametrize("text", ["{not json", "[]", '{"pid": 1, "port": "x", "token": "t"}',
                                  '{"pid": 1, "port": 8765}'])
def test_read_bad_file(data_dir, text):
    data_dir.mkdir(parents=True)
    (data_dir / "instance.json").write_text(text, encoding="utf-8")

    assert instance.read(data_dir) is None


def test_alive_needs_an_answer(data_dir):
    from test_launcher import _free_port

    # Nobody listens on the port: not alive, and no error.
    assert instance.alive({"pid": 1, "port": _free_port(), "token": "x"}, 0.5) is False
    assert instance.alive(None, 0.5) is False


PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def test_alive_ignores_proxy_settings(data_dir, monkeypatch):
    # AC-20: the check reaches 127.0.0.1 directly, whatever the proxy variables say.
    import httpx

    from test_launcher import WAIT, _free_port, _start_server

    running, thread = _start_server(_free_port())
    try:
        record = instance.read(data_dir)
        dead_proxy = f"http://127.0.0.1:{_free_port()}"
        for name in PROXY_VARIABLES:
            monkeypatch.setenv(name, dead_proxy)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        # The variables do send an ordinary request to the dead proxy.
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://127.0.0.1:{record['port']}/instance", timeout=2)

        assert instance.alive(record, 2) is True
    finally:
        running.shutdown()
        thread.join(WAIT)


def test_start_lock_waits(data_dir):
    held = threading.Event()
    release = threading.Event()

    def holder():
        with instance.start_lock(data_dir, 5):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        assert (data_dir / "launcher.lock").exists()
        # A second launcher gives up after its wait.
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with instance.start_lock(data_dir, 0.5):
                pass
        assert time.monotonic() - started >= 0.4

        # One that waits long enough gets the lock once the first lets go.
        got = threading.Event()

        def waiter():
            with instance.start_lock(data_dir, 10):
                got.set()

        second = threading.Thread(target=waiter)
        second.start()
        time.sleep(0.3)
        assert not got.is_set()
        release.set()
        second.join(10)
        assert got.is_set()
    finally:
        release.set()
        thread.join(10)


def test_start_lock_wait_from_settings(data_dir):
    from chess_coach.settings import Settings

    settings = Settings.load()
    assert settings.get("app.start_lock_seconds") == 30
    assert settings.get("app.instance_timeout_seconds") == 1.0
    settings.set("app.start_lock_seconds", 1)
    settings.save()
    held = threading.Event()
    release = threading.Event()

    def holder():
        with instance.start_lock(data_dir, 5):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with instance.start_lock(data_dir):
                pass
        assert 0.9 <= time.monotonic() - started < 5
    finally:
        release.set()
        thread.join(10)
