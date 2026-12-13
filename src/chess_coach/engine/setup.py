"""Finding and installing Stockfish.

The engine is the official Stockfish release from GitHub, downloaded at run
time into `<data>/engine/` (D-02, B-50); the `engine.path` setting overrides it.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

from chess_coach import paths
from chess_coach.settings import Settings
from chess_coach.sources.http import HttpError, PoliteClient, RateLimited

RELEASE_URL = "https://api.github.com/repos/official-stockfish/Stockfish/releases/latest"
ENGINE_DIR = "engine"
ENGINE_NAME = "stockfish.exe" if sys.platform == "win32" else "stockfish"
ARCHIVE_TYPES = (".zip", ".tar.gz", ".tar")

# Release asset names come in two schemes:
# - from sf_19, one build per OS and arch: `stockfish-<os>-<arch>-universal`
#   (macOS: `stockfish-macos-universal`), packed as `.zip` or `.tar.gz`;
# - before it, one build per CPU: `stockfish-<os>-x86-64[-avx2|-sse41-popcnt]`
#   and `stockfish-macos-*apple-silicon`, packed as `.zip` or `.tar`, with
#   `ubuntu` as the Linux name.
_UNIVERSAL_OS_NAMES = {"windows": "windows", "linux": "linux", "darwin": "macos"}
_LEGACY_OS_NAMES = {"windows": "windows", "linux": "ubuntu", "darwin": "macos"}
_X86_MACHINES = {"amd64", "x86_64", "x64", "i686-64"}
_ARM_MACHINES = {"arm64", "aarch64"}
_RISCV_MACHINES = {"riscv64"}


class EngineAssetMissing(LookupError):
    """The release has no Stockfish build for this OS and CPU."""

    def __init__(self, system: str, machine: str):
        super().__init__(f"no Stockfish build for {system} on {machine}; set engine.path to an engine you installed")
        self.system = system
        self.machine = machine


class EngineDownloadError(RuntimeError):
    """The release could not be read or the engine could not be downloaded."""


def engine_dir() -> Path:
    return paths.data_dir() / ENGINE_DIR


def _usable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_engine(settings: Settings) -> Path | None:
    """`engine.path` when it names an executable file, else the downloaded engine, else None."""
    configured = str(settings.get("engine.path")).strip()
    if configured and _usable(Path(configured)):
        return Path(configured)
    downloaded = engine_dir() / ENGINE_NAME
    return downloaded if _usable(downloaded) else None


def _stem(name: str) -> str | None:
    for extension in ARCHIVE_TYPES:
        if name.endswith(extension):
            return name[: -len(extension)]
    return None


def _universal_stems(system: str, arch: str) -> list[str]:
    """The sf_19 universal build names for the OS and (lower-case) machine."""
    os_name = _UNIVERSAL_OS_NAMES.get(system.lower())
    if os_name == "macos":
        return ["stockfish-macos-universal"] if arch in _X86_MACHINES | _ARM_MACHINES else []
    if os_name is None:
        return []
    if arch in _X86_MACHINES:
        return [f"stockfish-{os_name}-x86-64-universal"]
    if arch in _ARM_MACHINES:
        return [f"stockfish-{os_name}-arm64-universal"]
    if arch in _RISCV_MACHINES:
        return [f"stockfish-{os_name}-riscv64-universal"]
    return []


def pick_asset(assets: Iterable[dict], system: str, machine: str, cpu_flags: Iterable[str]) -> dict:
    """The release asset for the OS (`platform.system()`), machine and CPU flags (py-cpuinfo)."""
    by_stem = {_stem(str(asset.get("name", ""))): asset for asset in assets}
    by_stem.pop(None, None)
    arch = machine.lower()
    flags = set(cpu_flags)
    wanted = _universal_stems(system, arch)
    os_name = _LEGACY_OS_NAMES.get(system.lower())
    if os_name == "macos" and arch in _ARM_MACHINES:
        wanted += [stem for stem in by_stem if stem.startswith("stockfish-macos-") and stem.endswith("apple-silicon")]
    elif os_name is not None and arch in _X86_MACHINES:
        base = f"stockfish-{os_name}-x86-64"
        if "avx2" in flags:
            wanted.append(f"{base}-avx2")
        if {"sse4_1", "popcnt"} <= flags:
            wanted.append(f"{base}-sse41-popcnt")
        wanted.append(base)
    for stem in wanted:
        if stem in by_stem:
            return by_stem[stem]
    raise EngineAssetMissing(system, machine)


def _cpu_flags() -> list[str]:
    import cpuinfo

    return list(cpuinfo.get_cpu_info().get("flags", []))


def _release(client: PoliteClient) -> dict:
    try:
        data = client.get(RELEASE_URL, headers={"Accept": "application/vnd.github+json"}).json()
    except HttpError as error:
        if error.status in (403, 429) and error.headers.get("X-RateLimit-Remaining") == "0":
            raise EngineDownloadError(
                "GitHub's limit of requests without an account is used up; try again later"
            ) from None
        raise EngineDownloadError(f"the Stockfish release could not be read: {error}") from None
    except (RateLimited, httpx.HTTPError) as error:
        raise EngineDownloadError(f"the Stockfish release could not be read: {error}") from None
    except ValueError as error:
        raise EngineDownloadError(f"the Stockfish release could not be read: unreadable answer ({error})") from None
    if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
        raise EngineDownloadError("the Stockfish release lists no files")
    return data


def _download(client: PoliteClient, asset: dict, target: Path, progress: Callable[[int, int], Any]) -> None:
    url = str(asset.get("browser_download_url", ""))
    size = asset.get("size") if isinstance(asset.get("size"), int) else 0
    try:
        with client.stream(url) as response, open(target, "wb") as handle:
            total = size or int(response.headers.get("Content-Length") or 0)
            done = 0
            progress(done, total)
            for chunk in response.iter_bytes():
                handle.write(chunk)
                done += len(chunk)
                progress(done, max(total, done))
    except (HttpError, RateLimited, httpx.HTTPError) as error:
        raise EngineDownloadError(f"the Stockfish download failed: {error}; try again") from None
    if total and done != total:
        raise EngineDownloadError(f"the Stockfish download stopped at {done} of {total} bytes; try again")


def _extract(archive: Path, stem: str, target: Path) -> None:
    """Copy the engine binary out of the archive (never extracting other paths)."""
    names = (stem, stem + ".exe")
    try:
        if zipfile.is_zipfile(archive):
            with zipfile.ZipFile(archive) as bundle:
                member = next((m for m in bundle.infolist() if not m.is_dir() and m.filename.rsplit("/", 1)[-1] in names), None)
                if member is None:
                    raise EngineDownloadError(f"the archive {archive.name} holds no {stem}")
                with bundle.open(member) as source, open(target, "wb") as handle:
                    shutil.copyfileobj(source, handle)
        else:
            with tarfile.open(archive) as bundle:
                member = next((m for m in bundle.getmembers() if m.isfile() and m.name.rsplit("/", 1)[-1] in names), None)
                if member is None:
                    raise EngineDownloadError(f"the archive {archive.name} holds no {stem}")
                source = bundle.extractfile(member)
                with source, open(target, "wb") as handle:
                    shutil.copyfileobj(source, handle)
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as error:
        raise EngineDownloadError(f"the Stockfish archive could not be unpacked: {error}") from None
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def install_stockfish(
    client: PoliteClient,
    progress: Callable[[int, int], Any] = lambda done, total: None,
    system: str | None = None,
    machine: str | None = None,
    cpu_flags: Iterable[str] | None = None,
) -> Path:
    """Download the latest Stockfish for this computer into `<data>/engine/`; return its path.

    `progress(done, total)` gets the bytes downloaded. Nothing is left in
    `<data>/engine/` unless the whole engine was unpacked.
    """
    system = system or platform.system()
    machine = machine or platform.machine()
    release = _release(client)
    flags = cpu_flags if cpu_flags is not None else _cpu_flags()
    asset = pick_asset(release["assets"], system, machine, flags)
    stem = _stem(str(asset["name"]))
    data = paths.data_dir()
    # Work in a scratch folder next to engine/, so a failure there leaves engine/ as it was.
    work = Path(tempfile.mkdtemp(prefix="engine-download-", dir=data))
    try:
        archive = work / str(asset["name"])
        _download(client, asset, archive, progress)
        binary = work / ENGINE_NAME
        _extract(archive, stem, binary)
        folder = engine_dir()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / ENGINE_NAME
        os.replace(binary, target)
        return target
    finally:
        shutil.rmtree(work, ignore_errors=True)
