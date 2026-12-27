"""Versioned, declarative production rules. No executable expressions or provider calls."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, ValidationError, field_validator, model_validator

from .packages import CompositionError, Hash, Identifier, StrictModel, canonical, read_json


Color = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")]
Position = Annotated[float, Field(ge=-2, le=2)]
Extent = Annotated[float, Field(gt=0, le=2)]
Opacity = Annotated[float, Field(ge=0, le=1)]
Rotation = Annotated[float, Field(ge=-3600, le=3600)]
MAX_PIXELS = 2_073_600
MAX_FILES = 1500
MAX_BYTES = 128 * 1024 * 1024
MAX_DECODED_PIXELS = 134_217_728


def safe_path(value: str) -> str:
    """Portable member path, not a URL, absolute path, shell option or Windows device."""
    path = PurePosixPath(value)
    if not value or len(value) > 240 or str(path) != value or len(path.parts) > 8:
        raise ValueError("Use a normalized relative asset path, at most 240 characters.")
    devices = {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(10)),
        *(f"lpt{i}" for i in range(10)),
    }
    for part in path.parts:
        if (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 _.-]{0,100}", part)
            or part.endswith((" ", "."))
            or part.split(".")[0].casefold() in devices
        ):
            raise ValueError("Unsafe or nonportable asset path.")
    return value


class FileRef(StrictModel):
    path: str
    sha256: Hash | None = None

    @field_validator("path")
    @classmethod
    def path_valid(cls, value: str) -> str:
        return safe_path(value)


class Drawing(FileRef):
    ticks: int = Field(default=1, ge=1, le=600)


class ImageAsset(FileRef):
    type: Literal["image"]


class SequenceAsset(StrictModel):
    type: Literal["sequence"]
    fps: int = Field(ge=1, le=60)
    frames: list[Drawing] = Field(min_length=1, max_length=600)

    @model_validator(mode="after")
    def bounded(self):
        if sum(frame.ticks for frame in self.frames) > 3600:
            raise ValueError("Sequence exceeds 3600 exposure ticks.")
        return self


Asset = Annotated[ImageAsset | SequenceAsset, Field(discriminator="type")]


class AssetSource(StrictModel):
    type: Literal["asset"]
    asset: Identifier
    fit: Literal["contain", "cover", "stretch"] = "contain"
    end_mode: Literal["hold", "loop", "hide"] = "hold"
    offset_ticks: int = Field(default=0, ge=0, le=3600)
    speed_num: int = Field(default=1, ge=1, le=16)
    speed_den: int = Field(default=1, ge=1, le=16)


class ShapeSource(StrictModel):
    type: Literal["rectangle", "ellipse", "line", "arrow"]
    fill: Color = "#FFFFFF"
    stroke: Color = "#FFFFFF00"
    stroke_width: float = Field(default=0.0, ge=0, le=0.2)
    radius: float = Field(default=0.0, ge=0, le=0.5)


class TextSource(StrictModel):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=1000)
    color: Color = "#FFFFFF"
    font_size: float = Field(default=0.06, ge=0.01, le=0.25)
    align: Literal["left", "center", "right"] = "left"

    @field_validator("text")
    @classmethod
    def plain_text(cls, value: str) -> str:
        # Explicit small profile: raster image assets can carry any typography.
        if any(char != "\n" and not 32 <= ord(char) <= 126 for char in value):
            raise ValueError(
                "Text profile supports printable ASCII and newlines; use images otherwise."
            )
        if len(value.splitlines()) > 12 or not value.strip():
            raise ValueError("Text needs content and at most twelve lines.")
        return value


Source = Annotated[AssetSource | ShapeSource | TextSource, Field(discriminator="type")]


class Transform(StrictModel):
    x: Position = 0.0
    y: Position = 0.0
    width: Extent = 1.0
    height: Extent = 1.0
    opacity: Opacity = 1.0
    rotation: Rotation = 0.0


class Keyframe(StrictModel):
    frame: int = Field(ge=0, le=18_000)
    x: Position | None = None
    y: Position | None = None
    width: Extent | None = None
    height: Extent | None = None
    opacity: Opacity | None = None
    rotation: Rotation | None = None


class RuleLayer(StrictModel):
    id: Identifier
    source: Source
    start: int = Field(default=0, ge=0, le=18_000)
    end: int | None = Field(default=None, ge=1, le=18_000)
    transform: Transform = Field(default_factory=Transform)
    keyframes: list[Keyframe] = Field(default_factory=list, max_length=128)
    easing: Literal["linear", "ease_in_out", "step"] = "linear"

    @model_validator(mode="after")
    def ordered(self):
        times = [key.frame for key in self.keyframes]
        if times and (times[0] != 0 or times != sorted(set(times))):
            raise ValueError("Keyframes must start at zero and have unique increasing times.")
        for key in self.keyframes:
            if all(value is None for name, value in key.model_dump().items() if name != "frame"):
                raise ValueError("Each keyframe must set at least one transform property.")
        return self


class RuleScene(StrictModel):
    id: Identifier
    frames: int = Field(ge=1, le=18_000)
    background: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")] = "#FFFFFF"
    layers: list[RuleLayer] = Field(default_factory=list, max_length=24)
    caption: str = Field(default="", max_length=280)

    @field_validator("caption")
    @classmethod
    def plain_caption(cls, value: str) -> str:
        if (
            any(
                ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                for char in value
            )
            or "<" in value
            or ">" in value
        ):
            raise ValueError("Captions must be single-line plain text without markup.")
        return value

    @model_validator(mode="after")
    def timing(self):
        if len({layer.id for layer in self.layers}) != len(self.layers):
            raise ValueError(f"Scene {self.id}: duplicate layer id.")
        for layer in self.layers:
            end = self.frames if layer.end is None else layer.end
            if not layer.start < end <= self.frames:
                raise ValueError(f"Layer {layer.id}: visibility must fit inside its scene.")
            if layer.keyframes and layer.keyframes[-1].frame >= end - layer.start:
                raise ValueError(
                    f"Layer {layer.id}: keyframes must fit inside visibility duration."
                )
        return self


class Canvas(StrictModel):
    width: int = Field(ge=16, le=1920)
    height: int = Field(ge=16, le=1920)
    fps: int = Field(ge=4, le=60)

    @model_validator(mode="after")
    def bounds(self):
        if self.width % 2 or self.height % 2 or self.width * self.height > MAX_PIXELS:
            raise ValueError("Canvas must have even dimensions and at most 2,073,600 pixels.")
        return self


class RuleAudio(FileRef):
    start_frame: int = Field(default=0, ge=0)
    trim_frames: int | None = Field(default=None, ge=1)
    gain: float = Field(default=1.0, ge=0, le=1)


class Production(StrictModel):
    schema_name: Literal["ai-video-project/v2"] = Field(alias="schema")
    title: str = Field(min_length=1, max_length=120)
    canvas: Canvas
    assets: dict[Identifier, Asset] = Field(default_factory=dict, max_length=64)
    audio: RuleAudio | None = None
    scenes: list[RuleScene] = Field(min_length=1, max_length=100)

    @field_validator("title")
    @classmethod
    def readable_title(cls, value: str) -> str:
        if not value.strip() or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise ValueError("Title must be nonempty valid text without controls.")
        return value

    @property
    def width(self) -> int:
        return self.canvas.width

    @property
    def height(self) -> int:
        return self.canvas.height

    @property
    def fps(self) -> int:
        return self.canvas.fps

    @model_validator(mode="after")
    def bounded(self):
        total = sum(scene.frames for scene in self.scenes)
        if total > self.fps * 300 or total * self.width * self.height > 2_000_000_000:
            raise ValueError("Production exceeds five minutes or the pixel-frame budget.")
        if len({scene.id for scene in self.scenes}) != len(self.scenes):
            raise ValueError("Scene identifiers must be unique.")
        if self.audio and self.audio.start_frame >= total:
            raise ValueError("Audio starts outside the production.")
        for scene in self.scenes:
            for layer in scene.layers:
                if isinstance(layer.source, AssetSource):
                    asset = self.assets.get(layer.source.asset)
                    if asset is None:
                        raise ValueError(
                            f"Scene {scene.id} references missing asset {layer.source.asset}."
                        )
                    if isinstance(asset, ImageAsset) and (
                        layer.source.end_mode != "hold"
                        or layer.source.offset_ticks
                        or layer.source.speed_num != 1
                        or layer.source.speed_den != 1
                    ):
                        raise ValueError("Static images do not have clip playback controls.")
        return self

    def encoded(self) -> bytes:
        return canonical(self.model_dump(by_alias=True))

    def references(self) -> list[FileRef]:
        refs: list[FileRef] = []
        for asset in self.assets.values():
            refs.extend(asset.frames if isinstance(asset, SequenceAsset) else [asset])
        if self.audio:
            refs.append(self.audio)
        return refs


def parse_production(data: bytes) -> Production:
    try:
        return Production.model_validate(read_json(data))
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()[:5]
        )
        raise CompositionError("Invalid production: " + details) from error
