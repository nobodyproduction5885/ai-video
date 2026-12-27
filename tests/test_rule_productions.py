"""Reusable rules and complete bundle-to-video acceptance, independent of demo names."""

from __future__ import annotations

import copy
import io
import json
import os
import stat
import struct
import subprocess
import sys
import wave
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from app.composition.bundles import (
    import_production,
    load_production,
    pack_production,
    prepare_audio,
    read_zip,
    validate_files,
)
from app.composition.demo import create_demo, fixture_package
from app.composition.packages import CompositionError, canonical, digest, validate_package
from app.composition.raster import RulesCompositor, sequence_path, state_at
from app.composition.render import render_project, verify_output
from app.composition.rules import Production, RuleLayer, parse_production
from app.media_runtime import MediaError, RenderCancelled, runtime_status


ROOT = Path(__file__).resolve().parents[1]


def png(color="red", size=(32, 16)):
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def rule():
    return {
        "schema": "ai-video-project/v2",
        "title": "Unrelated user production",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {"logo": {"type": "image", "path": "assets/source.png"}},
        "scenes": [
            {
                "id": "only",
                "frames": 24,
                "background": "#FFFFFF",
                "layers": [
                    {
                        "id": "movable",
                        "source": {"type": "asset", "asset": "logo"},
                        "transform": {"x": 0.0, "y": 0.0, "width": 0.5, "height": 1.0},
                        "keyframes": [{"frame": 0, "x": 0.0}, {"frame": 23, "x": 0.5}],
                    }
                ],
            }
        ],
    }


def files(plan=None):
    return {"project.json": canonical(rule() if plan is None else plan), "assets/source.png": png()}


def zip_bytes(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return output.getvalue()


def write_project(root, data=None):
    root.mkdir(parents=True)
    for name, content in files().items() if data is None else data.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def test_input_paths_json_assets_and_zip_equivalent(tmp_path):
    raw = write_project(tmp_path / "raw")
    separate = tmp_path / "chosen.json"
    separate.write_bytes((raw / "project.json").read_bytes())
    a = load_production(separate, assets_root=raw)
    b = load_production(raw)
    archive = tmp_path / "production.zip"
    record = pack_production(raw, archive)
    saved_archive = archive.read_bytes()
    c = load_production(archive)
    assert a.plan == b.plan == c.plan
    assert a.media == b.media == c.media
    assert record["sha256"] == digest(archive.read_bytes())
    assert c.plan.assets["logo"].sha256 == digest(png())
    imported = import_production(archive, tmp_path / "workspace")
    assert imported.plan == c.plan
    assert not (tmp_path / "workspace" / "files.json").exists()
    assert archive.read_bytes() == saved_archive
    with pytest.raises(CompositionError):
        import_production(archive, tmp_path / "workspace")


def test_workspace_can_be_edited_without_changing_pinned_assets(tmp_path):
    raw = write_project(tmp_path / "raw")
    target = tmp_path / "editable"
    import_production(raw, target)
    value = json.loads((target / "project.json").read_bytes())
    value["scenes"][0]["frames"] = 30
    value["title"] = "Edited by a person, not Python source"
    (target / "project.json").write_bytes(canonical(value))
    assert load_production(target).plan.scenes[0].frames == 30
    (target / "assets/source.png").write_bytes(png("blue"))
    with pytest.raises(CompositionError, match="hash mismatch"):
        load_production(target)
    assert load_production(raw).plan.title == "Unrelated user production"


@pytest.mark.parametrize(
    "path",
    [
        "../escape.png",
        "/absolute.png",
        "C:/evil.png",
        "assets\\evil.png",
        "assets//evil.png",
        "assets/./evil.png",
        "assets/CON.png",
        "assets/aux.PNG",
        "assets/nul.wav",
        "assets/name. /x.png",
        "assets/x.png:stream",
        "https://evil.test/a.png",
        "-option.png",
        "a/../../x.png",
    ],
)
def test_paths_fail_before_import_writes(tmp_path, path):
    value = rule()
    value["assets"]["logo"]["path"] = path
    source = tmp_path / "bad.json"
    source.write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        import_production(source, tmp_path / "never-created")
    assert not (tmp_path / "never-created").exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda x: x.update(schema="ai-video-project/v9"),
        lambda x: x.pop("schema"),
        lambda x: x.update(execute="python code"),
        lambda x: x["canvas"].update(fps=True),
        lambda x: x["canvas"].update(width=159),
        lambda x: x["canvas"].update(height=3000),
        lambda x: x["scenes"][0].update(frames=0),
        lambda x: x["scenes"].append(copy.deepcopy(x["scenes"][0])),
        lambda x: x["scenes"][0]["layers"].append(copy.deepcopy(x["scenes"][0]["layers"][0])),
        lambda x: x["scenes"][0]["layers"][0].update(start=24),
        lambda x: x["scenes"][0]["layers"][0].update(end=25),
        lambda x: x["scenes"][0]["layers"][0].update(easing="eval(this)"),
        lambda x: x["scenes"][0]["layers"][0]["source"].update(asset="not-uploaded"),
        lambda x: x["scenes"][0]["layers"][0]["source"].update(fit="guess"),
        lambda x: x["scenes"][0]["layers"][0]["source"].update(end_mode="loop"),
        lambda x: x["scenes"][0]["layers"][0]["keyframes"][0].update(frame=1),
        lambda x: x["scenes"][0]["layers"][0]["keyframes"][1].update(frame=0),
        lambda x: x["scenes"][0]["layers"][0]["keyframes"][1].update(frame=24),
        lambda x: x["scenes"][0]["layers"][0]["keyframes"][1].update(width=0),
        lambda x: x["scenes"][0]["layers"][0]["transform"].update(opacity=2),
        lambda x: x["scenes"][0].update(caption="injected\n00:00:01"),
        lambda x: x.update(title="\ud800"),
    ],
)
def test_invalid_rules(change):
    value = rule()
    change(value)
    with pytest.raises((CompositionError, UnicodeError)):
        validate_files({"project.json": json.dumps(value).encode(), "assets/source.png": png()})


