"""Compile-time supplied-footage contract for authoring/v4."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from .audio_types import AudioRole
from .packages import Hash, Identifier, StrictModel
from .rules import FileRef


MAX_FOOTAGE_CLIPS = 8
MAX_FOOTAGE_FRAMES = 600
MAX_FOOTAGE_PIXELS = 134_217_728
MAX_FOOTAGE_WIDTH = 1920
MAX_FOOTAGE_HEIGHT = 1080


class MutedFootageAudio(StrictModel):
    mode: Literal["mute"] = "mute"


class TimelineFootageAudio(StrictModel):
    mode: Literal["timeline"]
    id: Identifier
    role: AudioRole = "sfx"
    start_frame: int = Field(default=0, ge=0, le=18_000)
    gain: float = Field(default=1.0, ge=0, le=2)
    fade_in_frames: int = Field(default=0, ge=0, le=18_000)
    fade_out_frames: int = Field(default=0, ge=0, le=18_000)


FootageAudio = Annotated[
    MutedFootageAudio | TimelineFootageAudio,
    Field(discriminator="mode"),
]


class FootageClip(FileRef):
    sha256: Hash
    trim_start_frame: int = Field(default=0, ge=0, le=18_000)
    trim_end_frame: int | None = Field(default=None, ge=1, le=18_000)
    audio: FootageAudio = Field(default_factory=MutedFootageAudio)

    @model_validator(mode="after")
    def trim_order(self):
        if not self.path.lower().endswith(".mp4"):
            raise ValueError("Footage sources must be explicit .mp4 files.")
        if self.trim_end_frame is not None and self.trim_end_frame <= self.trim_start_frame:
            raise ValueError("trim_end_frame must be greater than trim_start_frame.")
        return self


def footage_capabilities() -> dict:
    return {
        "authoring_schema": "ai-video-authoring/v4",
        "source_profile": "MP4/H.264 CFR with optional AAC audio",
        "compiles_to": "resolved v2 image sequence plus optional #9 PCM mix track",
        "clips": MAX_FOOTAGE_CLIPS,
        "source_frames_per_clip": MAX_FOOTAGE_FRAMES,
        "max_source_dimensions": [MAX_FOOTAGE_WIDTH, MAX_FOOTAGE_HEIGHT],
        "max_decoded_footage_pixels": MAX_FOOTAGE_PIXELS,
        "frame_rate": "exact integer CFR, 4-60 fps; VFR rejected",
        "playback": (
            "existing v2 sequence timing: layer start/end, rational speed, "
            "hold/loop/hide, contain/cover/stretch"
        ),
        "audio": {
            "modes": ["mute", "timeline"],
            "timeline": "decoded selected trim enters deterministic #9 audio mixer",
            "automatic_time_stretch": False,
        },
        "source_clip_in_production": False,
        "runtime_mp4_decoder": False,
        "optical_flow": False,
        "invented_frames": False,
        "downloads": False,
    }
