"""Consumer, persistence and real-media acceptance; no model calls or external services."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import threading
import wave
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.composition import packages as package_module
from app.composition.demo import create_demo, fixture_package, fixture_wav
from app.composition.packages import (
    CompositionError,
    canonical,
    digest,
    frame_hash_at,
    read_json,
    validate_package,
)
from app.composition.project import (
    Project,
    import_asset,
    import_audio,
    init_project,
    load_project,
    project_lock,
    save_project,
    validate_project,
)
from app.composition.render import Compositor, captions_srt, render_project, verify_output
from app.media_runtime import MediaError, RenderCancelled, run_tool, runtime_status


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def pack(files, *, reindex=True):
    if reindex:
        files["files.json"] = canonical(
            {
                name: {"sha256": digest(data), "size": len(data)}
                for name, data in files.items()
                if name != "files.json"
            }
        )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


def modify_manifest(change):
    files = unpack(fixture_package())
    manifest = json.loads(files["manifest.json"])
    change(manifest)
    files["manifest.json"] = json.dumps(manifest).encode()
    return pack(files)


@pytest.mark.parametrize("animated", [True, False])
def test_package_contract_and_media(animated):
    data = fixture_package(animated=animated)
    package = validate_package(data)
    assert package.hash == digest(data)
    assert bool(package.manifest.clips) is animated
    assert package.manifest.semantics.technical_review == "not_verified"
    with package.image(package.manifest.anchor_hash) as image:
        assert image.mode == "RGBA" and image.size == (64, 64)
    assert data == fixture_package(animated=animated)


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.update(schema="asset-package/v2"),
        lambda m: m.update(capabilities=["transform.2d", "point_at"]),
        lambda m: m.update(capabilities=["transform.2d", "transform.2d"]),
        lambda m: m["asset"].update(representation="static.rgba"),
        lambda m: m["asset"].update(source_revision=True),
        lambda m: m["asset"].update(version="latest"),
        lambda m: m["coordinates"].update(origin="center"),
        lambda m: m["clips"][0].update(fps=0),
        lambda m: m["clips"][0].update(fps="24"),
        lambda m: m["clips"][0].update(loop_requested=1),
        lambda m: m["clips"][0]["frames"][0].update(ticks=True),
        lambda m: m["clips"][0]["frames"][0].update(ticks=0),
        lambda m: m["clips"].append(m["clips"][0]),
        lambda m: m["anchors"].append(m["anchors"][0]),
        lambda m: m["anchors"][0].update(x=float("nan")),
        lambda m: m["rights"].update(status="restricted"),
        lambda m: m["rights"].update(publication_acknowledged=False),
        lambda m: m["rights"].update(publication_acknowledged=1),
        lambda m: m["semantics"].update(technical_review="verified"),
        lambda m: m.update(script="execute me"),
    ],
)
def test_reject_unsupported_or_inconsistent_manifest(change):
    with pytest.raises(CompositionError):
        validate_package(modify_manifest(change))


@pytest.mark.parametrize(
    "name", ["../escape", "/manifest.json", "C:/manifest.json", "media\\evil.png", "run.py"]
)
def test_reject_unsafe_members(name):
    files = unpack(fixture_package())
    files[name] = b"unsafe"
    with pytest.raises(CompositionError):
        validate_package(pack(files))


def test_reject_duplicate_member_and_symlink():
    files = unpack(fixture_package())
    for duplicate in (True, False):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
            entry = zipfile.ZipInfo("manifest.json" if duplicate else "media/" + "a" * 64 + ".png")
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
            if duplicate:
                with pytest.warns(UserWarning):
                    archive.writestr(entry, b"target")
            else:
                archive.writestr(entry, b"target")
        with pytest.raises(CompositionError):
            validate_package(output.getvalue())


@pytest.mark.parametrize(
    "case",
    ["missing", "extra", "corrupt", "index", "boolean-size", "duplicate-json", "truncated-png"],
)
def test_package_integrity_rejections(case):
    files = unpack(fixture_package())
    media = next(name for name in files if name.startswith("media/"))
    reindex = True
    if case == "missing":
        del files[media]
    elif case == "extra":
        files["media/" + "a" * 64 + ".png"] = files[media]
    elif case == "corrupt":
        files[media] += b"modified"
        reindex = False
    elif case == "index":
        files["files.json"] = b"{}"
        reindex = False
    elif case == "boolean-size":
        index = json.loads(files["files.json"])
        index[media]["size"] = True
        files["files.json"] = canonical(index)
        reindex = False
    elif case == "duplicate-json":
        files["manifest.json"] = files["manifest.json"][:-1] + b',"schema":"asset-package/v1"}'
    else:
        old_hash = media[6:-4]
        content = files.pop(media)[:30]
        new_hash = digest(content)
        files["media/" + new_hash + ".png"] = content
        files["manifest.json"] = files["manifest.json"].replace(
            old_hash.encode(), new_hash.encode()
        )
    with pytest.raises(CompositionError):
        validate_package(pack(files, reindex=reindex))


def test_pixel_and_archive_limits(monkeypatch):
    data = fixture_package()
    monkeypatch.setattr(package_module, "MAX_PACKAGE_BYTES", len(data) - 1)
    with pytest.raises(CompositionError):
        validate_package(data)
    monkeypatch.setattr(package_module, "MAX_PACKAGE_BYTES", 128 * 1024 * 1024)
    monkeypatch.setattr(package_module, "MAX_IMAGE_PIXELS", 4)
    with pytest.raises(CompositionError):
        validate_package(data)


def test_integer_exposures_hold_and_loop():
    clip = validate_package(fixture_package()).manifest.clips[0]
    first, second = [frame.hash for frame in clip.frames]
    for fps in (12, 25, 30, 60):
        for frame in range(fps * 20):
            expected = (first, second)[(frame * 4 // fps) % 8 // 4]
            assert frame_hash_at(clip, frame, fps, "loop") == expected
        assert frame_hash_at(clip, fps - 1, fps) == first
        assert frame_hash_at(clip, fps, fps) == second
        assert frame_hash_at(clip, fps * 200, fps) == second


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    create_demo(root, seconds_per_scene=1)
    return root


def test_import_rejects_without_mutation_and_requires_ack(tmp_path):
    root = tmp_path / "project"
    init_project(root)
    before = (root / "project.json").read_bytes()
    source = tmp_path / "source.sketchasset"
    source.write_bytes(fixture_package())
    with pytest.raises(CompositionError):
        import_asset(root, source, "character")
    with pytest.raises(CompositionError):
        import_asset(root, source, "../alias", acknowledge_rights=True)
    source.write_bytes(b"corrupt")
    with pytest.raises(CompositionError):
        import_asset(root, source, "character", acknowledge_rights=True)
    assert (root / "project.json").read_bytes() == before
    assert list((root / "assets").iterdir()) == []
    assert not (root / ".composition.lock").exists()


def test_aliases_pin_publications_and_cannot_upgrade_silently(project, tmp_path):
    original = (project / "project.json").read_bytes()
    source = tmp_path / "replacement.sketchasset"
    source.write_bytes(modify_manifest(lambda m: m["asset"].update(version="2.0.0")))
    with pytest.raises(CompositionError):
        import_asset(project, source, "character", acknowledge_rights=True)
    assert (project / "project.json").read_bytes() == original
    plan, packages, _ = validate_project(project)
    assert plan.assets["character"].version == "1.0.0"
    assert packages["character"].manifest.asset.version == "1.0.0"
    source.unlink()
    assert validate_project(project)[0] == plan


def test_lock_and_stale_save_preserve_plan(project):
    original = (project / "project.json").read_bytes()
    plan = load_project(project)
    plan.title = "Changed title"
    with project_lock(project), pytest.raises(CompositionError):
        save_project(project, plan, digest(original))
    with pytest.raises(CompositionError):
        save_project(project, plan, "0" * 64)
    assert (project / "project.json").read_bytes() == original
    save_project(project, plan, digest(original))
    assert load_project(project).title == "Changed title"


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.update(width=319),
        lambda m: m.update(fps=True),
        lambda m: m.update(width=10000),
        lambda m: m["scenes"][0].update(frames=0),
        lambda m: m["scenes"][0].update(caption="bad\n00:00:01 --> 00:00:05"),
        lambda m: m["scenes"][0]["layers"][1].update(action="point_at"),
        lambda m: m["scenes"][0]["layers"][1].update(asset="missing"),
        lambda m: m["scenes"][0]["layers"][1].update(clip="retarget"),
        lambda m: m["assets"]["character"].update(version="2.0.0"),
        lambda m: m["assets"]["character"].update(rights_acknowledged=False),
    ],
)
def test_invalid_scene_plan_rejected(project, change):
    value = json.loads((project / "project.json").read_bytes())
    change(value)
    (project / "project.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        validate_project(project)


def test_audio_hash_truncation_and_length(project, tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(fixture_wav(1)[:-50])
    with pytest.raises(CompositionError):
        import_audio(project, source)
    source.write_bytes(fixture_wav(4))
    import_audio(project, source)
    with pytest.raises(CompositionError, match="longer"):
        validate_project(project)
    source.write_bytes(fixture_wav(1))
    ref = import_audio(project, source)
    validate_project(project)
    (project / "media" / f"{ref.hash}.wav").write_bytes(b"tampered")
    with pytest.raises(CompositionError, match="hash"):
        validate_project(project)


def test_compositor_transparency_and_scene_cut(project):
    plan, packages, _ = validate_project(project)
    compositor = Compositor(plan, packages)
    try:
        with compositor.frame(0, 0) as first, compositor.frame(1, 0) as second:
            assert first.getpixel((0, 0)) == (255, 255, 255)
            assert second.getpixel((0, 0)) == (32, 64, 96)
            assert first.getpixel((41, 94)) == (237, 103, 117)
        with pytest.raises(CompositionError):
            compositor.frame(0, 12)
    finally:
        compositor.close()
    srt = captions_srt(plan).decode()
    assert "00:00:00,000 --> 00:00:01,000" in srt
    assert "00:00:02,000 --> 00:00:03,000" in srt


@pytest.fixture(scope="module")
def media_tools():
    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required for real-media acceptance")
    return status


def test_real_render_streams_pixels_audio_captions_and_receipt(project, tmp_path, media_tools):
    output = tmp_path / "production"
    receipt = render_project(project, output, timeout=60)
    assert receipt["validation"]["video_frames"] == 36
    assert receipt["validation"]["full_decode"] == "passed"
    assert receipt["validation"]["audio"] and receipt["validation"]["captions"]
    assert verify_output(output) == receipt
    assert all(item["technical_review"] == "not_verified" for item in receipt["inputs"].values())
    assert not (output / ".working").exists()
    video = output / "result" / "video.mp4"
    cap = cv2.VideoCapture(str(video))
    try:
        for frame, expected in ((0, (255, 255, 255)), (12, (32, 64, 96)), (24, (215, 239, 232))):
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
            ok, image = cap.read()
            assert ok
            assert (
                max(
                    abs(int(actual) - desired)
                    for actual, desired in zip(image[0, 0][::-1], expected, strict=True)
                )
                < 8
            )
    finally:
        cap.release()
    decoded = tmp_path / "decoded.wav"
    run_tool(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-c:a",
            "pcm_s16le",
            str(decoded),
        ]
    )
    with wave.open(str(decoded), "rb") as stream:
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype(float)
    for second in range(3):
        on = samples[second * 8000 + 240 : second * 8000 + 560]
        off = samples[second * 8000 + 3200 : second * 8000 + 5600]
        assert np.sqrt(np.mean(on**2)) > 1000
        assert np.sqrt(np.mean(off**2)) < 100
    subtitles = tmp_path / "decoded.srt"
    run_tool(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(video),
            "-map",
            "0:s:0",
            "-c:s",
            "srt",
            str(subtitles),
        ]
    )
    assert "Tone markers are test audio" in subtitles.read_text()
    original = video.read_bytes()
    with pytest.raises(FileExistsError):
        render_project(project, output)
    assert video.read_bytes() == original
    video.write_bytes(original + b"tampered")
    with pytest.raises(CompositionError):
        verify_output(output)


def test_cancel_during_composition_leaves_no_accepted_output(
    project, tmp_path, monkeypatch, media_tools
):
    stop = tmp_path / "STOP"
    output = tmp_path / "cancelled"
    original = Compositor.frame

    def cancel_after_first(self, *args):
        image = original(self, *args)
        stop.touch()
        return image

    monkeypatch.setattr(Compositor, "frame", cancel_after_first)
    with pytest.raises(RenderCancelled):
        render_project(project, output, cancel_file=stop)
    assert json.loads((output / "job.json").read_bytes())["state"] == "cancelled"
    assert not (output / "result").exists() and not (output / ".working").exists()
    with pytest.raises(CompositionError):
        verify_output(output)


def test_stop_before_start_does_not_create_output(project, tmp_path):
    stop = tmp_path / "STOP"
    stop.touch()
    output = tmp_path / "never-created"
    with pytest.raises(RenderCancelled):
        render_project(project, output, cancel_file=stop)
    assert not output.exists()


def test_tool_timeout_cancellation_and_log_limit(tmp_path):
    with pytest.raises(MediaError, match="budget"):
        run_tool([sys.executable, "-c", "import time; time.sleep(10)"], 0.1)
    stop = tmp_path / "STOP"
    timer = threading.Timer(0.1, stop.touch)
    timer.start()
    try:
        with pytest.raises(RenderCancelled):
            run_tool([sys.executable, "-c", "import time; time.sleep(10)"], 10, stop)
    finally:
        timer.join()
    with pytest.raises(MediaError, match="output budget"):
        run_tool([sys.executable, "-c", "import sys; sys.stdout.write('x' * 2000010)"], 10)


def test_render_failure_remains_failed(project, tmp_path, monkeypatch, media_tools):
    import app.composition.render as module

    def fail(*args, **kwargs):
        raise MediaError("Synthetic encoder failure")

    monkeypatch.setattr(module, "run_tool", fail)
    output = tmp_path / "failure"
    with pytest.raises(MediaError):
        render_project(project, output)
    assert json.loads((output / "job.json").read_bytes())["state"] == "failed"
    assert not (output / "result").exists() and not (output / ".working").exists()


def test_json_rejects_nonfinite_and_duplicate_keys():
    for data in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}'):
        with pytest.raises(CompositionError):
            read_json(data)


def test_real_clip_pose_changes_and_short_audio_padding(tmp_path, media_tools):
    root = tmp_path / "motion"
    create_demo(root, seconds_per_scene=2)
    short = tmp_path / "short.wav"
    short.write_bytes(fixture_wav(1))
    import_audio(root, short)
    output = tmp_path / "motion-output"
    receipt = render_project(root, output, timeout=60)
    assert receipt["validation"]["video_frames"] == 72
    cap = cv2.VideoCapture(str(output / "result" / "video.mp4"))
    colors = []
    try:
        for frame in (0, 11, 12, 23):
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
            ok, image = cap.read()
            assert ok
            colors.append(image[94, 41][::-1].astype(int))
    finally:
        cap.release()
    assert colors[0][0] > colors[0][2] + 80
    assert max(abs(colors[0] - colors[1])) < 8
    assert colors[2][2] > colors[2][0] + 80
    assert max(abs(colors[2] - colors[3])) < 8


def test_static_render_without_audio_or_captions(project, tmp_path, media_tools):
    value = load_project(project).model_dump(by_alias=True)
    value["audio"] = None
    value["scenes"] = [{"frames": 12, "layers": [{"asset": "character"}]}]
    save_project(
        project, Project.model_validate(value), digest((project / "project.json").read_bytes())
    )
    receipt = render_project(project, tmp_path / "static")
    assert not receipt["validation"]["audio"] and not receipt["validation"]["captions"]


def test_private_provenance_does_not_leak_into_receipt(project, tmp_path, media_tools):
    files = unpack(fixture_package())
    files["provenance.json"] = canonical(
        {
            "records": [{"private_prompt": "SYNTHETIC_PRIVATE_SENTINEL"}],
            "private_details_included": True,
        }
    )
    source = tmp_path / "private.sketchasset"
    source.write_bytes(pack(files))
    import_asset(project, source, "private-copy", acknowledge_rights=True)
    receipt = render_project(project, tmp_path / "private-output")
    assert "SYNTHETIC_PRIVATE_SENTINEL" not in canonical(receipt).decode()


def test_missing_schema_and_stored_asset_tampering(project):
    value = load_project(project).model_dump(by_alias=True)
    del value["schema"]
    (project / "project.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError, match="declare"):
        load_project(project)
    value["schema"] = "ai-video-project/v1"
    (project / "project.json").write_bytes(canonical(value))
    ref = load_project(project).assets["character"]
    (project / "assets" / f"{ref.package_hash}.sketchasset").write_bytes(b"changed")
    with pytest.raises(CompositionError):
        validate_project(project)


def test_health_function_reports_failed_tools_without_importing_legacy_shell(tmp_path):
    # Exercise the actual route body in isolation. Full API integration remains in the legacy suite.
    import ast
    from datetime import datetime
    from types import SimpleNamespace

    from fastapi.responses import JSONResponse

    source = Path(__file__).parents[1] / "app" / "studio" / "web.py"
    function = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "health_check"
    )
    function.decorator_list = []
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    namespace = {
        "studio": SimpleNamespace(workspace_path=tmp_path),
        "datetime": datetime,
        "JSONResponse": JSONResponse,
        "runtime_status": lambda: {
            "tools_ready": False,
            "render_verified": False,
            "errors": ["ffmpeg unavailable"],
        },
    }
    exec(compile(module, str(source), "exec"), namespace)
    response = namespace["health_check"]()
    assert response.status_code == 503
    assert json.loads(response.body)["checks"]["video_processing_available"] is False