@pytest.mark.parametrize(
    "data", [b'{"a":1,"a":2}', b'{"a":NaN}', b"[]", b"{broken", b'{"a":Infinity}']
)
def test_bad_json(data):
    with pytest.raises(CompositionError):
        parse_production(data)


def test_missing_extra_and_case_collision():
    original = files()
    for modified in (
        {"project.json": original["project.json"]},
        {**original, "assets/unused.png": png()},
        {**original, "assets/SOURCE.png": png()},
        {**original, "assets": b"file"},
    ):
        with pytest.raises(CompositionError):
            validate_files(modified)


def test_symlink_asset_rejected(tmp_path):
    root = write_project(tmp_path / "project")
    external = tmp_path / "external.png"
    external.write_bytes(png())
    (root / "assets/source.png").unlink()
    try:
        (root / "assets/source.png").symlink_to(external)
    except OSError:
        pytest.skip("Symlink privilege unavailable on this OS")
    with pytest.raises(CompositionError, match="symlink"):
        load_production(root)


@pytest.mark.parametrize("entry", ["../escape", "run.py", "../folder/", "assets/source.png:evil"])
def test_archive_entry_rejection(entry):
    with pytest.raises(CompositionError):
        read_zip(zip_bytes({**files(), entry: b"unexpected"}))


def test_archive_symlink_duplicate_and_metadata_limit():
    for duplicate in (False, True):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("project.json", files()["project.json"])
            item = zipfile.ZipInfo("project.json" if duplicate else "assets/source.png")
            item.external_attr = (stat.S_IFLNK | 0o777) << 16
            if duplicate:
                with pytest.warns(UserWarning):
                    archive.writestr(item, b"elsewhere")
            else:
                archive.writestr(item, b"elsewhere")
        with pytest.raises(CompositionError):
            read_zip(output.getvalue())
    with pytest.raises(CompositionError):
        read_zip(zip_bytes({"project.json": b" " * 2_000_001}))


def test_transport_hash_index_and_boolean_sizes():
    value = files()
    index = {name: {"sha256": digest(data), "size": len(data)} for name, data in value.items()}
    value["files.json"] = canonical(index)
    validate_files(value)
    index["assets/source.png"]["size"] = True
    value["files.json"] = canonical(index)
    with pytest.raises(CompositionError):
        validate_files(value)
    index["assets/source.png"]["size"] = len(value["assets/source.png"])
    value["files.json"] = canonical(index)
    value["assets/source.png"] = png("blue")
    with pytest.raises(CompositionError):
        validate_files(value)


