from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _no_shared_rate_limit():
    """A `429` wait one test's client recorded for a host does not reach the next test."""
    from chess_coach.sources import http

    http._HOST_NOT_BEFORE.clear()
    yield
    http._HOST_NOT_BEFORE.clear()


@pytest.fixture(autouse=True)
def _no_update_check_network(monkeypatch):
    """The update check a started server runs (plan 073) never reaches GitHub: a mock answers 404."""
    import httpx

    from chess_coach import updates

    real = updates.make_client

    def make_client(settings, transport=None, event_hooks=None):
        transport = transport or httpx.MockTransport(lambda request: httpx.Response(404))
        return real(settings, transport, event_hooks)

    monkeypatch.setattr(updates, "make_client", make_client)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A temporary data folder, named through CHESS_COACH_DATA."""
    folder = tmp_path / "data"
    monkeypatch.setenv("CHESS_COACH_DATA", str(folder))
    return folder


@pytest.fixture
def fixtures_dir():
    return FIXTURES


# Another process holding the data lock `<data>/data.lock` the way a backup takes it (plan 058). With a snapshot
# name, it also writes that file in the data folder while it holds the lock and deletes it before letting go.
_DATA_LOCK_HOLDER = r"""
import sys
from pathlib import Path

from chess_coach import instance

folder = Path(sys.argv[1])
snapshot = folder / sys.argv[2] if len(sys.argv) > 2 else None
handle = open(folder / "data.lock", "a+b")
if not instance.try_lock(handle):
    print("not held", flush=True)
    sys.exit(1)
if snapshot is not None:
    snapshot.write_bytes(b"the snapshot of another process")
print("held", flush=True)
sys.stdin.readline()
if snapshot is not None:
    snapshot.unlink()
instance.unlock(handle)
handle.close()
"""


class _DataLockHolder:
    def __init__(self, folder, snapshot=None):
        import subprocess
        import sys

        Path(folder).mkdir(parents=True, exist_ok=True)
        args = [sys.executable, "-c", _DATA_LOCK_HOLDER, str(folder)] + ([snapshot] if snapshot else [])
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        answer = self.process.stdout.readline().strip()
        if answer != "held":
            self.process.kill()
            raise AssertionError(f"the other process could not take the data lock: {answer!r}")

    def release(self):
        """Let the lock go and wait until the other process has ended."""
        if self.process.poll() is None:
            try:
                self.process.stdin.write("\n")
                self.process.stdin.flush()
                self.process.wait(timeout=30)
            except Exception:
                self.process.kill()
                raise
        assert self.process.returncode == 0, self.process.returncode


@pytest.fixture
def other_process_lock():
    """`hold(folder, snapshot=None)` starts a process that holds the data lock until `.release()`."""
    holders = []

    def hold(folder, snapshot=None):
        holder = _DataLockHolder(folder, snapshot)
        holders.append(holder)
        return holder

    yield hold
    for holder in holders:
        if holder.process.poll() is None:
            holder.release()
