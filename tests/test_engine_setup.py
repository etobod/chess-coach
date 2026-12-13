import io
import json
import os
import sys
import tarfile
import zipfile

import httpx
import pytest

from chess_coach.engine import setup as engine_setup
from chess_coach.settings import Settings
from chess_coach.sources import http


# API assumptions kept in one place (the milestone does not fix them):
# - `install_stockfish(client, progress)` takes a plan 005 `PoliteClient`
#   (built as `PoliteClient(settings, conn, transport=..., sleep=...)`) and a
#   `progress(done, total)` callable, and installs into `<data>/engine/`, with
#   `<data>` taken from `CHESS_COACH_DATA`;
# - the release is read from the GitHub "latest release" endpoint and each
#   asset is downloaded from its `browser_download_url`.
RELEASE_URL = "https://api.github.com/repos/official-stockfish/Stockfish/releases/latest"
DOWNLOAD_BASE = "https://github.com/official-stockfish/Stockfish/releases/download/sf_17"

FAKE_BINARY = b"#!fake stockfish binary, not a real engine\n" * 64

# Every official build name, so the test does not depend on the OS and CPU it
# runs on: whichever asset the code picks, it gets a valid archive.
ASSET_STEMS = [
    ("stockfish-windows-x86-64-avx2", ".zip"),
    ("stockfish-windows-x86-64-sse41-popcnt", ".zip"),
    ("stockfish-windows-x86-64", ".zip"),
    ("stockfish-ubuntu-x86-64-avx2", ".tar"),
    ("stockfish-ubuntu-x86-64-sse41-popcnt", ".tar"),
    ("stockfish-ubuntu-x86-64", ".tar"),
    ("stockfish-macos-m1-apple-silicon", ".tar"),
    ("stockfish-macos-x86-64-avx2", ".tar"),
    ("stockfish-macos-x86-64-sse41-popcnt", ".tar"),
    ("stockfish-macos-x86-64", ".tar"),
]


def _fake_zip(stem):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("stockfish/README.md", "Stockfish (fake test archive)\n")
        archive.writestr(f"stockfish/{stem}.exe", FAKE_BINARY)
    return buffer.getvalue()


def _fake_tar(stem, gzip=False):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz" if gzip else "w") as archive:
        readme = b"Stockfish (fake test archive)\n"
        info = tarfile.TarInfo("stockfish/README.md")
        info.size = len(readme)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(readme))
        info = tarfile.TarInfo(f"stockfish/{stem}")
        info.size = len(FAKE_BINARY)
        info.mode = 0o755
        archive.addfile(info, io.BytesIO(FAKE_BINARY))
    return buffer.getvalue()


def _archives(stems=ASSET_STEMS, base=DOWNLOAD_BASE):
    """Fake release bodies by download URL; `.tar.gz` assets get gzip-packed tars."""
    archives = {}
    for stem, ext in stems:
        body = _fake_zip(stem) if ext == ".zip" else _fake_tar(stem, gzip=ext == ".tar.gz")
        archives[f"{base}/{stem}{ext}"] = body
    return archives


def _release_json(archives):
    assets = []
    for url, body in archives.items():
        name = url.rsplit("/", 1)[1]
        assets.append(
            {
                "name": name,
                "size": len(body),
                "content_type": "application/octet-stream",
                "browser_download_url": url,
            }
        )
    return {"tag_name": "sf_17", "name": "Stockfish 17", "assets": assets}


def _client(handler):
    return http.PoliteClient(
        Settings.load(),
        None,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: None,
    )


def _engine_dir(data_dir):
    return data_dir / "engine"


def _files_under(folder):
    if not folder.exists():
        return []
    return [path for path in folder.rglob("*") if path.is_file()]


