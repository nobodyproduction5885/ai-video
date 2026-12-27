"""Compile supplied MP4/H.264 footage into bounded ordinary v2 sequence assets."""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, TypeAdapter, ValidationError

from app.media_runtime import MediaError, probe_media, run_tool, runtime_status
from app.media_selection import CONFIG_ENV

from .audio_compile import compile_audio_document
from .audio_types import AudioTimeline
from .footage_types import (
    MAX_FOOTAGE_CLIPS,
    MAX_FOOTAGE_FRAMES,
    MAX_FOOTAGE_HEIGHT,
    MAX_FOOTAGE_PIXELS,
    MAX_FOOTAGE_WIDTH,
    FootageClip,
    TimelineFootageAudio,
)
from .packages import CompositionError, Identifier, bounded_read, canonical, digest
from .style_compile import compile_styled_document, styling_schema


if TYPE_CHECKING:
    from .compiler import CompileResult


FOOTAGE_ADAPTER: TypeAdapter[dict[Identifier, FootageClip]] = TypeAdapter(
    Annotated[
        dict[Identifier, FootageClip],
        Field(min_length=1, max_length=MAX_FOOTAGE_CLIPS),
    ]
)


def footage_authoring_schema() -> dict:
    schema = copy.deepcopy(styling_schema())
    footage = FOOTAGE_ADAPTER.json_schema()
    timeline = AudioTimeline.model_json_schema(by_alias=True)
    schema["$defs"].update(footage.pop("$defs", {}))
    schema["$defs"].update(timeline.pop("$defs", {}))
    schema["properties"].pop("audio", None)
    schema["properties"]["footage"] = footage
    schema["properties"]["audio_timeline"] = timeline
    schema["properties"]["schema"]["const"] = "ai-video-authoring/v4"
    required = [name for name in schema.get("required", []) if name != "audio_timeline"]
    if "footage" not in required:
        required.append("footage")
    schema["required"] = required
    schema["title"] = "FootageAuthoringProject"
    return schema


def _source_path(root: Path, name: str) -> Path:
    from .rules import safe_path

    safe_path(name)
    current = root
    if (
        not current.is_dir()
        or current.is_symlink()
        or (getattr(current.lstat(), "st_file_attributes", 0) & 0x400)
    ):
        raise CompositionError("Footage root must be an ordinary local directory.")
    for part in name.split("/"):
        current /= part
        if current.is_symlink() or (
            current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400
        ):
            raise CompositionError("Footage paths cannot traverse symlinks or reparse points.")
    if not current.is_file():
        raise CompositionError("Missing footage source: " + name)
    return current


def _integer_rate(value: object) -> int:
    if not isinstance(value, str):
        raise CompositionError("Footage frame rate metadata is missing.")
    try:
        rate = Fraction(value)
    except (ValueError, ZeroDivisionError, OverflowError) as error:
        raise CompositionError("Footage frame rate metadata is invalid.") from error
    if rate.denominator != 1 or not 4 <= rate.numerator <= 60:
        raise CompositionError("Footage must use an exact integer CFR between 4 and 60 fps.")
    return int(rate.numerator)


def _positive_int(value: object, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise CompositionError("Invalid footage " + label + ".")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise CompositionError("Invalid footage " + label + ".") from error
    if str(number) != str(value) or not 1 <= number <= maximum:
        raise CompositionError("Unsupported footage " + label + ".")
    return number


def _verify_cfr_frames(path: Path, fps: int, expected_frames: int) -> None:
    try:
        value = json.loads(
            run_tool(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=best_effort_timestamp_time,duration_time,pkt_duration_time",
                    "-of",
                    "json",
                    str(path.resolve()),
                ],
                30,
            )
        )
    except (MediaError, ValueError) as error:
        raise CompositionError("Could not verify footage frame timing.") from error
    frames = value.get("frames") if isinstance(value, dict) else None
    if not isinstance(frames, list) or len(frames) != expected_frames:
        raise CompositionError("Footage frame timing count differs from stream metadata.")
    expected = 1 / fps
    timestamps = []
    for frame in frames:
        if not isinstance(frame, dict):
            raise CompositionError("Footage frame timing metadata is malformed.")
        try:
            timestamp = float(frame["best_effort_timestamp_time"])
            durations = [
                float(frame[key]) for key in ("duration_time", "pkt_duration_time") if key in frame
            ]
            if not durations:
                raise KeyError("duration_time")
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise CompositionError(
                "Footage requires explicit per-frame CFR timing metadata."
            ) from error
        if not math.isfinite(timestamp) or any(
            not math.isfinite(duration) or abs(duration - expected) > 0.00002
            for duration in durations
        ):
            raise CompositionError("Variable-frame-rate footage is not supported.")
        timestamps.append(timestamp)
    if not timestamps or abs(timestamps[0]) > 0.00002:
        raise CompositionError("Footage video timing must start at zero.")
    if any(
        abs((right - left) - expected) > 0.00002
        for left, right in zip(timestamps, timestamps[1:], strict=False)
    ):
        raise CompositionError("Variable-frame-rate footage is not supported.")


