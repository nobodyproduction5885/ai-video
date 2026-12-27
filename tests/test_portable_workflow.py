"""Rule variation, independent replay and complete delivery acceptance; no hosted runner."""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from PIL import Image

from app.composition.bundles import (
    load_production,
    pack_production,
    publish_production,
    validate_files,
)
from app.composition.delivery import create_delivery, verify_delivery
from app.composition.identity import ENGINE_FILES, engine_identity
from app.composition.packages import CompositionError, canonical, digest
from app.composition.render import file_digest, render_project, verify_output
from app.composition.variants import apply_variation, create_variation, parse_variation
from app.media_runtime import RenderCancelled, runtime_status


ROOT = Path(__file__).resolve().parents[1]


def input_files():
    picture = io.BytesIO()
    Image.new("RGBA", (16, 16), (230, 40, 60, 255)).save(picture, format="PNG")
    plan = {
        "schema": "ai-video-project/v2",
        "title": "Independent production",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {"picture": {"type": "image", "path": "assets/picture.png"}},
        "scenes": [
            {
                "id": "opening",
                "frames": 24,
                "background": "#FFFFFF",
                "caption": "Test caption",
                "layers": [
                    {
                        "id": "subject",
                        "source": {"type": "asset", "asset": "picture"},
                        "transform": {"width": 0.25, "height": 0.5},
                        "keyframes": [{"frame": 0, "x": 0.0}, {"frame": 23, "x": 0.5}],
                    },
                    {
                        "id": "label",
                        "source": {"type": "text", "text": "Hello", "color": "#111111"},
                        "transform": {"x": 0.3, "y": 0.6, "width": 0.6, "height": 0.25},
                    },
                ],
            }
        ],
    }
    return {"project.json": canonical(plan), "assets/picture.png": picture.getvalue()}


def change_for(snapshot, changes=None):
    return {
        "schema": "ai-video-variation/v1",
        "base_plan_sha256": digest(snapshot.plan.encoded()),
        "changes": changes
        or [{"scope": "scene", "scene": "opening", "patch": {"background": "#102040"}}],
    }


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source"
    publish_production(validate_files(input_files()), path)
    return path


def test_variation_uses_ids_and_preserves_original(source, tmp_path):
    before = load_production(source)
    spec = change_for(
        before,
        [
            {"scope": "production", "patch": {"title": "A different production"}},
            {
                "scope": "scene",
                "scene": "opening",
                "patch": {"background": "#223344", "frames": 36},
            },
            {
                "scope": "layer",
                "scene": "opening",
                "layer": "label",
                "patch": {"source": {"text": "Different"}},
            },
        ],
    )
    file = tmp_path / "change.json"
    file.write_bytes(canonical(spec))
    report = create_variation(source, file, tmp_path / "variation")
    result = load_production(tmp_path / "variation")
    assert result.plan.title == "A different production"
    assert result.plan.scenes[0].layers[1].source.text == "Different"
    assert result.plan.scenes[0].frames == 36
    assert report["before"]["frames"] == 24 and report["after"]["frames"] == 36
    assert report["media_unchanged"] is True and result.media == before.media
    assert load_production(source).plan == before.plan
    assert file.read_bytes() == canonical(spec)


def test_array_replacement_and_sparse_transform_patch():
    snapshot = validate_files(input_files())
    spec = change_for(
        snapshot,
        [
            {
                "scope": "layer",
                "scene": "opening",
                "layer": "subject",
                "patch": {"keyframes": [{"frame": 0, "x": 0.2}], "transform": {"opacity": 0.6}},
            }
        ],
    )
    result, report = apply_variation(snapshot, parse_variation(canonical(spec)))
    layer = result.plan.scenes[0].layers[0]
    assert len(layer.keyframes) == 1 and layer.transform.width == 0.25
    assert layer.transform.opacity == 0.6 and layer.keyframes[0].x == 0.2
    assert report["result_plan_sha256"] == digest(result.plan.encoded())


