"""Hash-pinned projects and atomic, cooperative local mutations."""

from __future__ import annotations

import io
import os
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, field_validator, model_validator

from .packages import (
    AssetPackage,
    CompositionError,
    Hash,
    Identifier,
    StrictModel,
    bounded_read,
    canonical,
    digest,
    read_json,
    validate_package,
)


MAX_PROJECT_BYTES = 512 * 1024 * 1024


class AssetRef(StrictModel):
    package_hash: Hash
    asset_id: Identifier
    version: str = Field(max_length=80)
    source_revision: int = Field(ge=0)
    rights_acknowledged: bool


class AudioRef(StrictModel):
    hash: Hash
    # The first profile accepts one local PCM WAV track starting at frame zero.
    format: Literal["wav.pcm"] = "wav.pcm"


class Layer(StrictModel):
    asset: Identifier
    clip: Identifier | None = None
    end_mode: Literal["hold", "loop"] = "hold"
    x: float = Field(default=0, ge=-1, le=1)
    y: float = Field(default=0, ge=-1, le=1)
    width: float = Field(default=1, gt=0, le=1)
    height: float = Field(default=1, gt=0, le=1)


class Scene(StrictModel):
    frames: int = Field(ge=1, le=18_000)
    color: str = Field(default="#FFFFFF", pattern=r"^#[0-9a-fA-F]{6}$")
    layers: list[Layer] = Field(default_factory=list, max_length=8)
    caption: str = Field(default="", max_length=280)

    @field_validator("caption")
    @classmethod
    def plain_caption(cls, value: str) -> str:
        if (
            any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "<" in value
            or ">" in value
        ):
            raise ValueError("Use one line of plain caption text without markup or controls.")
        return value


class Project(StrictModel):
    schema_name: Literal["ai-video-project/v1"] = Field(
        default="ai-video-project/v1", alias="schema"
    )
    title: str = Field(min_length=1, max_length=120)
    width: int = Field(default=640, ge=16, le=1920)
    height: int = Field(default=360, ge=16, le=1080)
    fps: int = Field(default=24, ge=4, le=60)
    assets: dict[Identifier, AssetRef] = Field(default_factory=dict, max_length=16)
    audio: AudioRef | None = None
    scenes: list[Scene] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def bounds(self):
        if self.width % 2 or self.height % 2:
            raise ValueError("H.264 output requires even canvas dimensions.")
        total = sum(scene.frames for scene in self.scenes)
        if total > self.fps * 300 or total * self.width * self.height > 2_000_000_000:
            raise ValueError("Production duration or pixel-frame budget exceeded.")
        return self

    def encoded(self) -> bytes:
        return canonical(self.model_dump(by_alias=True))


@contextmanager
def project_lock(root: Path):
    """Fail on concurrent writers; never steal a possibly active lock."""
    lock = root / ".composition.lock"
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise CompositionError(
            "Project is locked; verify no writer is running before recovery."
        ) from error
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        lock.unlink(missing_ok=True)


def atomic_write(path: Path, data: bytes) -> None:
    """Replace one owned file after flush; temporary files stay on the same volume."""
    descriptor, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def init_project(root: Path, title: str = "Untitled production") -> Project:
    plan = Project(title=title)
    # A new project must never reuse an existing user directory.
    root.mkdir(parents=True, exist_ok=False)
    (root / "assets").mkdir()
    (root / "media").mkdir()
    atomic_write(root / "project.json", plan.encoded())
    return plan


def load_project(root: Path) -> Project:
    try:
        value = read_json(bounded_read(root / "project.json", 2_000_000))
        if not isinstance(value, dict) or value.get("schema") != "ai-video-project/v1":
            raise CompositionError("Project must declare ai-video-project/v1 explicitly.")
        return Project.model_validate(value)
    except ValidationError as error:
        raise CompositionError("Invalid or unsupported project plan.") from error


def save_project(root: Path, plan: Project, expected_hash: str) -> None:
    with project_lock(root):
        current = bounded_read(root / "project.json", 2_000_000)
        if digest(current) != expected_hash:
            raise CompositionError("Project changed; reload before saving.")
        atomic_write(root / "project.json", plan.encoded())


def _store(root: Path, folder: str, name: str, data: bytes) -> None:
    directory = root / folder
    if directory.is_symlink() or not directory.is_dir():
        raise CompositionError("Project media directory is invalid.")
    target = directory / name
    if target.is_symlink():
        raise CompositionError("Stored media cannot be a symlink.")
    if target.exists():
        if bounded_read(target) != data:
            raise CompositionError("Existing immutable media is corrupt; refusing replacement.")
    else:
        atomic_write(target, data)