def _probe_clip(path: Path, clip: FootageClip) -> dict:
    try:
        metadata = probe_media(path, count_frames=True, timeout=30)
    except MediaError as error:
        raise CompositionError("Could not inspect supplied footage.") from error
    streams = metadata.get("streams")
    if not isinstance(streams, list) or any(not isinstance(stream, dict) for stream in streams):
        raise CompositionError("Footage metadata is malformed.")
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    others = [stream for stream in streams if stream.get("codec_type") not in {"video", "audio"}]
    if len(videos) != 1 or len(audios) > 1 or others:
        raise CompositionError(
            "Footage must contain one video stream and at most one audio stream."
        )
    video = videos[0]
    if video.get("codec_name") != "h264" or video.get("pix_fmt") != "yuv420p":
        raise CompositionError("Footage video must be H.264 yuv420p.")
    if video.get("sample_aspect_ratio") not in {None, "N/A", "1:1"}:
        raise CompositionError("Footage must use square pixels; display stretching is explicit.")
    tags = video.get("tags")
    if isinstance(tags, dict) and str(tags.get("rotate", "0")) not in {"0", "0.0"}:
        raise CompositionError("Footage rotation metadata is not supported.")
    side_data = video.get("side_data_list", [])
    if not isinstance(side_data, list) or any(not isinstance(item, dict) for item in side_data):
        raise CompositionError("Footage side-data metadata is malformed.")
    if any(
        item.get("side_data_type") == "Display Matrix"
        and str(item.get("rotation")) not in {"0", "0.0"}
        for item in side_data
    ):
        raise CompositionError("Footage rotation metadata is not supported.")
    fps = _integer_rate(video.get("r_frame_rate"))
    if _integer_rate(video.get("avg_frame_rate")) != fps:
        raise CompositionError("Variable-frame-rate footage is not supported.")
    width = _positive_int(video.get("width"), "width", MAX_FOOTAGE_WIDTH)
    height = _positive_int(video.get("height"), "height", MAX_FOOTAGE_HEIGHT)
    if width % 2 or height % 2:
        raise CompositionError("Footage dimensions must be even.")
    source_frames = _positive_int(
        video.get("nb_read_frames", video.get("nb_frames")),
        "frame count",
        MAX_FOOTAGE_FRAMES,
    )
    _verify_cfr_frames(path, fps, source_frames)
    start = clip.trim_start_frame
    end = source_frames if clip.trim_end_frame is None else clip.trim_end_frame
    if not 0 <= start < end <= source_frames:
        raise CompositionError("Footage trim falls outside the supplied clip.")
    frames = end - start
    if frames > MAX_FOOTAGE_FRAMES:
        raise CompositionError("Trimmed footage exceeds the 600-frame first-profile limit.")
    pixels = frames * width * height
    if pixels > MAX_FOOTAGE_PIXELS:
        raise CompositionError("Trimmed footage exceeds the decoded-pixel budget.")

    format_value = metadata.get("format")
    format_name = format_value.get("format_name") if isinstance(format_value, dict) else None
    if not isinstance(format_name, str) or "mp4" not in format_name.split(","):
        raise CompositionError("Footage container must be MP4.")

    audio_record = None
    if audios:
        audio = audios[0]
        if audio.get("codec_name") != "aac":
            raise CompositionError("Footage audio, when present, must be AAC.")
        channels = _positive_int(audio.get("channels"), "audio channel count", 2)
        sample_rate = _positive_int(audio.get("sample_rate"), "audio sample rate", 192_000)
        if sample_rate < 8_000:
            raise CompositionError("Footage audio sample rate is below the supported range.")
        try:
            audio_start = float(audio.get("start_time", "0"))
        except (TypeError, ValueError, OverflowError) as error:
            raise CompositionError("Footage audio start time is invalid.") from error
        if not math.isfinite(audio_start) or abs(audio_start) > 0.00002:
            raise CompositionError("Footage audio timing must start at zero.")
        audio_record = {
            "codec": "aac",
            "channels": channels,
            "sample_rate": sample_rate,
            "start_time": audio_start,
        }
    if isinstance(clip.audio, TimelineFootageAudio) and audio_record is None:
        raise CompositionError("Footage audio mode timeline requires one AAC audio stream.")

    return {
        "codec": "h264",
        "pixel_format": "yuv420p",
        "width": width,
        "height": height,
        "fps": fps,
        "source_frames": source_frames,
        "trim_start_frame": start,
        "trim_end_frame": end,
        "trimmed_frames": frames,
        "trimmed_pixels": pixels,
        "audio": audio_record,
    }


