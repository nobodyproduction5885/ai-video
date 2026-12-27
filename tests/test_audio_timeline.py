"""Deterministic compile-time multi-track audio timeline coverage."""

from __future__ import annotations

import io
import json
import shutil
import struct
import sys
import wave
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts import prepare_audio_example
from scripts.audio_fixture import audio_sources, square_wav
from scripts.prepare_audio_example import prepare_example

from app.composition.audio_compile import audio_authoring_schema
from app.composition.audio_mix import mix_audio
from app.composition.audio_types import AudioTimeline
from app.composition.bundles import load_production, pack_production
from app.composition.compiler import check_compile, compile_authoring, compile_source
from app.composition.packages import CompositionError, canonical, digest


ROOT = Path(__file__).resolve().parents[1]


def recipe() -> dict:
    value = json.loads((ROOT / "examples/audio/mix/authoring.json").read_bytes())
    assert isinstance(value, dict)
    return value


def timeline() -> AudioTimeline:
    return AudioTimeline.model_validate(recipe()["audio_timeline"])


def test_fixture_hashes_match_committed_recipe():
    expected = {track["path"]: track["sha256"] for track in recipe()["audio_timeline"]["tracks"]}
    assert {path: digest(data) for path, data in audio_sources().items()} == expected


def test_prepare_audio_cli_preserves_existing_destination(tmp_path, monkeypatch):
    source = tmp_path / "existing source"
    source.mkdir()
    marker = source / "authoring.json"
    marker.write_bytes(b"user-owned project")
    monkeypatch.setattr(sys, "argv", ["prepare_audio_example.py", str(source)])
    with pytest.raises(FileExistsError):
        prepare_audio_example.main()
    assert marker.read_bytes() == b"user-owned project"
    assert list(source.iterdir()) == [marker]


def test_prepare_audio_validates_before_creating_destination(tmp_path, monkeypatch):
    sources = audio_sources()
    sources["audio/music.wav"] = b"corrupt fixture"
    monkeypatch.setattr(prepare_audio_example, "audio_sources", lambda: sources)
    destination = tmp_path / "never published"
    with pytest.raises(ValueError, match="pinned hash"):
        prepare_example(destination)
    assert not destination.exists()


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_prepare_audio_removes_only_its_failed_output(tmp_path, monkeypatch, failure):
    destination = tmp_path / "new source"
    marker = tmp_path / "user.wav"
    marker.write_bytes(b"preserved")
    write_bytes = Path.write_bytes

    def fail_authoring(path, data):
        if path == destination / "authoring.json":
            assert (destination / "audio/music.wav").is_file()
            raise failure("injected publication failure")
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail_authoring)
    with pytest.raises(failure, match="injected publication failure"):
        prepare_example(destination)
    assert not destination.exists()
    assert marker.read_bytes() == b"preserved"


def test_mix_is_deterministic_and_records_declared_rules():
    first = mix_audio(timeline(), audio_sources(), fps=24, total_frames=96)
    second = mix_audio(timeline(), audio_sources(), fps=24, total_frames=96)
    assert first.data == second.data
    assert first.receipt == second.receipt
    assert first.receipt["mix_order"] == ["voice", "bed", "cue"]
    assert first.receipt["sample_rate"] == 8000
    assert first.receipt["channels"] == 1
    assert first.receipt["output_sample_frames"] == 32000
    assert first.receipt["ducking"] == [
        {"roles": ["music"], "start_frame": 6, "end_frame": 72, "gain": 0.35}
    ]
    assert first.receipt["output_wav_sha256"] == digest(first.data)
    with wave.open(io.BytesIO(first.data), "rb") as stream:
        assert stream.getframerate() == 8000
        assert stream.getnchannels() == 1
        assert stream.getsampwidth() == 2
        assert stream.getnframes() == 32000


def test_normalization_and_clipping_are_explicit():
    source = square_wav(8000, 30000, 4)
    sources = {"a.wav": source, "b.wav": source}
    base = {
        "schema": "ai-video-audio-timeline/v1",
        "tracks": [
            {"id": "a", "role": "music", "path": "a.wav", "sha256": digest(source), "gain": 2.0},
            {"id": "b", "role": "sfx", "path": "b.wav", "sha256": digest(source), "gain": 2.0},
        ],
    }
    with pytest.raises(CompositionError, match="clips"):
        mix_audio(AudioTimeline.model_validate(base), sources, fps=24, total_frames=24)

    limited = AudioTimeline.model_validate({**base, "clipping": "limit"})
    result = mix_audio(limited, sources, fps=24, total_frames=24)
    assert result.receipt["clipped_channel_samples"] > 0
    assert result.receipt["output_peak_sample"] >= 32767

    normalized = AudioTimeline.model_validate(
        {**base, "normalization": "attenuate-peak", "target_peak": 0.5}
    )
    result = mix_audio(normalized, sources, fps=24, total_frames=24)
    assert result.receipt["normalization_scale"]["denominator"] > 1
    assert result.receipt["clipped_channel_samples"] == 0
    assert result.receipt["output_peak_sample"] <= round(32767 * 0.5)


