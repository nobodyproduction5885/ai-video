"""Portable production editing, import safety, and honest local validation."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from app.composition.bundles import (
    import_production,
    load_production,
    pack_production,
    validate_files,
)
from app.composition.packages import CompositionError, canonical, digest, read_json
from app.composition.raster import RulesCompositor
from app.composition.render import _verify_streams, render_project, verify_output
from app.composition.rules import Production
from app.media_runtime import MediaError


def png(color="red"):
    stream = io.BytesIO()
    Image.new("RGBA", (16, 16), color).save(stream, format="PNG")
    return stream.getvalue()


def recipe():
    return {
        "schema": "ai-video-project/v2",
        "title": "Test production",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {"photo": {"type": "image", "path": "assets/photo.png"}},
        "scenes": [
            {
                "id": "scene",
                "frames": 12,
                "layers": [
                    {
                        "id": "subject",
                        "source": {"type": "asset", "asset": "photo"},
                        "transform": {"width": 0.5, "height": 0.5},
                    }
                ],
            }
        ],
    }


def source(tmp_path):
    root = tmp_path / "source"
    (root / "assets").mkdir(parents=True)
    (root / "project.json").write_bytes(canonical(recipe()))
    (root / "assets/photo.png").write_bytes(png())
    return root


@pytest.mark.parametrize("bad", ["assets/photo.png", "Assets/photo.png", "assets/PHOTO.png"])
def test_path_collision_rejected(bad):
    # Exact duplicate references are fine, conflicting spelling is not.
    value = recipe()
    value["assets"]["other"] = {"type": "image", "path": bad}
    data = {"project.json": canonical(value), "assets/photo.png": png()}
    if bad == "assets/photo.png":
        assert validate_files(data)
    else:
        data[bad] = png("blue")
        with pytest.raises(CompositionError):
            validate_files(data)


def test_directory_case_aliases_rejected():
    value = recipe()
    value["assets"]["other"] = {"type": "image", "path": "Assets/other.png"}
    with pytest.raises(CompositionError, match="case"):
        validate_files(
            {
                "project.json": canonical(value),
                "assets/photo.png": png(),
                "Assets/other.png": png("blue"),
            }
        )


def test_import_temp_allocation_failure_cleans_lock(tmp_path, monkeypatch):
    import app.composition.bundles as module

    root = source(tmp_path)

    def fail(**_):
        raise OSError("Synthetic no-space error")

    monkeypatch.setattr(module.tempfile, "mkdtemp", fail)
    with pytest.raises(OSError):
        import_production(root, tmp_path / "destination")
    assert not (tmp_path / ".destination.import-lock").exists()
    assert not (tmp_path / "destination").exists()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "0", "-1"])
def test_probe_duration_must_be_finite_positive(value):
    plan = Production.model_validate(recipe())
    metadata = {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 160,
                "height": 90,
                "pix_fmt": "yuv420p",
                "nb_read_frames": "12",
                "avg_frame_rate": "12/1",
            }
        ],
        "format": {"duration": value},
    }
    with pytest.raises(MediaError):
        _verify_streams(metadata, plan, False, False)


@pytest.mark.parametrize("data", [b'{"x":1e999}', b'{"x":-1e999}', b'{"x":"\\ud800"}'])
def test_all_json_values_are_portable(data):
    with pytest.raises(CompositionError):
        read_json(data)


def test_metadata_budget_enforced_before_file_read(tmp_path, monkeypatch):
    import app.composition.bundles as module

    root = source(tmp_path)
    recorded = []
    original = module.bounded_read

    def capture(path, limit):
        recorded.append((path.name, limit))
        return original(path, limit)

    monkeypatch.setattr(module, "bounded_read", capture)
    load_production(root)
    assert ("project.json", 2_000_000) in recorded


def test_selected_v1_file_is_not_ignored(tmp_path):
    from app.composition.demo import create_demo
    from app.composition.render import production_inputs

    root = tmp_path / "v1"
    create_demo(root, seconds_per_scene=1)
    chosen = root / "chosen.json"
    chosen.write_bytes((root / "project.json").read_bytes())
    with pytest.raises(CompositionError, match="project.json"):
        production_inputs(chosen)


def test_render_setup_failure_closes_compositor(tmp_path, monkeypatch):
    import app.composition.render as module

    root = source(tmp_path)
    closed = []
    original = RulesCompositor.close

    def close(self):
        closed.append(True)
        original(self)

    monkeypatch.setattr(RulesCompositor, "close", close)
    monkeypatch.setattr(
        module, "runtime_status", lambda **kwargs: {"tools_ready": False, "errors": ["absent"]}
    )
    with pytest.raises(MediaError):
        render_project(root, tmp_path / "out")
    assert len(closed) == 2  # preflight compositor and render compositor


def test_export_bytes_and_original_inputs_preserved(tmp_path):
    root = source(tmp_path)
    before = {
        p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    pack_production(root, a)
    pack_production(root, b)
    assert a.read_bytes() == b.read_bytes()
    dest = tmp_path / "imported"
    import_production(a, dest)
    assert load_production(dest).plan.assets["photo"].sha256 == digest(png())
    assert before == {
        p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


def test_authoring_creates_variable_length_projects(tmp_path):
    from app.composition.authoring import inspect_production, new_production

    created = new_production(
        tmp_path / "new",
        frames=84,
        fps=12,
        width=320,
        height=180,
        title="Seven seconds, not a preset",
    )
    assert created.plan.schema_name == "ai-video-project/v2"
    assert inspect_production(tmp_path / "new")["duration_seconds"] == 7
    assert created.plan.assets == {}
    with pytest.raises(CompositionError):
        new_production(tmp_path / "new")


def test_add_and_replace_image_preserve_source_and_scenes(tmp_path):
    from app.composition.authoring import image_variant

    root = source(tmp_path)
    original = {
        p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }
    supplied = tmp_path / "new.png"
    supplied.write_bytes(png("blue"))
    added = image_variant(root, "badge", supplied, tmp_path / "added")
    assert added.plan.assets["badge"].sha256 == digest(png("blue"))
    assert added.plan.scenes[0].layers[0].source.asset == "photo"
    replaced = image_variant(root, "photo", supplied, tmp_path / "replaced", replace=True)
    assert replaced.plan.scenes[0].layers[0].source.asset == "photo"
    assert "assets/photo.png" not in replaced.media
    assert replaced.plan.assets["photo"].sha256 == digest(png("blue"))
    with pytest.raises(CompositionError):
        image_variant(root, "photo", supplied, tmp_path / "never")
    with pytest.raises(CompositionError):
        image_variant(root, "missing", supplied, tmp_path / "never", replace=True)
    assert not (tmp_path / "never").exists()
    assert original == {
        p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()
    }


def test_replacement_preserves_asset_shared_by_another_alias(tmp_path):
    from app.composition.authoring import image_variant

    root = source(tmp_path)
    value = recipe()
    value["assets"]["retained"] = dict(value["assets"]["photo"])
    (root / "project.json").write_bytes(canonical(value))
    new = tmp_path / "new.png"
    new.write_bytes(png("blue"))
    variant = image_variant(root, "photo", new, tmp_path / "changed", replace=True)
    assert variant.media["assets/photo.png"] == png()
    assert variant.plan.assets["retained"].sha256 == digest(png())
    assert variant.plan.assets["photo"].sha256 == digest(png("blue"))


def test_sequence_replacement_is_not_silently_flattened(tmp_path):
    from app.composition.authoring import image_variant

    root = source(tmp_path)
    value = recipe()
    value["assets"]["photo"] = {
        "type": "sequence",
        "fps": 12,
        "frames": [{"path": "assets/photo.png", "ticks": 1}],
    }
    (root / "project.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError, match="still-image"):
        image_variant(root, "photo", root / "assets/photo.png", tmp_path / "out", replace=True)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("alias", ["../unsafe", "", "a" * 121])
def test_invalid_alias_never_creates_variant(tmp_path, alias):
    from pydantic import ValidationError

    from app.composition.authoring import image_variant

    root = source(tmp_path)
    with pytest.raises((CompositionError, ValidationError)):
        image_variant(root, alias, root / "assets/photo.png", tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_invalid_image_never_creates_variant(tmp_path):
    from app.composition.authoring import image_variant

    root = source(tmp_path)
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    with pytest.raises(CompositionError):
        image_variant(root, "new", bad, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_inspect_does_not_modify_source(tmp_path):
    from app.composition.authoring import inspect_production

    root = source(tmp_path)
    before = (root / "project.json").read_bytes()
    report = inspect_production(root)
    assert report["total_frames"] == 12
    assert report["scenes"][0] == {
        "id": "scene",
        "start_frame": 0,
        "end_frame": 12,
        "layers": 1,
        "keyframes": 0,
    }
    assert report["media"]["assets/photo.png"]["sha256"] == digest(png())
    assert str(tmp_path) not in json.dumps(report)
    assert (root / "project.json").read_bytes() == before


def test_compositor_owns_immutable_input_snapshot():
    snapshot = validate_files({"project.json": canonical(recipe()), "assets/photo.png": png()})
    engine = RulesCompositor(snapshot)
    try:
        with engine.frame(0, 0) as before:
            expected = before.tobytes()
        snapshot.plan.scenes[0].background = "#000000"
        snapshot.media["assets/photo.png"] = png("blue")
        with engine.frame(0, 0) as after:
            assert after.tobytes() == expected
    finally:
        engine.close()


def test_incomplete_project_is_rejected(tmp_path):
    root = source(tmp_path)
    (root / ".importing").write_text("incomplete")
    with pytest.raises(CompositionError, match="incomplete"):
        load_production(root)


def test_concurrent_destination_is_never_replaced(tmp_path, monkeypatch):
    import app.composition.bundles as module

    root = source(tmp_path)
    destination = tmp_path / "concurrent"
    write = module.atomic_write

    def racing_write(path, content):
        write(path, content)
        destination.mkdir(exist_ok=True)
        (destination / "owned.txt").write_text("existing user data")

    monkeypatch.setattr(module, "atomic_write", racing_write)
    with pytest.raises(FileExistsError):
        import_production(root, destination)
    assert (destination / "owned.txt").read_text() == "existing user data"
    assert not (destination / "project.json").exists()
    assert not (tmp_path / ".concurrent.import-lock").exists()


def test_import_publication_failure_rolls_back_owned_directory(tmp_path, monkeypatch):
    root = source(tmp_path)
    original = Path.rename

    def fail_media(path, target):
        if Path(target).parts[-2:] == ("assets", "photo.png"):
            raise OSError("synthetic interrupted publication")
        return original(path, target)

    monkeypatch.setattr(Path, "rename", fail_media)
    with pytest.raises(OSError):
        import_production(root, tmp_path / "failed")
    assert not (tmp_path / "failed").exists()
    assert not (tmp_path / ".failed.import-lock").exists()
    assert (root / "assets/photo.png").read_bytes() == png()


def test_deep_output_verification_and_record_types(tmp_path):
    root = source(tmp_path)
    result = tmp_path / "render"
    receipt = render_project(root, result)
    assert verify_output(result, decode=True) == receipt
    path = result / "result/receipt.json"
    value = json.loads(path.read_bytes())
    value["files"]["video.mp4"]["size"] = True
    path.write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        verify_output(result)


def test_authoring_cli_and_deep_verification(tmp_path):
    root = Path(__file__).resolve().parents[1]
    project = tmp_path / "cli production"
    image = tmp_path / "new image.png"
    image.write_bytes(png())
    commands = [
        ["new-production", str(project), "--fps", "12", "--frames", "12"],
        ["add-image", str(project), "logo", str(image), str(tmp_path / "with-image")],
        ["inspect", str(tmp_path / "with-image")],
        [
            "replace-image",
            str(tmp_path / "with-image"),
            "logo",
            str(image),
            str(tmp_path / "variant"),
        ],
        ["render", str(tmp_path / "variant"), str(tmp_path / "output")],
        ["verify-output", str(tmp_path / "output"), "--decode"],
    ]
    for arguments in commands:
        result = subprocess.run(
            [sys.executable, "-m", "app.composition", *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == 0, result.stderr
        assert isinstance(json.loads(result.stdout), dict)


def test_local_policy_only_accepts_reviewed_workflow(tmp_path):
    from scripts.validate_local import policy_errors

    assert policy_errors(tmp_path) == []
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "release.yml").write_text("name: forbidden")
    assert "Only the reviewed" in policy_errors(tmp_path)[0]
    (workflows / "release.yml").unlink()
    approved = workflows / "public-source.yml"
    source = Path(__file__).resolve().parents[1] / ".github/workflows/public-source.yml"
    approved.write_bytes(source.read_bytes())
    assert policy_errors(tmp_path) == []
    approved.write_text("permissions: write-all")
    assert policy_errors(tmp_path)


def test_local_runner_reports_missing_tool_as_blocked(tmp_path, monkeypatch):
    from scripts import validate_local as module

    monkeypatch.setattr(module.importlib.util, "find_spec", lambda _: None)
    result = module.run_check(
        "quality", [sys.executable, "-m", "absent-tool"], tmp_path, module="absent_tool"
    )
    assert result["status"] == "BLOCKED"
    assert not (tmp_path / "quality.log").exists()


def test_local_runner_records_failures_and_logs(tmp_path):
    from scripts.validate_local import run_check

    result = run_check(
        "negative",
        [sys.executable, "-c", 'print("expected failure"); raise SystemExit(7)'],
        tmp_path,
        timeout=5,
    )
    assert result["status"] == "FAIL" and result["exit_code"] == 7
    assert "expected failure" in (tmp_path / "negative.log").read_text()


def test_local_runner_timeout_reaps_owned_process(tmp_path):
    from scripts.validate_local import run_check

    result = run_check(
        "timeout", [sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, timeout=0.1
    )
    assert result["status"] == "FAIL" and "time budget" in result["reason"]


def test_local_runner_selected_scope_is_explicit(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "evidence"
    result = subprocess.run(
        [sys.executable, "scripts/validate_local.py", "--output", str(output), "--phase", "policy"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["state"] == "passed"
    assert summary["scope"]["complete"] is False
    assert summary["source_before"]["source_sha256"] == summary["source_after"]["source_sha256"]
    assert not any(check["check"] == "tests" for check in summary["checks"])


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"streams": None},
        {"streams": [None], "format": {}},
        {"streams": [], "format": "wrong"},
    ],
)
def test_invalid_probe_structure_is_a_controlled_error(metadata):
    with pytest.raises(MediaError, match="metadata"):
        _verify_streams(metadata, Production.model_validate(recipe()), False, False)