def _extract_frames(path: Path, info: dict, destination: Path) -> list[bytes]:
    destination.mkdir()
    pattern = destination / "%06d.png"
    filter_value = (
        f"trim=start_frame={info['trim_start_frame']}:"
        f"end_frame={info['trim_end_frame']},setpts=PTS-STARTPTS"
    )
    try:
        run_tool(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-i",
                str(path.resolve()),
                "-map",
                "0:v:0",
                "-vf",
                filter_value,
                "-fps_mode",
                "passthrough",
                "-start_number",
                "0",
                "-compression_level",
                "9",
                "-threads",
                "1",
                "-map_metadata",
                "-1",
                str(pattern),
            ],
            300,
        )
    except MediaError as error:
        raise CompositionError("Footage frame decoding failed.") from error
    files = sorted(destination.glob("*.png"))
    if len(files) != info["trimmed_frames"] or any(
        file.name != f"{index:06d}.png" for index, file in enumerate(files)
    ):
        raise CompositionError("Decoded footage frame count differs from probed metadata.")
    result = []
    from .bundles import read_image

    for file in files:
        data = bounded_read(file)
        with read_image(data, file.name) as image:
            if image.size != (info["width"], info["height"]):
                raise CompositionError("Decoded footage frame dimensions changed.")
        result.append(data)
    return result


def _extract_audio(path: Path, info: dict, destination: Path) -> bytes:
    audio = info["audio"]
    if not isinstance(audio, dict):
        raise CompositionError("Footage has no audio stream to extract.")
    start_sample = info["trim_start_frame"] * audio["sample_rate"] // info["fps"]
    end_sample = info["trim_end_frame"] * audio["sample_rate"] // info["fps"]
    filter_value = f"atrim=start_sample={start_sample}:end_sample={end_sample},asetpts=PTS-STARTPTS"
    try:
        run_tool(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-i",
                str(path.resolve()),
                "-map",
                "0:a:0",
                "-af",
                filter_value,
                "-c:a",
                "pcm_s16le",
                "-ar",
                str(audio["sample_rate"]),
                "-ac",
                str(audio["channels"]),
                "-map_metadata",
                "-1",
                str(destination),
            ],
            120,
        )
    except MediaError as error:
        raise CompositionError("Footage audio decoding failed.") from error
    data = bounded_read(destination)
    from .project import validate_audio

    decoded = validate_audio(data)
    if (
        decoded["sample_width"] != 2
        or decoded["rate"] != audio["sample_rate"]
        or decoded["channels"] != audio["channels"]
    ):
        raise CompositionError("Decoded footage audio differs from the declared PCM profile.")
    if decoded["frames"] != end_sample - start_sample:
        raise CompositionError("Decoded footage audio sample count differs from the selected trim.")
    return data


