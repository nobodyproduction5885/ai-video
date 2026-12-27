"""Deterministic bounded PCM mixing for authoring/v3; no resampling or inference."""

from __future__ import annotations

import io
import sys
import wave
from array import array
from dataclasses import dataclass

from .audio_types import MAX_MIX_CHANNEL_SAMPLES, AudioTimeline
from .packages import CompositionError, digest
from .project import validate_audio


_SCALE = 1_000_000


@dataclass(frozen=True)
class AudioMixResult:
    data: bytes
    receipt: dict


def _signed_round(value: int, numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise CompositionError("Invalid audio scaling denominator.")
    magnitude = (abs(value) * numerator + denominator // 2) // denominator
    return -magnitude if value < 0 else magnitude


def _factor(value: float) -> int:
    return round(value * _SCALE)


def _ramp(index: int, samples: int) -> int:
    if samples <= 0:
        return _SCALE
    if samples == 1:
        return _SCALE
    return min(_SCALE, max(0, index) * _SCALE // (samples - 1))


def _pcm16(data: bytes) -> tuple[dict, array]:
    info = validate_audio(data)
    if info["sample_width"] != 2:
        raise CompositionError("Audio timeline sources must be 16-bit PCM WAV.")
    values = array("h")
    with wave.open(io.BytesIO(data), "rb") as source:
        values.frombytes(source.readframes(source.getnframes()))
    if sys.byteorder != "little":
        values.byteswap()
    if len(values) != info["frames"] * info["channels"]:
        raise CompositionError("PCM WAV sample count does not match its header.")
    return info, values


def mix_audio(
    timeline: AudioTimeline,
    sources: dict[str, bytes],
    *,
    fps: int,
    total_frames: int,
) -> AudioMixResult:
    """Mix one explicit timeline into a full-length 16-bit PCM WAV."""
    if fps <= 0 or total_frames <= 0:
        raise CompositionError("Audio mixing requires a positive production timeline.")
    declared_paths = {track.path for track in timeline.tracks}
    if set(sources) != declared_paths:
        raise CompositionError("Audio source bytes must exactly match declared track paths.")

    decoded: dict[str, tuple[dict, array]] = {}
    track_records = []
    sample_rate = None
    mix_channels = 1
    source_bytes = 0
    for track in timeline.tracks:
        if not track.path.lower().endswith(".wav"):
            raise CompositionError("Audio timeline sources must use .wav paths.")
        data = sources[track.path]
        source_bytes += len(data)
        if digest(data) != track.sha256:
            raise CompositionError("Audio source hash mismatch: " + track.path)
        info, samples = _pcm16(data)
        if sample_rate is None:
            sample_rate = info["rate"]
        elif info["rate"] != sample_rate:
            raise CompositionError("All audio timeline sources must use one sample rate.")
        mix_channels = max(mix_channels, info["channels"])
        decoded[track.id] = (info, samples)
        track_records.append(
            {
                "id": track.id,
                "role": track.role,
                "path": track.path,
                "sha256": track.sha256,
                "source_bytes": len(data),
                "sample_rate": info["rate"],
                "source_channels": info["channels"],
                "source_sample_frames": info["frames"],
                "start_frame": track.start_frame,
                "trim_start_frame": track.trim_start_frame,
                "trim_end_frame": track.trim_end_frame,
                "gain": track.gain,
                "fade_in_frames": track.fade_in_frames,
                "fade_out_frames": track.fade_out_frames,
                "mute": track.mute,
            }
        )
    if sample_rate is None:
        raise CompositionError("Audio timeline has no source sample rate.")

    audible_roles = {track.role for track in timeline.tracks if not track.mute and track.gain > 0}
    for rule in timeline.ducking:
        if rule.end_frame > total_frames:
            raise CompositionError("Audio ducking range exceeds the production timeline.")
        if not audible_roles.intersection(rule.roles):
            raise CompositionError("Audio ducking rule targets no audible track role.")

    output_sample_frames = total_frames * sample_rate // fps
    channel_samples = output_sample_frames * mix_channels
    if channel_samples <= 0 or channel_samples > MAX_MIX_CHANNEL_SAMPLES:
        raise CompositionError("Audio mix exceeds the bounded channel-sample budget.")
    mixed = array("i", [0]) * channel_samples

    duck_ranges = [
        (
            set(rule.roles),
            rule.start_frame * sample_rate // fps,
            rule.end_frame * sample_rate // fps,
            _factor(rule.gain),
        )
        for rule in timeline.ducking
    ]
    for track in timeline.tracks:
        info, samples = decoded[track.id]
        trim_start = track.trim_start_frame * sample_rate // fps
        trim_end = (
            track.trim_end_frame * sample_rate // fps
            if track.trim_end_frame is not None
            else info["frames"]
        )
        if not 0 <= trim_start < trim_end <= info["frames"]:
            raise CompositionError("Audio trim falls outside source recording: " + track.id)
        segment = trim_end - trim_start
        output_start = track.start_frame * sample_rate // fps
        if output_start >= output_sample_frames or output_start + segment > output_sample_frames:
            raise CompositionError(
                "Audio track exceeds production timeline; trim it explicitly: " + track.id
            )
        fade_in = track.fade_in_frames * sample_rate // fps
        fade_out = track.fade_out_frames * sample_rate // fps
        if fade_in + fade_out > segment:
            raise CompositionError("Audio fades exceed the trimmed source duration: " + track.id)
        if track.mute or track.gain == 0:
            continue
        base_gain = _factor(track.gain)
        for index in range(segment):
            factor = base_gain
            if fade_in and index < fade_in:
                factor = factor * _ramp(index, fade_in) // _SCALE
            if fade_out and index >= segment - fade_out:
                factor = factor * _ramp(segment - 1 - index, fade_out) // _SCALE
            output_index = output_start + index
            for roles, start, end, gain in duck_ranges:
                if track.role in roles and start <= output_index < end:
                    factor = factor * gain // _SCALE
            source_index = (trim_start + index) * info["channels"]
            target_index = output_index * mix_channels
            if mix_channels == 1:
                mixed[target_index] += _signed_round(samples[source_index], factor, _SCALE)
            elif info["channels"] == 1:
                value = _signed_round(samples[source_index], factor, _SCALE)
                mixed[target_index] += value
                mixed[target_index + 1] += value
            else:
                mixed[target_index] += _signed_round(samples[source_index], factor, _SCALE)
                mixed[target_index + 1] += _signed_round(samples[source_index + 1], factor, _SCALE)

    pre_peak = max((abs(value) for value in mixed), default=0)
    scale_num = 1
    scale_den = 1
    target_sample = round(32767 * timeline.target_peak)
    if timeline.normalization == "attenuate-peak" and pre_peak > target_sample and pre_peak > 0:
        scale_num = target_sample
        scale_den = pre_peak

    output = array("h")
    clipped = 0
    output_peak = 0
    for value in mixed:
        scaled = _signed_round(value, scale_num, scale_den)
        if scaled < -32768 or scaled > 32767:
            if timeline.clipping == "error":
                raise CompositionError(
                    "Audio mix clips; lower gain or choose explicit normalization/limit policy."
                )
            clipped += 1
            scaled = max(-32768, min(32767, scaled))
        output.append(scaled)
        output_peak = max(output_peak, abs(scaled))
    if sys.byteorder != "little":
        output.byteswap()

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target:
        target.setnchannels(mix_channels)
        target.setsampwidth(2)
        target.setframerate(sample_rate)
        target.writeframes(output.tobytes())
    data = buffer.getvalue()
    receipt = {
        "schema": "ai-video-audio-mix/v1",
        "timeline_schema": timeline.schema_name,
        "mix_order": [track.id for track in timeline.tracks],
        "tracks": track_records,
        "ducking": [rule.model_dump() for rule in timeline.ducking],
        "sample_rate": sample_rate,
        "channels": mix_channels,
        "sample_width_bytes": 2,
        "production_frames": total_frames,
        "output_sample_frames": output_sample_frames,
        "source_bytes": source_bytes,
        "pre_normalization_peak_sample": pre_peak,
        "normalization": timeline.normalization,
        "target_peak": timeline.target_peak,
        "normalization_scale": {"numerator": scale_num, "denominator": scale_den},
        "clipping": timeline.clipping,
        "clipped_channel_samples": clipped,
        "output_peak_sample": output_peak,
        "output_wav_sha256": digest(data),
        "output_wav_bytes": len(data),
        "resampling": False,
        "generated_audio": False,
    }
    return AudioMixResult(data, receipt)