def test_size_and_image_format_limits(monkeypatch):
    import app.composition.bundles as module

    value = files()
    monkeypatch.setattr(module, "MAX_BYTES", 50)
    with pytest.raises(CompositionError):
        validate_files(value)
    monkeypatch.setattr(module, "MAX_BYTES", 128 * 1024 * 1024)
    monkeypatch.setattr(module, "MAX_DECODED_PIXELS", 10)
    with pytest.raises(CompositionError):
        validate_files(value)
    monkeypatch.setattr(module, "MAX_DECODED_PIXELS", 134217728)
    value["assets/source.png"] = b"not png"
    with pytest.raises(CompositionError):
        validate_files(value)


@pytest.mark.parametrize(
    "easing,expected", [("linear", 0.25), ("ease_in_out", 0.15625), ("step", 0)]
)
def test_keyframe_interpolation_and_sparse_inheritance(easing, expected):
    layer = RuleLayer.model_validate(
        {
            "id": "layer",
            "source": {"type": "rectangle"},
            "transform": {"y": 0.3, "opacity": 0.7},
            "easing": easing,
            "keyframes": [
                {"frame": 0, "x": 0.0},
                {"frame": 20, "x": 1.0},
                {"frame": 40, "opacity": 1.0},
            ],
        }
    )
    at = state_at(layer, 5)
    assert at["x"] == expected and at["y"] == 0.3 and at["opacity"] == 0.7
    assert state_at(layer, 20)["x"] == 1
    assert state_at(layer, 50)["opacity"] == 1


def sequence():
    value = rule()
    value["assets"]["logo"] = {
        "type": "sequence",
        "fps": 4,
        "frames": [{"path": "assets/a.png", "ticks": 2}, {"path": "assets/b.png", "ticks": 1}],
    }
    return value


@pytest.mark.parametrize(
    "mode,last", [("hold", "assets/b.png"), ("loop", "assets/a.png"), ("hide", None)]
)
def test_sequence_exposures_speed_offset(mode, last):
    value = sequence()
    source = value["scenes"][0]["layers"][0]["source"]
    source["end_mode"] = mode
    plan = Production.model_validate(value)
    asset = plan.assets["logo"]
    source = plan.scenes[0].layers[0].source
    assert sequence_path(asset, source, 0, 12) == "assets/a.png"
    assert sequence_path(asset, source, 5, 12) == "assets/a.png"
    assert sequence_path(asset, source, 6, 12) == "assets/b.png"
    assert sequence_path(asset, source, 9, 12) == last
    source.speed_num = 2
    assert sequence_path(asset, source, 3, 12) == "assets/b.png"
    source.offset_ticks = 2
    assert sequence_path(asset, source, 0, 12) == "assets/b.png"


def test_sequence_dimensions_and_corrupt_images():
    value = sequence()
    media = {
        "project.json": canonical(value),
        "assets/a.png": png(),
        "assets/b.png": png(size=(40, 20)),
    }
    with pytest.raises(CompositionError):
        validate_files(media)
    media["assets/b.png"] = png("blue")
    validate_files(media)


@pytest.mark.parametrize("fit", ["contain", "cover", "stretch"])
def test_fit_and_transforms_are_not_example_specific(fit):
    value = rule()
    layer = value["scenes"][0]["layers"][0]
    layer["source"]["fit"] = fit
    renderer = RulesCompositor(validate_files(files(value)))
    try:
        with renderer.frame(0, 0) as first, renderer.frame(0, 23) as last:
            assert first.getpixel((40, 45)) == (255, 0, 0)
            assert last.getpixel((120, 45)) == (255, 0, 0)
            assert last.getpixel((40, 45)) == (255, 255, 255)
            assert first.getpixel((40, 0)) == ((255, 255, 255) if fit == "contain" else (255, 0, 0))
    finally:
        renderer.close()


def test_alpha_z_order_visibility_rotation_and_shapes():
    value = rule()
    value["assets"] = {}
    value["scenes"][0]["layers"] = [
        {"id": "lower", "source": {"type": "rectangle", "fill": "#0000FF"}},
        {
            "id": "upper",
            "source": {"type": "rectangle", "fill": "#FF0000"},
            "start": 3,
            "end": 6,
            "transform": {"width": 0.2, "height": 0.4, "opacity": 0.5, "rotation": 90},
        },
    ]
    renderer = RulesCompositor(validate_files({"project.json": canonical(value)}))
    try:
        with (
            renderer.frame(0, 2) as before,
            renderer.frame(0, 3) as visible,
            renderer.frame(0, 6) as after,
        ):
            assert before.getpixel((16, 18)) == after.getpixel((16, 18)) == (0, 0, 255)
            r, g, b = visible.getpixel((16, 18))
            assert r == 128 and g == 0 and b == 127
    finally:
        renderer.close()