def import_asset(
    root: Path, source: Path, alias: str, *, acknowledge_rights: bool = False
) -> AssetRef:
    if acknowledge_rights is not True:
        raise CompositionError("Acknowledge usage rights explicitly before importing.")
    data = bounded_read(source)
    package = validate_package(data)
    asset = package.manifest.asset
    reference = AssetRef(
        package_hash=package.hash,
        asset_id=asset.id,
        version=asset.version,
        source_revision=asset.source_revision,
        rights_acknowledged=True,
    )
    with project_lock(root):
        plan = load_project(root)
        if alias in plan.assets and plan.assets[alias] != reference:
            raise CompositionError("Alias already pins a different publication; use a new alias.")
        # Validate aliases and asset-count limits before writing any media.
        value = plan.model_dump(by_alias=True)
        value["assets"][alias] = reference.model_dump()
        try:
            plan = Project.model_validate(value)
        except ValidationError as error:
            raise CompositionError("Invalid asset alias or project limit.") from error
        _store(root, "assets", f"{package.hash}.sketchasset", data)
        atomic_write(root / "project.json", plan.encoded())
    return reference


def validate_audio(data: bytes) -> dict:
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            if (
                audio.getcomptype() != "NONE"
                or audio.getnchannels() not in (1, 2)
                or audio.getsampwidth() not in (1, 2, 3, 4)
                or not 8000 <= audio.getframerate() <= 96000
                or not 0 < audio.getnframes() <= audio.getframerate() * 300
            ):
                raise CompositionError(
                    "Unsupported narration; use at most five minutes of PCM WAV."
                )
            expected = audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
            if len(audio.readframes(audio.getnframes())) != expected:
                raise CompositionError("Narration WAV is truncated.")
            return {
                "frames": audio.getnframes(),
                "rate": audio.getframerate(),
                "channels": audio.getnchannels(),
                "sample_width": audio.getsampwidth(),
            }
    except (wave.Error, EOFError, OSError) as error:
        raise CompositionError("Invalid PCM WAV narration.") from error


def import_audio(root: Path, source: Path) -> AudioRef:
    data = bounded_read(source)
    validate_audio(data)
    reference = AudioRef(hash=digest(data))
    with project_lock(root):
        plan = load_project(root)
        _store(root, "media", f"{reference.hash}.wav", data)
        plan.audio = reference
        atomic_write(root / "project.json", plan.encoded())
    return reference


def validate_project(root: Path) -> tuple[Project, dict[str, AssetPackage], bytes | None]:
    """Snapshot verified bytes; rendering never rereads live upstream sources."""
    plan = load_project(root)
    if not plan.scenes:
        raise CompositionError("Add at least one scene before rendering.")
    packages = {}
    total_bytes = 0
    for alias, reference in plan.assets.items():
        directory = root / "assets"
        if directory.is_symlink():
            raise CompositionError("Project assets directory cannot be a symlink.")
        data = bounded_read(directory / f"{reference.package_hash}.sketchasset")
        total_bytes += len(data)
        if total_bytes > MAX_PROJECT_BYTES:
            raise CompositionError("Project package-byte budget exceeded.")
        package = validate_package(data)
        asset = package.manifest.asset
        if (package.hash, asset.id, asset.version, asset.source_revision) != (
            reference.package_hash,
            reference.asset_id,
            reference.version,
            reference.source_revision,
        ):
            raise CompositionError("Pinned asset identity does not match stored publication.")
        if not reference.rights_acknowledged:
            raise CompositionError("Asset usage rights have not been acknowledged.")
        packages[alias] = package
    for scene in plan.scenes:
        for layer in scene.layers:
            if layer.asset not in packages:
                raise CompositionError("Scene references an unknown asset.")
            manifest = packages[layer.asset].manifest
            if layer.clip is not None and layer.clip not in {clip.id for clip in manifest.clips}:
                raise CompositionError("Scene references an unknown or unsupported motion clip.")
            if layer.clip is None and layer.end_mode != "hold":
                raise CompositionError("Static assets do not have a loop action.")
    audio_data = None
    if plan.audio:
        if (root / "media").is_symlink():
            raise CompositionError("Project media directory cannot be a symlink.")
        audio_data = bounded_read(root / "media" / f"{plan.audio.hash}.wav")
        if digest(audio_data) != plan.audio.hash:
            raise CompositionError("Narration hash mismatch.")
        info = validate_audio(audio_data)
        if info["frames"] * plan.fps > sum(scene.frames for scene in plan.scenes) * info["rate"]:
            raise CompositionError(
                "Narration is longer than the timeline; trim it explicitly first."
            )
    return plan, packages, audio_data
