"""Higher-level authoring compiles to resolved v2 without renderer-specific semantics."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from app.composition.compiler import (
    MAX_TEMPLATE_NODES,
    AuthoringProject,
    check_compile,
    compile_authoring,
    compile_source,
    parse_authoring,
)
from app.composition.packages import CompositionError, canonical, digest


ROOT = Path(__file__).resolve().parents[1]


def png() -> bytes:
    stream = io.BytesIO()
    Image.new("RGBA", (16, 16), (50, 100, 180, 255)).save(stream, format="PNG")
    return stream.getvalue()


def basic() -> dict:
    return {
        "schema": "ai-video-authoring/v1",
        "title": {"$var": "title"},
        "canvas": {"width": 320, "height": 180, "fps": 12},
        "assets": {},
        "variables": {
            "title": {"type": "text", "value": "Compiled production"},
            "accent": {"type": "color", "value": "#31B3A8"},
            "frames": {"type": "frames", "value": 48},
        },
        "components": {
            "heading": {
                "parameters": {
                    "text": {"type": "text"},
                    "color": {"type": "color", "default": {"$var": "accent"}},
                },
                "items": [
                    {
                        "type": "layer",
                        "id": "bar",
                        "template": {
                            "source": {
                                "type": "rectangle",
                                "fill": {"$param": "color"},
                            },
                            "transform": {
                                "x": 0.08,
                                "y": 0.1,
                                "width": 0.12,
                                "height": 0.02,
                            },
                        },
                    },
                    {
                        "type": "layer",
                        "id": "text",
                        "template": {
                            "source": {
                                "type": "text",
                                "text": {"$param": "text"},
                                "color": "#FFFFFF",
                                "font_size": 0.07,
                            },
                            "transform": {
                                "x": 0.08,
                                "y": 0.18,
                                "width": 0.84,
                                "height": 0.2,
                            },
                        },
                    },
                ],
            }
        },
        "scene_templates": {
            "card": {
                "parameters": {"headline": {"type": "text"}},
                "frames": {"$var": "frames"},
                "background": "#173849",
                "items": [
                    {
                        "type": "component",
                        "component": "heading",
                        "id": "hero",
                        "with": {"text": {"$param": "headline"}},
                    }
                ],
            }
        },
        "scenes": [
            {
                "id": "scene",
                "template": "card",
                "repeat": [
                    {"id": "one", "with": {"headline": "First"}},
                    {"id": "two", "with": {"headline": "Second"}},
                ],
            }
        ],
    }


def write_source(tmp_path: Path, value: dict | None = None) -> Path:
    root = tmp_path / "authoring source"
    root.mkdir()
    (root / "authoring.json").write_bytes(canonical(basic() if value is None else value))
    return root


@pytest.mark.parametrize("location", ["variable", "default", "binding"])
@pytest.mark.parametrize("number", [10**400, -(10**400)], ids=["positive", "negative"])
def test_oversized_numbers_fail_without_publishing(tmp_path, location, number):
    value = basic()
    if location == "variable":
        value["variables"]["oversized"] = {"type": "number", "value": number}
    else:
        spec = {"type": "number"}
        if location == "default":
            spec["default"] = number
        else:
            value["scene_templates"]["card"]["items"][0]["with"]["oversized"] = number
        value["components"]["heading"]["parameters"]["oversized"] = spec
    root = write_source(tmp_path, value)
    before = (root / "authoring.json").read_bytes()
    destination = tmp_path / "resolved"
    for operation in (lambda: check_compile(root), lambda: compile_authoring(root, destination)):
        with pytest.raises(CompositionError, match="authoring bound"):
            operation()
        assert not destination.exists()
        assert (root / "authoring.json").read_bytes() == before


@pytest.mark.parametrize("location", ["variable", "default", "binding"])
@pytest.mark.parametrize(
    "kind,valid,invalid",
    [
        ("text", "Literal {$var: accent}", ""),
        ("color", "#10203080", "#BAD"),
        ("number", 1.25, True),
        ("integer", 7, 7.5),
        ("frames", 24, 0),
        ("asset", "hero", "missing"),
        ("boolean", True, 1),
    ],
)
def test_declared_types_validate_without_coercion(tmp_path, location, kind, valid, invalid):
    value = basic()
    value["assets"] = {"hero": {"type": "image", "path": "hero.png"}}
    parameters = value["components"]["heading"]["parameters"]
    bindings = value["scene_templates"]["card"]["items"][0]["with"]
    if location == "variable":
        target = {"type": kind, "value": valid}
        value["variables"]["typed"] = target
        parameters["typed"] = {"type": kind}
        bindings["typed"] = {"$var": "typed"}
        field = "value"
    elif location == "default":
        target = {"type": kind, "default": valid}
        parameters["typed"] = target
        field = "default"
    else:
        parameters["typed"] = {"type": kind}
        target = bindings
        target["typed"] = valid
        field = "typed"
    root = write_source(tmp_path, value)
    (root / "hero.png").write_bytes(png())
    assert compile_source(root).snapshot.plan.schema_name == "ai-video-project/v2"
    target[field] = invalid
    (root / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        compile_source(root)


def test_nested_component_repeat_ids_survive_reordering(tmp_path):
    value = basic()
    value["components"]["wrapper"] = {
        "parameters": {"label": {"type": "text"}},
        "items": [
            {
                "type": "component",
                "component": "heading",
                "id": "child",
                "with": {"text": {"$param": "label"}},
            }
        ],
    }
    use = {
        "type": "component",
        "component": "wrapper",
        "id": "group",
        "repeat": [
            {"id": "alpha", "with": {"label": "First"}},
            {"id": "beta", "with": {"label": "Second"}},
        ],
    }
    value["scene_templates"]["card"]["items"] = [use]
    root = write_source(tmp_path, value)
    first = compile_source(root)
    layers = first.snapshot.plan.scenes[0].layers
    assert [layer.id for layer in layers] == [
        "group.alpha.child.bar",
        "group.alpha.child.text",
        "group.beta.child.bar",
        "group.beta.child.text",
    ]
    assert layers[1].source.text == "First"
    assert layers[3].source.text == "Second"
    use["repeat"].reverse()
    value["scenes"][0]["repeat"].reverse()
    (root / "authoring.json").write_bytes(canonical(value))
    second = compile_source(root)
    assert {
        (scene.id, layer.id): layer.model_dump()
        for scene in first.snapshot.plan.scenes
        for layer in scene.layers
    } == {
        (scene.id, layer.id): layer.model_dump()
        for scene in second.snapshot.plan.scenes
        for layer in scene.layers
    }


@pytest.mark.parametrize(
    "bindings,match",
    [
        ({}, "Missing required parameter: text"),
        ({"text": "valid", "extra": "unknown"}, "Unknown parameter bindings"),
        ({"text": {"$var": "headline"}}, "Unknown variable"),
        ({"text": {"$param": "title"}}, "Unknown parameter"),
        ({"text": {"$param": "headline", "fallback": "text"}}, "ambiguous"),
        ({"text": {"$param": ["headline"]}}, "valid identifier"),
        ({"text": {"$asset": "headline"}}, "declared as asset"),
    ],
)
def test_component_bindings_and_reference_namespaces_are_strict(tmp_path, bindings, match):
    value = basic()
    value["scene_templates"]["card"]["items"][0]["with"] = bindings
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError, match=match):
        compile_source(root)


def test_text_is_literal_not_an_expression(tmp_path):
    value = basic()
    literal = "${accent} {$var: title} 1 + 2 __import__('os').system('never')"
    value["scene_templates"]["card"]["items"][0]["with"]["text"] = literal
    root = write_source(tmp_path, value)
    assert compile_source(root).snapshot.plan.scenes[0].layers[1].source.text == literal


@pytest.mark.parametrize("location", ["scene", "component"])
@pytest.mark.parametrize(
    "repeat",
    [
        [{"id": "duplicate"}, {"id": "duplicate"}],
        [{"id": f"r{index}"} for index in range(33)],
        {"count": 32, "expression": "index + 1"},
    ],
    ids=["duplicate-ids", "over-limit", "not-an-array"],
)
def test_repeats_require_unique_bounded_explicit_arrays(tmp_path, location, repeat):
    value = basic()
    target = (
        value["scenes"][0] if location == "scene" else value["scene_templates"]["card"]["items"][0]
    )
    target["repeat"] = repeat
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError):
        compile_source(root)


def test_template_node_budget_fails_before_publication(tmp_path):
    value = basic()
    value["components"]["heading"]["items"][0]["template"]["payload"] = [0] * MAX_TEMPLATE_NODES
    root = write_source(tmp_path, value)
    destination = tmp_path / "resolved"
    with pytest.raises(CompositionError, match="node budget"):
        compile_authoring(root, destination)
    assert not destination.exists()


@pytest.mark.parametrize("failure", ["unsafe-path", "corrupt-media", "wrong-hash", "implicit-slot"])
def test_asset_validation_precedes_workspace_publication(tmp_path, failure):
    value = basic()
    asset = {"type": "image", "path": "hero.png"}
    value["assets"]["hero"] = asset
    value["components"]["heading"]["parameters"]["photo"] = {"type": "asset", "default": "hero"}
    source = {"type": "asset", "asset": {"$asset": "photo"}}
    value["components"]["heading"]["items"][0]["template"]["source"] = source
    if failure == "unsafe-path":
        asset["path"] = "../hero.png"
    elif failure == "wrong-hash":
        asset["sha256"] = "0" * 64
    elif failure == "implicit-slot":
        source["asset"] = {"$param": "photo"}
    root = write_source(tmp_path, value)
    (root / "hero.png").write_bytes(b"not an image" if failure == "corrupt-media" else png())
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    destination = tmp_path / "resolved"
    for operation in (lambda: check_compile(root), lambda: compile_authoring(root, destination)):
        with pytest.raises(CompositionError):
            operation()
        assert not destination.exists()
        assert {path.name: path.read_bytes() for path in root.iterdir()} == before


def test_variables_components_scene_templates_and_repeat_compile(tmp_path):
    root = write_source(tmp_path)
    result = compile_source(root)
    plan = result.snapshot.plan
    assert plan.schema_name == "ai-video-project/v2"
    assert plan.title == "Compiled production"
    assert [scene.id for scene in plan.scenes] == ["scene.one", "scene.two"]
    assert [layer.id for layer in plan.scenes[0].layers] == ["hero.bar", "hero.text"]
    assert plan.scenes[0].layers[0].source.fill == "#31B3A8"
    assert plan.scenes[1].layers[1].source.text == "Second"
    assert result.receipt["stats"]["compiled_scenes"] == 2
    assert result.receipt["stats"]["components_used"] == ["heading"]
    assert result.receipt["plan_sha256"] == digest(plan.encoded())
    assert check_compile(root) == result.receipt


def test_asset_slot_resolves_only_existing_pinned_media(tmp_path):
    value = basic()
    value["assets"] = {"hero": {"type": "image", "path": "assets/hero.png"}}
    value["components"]["image"] = {
        "parameters": {"photo": {"type": "asset"}},
        "items": [
            {
                "type": "layer",
                "id": "image",
                "template": {
                    "source": {"type": "asset", "asset": {"$asset": "photo"}},
                    "transform": {"width": 0.5, "height": 0.5},
                },
            }
        ],
    }
    value["scene_templates"]["card"]["items"].append(
        {
            "type": "component",
            "component": "image",
            "id": "photo",
            "with": {"photo": "hero"},
        }
    )
    root = write_source(tmp_path, value)
    (root / "assets").mkdir()
    (root / "assets/hero.png").write_bytes(png())
    result = compile_source(root)
    assert result.snapshot.plan.assets["hero"].sha256 == digest(png())
    assert result.snapshot.plan.scenes[0].layers[-1].source.asset == "hero"
    assert result.receipt["media"]["assets/hero.png"]["sha256"] == digest(png())

    bad = json.loads((root / "authoring.json").read_bytes())
    bad["scene_templates"]["card"]["items"][-1]["with"]["photo"] = "missing"
    (root / "authoring.json").write_bytes(canonical(bad))
    with pytest.raises(CompositionError, match="Unknown asset alias"):
        compile_source(root)


def test_component_cycle_is_rejected(tmp_path):
    value = basic()
    value["components"] = {
        "a": {"items": [{"type": "component", "component": "b", "id": "b"}]},
        "b": {"items": [{"type": "component", "component": "a", "id": "a"}]},
    }
    value["scene_templates"]["card"]["items"] = [
        {"type": "component", "component": "a", "id": "start"}
    ]
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError, match="cycle"):
        compile_source(root)


@pytest.mark.parametrize(
    "mutation,match",
    [
        (
            lambda v: v["variables"].update(x={"type": "frames", "value": True}),
            "integer",
        ),
        (
            lambda v: v["scenes"][0].update(template="missing"),
            "unknown templates",
        ),
        (
            lambda v: v["scenes"][0].update(**{"with": {"unknown": 1}}),
            "Unknown parameter",
        ),
        (
            lambda v: v["components"]["heading"]["items"][0]["template"].update(
                fill={"$unknown": "accent"}
            ),
            "reference",
        ),
        (
            lambda v: v["components"]["heading"]["items"][0]["template"].update(id="dynamic"),
            "ids are declared outside",
        ),
    ],
)
def test_invalid_authoring_is_controlled(tmp_path, mutation, match):
    value = basic()
    mutation(value)
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError, match=match):
        compile_source(root)


def test_component_depth_limit_is_enforced(tmp_path):
    value = basic()
    components = {}
    for index in range(18):
        name = f"c{index}"
        if index == 17:
            components[name] = {
                "items": [
                    {
                        "type": "layer",
                        "id": "leaf",
                        "template": {"source": {"type": "rectangle"}},
                    }
                ]
            }
        else:
            components[name] = {
                "items": [
                    {
                        "type": "component",
                        "component": f"c{index + 1}",
                        "id": "next",
                    }
                ]
            }
    value["components"] = components
    value["scene_templates"]["card"]["items"] = [
        {"type": "component", "component": "c0", "id": "root"}
    ]
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError, match="nesting"):
        compile_source(root)


def test_repeat_and_expansion_budgets_are_enforced(tmp_path):
    value = basic()
    value["components"] = {
        "leaf": {
            "items": [
                {
                    "type": "layer",
                    "id": "box",
                    "template": {"source": {"type": "rectangle"}},
                }
            ]
        },
        "middle": {
            "items": [
                {
                    "type": "component",
                    "component": "leaf",
                    "id": "leaf",
                    "repeat": [{"id": f"r{index}"} for index in range(32)],
                }
            ]
        },
        "root": {
            "items": [
                {
                    "type": "component",
                    "component": "middle",
                    "id": "middle",
                    "repeat": [{"id": f"r{index}"} for index in range(32)],
                }
            ]
        },
    }
    value["scene_templates"]["card"]["items"] = [
        {
            "type": "component",
            "component": "root",
            "id": "root",
            "repeat": [{"id": f"r{index}"} for index in range(5)],
        }
    ]
    root = write_source(tmp_path, value)
    with pytest.raises(CompositionError, match="expansion budget"):
        compile_source(root)

    value = basic()
    value["scenes"][0]["repeat"] = [
        {"id": f"r{index}", "with": {"headline": "x"}} for index in range(33)
    ]
    root = tmp_path / "too many repeats"
    root.mkdir()
    (root / "authoring.json").write_bytes(canonical(value))
    with pytest.raises(CompositionError):
        compile_source(root)


def test_compile_publishes_resolved_v2_without_modifying_authoring(tmp_path):
    root = write_source(tmp_path)
    before = (root / "authoring.json").read_bytes()
    destination = tmp_path / "resolved"
    checked = check_compile(root)
    assert sorted(path.name for path in tmp_path.iterdir()) == [root.name]
    assert sorted(path.name for path in root.iterdir()) == ["authoring.json"]
    receipt = compile_authoring(root, destination)
    assert json.loads((destination / "project.json").read_bytes())["schema"] == (
        "ai-video-project/v2"
    )
    assert not (destination / "authoring.json").exists()
    assert receipt == checked
    assert receipt["authoring_sha256"] == digest(
        canonical(parse_authoring(before).model_dump(by_alias=True))
    )
    assert (root / "authoring.json").read_bytes() == before
    with pytest.raises(CompositionError):
        compile_authoring(root, destination)


def test_authoring_schema_is_strict_and_non_executable():
    value = basic()
    value["python"] = "print('never')"
    with pytest.raises(CompositionError):
        parse_authoring(canonical(value))
    with pytest.raises(CompositionError):
        parse_authoring(b'{"schema":"ai-video-authoring/v1","schema":"duplicate"}')


def test_shipped_authoring_examples_compile_differently():
    examples = {
        path.parent.name: compile_source(path)
        for path in sorted((ROOT / "examples/authoring").glob("*/authoring.json"))
    }
    assert set(examples) == {"brand-cards", "metric-grid", "photo-story"}
    hashes = {result.receipt["plan_sha256"] for result in examples.values()}
    assert len(hashes) == 3
    assert {len(result.snapshot.plan.scenes) for result in examples.values()} == {
        1,
        2,
    }
    assert any(result.snapshot.media for result in examples.values())
    assert any(not result.snapshot.media for result in examples.values())


def test_authoring_cli_check_and_compile(tmp_path):
    source = write_source(tmp_path)
    destination = tmp_path / "compiled project"
    for arguments in (
        ["schema", "--kind", "authoring"],
        ["check-compile", str(source)],
        ["compile", str(source), str(destination)],
    ):
        result = subprocess.run(
            [sys.executable, "-m", "app.composition", *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert isinstance(json.loads(result.stdout), dict)
    assert (destination / "project.json").is_file()
    assert not (destination / "authoring.json").exists()


def test_schema_snapshot_matches_runtime():
    expected = canonical(AuthoringProject.model_json_schema(by_alias=True)) + b"\n"
    assert (ROOT / "contracts/authoring-v1.schema.json").read_bytes() == expected
