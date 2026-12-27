"""Real authoring expansion, asset pinning and portable-output checks for styling."""

from __future__ import annotations

import json
import shutil
import zipfile

import pytest
from PIL import Image
from scripts.style_fixture import synthetic_font

from app.composition.bundles import load_production, pack_production
from app.composition.compiler import check_compile, compile_authoring, compile_source
from app.composition.packages import CompositionError, canonical, digest
from app.composition.raster import RulesCompositor


def document(font_hash):
    return {
        "schema": "ai-video-authoring/v2",
        "title": "Style fixture",
        "canvas": {"width": 320, "height": 180, "fps": 12},
        "fonts": {
            "body": {"path": "fonts/local.ttf", "sha256": font_hash, "rights_acknowledged": True}
        },
        "assets": {"photo": {"type": "image", "path": "photo.png"}},
        "components": {
            "card": {
                "parameters": {"text": {"type": "text"}},
                "items": [
                    {
                        "type": "layer",
                        "id": "panel",
                        "template": {
                            "source": {
                                "type": "panel",
                                "fill": {
                                    "start": "#183B51",
                                    "end": "#247C88",
                                    "axis": "horizontal",
                                },
                            },
                            "layout": {
                                "x": 0.5,
                                "y": 0.5,
                                "width": 0.9,
                                "height": 0.8,
                                "anchor_x": 0.5,
                                "anchor_y": 0.5,
                            },
                        },
                    },
                    {
                        "type": "layer",
                        "id": "title",
                        "template": {
                            "source": {
                                "type": "styled-text",
                                "text": {"$param": "text"},
                                "font": "body",
                                "font_size": 0.12,
                            },
                            "transform": {"x": 0.1, "y": 0.2, "width": 0.8, "height": 0.3},
                        },
                    },
                    {
                        "type": "layer",
                        "id": "photo",
                        "template": {
                            "source": {"type": "styled-image", "asset": "photo", "fit": "cover"},
                            "transform": {"x": 0.6, "y": 0.55, "width": 0.2, "height": 0.2},
                        },
                    },
                ],
            }
        },
        "scene_templates": {
            "card": {
                "frames": 24,
                "background": "#000000",
                "items": [
                    {
                        "type": "component",
                        "component": "card",
                        "id": "hero",
                        "with": {"text": "Test é Ω"},
                    }
                ],
            }
        },
        "scenes": [{"id": "scene", "template": "card"}],
    }


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source with spaces"
    (root / "fonts").mkdir(parents=True)
    font = synthetic_font()
    (root / "fonts/local.ttf").write_bytes(font)
    image = Image.new("RGBA", (60, 30), "orange")
    image.save(root / "photo.png")
    (root / "authoring.json").write_bytes(canonical(document(digest(font))))
    return root


def test_style_compile_deterministic_no_fonts_in_resolved_output(source, tmp_path):
    before = (source / "authoring.json").read_bytes()
    first = compile_source(source)
    second = compile_source(source)
    assert first.receipt == second.receipt
    assert first.snapshot.plan.encoded() == second.snapshot.plan.encoded()
    assert len(first.receipt["styled_layers"]) == 3
    assert not any(path.endswith((".ttf", ".otf")) for path in first.snapshot.media)
    assert all(layer.source.type == "asset" for layer in first.snapshot.plan.scenes[0].layers)
    out = tmp_path / "compiled"
    receipt = compile_authoring(source, out)
    assert receipt == first.receipt == check_compile(source)
    assert (source / "authoring.json").read_bytes() == before
    archive = tmp_path / "production.zip"
    pack_production(out, archive)
    with zipfile.ZipFile(archive) as z:
        assert all(not name.endswith((".ttf", ".otf")) for name in z.namelist())
    shutil.rmtree(source)
    snapshot = load_production(out)
    raster = RulesCompositor(snapshot)
    try:
        with raster.frame(0, 0) as frame:
            assert frame.getpixel((160, 90)) != (0, 0, 0)
    finally:
        raster.close()


@pytest.mark.parametrize(
    "mode",
    [
        "font-hash",
        "missing-font",
        "font-rights",
        "layout-conflict",
        "missing-glyph",
        "bad-kind",
        "missing-image",
        "extra-field",
    ],
)
def test_style_failure_never_publishes(source, tmp_path, mode):
    value = json.loads((source / "authoring.json").read_bytes())
    if mode == "font-hash":
        value["fonts"]["body"]["sha256"] = "0" * 64
    if mode == "missing-font":
        value["fonts"]["body"]["path"] = "fonts/absent.ttf"
    if mode == "font-rights":
        value["fonts"]["body"]["rights_acknowledged"] = False
    if mode == "layout-conflict":
        value["components"]["card"]["items"][0]["template"]["transform"] = {"x": 0}
    if mode == "missing-glyph":
        value["scene_templates"]["card"]["items"][0]["with"]["text"] = "中"
    if mode == "bad-kind":
        value["components"]["card"]["items"][0]["template"]["source"]["type"] = "execute"
    if mode == "missing-image":
        (source / "photo.png").unlink()
    if mode == "extra-field":
        value["unknown"] = "not ignored"
    (source / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        compile_authoring(source, tmp_path / "no-output")
    assert not (tmp_path / "no-output").exists()


def test_legacy_authoring_is_not_reinterpreted(source):
    value = json.loads((source / "authoring.json").read_bytes())
    value["schema"] = "ai-video-authoring/v1"
    value.pop("fonts")
    (source / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        compile_source(source)


def test_style_without_fonts_requires_no_font_source(source):
    value = json.loads((source / "authoring.json").read_bytes())
    value["fonts"] = {}
    value["components"]["card"]["items"].pop(1)
    (source / "authoring.json").write_bytes(canonical(value))
    result = compile_source(source)
    assert result.receipt["fonts"] == {}
    assert result.receipt["typography_environment"] is None


def test_style_sheet_and_font_tool_are_local(source, tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from app.composition.style_review import contact_sheet

    out = tmp_path / "compiled"
    compile_authoring(source, out)
    record = contact_sheet(out, tmp_path / "review")
    assert len(record["samples"]) == 3
    assert (tmp_path / "review/contact-sheet.png").is_file()
    assert record["omitted_frames"] == 0
    with pytest.raises(FileExistsError):
        contact_sheet(out, tmp_path / "review")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.composition.style_tools",
            "inspect-font",
            str(source / "fonts/local.ttf"),
            "--root",
            str(source),
            "--acknowledge-rights",
        ],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["font"]["path"] == "fonts/local.ttf"
    assert report["font_bytes_copied"] is False


def test_oversized_font_is_rejected(source):
    from app.composition.style_compile import read_local_font
    from app.composition.style_types import MAX_FONT_BYTES

    target = source / "fonts/oversized.ttf"
    with target.open("wb") as stream:
        stream.truncate(MAX_FONT_BYTES + 1)
    with pytest.raises(CompositionError):
        read_local_font(source, "fonts/oversized.ttf")


def test_linked_font_is_rejected(source):
    from app.composition.style_compile import read_local_font

    link = source / "fonts/link.ttf"
    try:
        link.symlink_to(source / "fonts/local.ttf")
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(CompositionError):
        read_local_font(source, "fonts/link.ttf")
