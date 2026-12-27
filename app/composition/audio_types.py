"""Compile-time deterministic multi-track audio contract."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from .packages import Hash, Identifier, StrictModel
from .rules import FileRef


AudioRole = Literal["narration", "music", "sfx"]
MAX_AUDIO_TRACKS = 16
MAX_DUCKING_RULES = 64
MAX_MIX_CHANNEL_SAMPLES = 30_000_000


class AudioTrack(FileRef):
    id: Identifier
    role: AudioRole
    sha256: Hash
    start_frame: int = Field(default=0, ge=0, le=18_000)
    trim_start_frame: int = Field(default=0, ge=0, le=18_000)
    trim_end_frame: int | None = Field(default=None, ge=1, le=18_000)
    gain: float = Field(default=1.0, ge=0, le=2)
    fade_in_frames: int = Field(default=0, ge=0, le=18_000)
    fade_out_frames: int = Field(default=0, ge=0, le=18_000)
    mute: bool = False

    @model_validator(mode="after")
    def trim_order(self):
        if self.trim_end_frame is not None and self.trim_end_frame <= self.trim_start_frame:
            raise ValueError("trim_end_frame must be greater than trim_start_frame.")
        if self.trim_end_frame is not None:
            duration = self.trim_end_frame - self.trim_start_frame
            if self.fade_in_frames + self.fade_out_frames > duration:
                raise ValueError("Track fades cannot exceed the explicitly trimmed duration.")
        return self


class DuckingRule(StrictModel):
    roles: list[AudioRole] = Field(min_length=1, max_length=3)
    start_frame: int = Field(ge=0, le=18_000)
    end_frame: int = Field(ge=1, le=18_000)
    gain: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def bounded(self):
        if self.end_frame <= self.start_frame:
            raise ValueError("Ducking end_frame must be greater than start_frame.")
        if len(set(self.roles)) != len(self.roles):
            raise ValueError("Ducking roles must be unique.")
        return self


class AudioTimeline(StrictModel):
    schema_name: Literal["ai-video-audio-timeline/v1"] = Field(
        default="ai-video-audio-timeline/v1", alias="schema"
    )
    tracks: list[AudioTrack] = Field(min_length=1, max_length=MAX_AUDIO_TRACKS)
    ducking: list[DuckingRule] = Field(default_factory=list, max_length=MAX_DUCKING_RULES)
    normalization: Literal["none", "attenuate-peak"] = "none"
    target_peak: float = Field(default=0.95, gt=0, le=1)
    clipping: Literal["error", "limit"] = "error"

    @model_validator(mode="after")
    def identities(self):
        if len({track.id for track in self.tracks}) != len(self.tracks):
            raise ValueError("Audio track ids must be unique.")
        return self


def audio_capabilities() -> dict:
    return {
        "authoring_schema": "ai-video-authoring/v3",
        "timeline_schema": "ai-video-audio-timeline/v1",
        "compiles_to": "one hash-pinned 16-bit PCM WAV in ai-video-project/v2",
        "source_formats": ["16-bit PCM WAV"],
        "roles": ["music", "narration", "sfx"],
        "tracks": MAX_AUDIO_TRACKS,
        "ducking_rules": MAX_DUCKING_RULES,
        "mix_order": "declared track array order",
        "sample_rate": "all source tracks must match; no implicit resampling",
        "channels": "mono/stereo; mono duplicates deterministically when mix is stereo",
        "placement": [
            "start_frame",
            "trim_start_frame",
            "trim_end_frame",
            "gain",
            "mute",
            "fade_in_frames",
            "fade_out_frames",
        ],
        "ducking": "declared role + frame ranges only; no signal inference",
        "normalization": ["none", "attenuate-peak"],
        "clipping": ["error", "limit"],
        "source_tracks_in_production": False,
        "generated_audio": False,
        "max_mix_channel_samples": MAX_MIX_CHANNEL_SAMPLES,
    }
