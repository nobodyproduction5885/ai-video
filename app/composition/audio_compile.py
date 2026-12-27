"""Compile authoring/v3 audio timelines into ordinary v2 projects with one mixed WAV."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from .audio_mix import mix_audio
from .audio_types import AudioTimeline
from .packages import CompositionError, canonical, digest
from .style_compile import compile_styled_document, styling_schema


if TYPE_CHECKING:
    from .compiler import CompileResult


def audio_authoring_schema() -> dict:
    schema = copy.deepcopy(styling_schema())
    timeline = AudioTimeline.model_json_schema(by_alias=True)
    schema["$defs"].update(timeline.pop("$defs", {}))
    schema["properties"].pop("audio", None)
    schema["properties"]["audio_timeline"] = timeline
    schema["properties"]["schema"]["const"] = "ai-video-authoring/v3"
    required = list(schema.get("required", []))
    if "audio_timeline" not in required:
        required.append("audio_timeline")
    schema["required"] = required
    schema["title"] = "AudioStyledAuthoringProject"
    return schema


def compile_audio_document(
    folder: Path, document: dict, *, media_overrides: dict[str, bytes] | None = None
) -> CompileResult:
    """Compile source-only track WAVs and styling into one portable resolved-v2 project."""
    from .bundles import _names, _read_member, validate_files
    from .compiler import CompileResult
    from .rules import MAX_BYTES, Production

    if document.get("schema") != "ai-video-authoring/v3":
        raise CompositionError("Audio authoring must declare ai-video-authoring/v3.")
    if "audio" in document:
        raise CompositionError("Authoring/v3 uses audio_timeline, not the legacy audio field.")
    if "audio_timeline" not in document:
        raise CompositionError("Authoring/v3 requires audio_timeline.")
    try:
        timeline = AudioTimeline.model_validate(document["audio_timeline"])
    except ValidationError as error:
        raise CompositionError("Invalid audio timeline: " + str(error)) from error

    original = copy.deepcopy(document)
    overrides = dict(media_overrides or {})
    visual = copy.deepcopy(document)
    visual.pop("audio_timeline")
    visual["schema"] = "ai-video-authoring/v2"
    base = compile_styled_document(folder, visual, media_overrides=overrides)

    paths = {track.path for track in timeline.tracks}
    _names(paths)
    sources = {
        path: overrides[path] if path in overrides else _read_member(folder, path) for path in paths
    }
    font_bytes = sum(record["size"] for record in base.receipt.get("fonts", {}).values())
    if (
        sum(len(data) for data in sources.values())
        + sum(len(data) for data in base.snapshot.media.values())
        + font_bytes
        > MAX_BYTES
    ):
        raise CompositionError("Audio authoring source exceeds the combined input budget.")

    plan = base.snapshot.plan
    total_frames = sum(scene.frames for scene in plan.scenes)
    mixed = mix_audio(timeline, sources, fps=plan.fps, total_frames=total_frames)
    mix_hash = digest(mixed.data)
    mix_path = f"audio/mix-{mix_hash}.wav"

    value = plan.model_dump(by_alias=True)
    value["audio"] = {
        "path": mix_path,
        "sha256": mix_hash,
        "start_frame": 0,
        "gain": 1.0,
    }
    try:
        resolved = Production.model_validate(value)
    except ValidationError as error:
        raise CompositionError("Compiled audio production is invalid: " + str(error)) from error
    media = {**base.snapshot.media, mix_path: mixed.data}
    snapshot = validate_files({"project.json": resolved.encoded(), **media})

    receipt = copy.deepcopy(base.receipt)
    receipt.update(
        authoring_schema="ai-video-authoring/v3",
        authoring_sha256=digest(canonical(original)),
        plan_sha256=digest(snapshot.plan.encoded()),
        media=snapshot.receipt_inputs(),
    )
    receipt["audio_mix"] = {
        **mixed.receipt,
        "compiled_path": mix_path,
        "source_tracks_packaged": False,
    }
    receipt["limitations"] = [
        *receipt.get("limitations", []),
        "Source track WAVs are compile-time inputs and are not included in the resolved project.",
        "Mixing does not resample, infer ducking, analyze loudness, or generate audio.",
    ]
    return CompileResult(snapshot, receipt)