@pytest.mark.parametrize(
    "patch",
    [
        {"scope": "scene", "scene": "missing", "patch": {"frames": 24}},
        {"scope": "layer", "scene": "opening", "layer": "missing", "patch": {"start": 1}},
        {"scope": "production", "patch": {"schema": "v3"}},
        {"scope": "scene", "scene": "opening", "patch": {"id": "renamed"}},
        {"scope": "scene", "scene": "opening", "patch": {"frames": 12}},
        {
            "scope": "layer",
            "scene": "opening",
            "layer": "label",
            "patch": {"source": {"type": "rectangle"}},
        },
        {
            "scope": "layer",
            "scene": "opening",
            "layer": "subject",
            "patch": {"source": {"asset": "not-present"}},
        },
        {
            "scope": "layer",
            "scene": "opening",
            "layer": "label",
            "patch": {"source": {"typo": "x"}},
        },
        {
            "scope": "layer",
            "scene": "opening",
            "layer": "subject",
            "patch": {"transform": {"width": 0}},
        },
        {
            "scope": "layer",
            "scene": "opening",
            "layer": "subject",
            "patch": {"keyframes": [{"frame": 0, "x": 0}, {"frame": 30, "x": 1}]},
        },
        {"scope": "production", "patch": {"canvas": {"fps": True}}},
        {"scope": "production", "patch": {"canvas": {"width": 159}}},
        {"scope": "production", "scene": "opening", "patch": {"title": "invalid target"}},
        {"scope": "scene", "patch": {"background": "#123456"}},
        {"scope": "layer", "scene": "opening", "patch": {"start": 1}},
        {"scope": "scene", "scene": "opening", "layer": "label", "patch": {"frames": 30}},
        {"scope": "scene", "scene": "opening", "patch": {}},
        {"scope": "scene", "scene": "opening", "patch": {"background": "#FFFFFF"}},
    ],
)
def test_bad_variation_has_no_side_effects(source, tmp_path, patch):
    snapshot = load_production(source)
    spec = change_for(snapshot, [patch])
    instructions = tmp_path / "bad.json"
    instructions.write_bytes(canonical(spec))
    with pytest.raises(CompositionError):
        create_variation(source, instructions, tmp_path / "never-created")
    assert not (tmp_path / "never-created").exists()
    assert load_production(source).plan == snapshot.plan


@pytest.mark.parametrize("kind", ["stale", "duplicate", "schema", "empty", "extra"])
def test_variation_contract_rejections(kind):
    snapshot = validate_files(input_files())
    spec = change_for(snapshot)
    if kind == "stale":
        spec["base_plan_sha256"] = "0" * 64
    elif kind == "duplicate":
        spec["changes"] *= 2
    elif kind == "schema":
        spec["schema"] = "ai-video-variation/v9"
    elif kind == "empty":
        spec["changes"] = []
    else:
        spec["shell"] = "do not execute"
    with pytest.raises(CompositionError):
        apply_variation(snapshot, parse_variation(canonical(spec)))


