"""Explicit scene iteration preserves compositor, input and publication boundaries."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest
from PIL import Image

from app import media_runtime
from app.composition import scenes
from app.composition.bundles import load_production, pack_production, prepare_audio
from app.composition.demo import create_demo
from app.composition.packages import CompositionError, canonical, digest
from app.composition.raster import RulesCompositor
from app.composition.render import production_inputs, render_project, verify_output
from app.composition.scenes import render_scene, verify_scene
from app.media_runtime import MediaError, RenderCancelled, runtime_status


ROOT = Path(__file__).resolve().parents[1]
CACHE_BUDGET = 2 * 1024 * 1024


@pytest.fixture(scope="module")
def media_tools():
    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required for real-media acceptance")
    return status


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    value = {
        "schema": "ai-video-project/v2",
        "title": "Scene review source",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {},
        "scenes": [
            {
                "id": "scene-a",
                "frames": 12,
                "background": "#112233",
                "caption": "First scene",
                "layers": [
                    {
                        "id": "moving",
                        "source": {"type": "rectangle", "fill": "#FF4400"},
                        "transform": {"width": 0.2, "height": 0.4},
                        "keyframes": [{"frame": 0, "x": 0.0}, {"frame": 11, "x": 0.7}],
                    }
                ],
            },
            {
                "id": "scene-b",
                "frames": 18,
                "background": "#334455",
                "caption": "Second scene",
                "layers": [
                    {
                        "id": "label",
                        "source": {"type": "text", "text": "B", "font_size": 0.2},
                    }
                ],
            },
        ],
    }
    (root / "project.json").write_bytes(canonical(value))
    return root


def inventory(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def edit_project(root, change):
    path = root / "project.json"
    value = json.loads(path.read_bytes())
    change(value)
    path.write_bytes(canonical(value))


def cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "app.composition", *map(str, arguments)],
        cwd=ROOT,
        capture_output=True,
        timeout=45,
    )


def assert_unpublished(output):
    assert not (output / "artifact").exists()
    assert not (output / ".working").exists()
    assert not any(thread.name == "ai-video-frame-writer" for thread in threading.enumerate())


@pytest.mark.parametrize(
    "selection",
    [
        {},
        {"scene_index": 0, "scene_id": "scene-a"},
        {"scene_index": -1},
        {"scene_index": 2},
        {"scene_index": True},
        {"scene_index": "0"},
        {"scene_id": "missing"},
        {"scene_id": ""},
        {"scene_id": 0},
    ],
)
def test_selection_is_explicit_strict_and_prepublication(project, tmp_path, selection):
    output = tmp_path / "rejected"
    before = inventory(project)
    with pytest.raises(CompositionError):
        render_scene(project, output, **selection)
    assert not output.exists()
    assert inventory(project) == before


@pytest.mark.parametrize("selection", [{"scene_index": 0}, {"scene_id": "scene-a"}])
def test_duplicate_scene_ids_never_resolve_ambiguously(project, tmp_path, selection):
    edit_project(project, lambda value: value["scenes"][1].update(id="scene-a"))
    output = tmp_path / "rejected"
    with pytest.raises(CompositionError):
        render_scene(project, output, **selection)
    assert not output.exists()


def test_v1_scene_selection_requires_existing_numeric_index(tmp_path, media_tools):
    source = tmp_path / "v1"
    create_demo(source, seconds_per_scene=1)
    before = inventory(source)
    receipt = render_scene(source, tmp_path / "v1-scene", scene_index=1)
    assert receipt["selected_scene"] == {"index": 1, "id": None, "frames": 12, "start_frame": 12}
    assert receipt["validation"]["full_decode"] == "passed"
    with pytest.raises(CompositionError):
        render_scene(source, tmp_path / "invented", scene_id="scene-2")
    assert not (tmp_path / "invented").exists()
    assert inventory(source) == before


@pytest.mark.parametrize(
    "cache_options",
    [
        {"cache_max_bytes": CACHE_BUDGET},
        {"cache_dir": "cache"},
        {"cache_dir": "cache", "cache_max_bytes": True},
        {"cache_dir": "cache", "cache_max_bytes": 0},
        {"cache_dir": "cache", "cache_max_bytes": -1},
    ],
)
def test_cache_configuration_must_be_explicit_and_bounded(project, tmp_path, cache_options):
    if "cache_dir" in cache_options:
        cache_options = {**cache_options, "cache_dir": tmp_path / cache_options["cache_dir"]}
    output = tmp_path / "rejected"
    with pytest.raises((CompositionError, ValueError)):
        render_scene(project, output, scene_index=0, **cache_options)
    assert not output.exists()


def test_no_cache_scene_matches_original_compositor_and_is_not_delivery(
    project, tmp_path, media_tools
):
    before = inventory(project)
    plan, _, _, compositor, inputs = production_inputs(project)
    rgb = hashlib.sha256()
    try:
        for frame in range(plan.scenes[1].frames):
            with compositor.frame(1, frame) as image:
                rgb.update(image.tobytes())
    finally:
        compositor.close()
    output = tmp_path / "scene"
    receipt = render_scene(project, output, scene_id="scene-b")
    assert receipt["schema"] == "ai-video-scene-artifact/v1"
    assert receipt["state"] == "verified"
    assert receipt["purpose"] == "iteration-review"
    assert receipt["source_plan_sha256"] == digest(plan.encoded())
    assert receipt["selected_scene"] == {
        "index": 1,
        "id": "scene-b",
        "frames": 18,
        "start_frame": 12,
    }
    assert receipt["composited_rgb_sha256"] == rgb.hexdigest()
    assert receipt["audio_hash"] is None
    assert receipt["inputs"] == inputs
    assert receipt["cache"]["status"] == "disabled"
    assert receipt["validation"]["full_decode"] == "passed"
    assert receipt["validation"]["video_frames"] == 18
    assert receipt["validation"]["captions"] is True
    video = (output / "artifact/video.mp4").read_bytes()
    assert receipt["video"] == {"sha256": digest(video), "size": len(video)}
    assert verify_scene(output) == receipt
    assert not (output / "result").exists()
    assert not (output / ".working").exists()
    with pytest.raises((CompositionError, OSError)):
        verify_output(output, decode=True)
    assert inventory(project) == before


def test_index_id_and_input_json_spelling_have_same_scene_identity(project, tmp_path, media_tools):
    first = render_scene(project, tmp_path / "index", scene_index=0)
    path = project / "project.json"
    # Whitespace and object insertion order are not semantic identity.
    value = json.loads(path.read_bytes())
    path.write_text(json.dumps(dict(reversed(list(value.items()))), indent=4), encoding="utf-8")
    second = render_scene(path, tmp_path / "id", scene_id="scene-a")
    for key in (
        "source_plan_sha256",
        "scene_semantic_sha256",
        "composited_rgb_sha256",
        "cache_key",
        "artifact_sha256",
    ):
        assert first[key] == second[key]


def test_portable_zip_scene_allows_sibling_output_cache_and_preserves_source(
    project, tmp_path, media_tools
):
    archive = tmp_path / "portable.zip"
    pack_production(project, archive)
    before_archive, before_project = archive.read_bytes(), inventory(project)
    options = {
        "scene_id": "scene-a",
        "cache_dir": tmp_path / "cache",
        "cache_max_bytes": CACHE_BUDGET,
    }
    cold = render_scene(archive, tmp_path / "zip-scene-cold", **options)
    warm_output = tmp_path / "zip-scene-warm"
    warm = render_scene(archive, warm_output, **options)
    assert cold["cache"]["status"] == "miss"
    assert warm["cache"]["status"] == "hit"
    assert warm["artifact_sha256"] == cold["artifact_sha256"]
    assert verify_scene(warm_output) == warm
    assert archive.read_bytes() == before_archive
    assert inventory(project) == before_project


def test_warm_hit_skips_compositor_but_still_verifies_source_and_video(
    project, tmp_path, media_tools, monkeypatch
):
    cache = tmp_path / "cache"
    before = inventory(project)
    options = {"scene_index": 0, "cache_dir": cache, "cache_max_bytes": CACHE_BUDGET}
    cold = render_scene(project, tmp_path / "cold", **options)
    assert cold["cache"]["status"] == "miss"

    def unexpected_frame(*args):
        pytest.fail("A valid cache hit must not regenerate scene frames")

    monkeypatch.setattr(RulesCompositor, "frame", unexpected_frame)
    warm_output = tmp_path / "warm"
    warm = render_scene(project, warm_output, **options)
    assert warm["cache"]["status"] == "hit"
    assert 0 < warm["cache"]["bytes"] <= CACHE_BUDGET
    for key in ("cache_key", "artifact_sha256", "composited_rgb_sha256", "audio_hash", "video"):
        assert warm[key] == cold[key]
    assert verify_scene(warm_output) == warm
    assert inventory(project) == before
    # Input validation still runs on a hit, so a now-invalid source is not bypassed.
    edit_project(project, lambda value: value.update(unexpected="fail closed"))
    with pytest.raises(CompositionError):
        render_scene(project, tmp_path / "invalid", **options)
    assert not (tmp_path / "invalid").exists()


def test_edit_invalidates_selected_scene_without_invalidating_unchanged_scene(
    project, tmp_path, media_tools
):
    original = inventory(project)
    options = {"cache_dir": tmp_path / "cache", "cache_max_bytes": CACHE_BUDGET}
    first_a = render_scene(project, tmp_path / "a-before", scene_id="scene-a", **options)
    first_b = render_scene(project, tmp_path / "b-before", scene_id="scene-b", **options)
    edited = tmp_path / "edited"
    shutil.copytree(project, edited)
    edit_project(edited, lambda value: value["scenes"][0].update(background="#AA7788"))
    second_a = render_scene(edited, tmp_path / "a-after", scene_id="scene-a", **options)
    second_b = render_scene(edited, tmp_path / "b-after", scene_id="scene-b", **options)
    assert second_a["cache"]["status"] == "miss"
    assert second_b["cache"]["status"] == "hit"
    assert first_a["cache_key"] != second_a["cache_key"]
    assert first_a["composited_rgb_sha256"] != second_a["composited_rgb_sha256"]
    for key in ("cache_key", "artifact_sha256", "scene_semantic_sha256", "composited_rgb_sha256"):
        assert first_b[key] == second_b[key]
    assert first_b["source_plan_sha256"] != second_b["source_plan_sha256"]
    assert second_b["source_plan_sha256"] == digest(load_production(edited).plan.encoded())
    assert inventory(project) == original


def test_changed_validated_media_invalidates_cached_scene(project, tmp_path, media_tools):
    assets = project / "assets"
    assets.mkdir()
    image_path = assets / "supplied.png"
    Image.new("RGB", (8, 8), "red").save(image_path)

    def add_asset(value):
        value["assets"]["supplied"] = {"type": "image", "path": "assets/supplied.png"}
        value["scenes"][0]["layers"] = [
            {"id": "image", "source": {"type": "asset", "asset": "supplied"}}
        ]

    edit_project(project, add_asset)
    options = {"scene_index": 0, "cache_dir": tmp_path / "cache", "cache_max_bytes": CACHE_BUDGET}
    first = render_scene(project, tmp_path / "red", **options)
    Image.new("RGB", (8, 8), "blue").save(image_path)
    second = render_scene(project, tmp_path / "blue", **options)
    assert second["cache"]["status"] == "miss"
    assert first["cache_key"] != second["cache_key"]
    assert first["composited_rgb_sha256"] != second["composited_rgb_sha256"]
    assert first["inputs"] != second["inputs"]
    assert "project.json" not in second["inputs"]


def test_engine_and_toolchain_identities_bound_cache_key(
    project, tmp_path, media_tools, monkeypatch
):
    options = {"scene_index": 0, "cache_dir": tmp_path / "cache", "cache_max_bytes": CACHE_BUDGET}
    first = render_scene(project, tmp_path / "original", **options)
    original_identity = scenes.engine_identity
    changed_identity = copy.deepcopy(original_identity())
    changed_identity["source_sha256"] = "0" * 64
    monkeypatch.setattr(scenes, "engine_identity", lambda: changed_identity)
    second = render_scene(project, tmp_path / "new-engine", **options)
    assert second["cache"]["status"] == "miss"
    assert first["cache_key"] != second["cache_key"]
    monkeypatch.setattr(scenes, "engine_identity", original_identity)
    changed_tools = copy.deepcopy(media_tools)
    changed_tools["versions"]["ffmpeg"] += " simulated toolchain identity change"
    monkeypatch.setattr(
        scenes, "_scene_tool_versions", lambda deadline, cancel_file: changed_tools["versions"]
    )
    third = render_scene(project, tmp_path / "new-toolchain", **options)
    assert third["cache"]["status"] == "miss"
    assert len({first["cache_key"], second["cache_key"], third["cache_key"]}) == 3
    assert first["composited_rgb_sha256"] == second["composited_rgb_sha256"]
    assert first["composited_rgb_sha256"] == third["composited_rgb_sha256"]


def test_scene_tool_preflight_uses_remaining_deadline_and_no_encoder_listing(tmp_path, monkeypatch):
    stop = tmp_path / "STOP"
    calls = []

    def run(arguments, timeout, cancel_file):
        calls.append((arguments, timeout, cancel_file))
        time.sleep(0.01)
        return f"{arguments[0]} version test-toolchain\nAdditional build configuration\n"

    monkeypatch.setattr(scenes, "run_tool", run)
    versions = scenes._scene_tool_versions(time.monotonic() + 1, stop)
    assert versions == {
        "ffmpeg": "ffmpeg version test-toolchain",
        "ffprobe": "ffprobe version test-toolchain",
    }
    assert sorted(call[0] for call in calls) == [["ffmpeg", "-version"], ["ffprobe", "-version"]]
    assert all(0 < call[1] <= 1 for call in calls)
    assert all(call[2] == stop for call in calls)


def test_scene_tool_preflight_cancellation_propagates_before_publication(
    project, tmp_path, monkeypatch
):
    stop, output, calls = tmp_path / "STOP", tmp_path / "cancelled", []
    rendezvous = threading.Barrier(2)
    stopped = []

    def run(arguments, timeout, cancel_file):
        calls.append(arguments)
        assert 0 < timeout <= 2
        assert cancel_file == stop
        rendezvous.wait(timeout=5)
        stop.touch()
        try:
            media_runtime.check_stop(time.monotonic() + timeout, cancel_file)
        finally:
            stopped.append(arguments[0])
        pytest.fail("Cancellation must propagate from the owned tool query")

    monkeypatch.setattr(scenes, "run_tool", run)
    with pytest.raises(RenderCancelled):
        render_scene(project, output, scene_index=0, timeout=2, cancel_file=stop)
    assert sorted(calls) == [["ffmpeg", "-version"], ["ffprobe", "-version"]]
    assert sorted(stopped) == ["ffmpeg", "ffprobe"]
    assert not output.exists()


def test_scene_tool_preflight_expired_deadline_does_not_start_tool(monkeypatch):
    def unexpected_run(*args, **kwargs):
        pytest.fail("Expired scene deadline must be checked before launching a tool")

    monkeypatch.setattr(scenes, "run_tool", unexpected_run)
    with pytest.raises(MediaError, match="budget"):
        scenes._scene_tool_versions(time.monotonic() - 1, None)


@pytest.mark.parametrize("version", ["", "\n"])
def test_scene_tool_preflight_missing_version_fails_closed(monkeypatch, version):
    monkeypatch.setattr(scenes, "run_tool", lambda *args, **kwargs: version)
    with pytest.raises(MediaError):
        scenes._scene_tool_versions(time.monotonic() + 1, None)


@pytest.mark.parametrize("location", ["source", "source-child", "output-child", "common-parent"])
def test_cache_cannot_overlap_source_or_destination(project, tmp_path, location):
    before = inventory(project)
    output = tmp_path / "destination"
    cache = {
        "source": project,
        "source-child": project / "cache",
        "output-child": output / "cache",
        "common-parent": tmp_path,
    }[location]
    with pytest.raises(CompositionError):
        render_scene(project, output, scene_index=0, cache_dir=cache, cache_max_bytes=CACHE_BUDGET)
    assert not output.exists()
    assert inventory(project) == before


def test_output_cannot_be_published_inside_source(project):
    before = inventory(project)
    with pytest.raises(CompositionError):
        render_scene(project, project / "scene-output", scene_index=0)
    assert inventory(project) == before


def test_scene_audio_is_exact_timeline_slice_with_padding(project, tmp_path, media_tools):
    audio_path = project / "narration.wav"
    with wave.open(str(audio_path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"".join(struct.pack("<h", (i % 200) * 40) for i in range(12000)))
    edit_project(project, lambda value: value.update(audio={"path": "narration.wav"}))
    prepared = prepare_audio(load_production(project))
    assert prepared is not None
    with wave.open(io.BytesIO(prepared), "rb") as audio:
        audio.setpos(8000)
        samples = audio.readframes(12000)
    samples += b"\0" * (12000 * 2 - len(samples))
    expected = io.BytesIO()
    with wave.open(expected, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(samples)
    receipt = render_scene(project, tmp_path / "audio-scene", scene_index=1)
    assert receipt["audio_hash"] == digest(expected.getvalue())
    assert receipt["validation"]["audio"] is True
    assert receipt["validation"]["full_decode"] == "passed"


def test_existing_destination_is_untouched(project, tmp_path, media_tools):
    output = tmp_path / "existing"
    output.mkdir()
    (output / "sentinel").write_bytes(b"do not replace")
    before = inventory(output)
    with pytest.raises(FileExistsError):
        render_scene(project, output, scene_index=0)
    assert inventory(output) == before


def test_cancellation_before_render_creates_no_output_or_cache(project, tmp_path):
    stop = tmp_path / "STOP"
    stop.touch()
    output, cache = tmp_path / "cancelled", tmp_path / "cache"
    with pytest.raises(RenderCancelled):
        render_scene(
            project,
            output,
            scene_index=0,
            cache_dir=cache,
            cache_max_bytes=CACHE_BUDGET,
            cancel_file=stop,
        )
    assert not output.exists()
    assert not cache.exists()


def test_cancellation_during_scene_feed_reaps_encoder_and_never_publishes(
    project, tmp_path, media_tools, monkeypatch
):
    before = inventory(project)
    stop = tmp_path / "STOP"
    original = RulesCompositor.frame

    def frame(self, *args):
        image = original(self, *args)
        stop.touch()
        return image

    monkeypatch.setattr(RulesCompositor, "frame", frame)
    output = tmp_path / "cancelled"
    with pytest.raises(RenderCancelled):
        render_scene(project, output, scene_index=0, cancel_file=stop)
    assert_unpublished(output)
    assert json.loads((output / "job.json").read_bytes())["state"] == "cancelled"
    assert inventory(project) == before


def test_timeout_during_scene_feed_has_no_artifact(project, tmp_path, media_tools, monkeypatch):
    original = RulesCompositor.frame
    generated = []

    def frame(self, *args):
        image = original(self, *args)
        generated.append(True)
        time.sleep(3.2)
        return image

    monkeypatch.setattr(RulesCompositor, "frame", frame)
    output = tmp_path / "timed-out"
    with pytest.raises(MediaError, match="budget|timeout"):
        render_scene(project, output, scene_index=0, timeout=3)
    assert generated, "The timeout regression must reach frame production."
    assert_unpublished(output)


def test_cancelled_cache_hit_never_publishes_or_damages_cached_entry(
    project, tmp_path, media_tools, monkeypatch
):
    cache = tmp_path / "cache"
    options = {"scene_index": 0, "cache_dir": cache, "cache_max_bytes": CACHE_BUDGET}
    render_scene(project, tmp_path / "cold", **options)
    before = inventory(cache)
    stop = tmp_path / "STOP"
    original = scenes._copy_video

    def cancel(*args, **kwargs):
        stop.touch()
        return original(*args, **kwargs)

    monkeypatch.setattr(scenes, "_copy_video", cancel)
    output = tmp_path / "cancelled-hit"
    with pytest.raises(RenderCancelled):
        render_scene(project, output, cancel_file=stop, **options)
    assert_unpublished(output)
    assert inventory(cache) == before


def test_cache_release_failure_cannot_publish_accepted_scene(
    project, tmp_path, media_tools, monkeypatch
):
    original_exit = scenes.SceneCache.__exit__

    def fail_after_release(self, *args):
        original_exit(self, *args)
        raise CompositionError("Synthetic cache release failure")

    monkeypatch.setattr(scenes.SceneCache, "__exit__", fail_after_release)
    output = tmp_path / "failed-release"
    before = inventory(project)
    with pytest.raises(CompositionError, match="cache release failure"):
        render_scene(
            project,
            output,
            scene_index=0,
            cache_dir=tmp_path / "cache",
            cache_max_bytes=CACHE_BUDGET,
        )
    assert_unpublished(output)
    assert json.loads((output / "job.json").read_bytes())["state"] == "failed"
    assert inventory(project) == before


@pytest.mark.parametrize("size", [0, 17])
def test_scene_video_identity_rejects_empty_and_over_budget_files(tmp_path, monkeypatch, size):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x" * size)
    monkeypatch.setattr(scenes, "MAX_SCENE_VIDEO_BYTES", 16)
    with pytest.raises(CompositionError, match="bounded"):
        scenes._video_identity(video, time.monotonic() + 5, None)


def test_scene_video_identity_rejects_hardlinked_content(tmp_path):
    video, linked = tmp_path / "video.mp4", tmp_path / "linked.mp4"
    video.write_bytes(b"shared content must remain untouched")
    os.link(video, linked)
    with pytest.raises(CompositionError, match="unlinked"):
        scenes._video_identity(linked, time.monotonic() + 5, None)
    assert video.read_bytes() == b"shared content must remain untouched"


def test_scene_video_hashing_polls_cancellation_between_bounded_reads(tmp_path, monkeypatch):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"x" * (3 * 1024 * 1024))
    stop = tmp_path / "STOP"
    original_check, checks = scenes.check_stop, []

    def check(deadline, cancel_file):
        checks.append(True)
        if len(checks) == 3:
            stop.touch()
        return original_check(deadline, cancel_file)

    monkeypatch.setattr(scenes, "check_stop", check)
    with pytest.raises(RenderCancelled):
        scenes._video_identity(video, time.monotonic() + 5, stop)
    assert len(checks) == 3


def test_scene_video_hashing_obeys_deadline_before_read(tmp_path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"content")
    with pytest.raises(MediaError, match="budget"):
        scenes._video_identity(video, time.monotonic() - 1, None)


def test_compositor_failure_cleans_up_owned_encoder(project, tmp_path, media_tools, monkeypatch):
    original_start = media_runtime.subprocess.Popen
    processes = []

    def start(arguments, *args, **kwargs):
        process = original_start(arguments, *args, **kwargs)
        if "rawvideo" in arguments:
            processes.append(process)
        return process

    def fail(*args):
        assert processes and processes[0].poll() is None
        raise CompositionError("Synthetic selected compositor failure")

    monkeypatch.setattr(media_runtime.subprocess, "Popen", start)
    monkeypatch.setattr(RulesCompositor, "frame", fail)
    output = tmp_path / "failed"
    with pytest.raises(CompositionError, match="compositor failure"):
        render_scene(project, output, scene_index=0)
    assert processes and all(process.poll() is not None for process in processes)
    assert_unpublished(output)


def test_verify_rejects_changed_video_and_forged_receipt(project, tmp_path, media_tools):
    output = tmp_path / "scene"
    render_scene(project, output, scene_index=0)
    video = output / "artifact/video.mp4"
    original = video.read_bytes()
    video.write_bytes(original[:-16])
    with pytest.raises((CompositionError, MediaError)):
        verify_scene(output)
    video.write_bytes(original)
    receipt_path = output / "artifact/receipt.json"
    receipt = json.loads(receipt_path.read_bytes())
    receipt["selected_scene"]["frames"] += 1
    receipt_path.write_bytes(canonical(receipt))
    with pytest.raises((CompositionError, MediaError)):
        verify_scene(output)


@pytest.mark.parametrize("member", ["job.json", "artifact/receipt.json", "artifact/video.mp4"])
def test_verify_rejects_nonregular_artifact_members(project, tmp_path, media_tools, member):
    output = tmp_path / "scene"
    render_scene(project, output, scene_index=0)
    member_path = output / member
    member_path.unlink()
    member_path.mkdir()
    with pytest.raises(CompositionError):
        verify_scene(output)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
@pytest.mark.parametrize("operation", ["source", "verify-artifact"])
def test_windows_scene_rejects_junction_ancestry_without_mutating_target(
    project, tmp_path, media_tools, operation
):
    import _winapi

    output = tmp_path / "scene"
    if operation == "verify-artifact":
        render_scene(project, output, scene_index=0)
    target = project if operation == "source" else output
    before = inventory(target)
    junction = tmp_path / "linked"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        with pytest.raises(CompositionError, match="reparse|link"):
            if operation == "source":
                render_scene(junction / "project.json", output, scene_index=0)
            else:
                verify_scene(junction)
        assert inventory(target) == before
    finally:
        junction.rmdir()  # Only remove this test's junction, never the target tree.


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 8.3 path alias API")
@pytest.mark.parametrize("operation", ["destination-alias", "cache-alias", "source-alias"])
def test_windows_short_path_alias_cannot_bypass_source_separation(project, tmp_path, operation):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetShortPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    kernel.GetShortPathNameW.restype = wintypes.DWORD
    required = kernel.GetShortPathNameW(str(project), None, 0)
    assert required, "The owned source must be accessible through the Windows path API."
    buffer = ctypes.create_unicode_buffer(required)
    written = kernel.GetShortPathNameW(str(project), buffer, len(buffer))
    assert 0 < written < len(buffer)
    alias = Path(buffer.value)
    if str(alias).casefold() == str(project).casefold():
        pytest.skip("The filesystem does not provide a distinct 8.3 alias for this fixture.")
    assert alias.resolve() == project.resolve()
    before = inventory(project)
    source = alias if operation == "source-alias" else project
    output = (
        tmp_path / "scene-output"
        if operation == "cache-alias"
        else (alias if operation == "destination-alias" else project) / "scene-output"
    )
    options = (
        {"cache_dir": alias / "scene-cache", "cache_max_bytes": CACHE_BUDGET}
        if operation == "cache-alias"
        else {}
    )
    with pytest.raises(CompositionError, match="source|separate"):
        render_scene(source, output, scene_index=0, **options)
    assert not output.exists()
    assert not (project / "scene-cache").exists()
    assert inventory(project) == before


@pytest.mark.parametrize("corruption", ["semantic", "binding", "undecodable"])
def test_storage_hashes_cannot_substitute_for_scene_binding_and_decode(
    project, tmp_path, media_tools, corruption
):
    cache = tmp_path / "cache"
    options = {"scene_index": 0, "cache_dir": cache, "cache_max_bytes": CACHE_BUDGET}
    cold = render_scene(project, tmp_path / "cold", **options)
    entry = cache / cold["cache_key"]
    artifact_path, manifest_path = entry / "artifact.json", entry / "manifest.json"
    artifact = json.loads(artifact_path.read_bytes())
    manifest = json.loads(manifest_path.read_bytes())
    if corruption == "semantic":
        artifact["scene_semantic_sha256"] = "0" * 64
    elif corruption == "binding":
        artifact["key_material"]["engine_identity"]["source_sha256"] = "0" * 64
    else:
        invalid_video = b"This is not a decodable scene video."
        (entry / "video.mp4").write_bytes(invalid_video)
        identity = {"sha256": digest(invalid_video), "size": len(invalid_video)}
        artifact["video"] = identity
        manifest["files"]["video.mp4"] = identity
    artifact["artifact_sha256"] = digest(
        canonical({key: value for key, value in artifact.items() if key != "artifact_sha256"})
    )
    content = canonical(artifact)
    artifact_path.write_bytes(content)
    manifest["files"]["artifact.json"] = {"sha256": digest(content), "size": len(content)}
    manifest_path.write_bytes(canonical(manifest))
    # The outer storage record is internally intact. Scene binding and decoding
    # must independently reject its invalid content, then produce a new verified miss.
    output = tmp_path / "recovered"
    recovered = render_scene(project, output, **options)
    assert recovered["cache"]["status"] == "miss"
    assert recovered["cache"]["reason"] == "artifact-invalid"
    assert recovered["artifact_sha256"] == cold["artifact_sha256"]
    assert verify_scene(output) == recovered


def test_scene_iteration_cannot_change_full_render_and_png_remains_available(
    project, tmp_path, media_tools
):
    before = inventory(project)
    render_scene(
        project,
        tmp_path / "scene",
        scene_index=0,
        cache_dir=tmp_path / "cache",
        cache_max_bytes=CACHE_BUDGET,
    )
    pipe_output, png_output = tmp_path / "full-pipe", tmp_path / "full-png"
    pipe = render_project(project, pipe_output)
    png = render_project(project, png_output, frame_transport="png")
    assert pipe["recipe"]["frame_transport"] == "pipe"
    assert png["recipe"]["frame_transport"] == "png"
    assert verify_output(pipe_output, decode=True) == pipe
    assert verify_output(png_output, decode=True) == png
    for key in ("plan_sha256", "composited_rgb_sha256", "audio_hash", "inputs", "validation"):
        assert pipe[key] == png[key]
    assert inventory(project) == before


def test_direct_scene_cli_explicit_selection_and_progress(project, tmp_path, media_tools):
    output = tmp_path / "cli-scene"
    process = cli("scene-render", project, output, "--scene-id", "scene-b", "--progress")
    assert process.returncode == 0, process.stderr
    receipt = json.loads(process.stdout)
    assert receipt["selected_scene"]["id"] == "scene-b"
    assert receipt["validation"]["full_decode"] == "passed"
    text = process.stdout.decode("utf-8")
    decoded, end = json.JSONDecoder().raw_decode(text)
    assert decoded == receipt and not text[end:].strip()
    stages = [json.loads(line)["stage"] for line in process.stderr.splitlines()]
    assert stages[0] == "validating" and stages[-1] == "complete"
    assert stages.index("compositing") < stages.index("encoding") < stages.index("verifying")
    missing = cli("scene-render", project, tmp_path / "missing")
    assert missing.returncode != 0
    assert not (tmp_path / "missing").exists()
    both = cli(
        "scene-render", project, tmp_path / "both", "--scene-id", "scene-a", "--scene-index", 0
    )
    assert both.returncode != 0
    assert not (tmp_path / "both").exists()


def test_public_job_envelope_has_no_scene_or_cache_option(project, tmp_path):
    from app.composition.jobs import job_request_schema

    schema = canonical(job_request_schema())
    assert b"scene-render" not in schema
    assert b"cache_dir" not in schema
    assert b"scene_index" not in schema


@pytest.mark.parametrize("failure", ["probe", "decode", "cancel"])
def test_parallel_scene_verification_joins_worker_on_failure(tmp_path, monkeypatch, failure):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"bounded-test-video")
    stop = tmp_path / "STOP"
    rendezvous = threading.Barrier(2)
    joined = threading.Event()

    def decode(arguments, timeout, cancel_file):
        assert arguments[0] == "ffmpeg"
        assert cancel_file == stop
        assert 0 < timeout <= 2
        try:
            rendezvous.wait(timeout=5)
            if failure == "decode":
                raise MediaError("decode failed")
            if failure == "cancel":
                stop.touch()
                raise RenderCancelled("cancelled")
        finally:
            joined.set()

    def probe(*args, **kwargs):
        assert kwargs["cancel_file"] == stop
        rendezvous.wait(timeout=5)
        if failure == "probe":
            raise MediaError("probe failed")
        return {}

    monkeypatch.setattr(scenes, "run_tool", decode)
    monkeypatch.setattr(scenes, "probe_media", probe)
    monkeypatch.setattr(scenes, "_probe_plan", lambda binding: {})
    monkeypatch.setattr(scenes, "_verify_streams", lambda *args: {})
    binding = {"audio_hash": None, "scene": {"caption": ""}}
    expected = RenderCancelled if failure == "cancel" else MediaError
    with pytest.raises(expected):
        scenes._verify_video(video, binding, time.monotonic() + 2, stop)
    assert joined.is_set()