def compile_footage_document(folder: Path, document: dict) -> CompileResult:
    """Resolve supplied clips once; playback receives only ordinary v2 assets."""
    from .compiler import CompileResult
    from .rules import MAX_BYTES, AssetSource

    if document.get("schema") != "ai-video-authoring/v4":
        raise CompositionError("Footage authoring must declare ai-video-authoring/v4.")
    if "audio" in document:
        raise CompositionError("Authoring/v4 uses audio_timeline or footage audio, not audio.")
    if "footage" not in document:
        raise CompositionError("Authoring/v4 requires footage.")

    try:
        footage: dict[str, FootageClip] = FOOTAGE_ADAPTER.validate_python(document["footage"])
    except ValidationError as error:
        raise CompositionError("Invalid footage declaration: " + str(error)) from error

    original = copy.deepcopy(document)
    working = copy.deepcopy(document)
    working.pop("footage")
    timeline_value = working.pop("audio_timeline", None)
    if isinstance(timeline_value, dict):
        tracks = timeline_value.get("tracks", [])
        if isinstance(tracks, list) and any(
            isinstance(track, dict)
            and isinstance(track.get("path"), str)
            and track["path"].startswith("audio/footage/")
            for track in tracks
        ):
            raise CompositionError(
                "The audio/footage path prefix is reserved for compiled footage audio."
            )
    assets = working.setdefault("assets", {})
    if not isinstance(assets, dict):
        raise CompositionError("Authoring assets must be an object.")
    overlap = set(assets) & set(footage)
    if overlap:
        raise CompositionError(
            "Footage aliases collide with declared assets: " + ", ".join(sorted(overlap))
        )
    if any(
        isinstance(value, dict)
        and isinstance(value.get("path"), str)
        and value["path"].startswith("assets/footage/")
        for value in assets.values()
    ):
        raise CompositionError("The assets/footage path prefix is reserved for compiled footage.")

    if CONFIG_ENV in os.environ:
        readiness = runtime_status()
        if not readiness["tools_ready"]:
            raise CompositionError(
                "Configured media tools are not ready: " + "; ".join(readiness["errors"])
            )

    overrides: dict[str, bytes] = {}
    records = []
    derived_tracks = []
    total_source_bytes = 0
    total_pixels = 0
    with tempfile.TemporaryDirectory(prefix=".ai-video-footage-") as temporary:
        temp = Path(temporary)
        for index, (alias, clip) in enumerate(sorted(footage.items())):
            path = _source_path(folder, clip.path)
            data = bounded_read(path, MAX_BYTES)
            total_source_bytes += len(data)
            if digest(data) != clip.sha256:
                raise CompositionError("Footage source hash mismatch: " + clip.path)
            if total_source_bytes > MAX_BYTES:
                raise CompositionError("Footage sources exceed the combined byte budget.")
            # Every probe/decode consumes the same verified snapshot, even if the source changes.
            path = temp / f"source-{index}.mp4"
            path.write_bytes(data)
            info = _probe_clip(path, clip)
            total_pixels += info["trimmed_pixels"]
            if total_pixels > MAX_FOOTAGE_PIXELS:
                raise CompositionError("Combined footage exceeds the decoded-pixel budget.")
            decoded = _extract_frames(path, info, temp / f"frames-{index}")
            drawings = []
            frame_hashes = []
            for frame_index, frame_data in enumerate(decoded):
                generated_path = f"assets/footage/{alias}/{frame_index:06d}.png"
                frame_hash = digest(frame_data)
                overrides[generated_path] = frame_data
                frame_hashes.append(frame_hash)
                drawings.append(
                    {
                        "path": generated_path,
                        "sha256": frame_hash,
                        "ticks": 1,
                    }
                )
            assets[alias] = {
                "type": "sequence",
                "fps": info["fps"],
                "frames": drawings,
            }

            audio_record: dict[str, str | int] = {"mode": clip.audio.mode}
            if isinstance(clip.audio, TimelineFootageAudio):
                wav = _extract_audio(path, info, temp / f"audio-{index}.wav")
                wav_hash = digest(wav)
                wav_path = f"audio/footage/{alias}-{wav_hash[:16]}.wav"
                overrides[wav_path] = wav
                derived_tracks.append(
                    {
                        "id": clip.audio.id,
                        "role": clip.audio.role,
                        "path": wav_path,
                        "sha256": wav_hash,
                        "start_frame": clip.audio.start_frame,
                        "gain": clip.audio.gain,
                        "fade_in_frames": clip.audio.fade_in_frames,
                        "fade_out_frames": clip.audio.fade_out_frames,
                    }
                )
                audio_record = {
                    "mode": "timeline",
                    "track_id": clip.audio.id,
                    "role": clip.audio.role,
                    "start_frame": clip.audio.start_frame,
                    "decoded_pcm_sha256": wav_hash,
                    "decoded_pcm_bytes": len(wav),
                }
            records.append(
                {
                    "alias": alias,
                    "path": clip.path,
                    "sha256": clip.sha256,
                    "source_bytes": len(data),
                    **info,
                    "generated_sequence_fps": info["fps"],
                    "generated_frames": len(drawings),
                    "generated_frame_inventory_sha256": digest(canonical(frame_hashes)),
                    "source_clip_packaged": False,
                    "audio_policy": audio_record,
                }
            )

    if total_source_bytes + sum(len(data) for data in overrides.values()) > MAX_BYTES:
        raise CompositionError("Footage source/generated media exceed the combined byte budget.")

    if timeline_value is not None:
        if not isinstance(timeline_value, dict):
            raise CompositionError("audio_timeline must be an object.")
        timeline_value = copy.deepcopy(timeline_value)
        tracks = timeline_value.setdefault("tracks", [])
        if not isinstance(tracks, list):
            raise CompositionError("audio_timeline tracks must be an array.")
        tracks.extend(derived_tracks)
    elif derived_tracks:
        timeline_value = {
            "schema": "ai-video-audio-timeline/v1",
            "tracks": derived_tracks,
        }

    if timeline_value is not None:
        working["schema"] = "ai-video-authoring/v3"
        working["audio_timeline"] = timeline_value
        base = compile_audio_document(folder, working, media_overrides=overrides)
    else:
        working["schema"] = "ai-video-authoring/v2"
        base = compile_styled_document(folder, working, media_overrides=overrides)

    derived_audio_bytes = sum(
        record["audio_policy"].get("decoded_pcm_bytes", 0) for record in records
    )
    source_audio_bytes = (
        base.receipt.get("audio_mix", {}).get("source_bytes", 0) - derived_audio_bytes
    )
    font_bytes = sum(record["size"] for record in base.receipt.get("fonts", {}).values())
    if (
        total_source_bytes
        + source_audio_bytes
        + font_bytes
        + sum(len(data) for data in base.snapshot.media.values())
        > MAX_BYTES
    ):
        raise CompositionError(
            "Footage authoring exceeds the combined source/resolved byte budget."
        )

    used = {
        layer.source.asset
        for scene in base.snapshot.plan.scenes
        for layer in scene.layers
        if isinstance(layer.source, AssetSource)
    }
    unused = sorted(set(footage) - used)
    if unused:
        raise CompositionError(
            "Footage declarations must be used by a visual layer: " + ", ".join(unused)
        )

    receipt = copy.deepcopy(base.receipt)
    receipt.update(
        authoring_schema="ai-video-authoring/v4",
        authoring_sha256=digest(canonical(original)),
        plan_sha256=digest(base.snapshot.plan.encoded()),
        media=base.snapshot.receipt_inputs(),
    )
    try:
        tools = {
            name: run_tool([name, "-version"], 5).splitlines()[0] for name in ("ffmpeg", "ffprobe")
        }
    except (MediaError, IndexError) as error:
        raise CompositionError("Could not identify the footage compile toolchain.") from error
    receipt["footage"] = {
        "schema": "ai-video-footage-compile/v1",
        "tools": tools,
        "clips": records,
        "source_clips_packaged": False,
        "runtime_mp4_decoder": False,
        "decoded_frame_pixels": total_pixels,
    }
    receipt["limitations"] = [
        *receipt.get("limitations", []),
        "Footage is compile-time only; resolved playback contains PNG sequences, not MP4.",
        "Only integer-CFR H.264/yuv420p MP4 with optional AAC audio is accepted.",
        "Visual speed does not automatically time-stretch extracted footage audio.",
        "No optical flow, invented frames, hidden downloads or runtime transcoder service.",
    ]
    return CompileResult(base.snapshot, receipt)