class _CutStream(httpx.SyncByteStream):
    """Yields the first half of the body, then fails like a dropped connection."""

    def __init__(self, body):
        self._half = body[: len(body) // 2]

    def __iter__(self):
        step = 1024
        for start in range(0, len(self._half), step):
            yield self._half[start : start + step]
        raise httpx.ReadError("connection reset halfway through the download")


def test_install_from_release(data_dir):
    archives = _archives()
    release = _release_json(archives)
    downloaded = []

    def handler(request):
        url = str(request.url)
        if url == RELEASE_URL:
            return httpx.Response(200, json=release)
        if url in archives:
            downloaded.append(url)
            body = archives[url]
            return httpx.Response(
                200,
                content=body,
                headers={"Content-Length": str(len(body))},
            )
        return httpx.Response(404)

    calls = []
    engine_setup.install_stockfish(
        _client(handler), lambda done, total: calls.append((done, total))
    )

    # Exactly one asset was downloaded, and progress ran up to its full size.
    assert len(downloaded) == 1
    total_size = len(archives[downloaded[0]])
    assert calls, "progress was never reported"
    dones = [done for done, _ in calls]
    assert dones == sorted(dones)
    assert calls[-1] == (total_size, total_size)

    # The engine binary is unpacked into <data>/engine/ and is executable.
    engines = [
        path
        for path in _files_under(_engine_dir(data_dir))
        if path.read_bytes() == FAKE_BINARY
    ]
    assert len(engines) == 1
    engine = engines[0]
    assert engine.name.startswith("stockfish")
    if sys.platform == "win32":
        assert engine.suffix == ".exe"
    assert os.access(engine, os.X_OK)


def test_failed_download_leaves_nothing(data_dir):
    archives = _archives()
    release = _release_json(archives)

    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == RELEASE_URL:
            return httpx.Response(200, json=release)
        if url in archives:
            body = archives[url]
            return httpx.Response(
                200,
                stream=_CutStream(body),
                headers={"Content-Length": str(len(body))},
            )
        return httpx.Response(404)

    # The download's own error, raised after the archive was requested and cut;
    # not any exception raised before the download starts.
    with pytest.raises(engine_setup.EngineDownloadError) as caught:
        engine_setup.install_stockfish(_client(handler), lambda done, total: None)
    assert str(caught.value).strip()
    assert any(url in archives for url in requested)

    # No engine, and no partial file of one, is left in <data>/engine/.
    assert _files_under(_engine_dir(data_dir)) == []


def test_github_rate_limit(data_dir):
    def handler(request):
        if str(request.url) == RELEASE_URL:
            return httpx.Response(
                403,
                json={"message": "API rate limit exceeded"},
                headers={
                    "X-RateLimit-Limit": "60",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": "1796900000",
                },
            )
        return httpx.Response(404)

    with pytest.raises(engine_setup.EngineDownloadError) as caught:
        engine_setup.install_stockfish(_client(handler), lambda done, total: None)

    # User-facing text is checked for structure only (TEST-PLAN (e)): the
    # error carries a message for the user.
    assert str(caught.value).strip()
    assert _files_under(_engine_dir(data_dir)) == []


# K2 and K4 API assumptions: `pick_asset(assets, system, machine, cpu_flags)`
# takes the release's asset list, `platform.system()` / `platform.machine()`
# names and the py-cpuinfo flags, and returns the chosen asset;
# `find_engine(settings)` returns the engine's path or None.
def _assets():
    return _release_json(_archives())["assets"]


ASSET_CASES = [
    ("Windows", "AMD64", ["sse4_1", "popcnt", "avx2"], "stockfish-windows-x86-64-avx2.zip"),
    ("Windows", "AMD64", ["sse4_1", "popcnt"], "stockfish-windows-x86-64-sse41-popcnt.zip"),
    ("Windows", "AMD64", [], "stockfish-windows-x86-64.zip"),
    ("Linux", "x86_64", ["sse4_1", "popcnt", "avx2"], "stockfish-ubuntu-x86-64-avx2.tar"),
    ("Linux", "x86_64", ["sse4_1", "popcnt"], "stockfish-ubuntu-x86-64-sse41-popcnt.tar"),
    ("Darwin", "x86_64", ["sse4_1", "popcnt", "avx2"], "stockfish-macos-x86-64-avx2.tar"),
    ("Darwin", "x86_64", [], "stockfish-macos-x86-64.tar"),
    ("Darwin", "arm64", [], "stockfish-macos-m1-apple-silicon.tar"),
]


def test_asset_choice():
    for system, machine, flags, expected in ASSET_CASES:
        chosen = engine_setup.pick_asset(_assets(), system, machine, flags)
        assert (system, machine, flags, chosen["name"]) == (system, machine, flags, expected)

    with pytest.raises(engine_setup.EngineAssetMissing) as caught:
        engine_setup.pick_asset(_assets(), "Linux", "aarch64", [])
    assert "Linux" in str(caught.value)
    assert "aarch64" in str(caught.value)


# Plan 072: the sf_19 release, one universal build per OS and arch (`.zip` or `.tar.gz`).
SF19_BASE = "https://github.com/official-stockfish/Stockfish/releases/download/sf_19"
SF19_STEMS = [
    ("stockfish-android-arm64-universal", ".tar.gz"),
    ("stockfish-android-armv7-neon", ".tar.gz"),
    ("stockfish-linux-arm64-universal", ".tar.gz"),
    ("stockfish-linux-riscv64-universal", ".tar.gz"),
    ("stockfish-linux-x86-64-universal", ".tar.gz"),
    ("stockfish-macos-universal", ".tar.gz"),
    ("stockfish-windows-arm64-universal", ".zip"),
    ("stockfish-windows-x86-64-universal", ".zip"),
]
ALL_FLAGS = [[], ["sse4_1", "popcnt"], ["sse4_1", "popcnt", "avx2"]]

SF19_CASES = [
    ("Windows", "AMD64", "stockfish-windows-x86-64-universal.zip"),
    ("Windows", "ARM64", "stockfish-windows-arm64-universal.zip"),
    ("Linux", "x86_64", "stockfish-linux-x86-64-universal.tar.gz"),
    ("Linux", "aarch64", "stockfish-linux-arm64-universal.tar.gz"),
    ("Darwin", "x86_64", "stockfish-macos-universal.tar.gz"),
    ("Darwin", "arm64", "stockfish-macos-universal.tar.gz"),
]


def _sf19_assets():
    return _release_json(_archives(SF19_STEMS, SF19_BASE))["assets"]


@pytest.mark.parametrize("system, machine, expected", SF19_CASES)
@pytest.mark.parametrize("flags", ALL_FLAGS)
def test_sf19_asset_choice(system, machine, expected, flags):
    chosen = engine_setup.pick_asset(_sf19_assets(), system, machine, flags)
    assert chosen["name"] == expected


def test_sf19_unknown_machine_is_missing():
    with pytest.raises(engine_setup.EngineAssetMissing) as caught:
        engine_setup.pick_asset(_sf19_assets(), "Linux", "mips", [])
    assert "Linux" in str(caught.value)
    assert "mips" in str(caught.value)


@pytest.mark.parametrize("system, machine, flags, legacy", [
    ("Windows", "AMD64", ["sse4_1", "popcnt", "avx2"], "stockfish-windows-x86-64-avx2.zip"),
    ("Windows", "AMD64", [], "stockfish-windows-x86-64.zip"),
    ("Linux", "x86_64", ["sse4_1", "popcnt"], "stockfish-ubuntu-x86-64-sse41-popcnt.tar"),
    ("Darwin", "arm64", [], "stockfish-macos-m1-apple-silicon.tar"),
    ("Darwin", "x86_64", ["sse4_1", "popcnt", "avx2"], "stockfish-macos-x86-64-avx2.tar"),
])
def test_universal_build_wins_over_per_cpu_builds(system, machine, flags, legacy):
    universal = {
        "Windows": ("stockfish-windows-x86-64-universal", ".zip"),
        "Linux": ("stockfish-linux-x86-64-universal", ".tar.gz"),
        "Darwin": ("stockfish-macos-universal", ".tar.gz"),
    }[system]
    assets = _release_json(_archives(ASSET_STEMS + [universal]))["assets"]
    # The old per-CPU build alone is still found; beside the universal one, the universal one wins.
    legacy_only = engine_setup.pick_asset(_assets(), system, machine, flags)
    assert legacy_only["name"] == legacy
    chosen = engine_setup.pick_asset(assets, system, machine, flags)
    assert chosen["name"] == universal[0] + universal[1]


@pytest.mark.parametrize("system, machine, expected", [
    ("Windows", "AMD64", "stockfish-windows-x86-64-universal.zip"),
    ("Linux", "x86_64", "stockfish-linux-x86-64-universal.tar.gz"),
    ("Darwin", "arm64", "stockfish-macos-universal.tar.gz"),
])
def test_install_from_sf19_release(data_dir, system, machine, expected):
    archives = _archives(SF19_STEMS, SF19_BASE)
    release = _release_json(archives)
    downloaded = []

    def handler(request):
        url = str(request.url)
        if url == RELEASE_URL:
            return httpx.Response(200, json=release)
        if url in archives:
            downloaded.append(url)
            body = archives[url]
            return httpx.Response(200, content=body, headers={"Content-Length": str(len(body))})
        return httpx.Response(404)

    engine_setup.install_stockfish(
        _client(handler), lambda done, total: None, system=system, machine=machine, cpu_flags=[]
    )

    assert downloaded == [f"{SF19_BASE}/{expected}"]
    engine = _engine_dir(data_dir) / engine_setup.ENGINE_NAME
    assert engine.read_bytes() == FAKE_BINARY
    assert os.access(engine, os.X_OK)
    assert [path.name for path in _files_under(_engine_dir(data_dir))] == [engine_setup.ENGINE_NAME]


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(FAKE_BINARY)
    path.chmod(0o755)
    return path


def test_configured_path_wins(data_dir, tmp_path):
    name = "stockfish.exe" if sys.platform == "win32" else "stockfish"
    downloaded = _executable(_engine_dir(data_dir) / name)
    configured = _executable(tmp_path / "custom" / name)

    settings = Settings.load()
    assert engine_setup.find_engine(settings) == downloaded

    settings.set("engine.path", str(configured))
    assert engine_setup.find_engine(settings) == configured

    settings.set("engine.path", str(tmp_path / "missing" / name))
    assert engine_setup.find_engine(settings) == downloaded