@pytest.mark.parametrize("kind", ["rectangle", "ellipse", "line", "arrow"])
def test_all_primitives_render(kind):
    value = rule()
    value["assets"] = {}
    value["scenes"][0]["layers"] = [{"id": "shape", "source": {"type": kind, "fill": "#000000"}}]
    renderer = RulesCompositor(validate_files({"project.json": canonical(value)}))
    with renderer.frame(0, 0) as image:
        assert image.getpixel((80, 45)) == (0, 0, 0)
    renderer.close()


def test_text_overflow_is_rejected_before_import():
    value = rule()
    value["assets"] = {}
    value["scenes"][0]["layers"] = [
        {
            "id": "label",
            "source": {"type": "text", "text": "A very long message", "font_size": 0.2},
            "transform": {"width": 0.05, "height": 0.05},
        }
    ]
    with pytest.raises(CompositionError, match="Text"):
        validate_files({"project.json": canonical(value)})
    value["scenes"][0]["layers"][0]["source"].update(text="OK", font_size=0.1)
    value["scenes"][0]["layers"][0]["transform"] = {"width": 1.0, "height": 1.0}
    validate_files({"project.json": canonical(value)})


def pcm():
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(struct.pack("<h", 2000) * 8000)
    return data.getvalue()


def test_audio_offset_trim_gain_and_overflow():
    value = rule()
    value["audio"] = {"path": "audio/a.wav", "start_frame": 6, "trim_frames": 6, "gain": 0.5}
    snapshot = validate_files({**files(value), "audio/a.wav": pcm()})
    data = prepare_audio(snapshot)
    with wave.open(io.BytesIO(data), "rb") as audio:
        samples = struct.unpack(
            "<" + "h" * audio.getnframes(), audio.readframes(audio.getnframes())
        )
        assert samples[:4000] == (0,) * 4000
        assert samples[4000:] == (1000,) * 4000
    value["audio"].update(start_frame=23, trim_frames=None)
    with pytest.raises(CompositionError, match="exceeds timeline"):
        validate_files({**files(value), "audio/a.wav": pcm()})


@pytest.fixture(scope="module")
def media():
    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required")


def test_real_bundle_render_repeatability_and_tamper(tmp_path, media):
    source = write_project(tmp_path / "source")
    archive = tmp_path / "input.zip"
    pack_production(source, archive)
    one = render_project(archive, tmp_path / "one", timeout=30)
    two = render_project(source, tmp_path / "two", timeout=30)
    assert one["composited_rgb_sha256"] == two["composited_rgb_sha256"]
    assert one["validation"]["video_frames"] == 24
    assert one["producer_contract_revision"] is None
    assert one["inputs"]["assets/source.png"]["sha256"] == digest(png())
    assert verify_output(tmp_path / "one") == one
    with (tmp_path / "one/result/video.mp4").open("ab") as stream:
        stream.write(b"corrupt")
    with pytest.raises(CompositionError):
        verify_output(tmp_path / "one")


def test_old_demo_still_renders_and_same_package_contract(tmp_path, media):
    source = tmp_path / "old"
    create_demo(source, seconds_per_scene=1)
    receipt = render_project(source, tmp_path / "old-output", timeout=30)
    assert receipt["project_schema"] == "ai-video-project/v1"
    assert receipt["validation"]["video_frames"] == 36
    assert receipt["validation"]["audio"] and receipt["validation"]["captions"]
    assert receipt["producer_contract_revision"] is not None
    validate_package(fixture_package())


def test_v2_cancel_and_failure_preserve_source(tmp_path, monkeypatch, media):
    source = write_project(tmp_path / "source")
    original = (source / "project.json").read_bytes()
    stop = tmp_path / "STOP"
    real = RulesCompositor.frame

    def cancel(self, *args):
        result = real(self, *args)
        stop.touch()
        return result

    monkeypatch.setattr(RulesCompositor, "frame", cancel)
    with pytest.raises(RenderCancelled):
        render_project(source, tmp_path / "cancelled", cancel_file=stop)
    assert not (tmp_path / "cancelled/result").exists()
    assert json.loads((tmp_path / "cancelled/job.json").read_bytes())["state"] == "cancelled"
    assert (source / "project.json").read_bytes() == original


