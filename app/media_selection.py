"""Opt-in, caller-pinned Windows media executables; never downloads or installs tools.

The default installed/source behavior is unchanged when AI_VIDEO_MEDIA_CONFIG is absent,
unless a future external-media launcher explicitly requires pinned tools in its process.
A configured pair is an explicit user trust decision, not vendor authentication,
license clearance, DLL closure, or a guarantee against concurrent hostile mutation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


CONFIG_ENV = "AI_VIDEO_MEDIA_CONFIG"
# Process-local guard reserved for the future external-media distribution launcher.
REQUIRED_ENV = "AI_VIDEO_REQUIRE_PINNED_MEDIA"
CONFIG_SCHEMA = "ai-video-media-selection/v1"
MAX_CONFIG_BYTES = 8192
MAX_EXECUTABLE_BYTES = 1024**3
MEDIA_NAMES = ("ffmpeg", "ffprobe")


class MediaSelectionError(ValueError):
    """Configured media selection is incomplete, unsafe, or no longer matches its pin."""


def _pairs_unique(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise MediaSelectionError("Media configuration contains duplicate keys.")
        result[key] = value
    return result


def _ordinary_absolute_file(raw: str, kind: str) -> Path:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 1024
        or "\x00" in raw
        or ".." in raw.replace("\\", "/").split("/")
    ):
        raise MediaSelectionError(f"{kind} requires a bounded absolute local path.")
    path = Path(raw)
    if not path.is_absolute() or (
        sys.platform == "win32"
        and (re.fullmatch("[A-Za-z]:", path.drive) is None or ":" in raw[2:])
    ):
        raise MediaSelectionError(f"{kind} requires a local absolute drive path.")
    # Check lexical ancestry before canonicalization: symlinks and NTFS junctions
    # are never silently followed to another executable.
    for ancestor in (*reversed(path.parents), path):
        try:
            info = ancestor.lstat()
        except OSError as error:
            raise MediaSelectionError(f"{kind} is unavailable.") from error
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise MediaSelectionError(f"{kind} cannot traverse links or reparse points.")
        expected = stat.S_ISREG if ancestor == path else stat.S_ISDIR
        if not expected(info.st_mode):
            raise MediaSelectionError(f"{kind} must use ordinary files and directories.")
    try:
        return path.resolve(strict=True)
    except OSError as error:
        raise MediaSelectionError(f"{kind} changed during path validation.") from error


def _x64_pe(path: Path, name: str) -> None:
    try:
        with path.open("rb") as stream:
            header = stream.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                raise MediaSelectionError(f"{name} must be a Windows x64 executable.")
            offset = int.from_bytes(header[60:64], "little")
            if not 64 <= offset <= min(path.stat().st_size - 6, 1024 * 1024):
                raise MediaSelectionError(f"{name} has an invalid Windows PE header.")
            stream.seek(offset)
            if stream.read(6) != b"PE\0\0\x64\x86":
                raise MediaSelectionError(f"{name} must be a Windows x64 executable.")
    except OSError as error:
        raise MediaSelectionError(f"{name} could not be inspected.") from error


def _sha256(path: Path, name: str, check: Callable[[], None] | None = None) -> str:
    try:
        size = path.stat().st_size
        if not 0 < size <= MAX_EXECUTABLE_BYTES:
            raise MediaSelectionError(f"{name} exceeds its executable byte budget.")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while True:
                if check is not None:
                    check()
                block = stream.read(1024 * 1024)
                if check is not None:
                    check()
                if not block:
                    break
                digest.update(block)
        if path.stat().st_size != size:
            raise MediaSelectionError(f"{name} changed during inspection.")
        return digest.hexdigest()
    except OSError as error:
        raise MediaSelectionError(f"{name} could not be inspected.") from error


def configured_media(
    *, check: Callable[[], None] | None = None
) -> dict[str, tuple[Path, str]] | None:
    """Read and reverify both user-selected executables for each media invocation.

    Returned paths are absolute; callers must never report them in public receipts.
    The expected SHA-256 values are caller-approved identities, not a trust list.
    """
    raw = os.environ.get(CONFIG_ENV)
    if raw is None:
        if os.environ.get(REQUIRED_ENV) == "1":
            raise MediaSelectionError(
                "Pinned local media selection is required; set AI_VIDEO_MEDIA_CONFIG."
            )
        return None
    if check is not None:
        check()
    if sys.platform != "win32":
        raise MediaSelectionError("Pinned local media selection currently requires Windows.")
    config = _ordinary_absolute_file(raw, "Media configuration")
    try:
        if not 0 < config.stat().st_size <= MAX_CONFIG_BYTES:
            raise MediaSelectionError("Media configuration exceeds its byte budget.")
        parsed = json.loads(config.read_bytes(), object_pairs_hook=_pairs_unique)
    except (OSError, UnicodeError, ValueError) as error:
        if isinstance(error, MediaSelectionError):
            raise
        raise MediaSelectionError("Media configuration is missing or invalid JSON.") from error
    if not isinstance(parsed, dict) or set(parsed) != {"schema", *MEDIA_NAMES}:
        raise MediaSelectionError("Media configuration requires its schema and exact tool pair.")
    if parsed["schema"] != CONFIG_SCHEMA:
        raise MediaSelectionError("Unsupported media configuration schema.")
    selected: dict[str, tuple[Path, str]] = {}
    for name in MEDIA_NAMES:
        item = parsed[name]
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise MediaSelectionError(f"{name} requires a path and SHA-256 pin.")
        expected = item["sha256"]
        if not isinstance(expected, str) or re.fullmatch("[0-9a-f]{64}", expected) is None:
            raise MediaSelectionError(f"{name} requires a lowercase SHA-256 pin.")
        path = _ordinary_absolute_file(item["path"], name)
        if path.name.casefold() != name + ".exe":
            raise MediaSelectionError(f"{name} executable name is incorrect.")
        _x64_pe(path, name)
        selected[name] = (path, expected)
    if selected["ffmpeg"][0].parent != selected["ffprobe"][0].parent:
        raise MediaSelectionError("FFmpeg and FFprobe must share one local tool directory.")
    # Both bounded files are rehashed on every invocation. Hashing is independent;
    # join both workers before returning any executable to a caller.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="media-pins") as pool:
        hashes = {
            name: pool.submit(_sha256, path, name, check) for name, (path, _) in selected.items()
        }
        for name, (_, expected) in selected.items():
            if hashes[name].result() != expected:
                raise MediaSelectionError(f"{name} executable SHA-256 does not match its pin.")
    if check is not None:
        check()
    return selected


def media_command(arguments: list[str], *, check: Callable[[], None] | None = None) -> list[str]:
    """Resolve media aliases, rejecting caller PATH overrides in configured mode."""
    if not arguments:
        return arguments
    original = arguments[0]
    basename = Path(original).name.casefold()
    name = basename.removesuffix(".exe")
    if name not in MEDIA_NAMES:
        return arguments
    selected = configured_media(check=check)
    if selected is None:
        return arguments
    if original.casefold() not in (name, name + ".exe"):
        raise MediaSelectionError("Configured media tools reject executable path overrides.")
    return [str(selected[name][0]), *arguments[1:]]


def media_pins(*, check: Callable[[], None] | None = None) -> dict[str, str] | None:
    selected = configured_media(check=check)
    return None if selected is None else {name: selected[name][1] for name in MEDIA_NAMES}