def _pcm_values(values: list[int], *, channels: int = 1, rate: int = 8000) -> bytes:
    if len(values) % channels:
        raise ValueError("PCM fixture values must align to channel count.")
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(struct.pack("<" + "h" * len(values), *values))
    return output.getvalue()


def _read_pcm_values(data: bytes) -> tuple[int, int, tuple[int, ...]]:
    with wave.open(io.BytesIO(data), "rb") as stream:
        payload = stream.readframes(stream.getnframes())
        return (
            stream.getframerate(),
            stream.getnchannels(),
            struct.unpack("<" + "h" * (len(payload) // 2), payload),
        )


def test_track_limit_and_receipt_keep_declared_order():
    source = _pcm_values([100] * 1000)
    tracks = [
        {"id": f"track-{i}", "role": "sfx", "path": "cue.wav", "sha256": digest(source)}
        for i in reversed(range(16))
    ]
    result = mix_audio(
        AudioTimeline.model_validate({"tracks": tracks}),
        {"cue.wav": source},
        fps=8,
        total_frames=1,
    )
    assert _read_pcm_values(result.data)[2] == (1600,) * 1000
    assert result.receipt["mix_order"] == [track["id"] for track in tracks]
    assert [track["id"] for track in result.receipt["tracks"]] == result.receipt["mix_order"]
    with pytest.raises(ValidationError):
        AudioTimeline.model_validate({"tracks": [*tracks, {**tracks[0], "id": "seventeenth"}]})


def test_limit_counts_channel_samples_and_normalization_never_amplifies():
    source = _pcm_values([20000, -20000, -20000, 1000, 500, -500], channels=2)
    track = {"id": "cue", "role": "sfx", "path": "cue.wav", "sha256": digest(source), "gain": 2.0}
    result = mix_audio(
        AudioTimeline.model_validate({"tracks": [track], "clipping": "limit"}),
        {"cue.wav": source},
        fps=8,
        total_frames=1,
    )
    assert _read_pcm_values(result.data)[2][:6] == (32767, -32768, -32768, 2000, 1000, -1000)
    assert result.receipt["clipped_channel_samples"] == 3
    assert result.receipt["pre_normalization_peak_sample"] == 40000
    quiet = {**track, "gain": 0.25}
    result = mix_audio(
        AudioTimeline.model_validate(
            {"tracks": [quiet], "normalization": "attenuate-peak", "target_peak": 0.5}
        ),
        {"cue.wav": source},
        fps=8,
        total_frames=1,
    )
    assert _read_pcm_values(result.data)[2][:6] == (5000, -5000, -5000, 250, 125, -125)
    assert result.receipt["normalization_scale"] == {"numerator": 1, "denominator": 1}
    assert result.receipt["clipped_channel_samples"] == 0


@pytest.mark.parametrize("width", [1, 3, 4])
def test_sources_must_be_16_bit_pcm(width):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as source:
        source.setnchannels(1)
        source.setsampwidth(width)
        source.setframerate(8000)
        source.writeframes(bytes(1000 * width))
    data = buffer.getvalue()
    track = {"id": "cue", "role": "sfx", "path": "cue.wav", "sha256": digest(data)}
    with pytest.raises(CompositionError, match="16-bit PCM"):
        mix_audio(
            AudioTimeline.model_validate({"tracks": [track]}),
            {"cue.wav": data},
            fps=8,
            total_frames=1,
        )


@pytest.mark.parametrize("patch", [{"mute": True}, {"gain": 0.0}])
def test_ducking_rejects_inaudible_target_roles(patch):
    data = _pcm_values([1000] * 1000)
    track = {"id": "bed", "role": "music", "path": "bed.wav", "sha256": digest(data), **patch}
    value = {
        "tracks": [track],
        "ducking": [{"roles": ["music"], "start_frame": 0, "end_frame": 1, "gain": 0.5}],
    }
    with pytest.raises(CompositionError, match="no audible track role"):
        mix_audio(AudioTimeline.model_validate(value), {"bed.wav": data}, fps=8, total_frames=1)


def test_fades_ducking_and_mute_have_exact_sample_effects():
    rate = 8000
    fps = 8
    voice = _pcm_values([1000] * 4000, rate=rate)
    music = _pcm_values([2000] * 4000, rate=rate)
    muted = _pcm_values([30000] * 4000, rate=rate)
    value = {
        "tracks": [
            {
                "id": "voice",
                "role": "narration",
                "path": "voice.wav",
                "sha256": digest(voice),
            },
            {
                "id": "bed",
                "role": "music",
                "path": "music.wav",
                "sha256": digest(music),
                "fade_in_frames": 1,
                "fade_out_frames": 1,
            },
            {
                "id": "muted",
                "role": "sfx",
                "path": "muted.wav",
                "sha256": digest(muted),
                "mute": True,
            },
        ],
        "ducking": [{"roles": ["music"], "start_frame": 1, "end_frame": 3, "gain": 0.5}],
    }
    result = mix_audio(
        AudioTimeline.model_validate(value),
        {"voice.wav": voice, "music.wav": music, "muted.wav": muted},
        fps=fps,
        total_frames=4,
    )
    sample_rate, channels, samples = _read_pcm_values(result.data)
    assert (sample_rate, channels) == (rate, 1)
    assert samples[0] == 1000
    assert samples[1] == 1002
    assert samples[499] == 1999
    assert samples[999] == 3000
    assert samples[1000] == 2000
    assert samples[2500] == 2000
    assert samples[3000] == 3000
    assert samples[3500] == 1999
    assert samples[3998] == 1002
    assert samples[3999] == 1000
    assert result.receipt["clipped_channel_samples"] == 0


def test_trim_and_timeline_placement_are_frame_exact():
    rate = 8000
    fps = 8
    source = _pcm_values(
        [100] * 1000 + [200] * 1000 + [300] * 1000 + [400] * 1000,
        rate=rate,
    )
    timeline = AudioTimeline.model_validate(
        {
            "tracks": [
                {
                    "id": "cue",
                    "role": "sfx",
                    "path": "cue.wav",
                    "sha256": digest(source),
                    "start_frame": 1,
                    "trim_start_frame": 1,
                    "trim_end_frame": 3,
                }
            ]
        }
    )
    result = mix_audio(timeline, {"cue.wav": source}, fps=fps, total_frames=4)
    _, _, samples = _read_pcm_values(result.data)
    assert samples[:1000] == (0,) * 1000
    assert samples[1000:2000] == (200,) * 1000
    assert samples[2000:3000] == (300,) * 1000
    assert samples[3000:] == (0,) * 1000


def test_mono_sources_upmix_deterministically_when_any_track_is_stereo():
    mono = _pcm_values([1000] * 1000)
    stereo = _pcm_values([value for _ in range(1000) for value in (2000, -2000)], channels=2)
    timeline = AudioTimeline.model_validate(
        {
            "tracks": [
                {"id": "mono", "role": "narration", "path": "mono.wav", "sha256": digest(mono)},
                {"id": "stereo", "role": "music", "path": "stereo.wav", "sha256": digest(stereo)},
            ]
        }
    )
    result = mix_audio(
        timeline,
        {"mono.wav": mono, "stereo.wav": stereo},
        fps=8,
        total_frames=1,
    )
    _, channels, samples = _read_pcm_values(result.data)
    assert channels == 2
    assert samples[:6] == (3000, -1000, 3000, -1000, 3000, -1000)


@pytest.mark.parametrize(
    "ducking,match",
    [
        (
            [{"roles": ["music"], "start_frame": 0, "end_frame": 2, "gain": 0.5}],
            "exceeds the production timeline",
        ),
        (
            [{"roles": ["sfx"], "start_frame": 0, "end_frame": 1, "gain": 0.5}],
            "no audible track role",
        ),
    ],
)
def test_ducking_must_be_effective_and_inside_production(ducking, match):
    source = _pcm_values([1000] * 1000)
    timeline = AudioTimeline.model_validate(
        {
            "tracks": [
                {"id": "bed", "role": "music", "path": "music.wav", "sha256": digest(source)}
            ],
            "ducking": ducking,
        }
    )
    with pytest.raises(CompositionError, match=match):
        mix_audio(timeline, {"music.wav": source}, fps=8, total_frames=1)


def test_sample_rates_must_match_and_no_resampling_occurs():
    a = square_wav(8000, 1000, 4, rate=8000)
    b = square_wav(16000, 1000, 4, rate=16000)
    value = {
        "tracks": [
            {"id": "a", "role": "music", "path": "a.wav", "sha256": digest(a)},
            {"id": "b", "role": "sfx", "path": "b.wav", "sha256": digest(b)},
        ]
    }
    with pytest.raises(CompositionError, match="one sample rate"):
        mix_audio(
            AudioTimeline.model_validate(value), {"a.wav": a, "b.wav": b}, fps=24, total_frames=48
        )


@pytest.mark.parametrize(
    "patch",
    [
        {"tracks": []},
        {
            "tracks": [
                {"id": "x", "role": "music", "path": "a.wav", "sha256": "0" * 64},
                {"id": "x", "role": "sfx", "path": "b.wav", "sha256": "1" * 64},
            ]
        },
        {
            "tracks": [
                {
                    "id": "x",
                    "role": "music",
                    "path": "a.wav",
                    "sha256": "0" * 64,
                    "trim_start_frame": 5,
                    "trim_end_frame": 5,
                }
            ]
        },
        {"tracks": [{"id": "x", "role": "guess", "path": "a.wav", "sha256": "0" * 64}]},
        {
            "tracks": [{"id": "x", "role": "music", "path": "a.wav", "sha256": "0" * 64}],
            "ducking": [
                {"roles": ["music", "music"], "start_frame": 0, "end_frame": 1, "gain": 0.5}
            ],
        },
    ],
)
def test_audio_contract_rejects_invalid_rules(patch):
    with pytest.raises(ValidationError):
        AudioTimeline.model_validate(patch)


@pytest.mark.parametrize("path", ["../cue.wav", "/cue.wav", "C:/cue.wav", "https://host/cue.wav"])
def test_audio_source_paths_are_local_and_portable(path):
    with pytest.raises(ValidationError, match="path"):
        AudioTimeline.model_validate(
            {"tracks": [{"id": "cue", "role": "sfx", "path": path, "sha256": "0" * 64}]}
        )


def test_authoring_v3_compiles_to_one_portable_wav(tmp_path):
    source = tmp_path / "audio authoring"
    prepare_example(source)
    before = {
        p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    checked = check_compile(source)
    result = compile_source(source)
    assert result.receipt == checked
    assert result.receipt["authoring_schema"] == "ai-video-authoring/v3"
    assert result.receipt["audio_mix"]["source_tracks_packaged"] is False
    assert result.snapshot.plan.schema_name == "ai-video-project/v2"
    assert result.snapshot.plan.audio is not None
    wavs = [name for name in result.snapshot.media if name.endswith(".wav")]
    assert wavs == [result.receipt["audio_mix"]["compiled_path"]]
    assert not {"audio/narration.wav", "audio/music.wav", "audio/sfx.wav"} & set(
        result.snapshot.media
    )

    destination = tmp_path / "compiled"
    receipt = compile_authoring(source, destination)
    assert receipt == checked
    archive = tmp_path / "production.zip"
    pack_production(destination, archive)
    shutil.rmtree(source)
    assert load_production(destination).plan.audio is not None
    assert load_production(archive).plan.encoded() == load_production(destination).plan.encoded()
    assert before["authoring.json"] == canonical(recipe())


def test_authoring_v3_failure_never_publishes(tmp_path):
    source = tmp_path / "bad audio"
    prepare_example(source)
    value = json.loads((source / "authoring.json").read_bytes())
    value["audio_timeline"]["tracks"][0]["sha256"] = "0" * 64
    (source / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError, match="hash"):
        compile_authoring(source, tmp_path / "never")
    assert not (tmp_path / "never").exists()


@pytest.mark.parametrize("corrupt", [b"not a WAV", b"RIFF"])
def test_corrupt_sources_fail_before_publication(tmp_path, corrupt):
    source = tmp_path / "corrupt audio"
    prepare_example(source)
    value = recipe()
    track = value["audio_timeline"]["tracks"][0]
    (source / track["path"]).write_bytes(corrupt)
    track["sha256"] = digest(corrupt)
    (source / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError, match="PCM WAV"):
        compile_authoring(source, tmp_path / "never")
    assert not (tmp_path / "never").exists()
    assert (source / track["path"]).read_bytes() == corrupt


def test_captions_are_independent_of_the_audio_mix(tmp_path):
    source = tmp_path / "audio source"
    prepare_example(source)
    first = compile_source(source)
    value = recipe()
    value["scene_templates"]["mix"]["caption"] = "Independent caption text"
    (source / "authoring.json").write_bytes(canonical(value))
    second = compile_source(source)
    assert second.receipt["audio_mix"] == first.receipt["audio_mix"]
    assert second.snapshot.plan.scenes[0].caption == "Independent caption text"
    assert second.receipt["plan_sha256"] != first.receipt["plan_sha256"]


def test_compiled_mix_tampering_fails_existing_v2_integrity_checks(tmp_path):
    source = tmp_path / "audio source"
    prepare_example(source)
    destination = tmp_path / "compiled"
    compilation = compile_authoring(source, destination)
    mixed = destination / compilation["audio_mix"]["compiled_path"]
    data = mixed.read_bytes()
    mixed.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(CompositionError, match="hash"):
        load_production(destination)
    assert check_compile(source) == compilation


def test_authoring_v3_schema_is_explicit():
    schema = audio_authoring_schema()
    assert schema["properties"]["schema"]["const"] == "ai-video-authoring/v3"
    assert "audio_timeline" in schema["required"]
    assert "audio" not in schema["properties"]
