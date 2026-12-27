"""Unit coverage for the renderer-neutral #12 benchmark harness."""

from __future__ import annotations

import json
import queue
import threading
from pathlib import Path

import pytest
from scripts import benchmark_render
from scripts.benchmark_render import _stage_timings, aggregate, inventory, prepare_case


def _event(stage: str, elapsed: float) -> dict:
    return {
        "elapsed_seconds": elapsed,
        "event": {
            "schema": "ai-video-progress/v1",
            "sequence": 1,
            "operation": "render",
            "stage": stage,
        },
    }


def test_stage_timings_use_first_stage_boundaries():
    events = [
        _event("validating", 0.1),
        _event("compositing", 0.5),
        _event("compositing", 1.0),
        _event("encoding", 3.0),
        _event("verifying", 4.25),
        _event("complete", 5.0),
    ]
    result = _stage_timings(events, 5.2)
    assert result == {
        "startup_seconds": pytest.approx(0.1),
        "validation_load_seconds": pytest.approx(0.4),
        "compositing_png_seconds": pytest.approx(2.5),
        "encoding_seconds": pytest.approx(1.25),
        "verification_seconds": pytest.approx(0.75),
        "completion_tail_seconds": pytest.approx(0.2),
        "process_seconds": pytest.approx(5.2),
    }


def test_stage_timings_require_complete_monotonic_progress():
    with pytest.raises(ValueError, match="Missing"):
        _stage_timings([_event("validating", 0.1)], 1.0)
    events = [
        _event("validating", 0.1),
        _event("compositing", 1.0),
        _event("encoding", 0.9),
        _event("verifying", 1.2),
        _event("complete", 1.3),
    ]
    with pytest.raises(ValueError, match="monotonic"):
        _stage_timings(events, 1.4)


def test_pipe_stage_timings_label_feed_and_drain_without_changing_boundaries():
    events = [
        _event(stage, float(index))
        for index, stage in enumerate(
            ("validating", "compositing", "encoding", "verifying", "complete"), start=1
        )
    ]
    png = _stage_timings(events, 6.0, "png")
    pipe = _stage_timings(events, 6.0, "pipe")
    assert "compositing_png_seconds" not in pipe
    assert pipe.pop("compositing_feed_seconds") == png.pop("compositing_png_seconds")
    assert pipe == png


@pytest.mark.parametrize("process_seconds", [float("nan"), float("inf"), -1.0])
def test_stage_timings_reject_invalid_process_duration(process_seconds):
    events = [
        _event(stage, index / 10)
        for index, stage in enumerate(
            ("validating", "compositing", "encoding", "verifying", "complete"), start=1
        )
    ]
    with pytest.raises(ValueError):
        _stage_timings(events, process_seconds)


def test_aggregate_requires_stable_semantic_identity():
    base = {
        "timings": {
            "startup_seconds": 0.1,
            "validation_load_seconds": 0.2,
            "compositing_png_seconds": 1.0,
            "encoding_seconds": 0.5,
            "verification_seconds": 0.3,
            "completion_tail_seconds": 0.1,
            "process_seconds": 2.2,
        },
        "plan_sha256": "a" * 64,
        "composited_rgb_sha256": "b" * 64,
        "audio_hash": None,
        "video_sha256": "c" * 64,
    }
    second = {
        **base,
        "timings": {**base["timings"], "process_seconds": 2.4},
    }
    result = aggregate([base, second])
    assert result["runs"] == 2
    assert result["median_seconds"]["process_seconds"] == pytest.approx(2.3)
    assert result["semantic_identity_stable"] is True
    assert result["encoded_video_sha256_stable"] is True

    changed = {**second, "composited_rgb_sha256": "d" * 64}
    with pytest.raises(ValueError, match="semantic"):
        aggregate([base, changed])

    changed_encoding = {**second, "video_sha256": "e" * 64}
    encoding_result = aggregate([base, changed_encoding])
    assert encoding_result["semantic_identity_stable"] is True
    assert encoding_result["encoded_video_sha256_stable"] is False


