"""Bounded consumer of the pinned Predictive Sketchbook asset-package/v1 contract."""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import stat
import warnings
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


PRODUCER_REVISION = "unconfigured"
MAX_PACKAGE_BYTES = 128 * 1024 * 1024
MAX_METADATA_BYTES = 2_000_000
MAX_IMAGE_PIXELS = 4_194_304
MAX_PACKAGE_PIXELS = 134_217_728
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CompositionError(ValueError):
    """Invalid, unsupported or unsafe production input."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def read_json(data: bytes) -> object:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise CompositionError("Duplicate JSON key.")
            result[key] = value
        return result

    def constant(_):
        raise CompositionError("Non-finite JSON number.")

    if len(data) > MAX_METADATA_BYTES:
        raise CompositionError("Metadata exceeds the consumer limit.")
    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, float) and not math.isfinite(item):
                raise CompositionError("Non-finite JSON number.")
            if isinstance(item, str):
                item.encode("utf-8", errors="strict")
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
        return value
    except (ValueError, UnicodeError, RecursionError) as error:
        raise CompositionError("Invalid JSON metadata.") from error


def bounded_read(path: Path, limit: int = MAX_PACKAGE_BYTES) -> bytes:
    if not path.is_file() or path.is_symlink():
        raise CompositionError("Expected a regular, non-symlink file.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CompositionError("File exceeds the consumer limit.")
    return data


class PackageAsset(StrictModel):
    id: Identifier
    name: str = Field(min_length=1, max_length=120)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$", max_length=80)
    asset_class: Literal["character.2d", "prop.2d", "background.2d", "diagram.2d"] = Field(
        alias="class"
    )
    representation: Literal["static.rgba", "flipbook.rgba"]
    source_revision: int = Field(ge=0)


class Coordinates(StrictModel):
    origin: Literal["top-left"]
    x_direction: Literal["right"]
    y_direction: Literal["down"]
    units: Literal["normalized"]


class AnchorPoint(StrictModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)


class Exposure(StrictModel):
    hash: Hash
    ticks: int = Field(ge=1, le=600)


class PackageClip(StrictModel):
    id: Identifier
    name: str = Field(min_length=1, max_length=120)
    fps: int = Field(ge=4, le=60)
    frames: list[Exposure] = Field(min_length=1, max_length=600)
    entry_state: str = Field(max_length=80)
    exit_state: str = Field(max_length=80)
    loop_requested: bool


class Semantics(StrictModel):
    depiction: Literal["fictional", "decorative", "schematic", "technical"]
    technical_review: Literal["not_verified"]
    source_notes: str = Field(max_length=8000)


class Rights(StrictModel):
    status: Literal["pending", "user_reviewed"]
    publication_acknowledged: bool

    @model_validator(mode="after")
    def acknowledged(self):
        if not self.publication_acknowledged:
            raise ValueError("Package publication was not acknowledged.")
        return self


class AssetManifest(StrictModel):
    schema_name: Literal["asset-package/v1"] = Field(alias="schema")
    contract_status: Literal["proposed; consumer conformance required"]
    asset: PackageAsset
    capabilities: list[Literal["transform.2d", "clip.play"]] = Field(min_length=1, max_length=2)
    coordinates: Coordinates
    anchor_hash: Hash
    anchors: list[AnchorPoint] = Field(max_length=24)
    clips: list[PackageClip] = Field(max_length=64)
    semantics: Semantics
    rights: Rights
    integrity: Literal["files.json"]
    provenance: Literal["provenance.json"]

    @model_validator(mode="after")
    def consistent(self):
        expected = {"transform.2d"} | ({"clip.play"} if self.clips else set())
        if set(self.capabilities) != expected or len(set(self.capabilities)) != len(
            self.capabilities
        ):
            raise ValueError("Capabilities must exactly match the media.")
        representation = "flipbook.rgba" if self.clips else "static.rgba"
        if self.asset.representation != representation:
            raise ValueError("Representation does not match the clips.")
        if len({clip.id for clip in self.clips}) != len(self.clips):
            raise ValueError("Duplicate clip identifier.")
        if len({point.name for point in self.anchors}) != len(self.anchors):
            raise ValueError("Duplicate anchor name.")
        if any(sum(frame.ticks for frame in clip.frames) > 3600 for clip in self.clips):
            raise ValueError("Clip exposure budget exceeded.")
        return self


class FileRecord(StrictModel):
    sha256: Hash
    size: int = Field(ge=0, le=MAX_PACKAGE_BYTES)


class Provenance(StrictModel):
    records: list[dict]
    private_details_included: bool


@dataclass(frozen=True)
class AssetPackage:
    hash: str
    manifest: AssetManifest
    files: dict[str, bytes]

    def image(self, media_hash: str) -> Image.Image:
        return read_png(self.files[f"media/{media_hash}.png"])


def read_png(data: bytes) -> Image.Image:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CompositionError("Packaged media must actually be PNG.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
                    raise CompositionError("Only single-frame PNG media is supported.")
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise CompositionError("Image exceeds the consumer pixel limit.")
                image.verify()
            decoded = Image.open(io.BytesIO(data))
            with decoded:
                return decoded.convert("RGBA")
    except (
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise CompositionError("Invalid PNG media.") from error


def validate_package(data: bytes) -> AssetPackage:
    """Validate before any filesystem mutation. Never extract archive-provided paths."""
    if len(data) > MAX_PACKAGE_BYTES:
        raise CompositionError("Package exceeds 128 MiB consumer limit.")
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 1500 or sum(entry.file_size for entry in entries) > MAX_PACKAGE_BYTES:
                raise CompositionError("Expanded package exceeds consumer limits.")
            for entry in entries:
                name = entry.filename
                allowed = name in {"manifest.json", "files.json", "provenance.json"}
                allowed = allowed or re.fullmatch(r"media/[0-9a-f]{64}\.png", name) is not None
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    not allowed
                    or name in files
                    or entry.is_dir()
                    or mode not in (0, stat.S_IFREG)
                    or entry.flag_bits & 1
                    or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                ):
                    raise CompositionError("Unsafe, duplicate or unsupported archive member.")
                if name.endswith(".json") and entry.file_size > MAX_METADATA_BYTES:
                    raise CompositionError("Oversized package metadata.")
                with archive.open(entry) as stream:
                    content = stream.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise CompositionError("Archive size mismatch.")
                files[name] = content
        manifest = AssetManifest.model_validate(read_json(files["manifest.json"]))
        Provenance.model_validate(read_json(files["provenance.json"]))
        index = read_json(files["files.json"])
        if not isinstance(index, dict) or set(index) != set(files) - {"files.json"}:
            raise CompositionError("Package index does not match its contents.")
        for name, value in index.items():
            record = FileRecord.model_validate(value)
            if record.sha256 != digest(files[name]) or record.size != len(files[name]):
                raise CompositionError("Package integrity check failed.")
        referenced = {manifest.anchor_hash}
        referenced.update(frame.hash for clip in manifest.clips for frame in clip.frames)
        if {name for name in files if name.startswith("media/")} != {
            f"media/{key}.png" for key in referenced
        }:
            raise CompositionError("Media must exactly match manifest references.")
        dimensions = {}
        total_pixels = 0
        for key in sorted(referenced):
            content = files[f"media/{key}.png"]
            if digest(content) != key:
                raise CompositionError("Referenced PNG hash mismatch.")
            with read_png(content) as image:
                dimensions[key] = image.size
                total_pixels += image.width * image.height
                if total_pixels > MAX_PACKAGE_PIXELS:
                    raise CompositionError("Package decoded-pixel budget exceeded.")
        for clip in manifest.clips:
            if len({dimensions[frame.hash] for frame in clip.frames}) != 1:
                raise CompositionError("All frames of a clip must have equal dimensions.")
        return AssetPackage(digest(data), manifest, files)
    except CompositionError:
        raise
    except (
        zipfile.BadZipFile,
        KeyError,
        ValueError,
        TypeError,
        OSError,
        RuntimeError,
        NotImplementedError,
        OverflowError,
        RecursionError,
        ValidationError,
    ) as error:
        raise CompositionError("Invalid or unsupported asset package.") from error


def frame_hash_at(clip: PackageClip, frame: int, fps: int, mode: str = "hold") -> str:
    """Integer sample-and-hold; no interpolation or generation at playback time."""
    if frame < 0 or fps <= 0 or mode not in {"hold", "loop"}:
        raise CompositionError("Invalid clip playback parameters.")
    total = sum(exposure.ticks for exposure in clip.frames)
    tick = frame * clip.fps // fps
    tick = tick % total if mode == "loop" else min(tick, total - 1)
    for exposure in clip.frames:
        if tick < exposure.ticks:
            return exposure.hash
        tick -= exposure.ticks
    raise CompositionError("Clip timing is invalid.")