def test_schema_and_cli_entrypoints(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "app.composition", "schema"], cwd=ROOT, capture_output=True
    )
    assert result.returncode == 0 and json.loads(result.stdout)["title"] == "Production"
    source = write_project(tmp_path / "source")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.composition",
            "import-production",
            str(source),
            str(tmp_path / "imported"),
        ],
        cwd=ROOT,
        capture_output=True,
    )
    assert result.returncode == 0
    result = subprocess.run(
        [sys.executable, "-m", "app.composition", "validate", str(tmp_path / "imported")],
        cwd=ROOT,
        capture_output=True,
    )
    assert result.returncode == 0 and json.loads(result.stdout)["frames"] == 24


def test_three_declarative_examples_differ_without_renderer_branches():
    examples = {
        path.parent.name: load_production(path)
        for path in (ROOT / "examples/rules").glob("*/project.json")
    }
    assert set(examples) == {"character", "presentation", "diagram"}
    assert {len(s.plan.scenes) for s in examples.values()} == {1, 2, 3}
    assert {sum(x.frames for x in s.plan.scenes) / s.plan.fps for s in examples.values()} == {
        10,
        15,
        24,
    }
    for snapshot in examples.values():
        engine = RulesCompositor(snapshot)
        for i, scene in enumerate(snapshot.plan.scenes):
            with engine.frame(i, scene.frames - 1) as image:
                assert image.size == (snapshot.plan.width, snapshot.plan.height)
        engine.close()
    assert examples["diagram"].media == {}


def test_standard_zip_directory_entries_are_harmless():
    content = files()
    archive = zip_bytes({"assets/": b"", **content})
    assert validate_files(read_zip(archive)).plan.title == rule()["title"]


def test_missing_caption_unicode_and_nonfinite_values():
    value = rule()
    value["scenes"][0]["caption"] = "\ud800"
    with pytest.raises(CompositionError):
        parse_production(json.dumps(value).encode())
    for setting in (float("nan"), float("inf")):
        value = rule()
        value["scenes"][0]["layers"][0]["transform"]["x"] = setting
        with pytest.raises(CompositionError):
            parse_production(json.dumps(value).encode())


def test_failed_import_rolls_back_and_preserves_input(tmp_path, monkeypatch):
    import app.composition.bundles as module

    source = write_project(tmp_path / "source")
    before = (source / "project.json").read_bytes()
    count = 0
    original = module.atomic_write

    def fail_second(path, data):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("Synthetic disk failure")
        return original(path, data)

    monkeypatch.setattr(module, "atomic_write", fail_second)
    with pytest.raises(OSError):
        import_production(source, tmp_path / "destination")
    assert not (tmp_path / "destination").exists()
    assert not list(tmp_path.glob(".production-*"))
    assert not list(tmp_path.glob("*.import-lock"))
    assert (source / "project.json").read_bytes() == before


def test_pack_refuses_existing_destination(tmp_path):
    source = write_project(tmp_path / "source")
    target = tmp_path / "owned.zip"
    target.write_bytes(b"do not change")
    with pytest.raises(FileExistsError):
        pack_production(source, target)
    assert target.read_bytes() == b"do not change"


def test_encoder_failure_has_no_completed_output(tmp_path, monkeypatch, media):
    import app.composition.render as module

    source = write_project(tmp_path / "source")

    def failure(*args, **kwargs):
        raise MediaError("Synthetic encoder failure")

    monkeypatch.setattr(module, "run_tool", failure)
    output = tmp_path / "failed"
    with pytest.raises(MediaError):
        render_project(source, output)
    assert json.loads((output / "job.json").read_bytes())["state"] == "failed"
    assert not (output / "result").exists()
    assert not (output / ".working").exists()


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -1, 0, 3601])
def test_bad_timeout_never_creates_job(tmp_path, timeout):
    output = tmp_path / "never-created"
    with pytest.raises(CompositionError):
        render_project(tmp_path / "source", output, timeout=timeout)
    assert not output.exists()