def _source_fixture(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    project = {
        "schema": "ai-video-project/v2",
        "title": "Preserved fixture",
        "canvas": {"width": 1280, "height": 720, "fps": 24},
        "scenes": [{"id": f"scene-{index}", "frames": 192} for index in range(3)],
        "audio": {"path": "audio/cue.wav", "start_frame": 6, "gain": 0.6},
    }
    (source / "project.json").write_bytes(json.dumps(project, indent=2).encode("utf-8") + b"\r\n")
    (source / "assets").mkdir()
    (source / "assets" / "tracked.png").write_bytes(b"fixture image bytes")
    (source / "audio").mkdir()
    (source / "audio" / "cue.wav").write_bytes(b"fixture audio bytes")
    return source


def test_prepare_cases_preserves_source_and_only_changes_owned_1080_canvas(tmp_path):
    source = _source_fixture(tmp_path)
    before = inventory(source)
    original_project = json.loads((source / "project.json").read_bytes())
    copied_720 = tmp_path / "720"
    copied_1080 = tmp_path / "1080"

    metadata_720 = prepare_case(source, copied_720, 1280, 720)
    metadata_1080 = prepare_case(source, copied_1080, 1920, 1080)

    assert inventory(source) == before
    assert inventory(copied_720) == before
    copied_inventory = inventory(copied_1080)
    assert copied_inventory.keys() == before.keys()
    assert copied_inventory["project.json"] != before["project.json"]
    assert {name: value for name, value in copied_inventory.items() if name != "project.json"} == {
        name: value for name, value in before.items() if name != "project.json"
    }
    expected_project = {
        **original_project,
        "canvas": {**original_project["canvas"], "width": 1920, "height": 1080},
    }
    assert json.loads((copied_1080 / "project.json").read_bytes()) == expected_project
    for metadata in (metadata_720, metadata_1080):
        assert metadata["fps"] == 24
        assert metadata["frames"] == 576
        assert metadata["duration_seconds"] == 24
    assert (metadata_720["width"], metadata_720["height"]) == (1280, 720)
    assert (metadata_1080["width"], metadata_1080["height"]) == (1920, 1080)


@pytest.mark.parametrize("field,value", [("width", 640), ("height", 480), ("fps", 30)])
def test_prepare_case_rejects_wrong_source_canvas_without_changing_source(tmp_path, field, value):
    source = _source_fixture(tmp_path)
    project_path = source / "project.json"
    project = json.loads(project_path.read_bytes())
    project["canvas"][field] = value
    project_path.write_bytes(json.dumps(project).encode("utf-8"))
    before = inventory(source)

    with pytest.raises(ValueError):
        prepare_case(source, tmp_path / "copy", 1280, 720)

    assert inventory(source) == before


@pytest.mark.parametrize("frame_transport", ["png", "pipe"])
@pytest.mark.parametrize("matching_receipt", [True, False])
def test_process_duration_uses_exit_observation_not_delayed_progress_drain(
    tmp_path, monkeypatch, frame_transport, matching_receipt
):
    progress_read = threading.Event()
    exit_observed = threading.Event()
    process_exited = threading.Event()
    clock = threading.local()
    main_thread = threading.current_thread()
    main_clock_calls = 0
    stages = ("validating", "compositing", "encoding", "verifying", "complete")
    receipt = {
        "schema": "ai-video-receipt/v1",
        "recipe": {"frame_transport": frame_transport if matching_receipt else "unsupported"},
        "plan_sha256": "a" * 64,
        "composited_rgb_sha256": "b" * 64,
        "audio_hash": "c" * 64,
        "files": {"video.mp4": {"sha256": "d" * 64, "size": 123}},
        "validation": {"full_decode": "passed"},
    }

    def observed_time():
        nonlocal main_clock_calls
        if threading.current_thread() is main_thread:
            main_clock_calls += 1
            return 0.0 if main_clock_calls == 1 else 100.0
        if hasattr(clock, "progress_time"):
            return clock.progress_time
        exit_observed.set()
        return 6.0

    class ProgressStream:
        def __iter__(self):
            for index, stage in enumerate(stages, start=1):
                clock.progress_time = float(index)
                yield json.dumps(_event(stage, index)["event"]) + "\n"
            progress_read.set()

        def close(self):
            pass

    class FakeProcess:
        pid = 12345

        def __init__(self, command, **kwargs):
            assert command[1:4] == ["-m", "app.composition", "render"]
            assert "--progress" in command
            assert command[command.index("--frame-transport") + 1] == frame_transport
            assert kwargs["shell"] is False
            kwargs["stdout"].write(json.dumps(receipt))
            kwargs["stdout"].flush()
            self.stderr = ProgressStream()

        def poll(self):
            return 0 if process_exited.is_set() else None

        def wait(self):
            assert progress_read.wait(timeout=2), "progress reader did not finish"
            process_exited.set()
            return 0

    real_queue = queue.Queue

    class DelayedDrainQueue(real_queue):
        def get(self, *args, **kwargs):
            assert exit_observed.wait(timeout=2), "independent process waiter did not observe exit"
            return super().get(*args, **kwargs)

    monkeypatch.setattr(benchmark_render.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(benchmark_render.time, "perf_counter", observed_time)
    monkeypatch.setattr(benchmark_render.queue, "Queue", DelayedDrainQueue)

    def run():
        return benchmark_render.run_render(
            tmp_path / "source",
            tmp_path / "destination",
            tmp_path / "evidence",
            timeout_seconds=900,
            frame_transport=frame_transport,
        )

    if not matching_receipt:
        with pytest.raises(ValueError, match="selected frame transport"):
            run()
        return
    result = run()

    assert result["timings"]["process_seconds"] == 6.0
    assert result["timings"]["completion_tail_seconds"] == 1.0
    assert result["video_sha256"] == receipt["files"]["video.mp4"]["sha256"]
    assert result["frame_transport"] == frame_transport


@pytest.mark.parametrize("selection", [None, "png", "pipe"])
def test_main_selects_and_records_explicit_transport(tmp_path, monkeypatch, selection):
    from app import media_runtime
    from app.composition import identity

    source = _source_fixture(tmp_path)
    output = tmp_path / "evidence"
    arguments = [
        "benchmark_render.py",
        "--output",
        str(output),
        "--source",
        str(source),
        "--repeat",
        "1",
    ]
    if selection is not None:
        arguments.extend(["--frame-transport", selection])
    expected_transport = selection or "png"
    calls = []

    def render(source, destination, evidence, *, timeout_seconds, frame_transport):
        calls.append(frame_transport)
        return {
            "frame_transport": frame_transport,
            "timings": {"process_seconds": 1.0},
            "plan_sha256": "a" * 64,
            "composited_rgb_sha256": "b" * 64,
            "audio_hash": None,
            "video_sha256": "c" * 64,
        }

    monkeypatch.setattr(benchmark_render.sys, "argv", arguments)
    monkeypatch.setattr(benchmark_render, "run_render", render)
    monkeypatch.setattr(benchmark_render, "git_revision", lambda: "d" * 40)
    monkeypatch.setattr(identity, "engine_identity", lambda: {"source_sha256": "e" * 64})
    monkeypatch.setattr(media_runtime, "runtime_status", lambda: {"tools_ready": True})
    assert benchmark_render.main() == 0
    summary = json.loads((output / "summary.json").read_bytes())
    assert calls == [expected_transport, expected_transport]
    assert summary["frame_transport"] == expected_transport
    assert summary["source_unchanged"] is True
    if expected_transport == "pipe":
        assert "overlapping" in summary["timing_semantics"]["compositing"]
        assert "drain" in summary["timing_semantics"]["encoding"]
    else:
        assert "PNG" in summary["timing_semantics"]["compositing"]


def test_main_rejects_unknown_transport_before_creating_evidence(tmp_path, monkeypatch):
    output = tmp_path / "evidence"
    monkeypatch.setattr(
        benchmark_render.sys,
        "argv",
        ["benchmark_render.py", "--output", str(output), "--frame-transport", "automatic"],
    )
    with pytest.raises(SystemExit) as error:
        benchmark_render.main()
    assert error.value.code == 2
    assert not output.exists()