@pytest.mark.parametrize(
    "data", [b"[]", b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":"\\ud800"}']
)
def test_variation_json_rejections(data):
    with pytest.raises(CompositionError):
        parse_variation(data)


def test_variant_cannot_overwrite_project(source, tmp_path):
    old = (source / "project.json").read_bytes()
    spec = tmp_path / "spec.json"
    spec.write_bytes(canonical(change_for(load_production(source))))
    with pytest.raises(CompositionError):
        create_variation(source, spec, source)
    assert (source / "project.json").read_bytes() == old


def test_mutated_model_is_revalidated():
    snapshot = validate_files(input_files())
    variation = parse_variation(canonical(change_for(snapshot)))
    variation.changes[0].patch = {"frames": False}
    with pytest.raises(CompositionError):
        apply_variation(snapshot, variation)


@pytest.fixture(scope="module")
def media_tools():
    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required for local media acceptance")


@pytest.fixture(scope="module")
def accepted(tmp_path_factory, media_tools):
    root = tmp_path_factory.mktemp("accepted delivery with spaces")
    source = root / "source with spaces"
    files = input_files()
    plan = json.loads(files["project.json"])
    plan["assets"]["picture"]["path"] = "assets/picture with spaces.png"
    files["project.json"] = canonical(plan)
    files["assets/picture with spaces.png"] = files.pop("assets/picture.png")
    publish_production(validate_files(files), source)
    result = root / "delivery with spaces"
    create_delivery(source, result, timeout=45)
    return result


def test_delivery_input_output_runtime_and_replay(accepted, tmp_path):
    manifest = verify_delivery(accepted, decode=True, require_engine_match=True)
    assert manifest["assessment"]["artistic"] == "not_assessed_by_command"
    archived = load_production(accepted / "production.zip")
    assert manifest["plan_sha256"] == digest(archived.plan.encoded())
    receipt = json.loads((accepted / "render/result/receipt.json").read_bytes())
    assert receipt["engine_identity"] == engine_identity()
    replay = render_project(
        accepted / "production.zip", tmp_path / "replayed with spaces", timeout=30
    )
    assert replay["files"]["video.mp4"] == receipt["files"]["video.mp4"]
    assert replay["composited_rgb_sha256"] == receipt["composited_rgb_sha256"]
    assert len(list((accepted / "review").glob("*.png"))) == 3
    assert not (accepted / ".assembling").exists()


def test_delivery_paths_with_spaces_and_review_files(accepted):
    class ReviewParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.videos = []
            self.images = []
            self.links = []

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "video":
                assert "controls" in values
                self.videos.append(values["src"])
            elif tag == "img":
                self.images.append(values["src"])
            elif tag == "a":
                self.links.append(values["href"])

    assert " " in accepted.name
    review = accepted / "review/index.html"
    parsed = ReviewParser()
    parsed.feed(review.read_text(encoding="utf-8"))
    assert parsed.videos == ["../render/result/video.mp4"]
    assert len(parsed.images) == 3
    assert "../production.zip" in parsed.links
    for value in parsed.videos + parsed.images + parsed.links:
        target = (review.parent / value).resolve()
        assert accepted.resolve() in target.parents
        assert target.is_file() and target.stat().st_size > 0


def copied(accepted, tmp_path):
    output = tmp_path / "copy"
    shutil.copytree(accepted, output)
    return output


def reindex(output, *names):
    path = output / "manifest.json"
    manifest = json.loads(path.read_bytes())
    for name in names:
        manifest["files"][name] = {
            "sha256": file_digest(output / name),
            "size": (output / name).stat().st_size,
        }
    path.write_bytes(canonical(manifest))


@pytest.mark.parametrize(
    "name",
    [
        "production.zip",
        "runtime.json",
        "README.txt",
        "review/index.html",
        "review/index.json",
        "render/result/video.mp4",
        "render/result/receipt.json",
        "render/result/plan.json",
    ],
)
def test_delivery_tampering_rejected(accepted, tmp_path, name):
    output = copied(accepted, tmp_path)
    with (output / name).open("ab") as stream:
        stream.write(b"tamper")
    with pytest.raises(CompositionError):
        verify_delivery(output)


def test_matching_index_does_not_hide_wrong_production(accepted, source, tmp_path):
    output = copied(accepted, tmp_path)
    value = json.loads((source / "project.json").read_bytes())
    value["scenes"][0]["background"] = "#221144"
    (source / "project.json").write_bytes(canonical(value))
    (output / "production.zip").unlink()
    pack_production(source, output / "production.zip")
    reindex(output, "production.zip")
    with pytest.raises(CompositionError, match="different"):
        verify_delivery(output)


def test_matching_index_does_not_hide_wrong_source_receipt(accepted, tmp_path):
    output = copied(accepted, tmp_path)
    path = output / "render/result/receipt.json"
    value = json.loads(path.read_bytes())
    value["inputs"] = {}
    path.write_bytes(canonical(value))
    reindex(output, "render/result/receipt.json")
    with pytest.raises(CompositionError, match="identities"):
        verify_delivery(output)


def test_caption_plan_disagreement_detected_after_rehash(accepted, tmp_path):
    output = copied(accepted, tmp_path)
    path = output / "render/result/captions.srt"
    path.write_text("different", encoding="utf-8")
    rp = output / "render/result/receipt.json"
    receipt = json.loads(rp.read_bytes())
    receipt["files"]["captions.srt"] = {"sha256": file_digest(path), "size": path.stat().st_size}
    rp.write_bytes(canonical(receipt))
    reindex(output, "render/result/captions.srt", "render/result/receipt.json")
    with pytest.raises(CompositionError, match="captions"):
        verify_output(output / "render", decode=True)
    with pytest.raises(CompositionError):
        verify_delivery(output)


@pytest.mark.parametrize(
    "case", ["extra", "missing", "assembling", "bool-size", "unknown-manifest", "review-index"]
)
def test_delivery_structural_rejections(accepted, tmp_path, case):
    output = copied(accepted, tmp_path)
    if case == "extra":
        (output / "execute.py").write_text("pass")
    elif case == "missing":
        (output / "review/index.html").unlink()
    elif case == "assembling":
        (output / ".assembling").touch()
    elif case == "review-index":
        (output / "review/index.json").write_text("[]")
        reindex(output, "review/index.json")
    else:
        path = output / "manifest.json"
        value = json.loads(path.read_bytes())
        if case == "bool-size":
            value["files"]["README.txt"]["size"] = True
        else:
            value["unexpected"] = "field"
        path.write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        verify_delivery(output)


def test_delivery_symlink_rejected(accepted, tmp_path):
    output = copied(accepted, tmp_path)
    (output / "README.txt").unlink()
    try:
        (output / "README.txt").symlink_to(accepted / "README.txt")
    except OSError:
        pytest.skip("OS symlink permission unavailable")
    with pytest.raises(CompositionError):
        verify_delivery(output)


def test_engine_match_is_explicit_not_implicit(accepted, monkeypatch):
    import app.composition.delivery as module

    changed = copy.deepcopy(engine_identity())
    changed["environment"]["pillow"] = "different"
    monkeypatch.setattr(module, "engine_identity", lambda: changed)
    verify_delivery(accepted)
    with pytest.raises(CompositionError, match="toolchain"):
        verify_delivery(accepted, require_engine_match=True)


def test_delivery_rollback_and_no_clobber(source, tmp_path, monkeypatch, media_tools):
    import app.composition.delivery as module

    original = (source / "project.json").read_bytes()

    def fail(*args):
        raise OSError("Synthetic review disk failure")

    monkeypatch.setattr(module, "_review", fail)
    with pytest.raises(OSError):
        create_delivery(source, tmp_path / "failed", timeout=30)
    assert not (tmp_path / "failed").exists()
    with pytest.raises(FileExistsError):
        create_delivery(source, source)
    assert (source / "project.json").read_bytes() == original


def test_source_is_frozen_before_render(source, tmp_path, monkeypatch, media_tools):
    import app.composition.delivery as module

    original_hash = digest(load_production(source).plan.encoded())
    render = module.render_project

    def other_writer(*args, **kwargs):
        path = source / "project.json"
        value = json.loads(path.read_bytes())
        value["title"] = "Later unrelated edit"
        path.write_bytes(canonical(value))
        return render(*args, **kwargs)

    monkeypatch.setattr(module, "render_project", other_writer)
    result = create_delivery(source, tmp_path / "frozen")
    assert result["plan_sha256"] == original_hash
    assert verify_delivery(tmp_path / "frozen")["plan_sha256"] == original_hash


def test_title_html_is_escaped(source, tmp_path, media_tools):
    path = source / "project.json"
    value = json.loads(path.read_bytes())
    value["title"] = '<script>alert("no")</script>'
    path.write_bytes(canonical(value))
    create_delivery(source, tmp_path / "escaped")
    page = (tmp_path / "escaped/review/index.html").read_text()
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "http://" not in page and "https://" not in page


@pytest.mark.parametrize("timeout", [True, 0, -1, float("nan"), float("inf"), 3601])
def test_delivery_bad_timeout_has_no_side_effects(tmp_path, timeout):
    with pytest.raises(CompositionError):
        create_delivery(tmp_path / "source", tmp_path / "out", timeout=timeout)
    assert not (tmp_path / "out").exists()


def test_delivery_cancel_before_start(source, tmp_path):
    stop = tmp_path / "STOP"
    stop.touch()
    with pytest.raises(RenderCancelled):
        create_delivery(source, tmp_path / "cancel", cancel_file=stop)
    assert not (tmp_path / "cancel").exists()


def test_delivery_cancel_during_review(source, tmp_path, monkeypatch, media_tools):
    import app.composition.delivery as module

    original = module._review
    stop = tmp_path / "STOP"

    def stop_now(snapshot, output, deadline, cancel_file):
        stop.touch()
        return original(snapshot, output, deadline, cancel_file)

    monkeypatch.setattr(module, "_review", stop_now)
    with pytest.raises(RenderCancelled):
        create_delivery(source, tmp_path / "cancelled", cancel_file=stop)
    assert not (tmp_path / "cancelled").exists()


def test_identity_portable_and_content_addressed():
    value = engine_identity()
    assert len(value["files"]) == len(ENGINE_FILES)
    assert value["source_sha256"] == digest(canonical(value["files"]))
    assert str(ROOT) not in canonical(value).decode()
    assert value == engine_identity()


def test_cli_independent_of_legacy_environment(source, tmp_path, media_tools):
    code = """import importlib.abc, sys
class NoLegacy(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in {
      'fastapi','uvicorn','jinja2','cv2','numpy','moviepy','dotenv','rich','ollama'}:
   raise ModuleNotFoundError('Legacy dependency imported: ' + fullname)
sys.meta_path.insert(0, NoLegacy())
from app.composition.__main__ import main
raise SystemExit(main())
"""
    env = {**os.environ, "VIDEO_BACKEND": "invalid-unrelated-value"}
    result = subprocess.run(
        [sys.executable, "-c", code, "deliver", str(source), str(tmp_path / "isolated")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["state"] == "complete"
    verify_delivery(tmp_path / "isolated", decode=True)


def test_cli_variation_schema_dryrun_and_delivery(accepted, source, tmp_path):
    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "app.composition", *map(str, args)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=45,
        )

    result = cli("schema", "--kind", "variation")
    assert result.returncode == 0 and json.loads(result.stdout)["title"] == "ProductionVariation"
    spec = tmp_path / "spec.json"
    spec.write_bytes(canonical(change_for(load_production(source))))
    result = cli("check-variation", source, spec)
    assert result.returncode == 0 and json.loads(result.stdout)["media_unchanged"] is True
    assert not (tmp_path / "variant").exists()
    result = cli("variant", source, spec, tmp_path / "variant")
    assert result.returncode == 0, result.stderr
    result = cli("verify-delivery", accepted, "--decode")
    assert result.returncode == 0, result.stderr


def test_v1_without_assets_still_renders(tmp_path, media_tools):
    root = tmp_path / "v1"
    root.mkdir()
    (root / "project.json").write_bytes(
        canonical(
            {
                "schema": "ai-video-project/v1",
                "title": "Legacy",
                "width": 160,
                "height": 90,
                "fps": 12,
                "assets": {},
                "scenes": [{"frames": 12, "color": "#123456"}],
            }
        )
    )
    receipt = render_project(root, tmp_path / "old")
    assert receipt["validation"]["video_frames"] == 12
    assert receipt["project_schema"] == "ai-video-project/v1"
    assert verify_output(tmp_path / "old", decode=True) == receipt


def test_legacy_imports_are_still_explicitly_available():
    import app
    from app import SETTINGS, setup_logging

    assert SETTINGS.fastapi_host and callable(setup_logging)
    with pytest.raises(AttributeError):
        _ = app.missing_name


@pytest.mark.parametrize(
    "field,value", [("plan_sha256", "0" * 64), ("project_schema", "ai-video-project/v1")]
)
def test_delivery_rejects_reindexed_false_plan_identity(accepted, tmp_path, field, value):
    output = copied(accepted, tmp_path)
    path = output / "render/result/receipt.json"
    receipt = json.loads(path.read_bytes())
    receipt[field] = value
    path.write_bytes(canonical(receipt))
    reindex(output, "render/result/receipt.json")
    with pytest.raises(CompositionError):
        verify_delivery(output)


@pytest.mark.parametrize("case", ["files", "environment", "version"])
def test_runtime_structure_is_checked_after_self_rehash(accepted, tmp_path, case):
    output = copied(accepted, tmp_path)
    path = output / "runtime.json"
    runtime = json.loads(path.read_bytes())
    if case == "files":
        runtime["files"] = {"execute.py": True}
        runtime["source_sha256"] = digest(canonical(runtime["files"]))
    elif case == "environment":
        runtime["environment"]["pillow"] = True
    else:
        runtime["version"] = "unrelated"
    path.write_bytes(canonical(runtime))
    rp = output / "render/result/receipt.json"
    receipt = json.loads(rp.read_bytes())
    receipt["engine_identity"] = runtime
    rp.write_bytes(canonical(receipt))
    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["engine_source_sha256"] = runtime["source_sha256"]
    manifest_path.write_bytes(canonical(manifest))
    reindex(output, "runtime.json", "render/result/receipt.json")
    with pytest.raises(CompositionError):
        verify_delivery(output)


def test_variation_schema_snapshot_matches_runtime():
    from app.composition.variants import ProductionVariation

    expected = canonical(ProductionVariation.model_json_schema(by_alias=True)) + b"\n"
    assert (ROOT / "contracts/variation-v1.schema.json").read_bytes() == expected


def test_packaging_keeps_production_small_and_all_old_dev_dependencies():
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    value = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = value["project"]
    assert project["version"] == engine_identity()["version"]
    assert project["dependencies"] == ["pillow>=10.1.0", "pydantic>=2.10,<3"]
    assert set(project["optional-dependencies"]["legacy"]) <= set(
        project["optional-dependencies"]["dev"]
    )
    tools = {
        "black>=24.8.0",
        "mypy>=2.3.0",
        "pytest>=8.3.0",
        "pytest-cov>=4.1.0",
        "httpx>=0.27.0",
        "ruff>=0.6.0",
        "pre-commit>=3.8.0",
    }
    assert tools <= set(project["optional-dependencies"]["dev"])
