"""Explicit caller-owned, byte-budgeted storage for verified scene artifacts.

The budget counts logical regular-file bytes, including manifests and pending writes.
One exclusive lock serializes users; a leftover lock requires caller intervention.
Entries are evicted by ascending key, never by timestamps or enumeration order.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import TracebackType
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from app.composition.packages import (
    MAX_METADATA_BYTES,
    CompositionError,
    Hash,
    StrictModel,
    canonical,
    digest,
    read_json,
)
from app.media_runtime import check_stop


CACHE_REVISION = 1
MAX_CACHE_ENTRIES = 4096
COPY_CHUNK_BYTES = 1024 * 1024
_KEY = re.compile(r"[0-9a-f]{64}\Z")
_ROOT = canonical({"schema": "ai-video-scene-cache-root/v1", "revision": CACHE_REVISION})
_FILES = {"manifest.json", "artifact.json", "video.mp4"}


class CacheFileIdentity(StrictModel):
    sha256: Hash
    size: Annotated[int, Field(ge=0)]


class CacheFiles(StrictModel):
    artifact: CacheFileIdentity = Field(alias="artifact.json")
    video: CacheFileIdentity = Field(alias="video.mp4")


class CacheManifest(StrictModel):
    schema_name: Literal["ai-video-scene-cache/v1"] = Field(alias="schema")
    revision: Literal[1]
    key: Hash
    files: CacheFiles


def cache_schema() -> dict:
    return CacheManifest.model_json_schema(by_alias=True)


@dataclass(frozen=True)
class CacheEntry:
    video: Path
    artifact: dict


def safe_ancestry(path: Path) -> Path:
    """Check lexical ancestry before resolving so links cannot disappear in resolve()."""
    if ".." in path.parts:
        raise CompositionError("Scene cache paths must not contain parent traversal.")
    path = Path(os.path.abspath(path))
    for current in (*reversed(path.parents), path):
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise CompositionError("Scene cache paths must not traverse links or reparse points.")
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise CompositionError("Scene cache ancestry must contain ordinary directories.")
        if current == path and not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise CompositionError("Scene cache paths must be ordinary files or directories.")
    # Preserve the rejection above, then normalize ordinary Windows short-name
    # aliases so callers compare the same physical ancestry consistently.
    return path.resolve()


class SceneCache:
    def __init__(
        self,
        root: Path,
        max_bytes: int,
        *,
        deadline: float,
        cancel_file: Path | None = None,
    ):
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < len(_ROOT):
            raise CompositionError(
                "Scene cache requires an explicit sufficient integer byte budget."
            )
        self.root = safe_ancestry(root)
        self.max_bytes = max_bytes
        self.deadline = deadline
        self.cancel_file = cancel_file
        self._locked = False
        self._evicted: list[str] = []

    def _stop(self) -> None:
        check_stop(self.deadline, self.cancel_file)

    def _require_lock(self) -> None:
        if not self._locked:
            raise CompositionError("Scene cache must be used within its exclusive context.")
        self._stop()
        safe_ancestry(self.root)

    def _regular(self, path: Path) -> os.stat_result:
        safe_ancestry(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CompositionError("Scene cache content must be ordinary unlinked regular files.")
        return info

    def _children(self, path: Path, maximum: int) -> list[Path]:
        self._stop()
        safe_ancestry(path)
        with os.scandir(path) as entries:
            children = [Path(entry.path) for entry in islice(entries, maximum + 1)]
        if len(children) > maximum:
            raise CompositionError("Scene cache exceeds its bounded entry count.")
        return sorted(children, key=lambda item: item.name)

    def _entry_files(self, path: Path) -> list[Path]:
        safe_ancestry(path)
        if not path.is_dir():
            raise CompositionError("Scene cache entry must be an ordinary directory.")
        files = self._children(path, len(_FILES))
        for file in files:
            self._stop()
            if file.name not in _FILES:
                raise CompositionError("Scene cache contains unowned entry content.")
            self._regular(file)
        return files

    def _remove_entry(self, path: Path) -> None:
        # Never recurse or follow a directory supplied by cache content.
        if path.parent != self.root or not (
            _KEY.fullmatch(path.name)
            or (path.name.startswith(".pending-") and _KEY.fullmatch(path.name[9:]))
        ):
            raise CompositionError("Scene cache cleanup target is not an owned entry.")
        files = self._entry_files(path)
        for file in files:
            self._stop()
            self._regular(file)
            file.unlink()
        path.rmdir()

    def _read(self, path: Path, maximum: int = MAX_METADATA_BYTES) -> bytes:
        self._stop()
        if self._regular(path).st_size > maximum:
            raise CompositionError("Scene cache metadata exceeds its byte bound.")
        with path.open("rb") as stream:
            data = stream.read(maximum + 1)
        self._stop()
        if len(data) > maximum:
            raise CompositionError("Scene cache metadata exceeds its byte bound.")
        return data

    def _identity(self, path: Path) -> dict:
        self._stop()
        info = self._regular(path)
        if info.st_size > self.max_bytes:
            raise CompositionError("Scene cache file exceeds the configured byte budget.")
        sha256 = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            while True:
                self._stop()
                chunk = stream.read(COPY_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > self.max_bytes:
                    raise CompositionError("Scene cache file grew beyond the byte budget.")
                sha256.update(chunk)
        if size != info.st_size:
            raise CompositionError("Scene cache content changed while it was read.")
        return {"sha256": sha256.hexdigest(), "size": size}

    def _inventory(self) -> tuple[int, list[Path]]:
        total = 0
        entries = []
        for child in self._children(self.root, MAX_CACHE_ENTRIES + 2):
            self._stop()
            if child.name in {"root.json", ".lock"}:
                total += self._regular(child).st_size
            elif _KEY.fullmatch(child.name) or (
                child.name.startswith(".pending-") and _KEY.fullmatch(child.name[9:])
            ):
                total += sum(self._regular(file).st_size for file in self._entry_files(child))
                if _KEY.fullmatch(child.name):
                    entries.append(child)
            else:
                raise CompositionError("Scene cache contains unowned root content.")
        return total, entries

    def _make_room(self, needed: int) -> None:
        if needed + len(_ROOT) > self.max_bytes:
            raise CompositionError("Scene artifact exceeds the configured cache byte budget.")
        total, entries = self._inventory()
        count = len(entries)
        for entry in entries:
            if total + needed <= self.max_bytes and count + bool(needed) <= MAX_CACHE_ENTRIES:
                break
            size = sum(self._regular(file).st_size for file in self._entry_files(entry))
            self._remove_entry(entry)
            self._evicted.append(entry.name)
            total -= size
            count -= 1
        if total + needed > self.max_bytes:
            raise CompositionError("Scene cache cannot satisfy the configured byte budget.")

    def __enter__(self) -> SceneCache:
        self._stop()
        safe_ancestry(self.root)
        self.root.mkdir(exist_ok=True)
        safe_ancestry(self.root)
        marker = self.root / "root.json"
        if marker.exists():
            if self._read(marker) != _ROOT:
                raise CompositionError("Scene cache root schema/revision mismatch.")
        elif self._children(self.root, MAX_CACHE_ENTRIES + 2):
            raise CompositionError(
                "Existing scene cache root is not an empty caller-owned directory."
            )
        try:
            with (self.root / ".lock").open("xb"):
                pass
        except FileExistsError as error:
            raise CompositionError(
                "Scene cache is busy; stale locks require caller intervention."
            ) from error
        self._locked = True
        try:
            if not marker.exists():
                self._write(marker, _ROOT)
            # A recognized staging directory is never a hit. Clean it deterministically
            # only while holding the lock and only when every child is an owned file.
            for child in self._children(self.root, MAX_CACHE_ENTRIES + 2):
                if child.name.startswith(".pending-") and _KEY.fullmatch(child.name[9:]):
                    self._remove_entry(child)
            self._make_room(0)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._locked:
            self._locked = False
            self._regular(self.root / ".lock")
            (self.root / ".lock").unlink()

    def _key(self, key: str) -> Path:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise CompositionError("Scene cache key must be a lowercase SHA-256 identity.")
        return self.root / key

    def lookup(self, key: str) -> tuple[CacheEntry | None, str]:
        self._require_lock()
        entry = self._key(key)
        if not entry.exists():
            return None, "absent"
        self._entry_files(entry)
        try:
            raw = read_json(self._read(entry / "manifest.json"))
            if isinstance(raw, dict) and (
                raw.get("schema") != "ai-video-scene-cache/v1"
                or raw.get("revision") != CACHE_REVISION
            ):
                return None, "schema-mismatch"
            manifest = CacheManifest.model_validate(raw)
            if manifest.key != key:
                return None, "corrupt"
            artifact_bytes = self._read(entry / "artifact.json")
            if manifest.files.artifact.model_dump() != {
                "sha256": digest(artifact_bytes),
                "size": len(artifact_bytes),
            } or manifest.files.video.model_dump() != self._identity(entry / "video.mp4"):
                return None, "corrupt"
            artifact = read_json(artifact_bytes)
            if not isinstance(artifact, dict) or canonical(artifact) != artifact_bytes:
                return None, "corrupt"
            return CacheEntry(entry / "video.mp4", artifact), "hit"
        except (CompositionError, ValidationError, FileNotFoundError):
            return None, "corrupt"

    def discard(self, key: str) -> None:
        self._require_lock()
        path = self._key(key)
        if path.exists():
            self._remove_entry(path)

    def _write(self, path: Path, data: bytes) -> None:
        self._stop()
        with path.open("xb") as stream:
            for offset in range(0, len(data), COPY_CHUNK_BYTES):
                self._stop()
                stream.write(data[offset : offset + COPY_CHUNK_BYTES])
            stream.flush()
            os.fsync(stream.fileno())

    def store(self, key: str, artifact: dict, video: Path) -> dict:
        self._require_lock()
        entry = self._key(key)
        artifact_bytes = canonical(artifact)
        if len(artifact_bytes) > MAX_METADATA_BYTES:
            raise CompositionError("Scene artifact metadata exceeds its byte bound.")
        video_identity = self._identity(video)
        manifest = CacheManifest.model_validate(
            {
                "schema": "ai-video-scene-cache/v1",
                "revision": CACHE_REVISION,
                "key": key,
                "files": {
                    "artifact.json": {
                        "sha256": digest(artifact_bytes),
                        "size": len(artifact_bytes),
                    },
                    "video.mp4": video_identity,
                },
            }
        )
        manifest_bytes = canonical(manifest.model_dump(by_alias=True))
        needed = len(manifest_bytes) + len(artifact_bytes) + video_identity["size"]
        if needed + len(_ROOT) > self.max_bytes:
            raise CompositionError("Scene artifact exceeds the configured cache byte budget.")
        if entry.exists():
            raise CompositionError(
                "Scene cache key already exists; discard invalid entries explicitly."
            )
        self._make_room(needed)
        pending = self.root / f".pending-{key}"
        pending.mkdir()
        try:
            self._write(pending / "artifact.json", artifact_bytes)
            self._stop()
            observed = hashlib.sha256()
            copied = 0
            self._regular(video)
            with video.open("rb") as source, (pending / "video.mp4").open("xb") as target:
                while True:
                    self._stop()
                    chunk = source.read(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > video_identity["size"]:
                        raise CompositionError("Scene artifact changed during cache publication.")
                    observed.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if {"sha256": observed.hexdigest(), "size": copied} != video_identity:
                raise CompositionError("Scene artifact changed during cache publication.")
            self._write(pending / "manifest.json", manifest_bytes)
            self._stop()
            pending.rename(entry)
            return {**self.stats(), "entry_bytes": needed, "evicted_keys": list(self._evicted)}
        except BaseException:
            # Cancellation must not prevent removal of this operation's pending files.
            # Do not use recursive deletion: unsafe/unrecognized content fails closed.
            original_deadline, original_cancel = self.deadline, self.cancel_file
            self.deadline, self.cancel_file = float("inf"), None
            try:
                if pending.exists():
                    self._remove_entry(pending)
            finally:
                self.deadline, self.cancel_file = original_deadline, original_cancel
            raise

    def stats(self) -> dict:
        self._require_lock()
        total, entries = self._inventory()
        return {"bytes": total, "max_bytes": self.max_bytes, "entries": len(entries)}
