"""Bounded higher-level authoring that compiles to ordinary ai-video-project/v2 JSON."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, TypeAlias

from pydantic import Field, JsonValue, ValidationError, model_validator

from .bundles import ProductionInput, _read_member, publish_production, validate_files
from .packages import CompositionError, Identifier, StrictModel, canonical, digest, read_json
from .rules import Asset, Production


ValueKind: TypeAlias = Literal["text", "color", "number", "integer", "frames", "asset", "boolean"]
MAX_VARIABLES = 128
MAX_COMPONENTS = 64
MAX_SCENE_TEMPLATES = 64
MAX_PARAMETERS = 32
MAX_ITEMS = 64
MAX_REPEAT = 32
MAX_EXPANSIONS = 4096
MAX_TEMPLATE_NODES = 20_000
MAX_COMPONENT_DEPTH = 16
_REFERENCE_KEYS = {"$var", "$param", "$asset"}
_IDENTIFIER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")


def _kind_value(kind: ValueKind, value: JsonValue, assets: set[str] | None = None) -> JsonValue:
    if kind == "boolean":
        if type(value) is not bool:
            raise ValueError("Expected a boolean value.")
        return value
    if kind in {"integer", "frames"}:
        if type(value) is not int:
            raise ValueError(f"Expected an integer for {kind}.")
        if abs(value) > 1_000_000_000:
            raise ValueError("Integer value exceeds the authoring bound.")
        if kind == "frames" and not 1 <= value <= 18_000:
            raise ValueError("Frame values must be between 1 and 18000.")
        return value
    if kind == "number":
        if type(value) is not int and type(value) is not float:
            raise ValueError("Expected a numeric value.")
        if abs(value) > 1_000_000_000 or not math.isfinite(value):
            raise ValueError("Number must be finite and within the authoring bound.")
        return value
    if kind == "color":
        if not isinstance(value, str) or _COLOR_RE.fullmatch(value) is None:
            raise ValueError("Expected a #RRGGBB or #RRGGBBAA color.")
        return value
    if kind == "asset":
        if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
            raise ValueError("Expected an asset alias identifier.")
        if assets is not None and value not in assets:
            raise ValueError(f"Unknown asset alias: {value}.")
        return value
    if kind == "text":
        if not isinstance(value, str) or not value or len(value) > 8000:
            raise ValueError("Text variables must contain 1 to 8000 characters.")
        value.encode("utf-8", errors="strict")
        return value
    raise ValueError("Unsupported authoring value type.")


class TypedValue(StrictModel):
    type: ValueKind
    value: JsonValue

    @model_validator(mode="after")
    def valid_value(self):
        _kind_value(self.type, self.value)
        return self


class ParameterSpec(StrictModel):
    type: ValueKind
    default: JsonValue | None = None

    @model_validator(mode="after")
    def valid_default(self):
        if self.default is not None:
            if isinstance(self.default, (dict, list)):
                if not (
                    isinstance(self.default, dict)
                    and len(self.default) == 1
                    and next(iter(self.default)) in _REFERENCE_KEYS
                ):
                    raise ValueError("Parameter defaults must be scalar values or one reference.")
            else:
                _kind_value(self.type, self.default)
        return self


class RepeatBinding(StrictModel):
    id: Identifier
    bindings: dict[Identifier, JsonValue] = Field(
        default_factory=dict, alias="with", max_length=MAX_PARAMETERS
    )


class LayerTemplate(StrictModel):
    type: Literal["layer"]
    id: Identifier
    template: dict[str, JsonValue] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def no_dynamic_id(self):
        if "id" in self.template:
            raise ValueError("Layer template ids are declared outside template data.")
        return self


class ComponentUse(StrictModel):
    type: Literal["component"]
    component: Identifier
    id: Identifier
    bindings: dict[Identifier, JsonValue] = Field(
        default_factory=dict, alias="with", max_length=MAX_PARAMETERS
    )
    repeat: list[RepeatBinding] = Field(default_factory=list, max_length=MAX_REPEAT)

    @model_validator(mode="after")
    def unique_repeat_ids(self):
        if len({item.id for item in self.repeat}) != len(self.repeat):
            raise ValueError("Repeated component instance ids must be unique.")
        return self


TemplateItem = Annotated[LayerTemplate | ComponentUse, Field(discriminator="type")]


class ComponentDefinition(StrictModel):
    parameters: dict[Identifier, ParameterSpec] = Field(
        default_factory=dict, max_length=MAX_PARAMETERS
    )
    items: list[TemplateItem] = Field(min_length=1, max_length=MAX_ITEMS)


class SceneTemplate(StrictModel):
    parameters: dict[Identifier, ParameterSpec] = Field(
        default_factory=dict, max_length=MAX_PARAMETERS
    )
    frames: JsonValue
    background: JsonValue = "#FFFFFF"
    caption: JsonValue = ""
    items: list[TemplateItem] = Field(default_factory=list, max_length=MAX_ITEMS)


class SceneUse(StrictModel):
    id: Identifier
    template: Identifier
    bindings: dict[Identifier, JsonValue] = Field(
        default_factory=dict, alias="with", max_length=MAX_PARAMETERS
    )
    repeat: list[RepeatBinding] = Field(default_factory=list, max_length=MAX_REPEAT)

    @model_validator(mode="after")
    def unique_repeat_ids(self):
        if len({item.id for item in self.repeat}) != len(self.repeat):
            raise ValueError("Repeated scene instance ids must be unique.")
        return self


class AuthoringProject(StrictModel):
    schema_name: Literal["ai-video-authoring/v1"] = Field(alias="schema")
    title: JsonValue
    canvas: dict[str, JsonValue] = Field(min_length=3, max_length=3)
    assets: dict[Identifier, Asset] = Field(default_factory=dict, max_length=64)
    audio: dict[str, JsonValue] | None = Field(default=None, max_length=8)
    variables: dict[Identifier, TypedValue] = Field(default_factory=dict, max_length=MAX_VARIABLES)
    components: dict[Identifier, ComponentDefinition] = Field(
        default_factory=dict, max_length=MAX_COMPONENTS
    )
    scene_templates: dict[Identifier, SceneTemplate] = Field(
        min_length=1, max_length=MAX_SCENE_TEMPLATES
    )
    scenes: list[SceneUse] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def consistent(self):
        if set(self.canvas) != {"width", "height", "fps"}:
            raise ValueError("Canvas must define exactly width, height and fps.")
        aliases = set(self.assets)
        for name, variable in self.variables.items():
            try:
                _kind_value(
                    variable.type,
                    variable.value,
                    aliases if variable.type == "asset" else None,
                )
            except ValueError as error:
                raise ValueError(f"Variable {name}: {error}") from error
        missing = sorted({scene.template for scene in self.scenes} - set(self.scene_templates))
        if missing:
            raise ValueError("Scenes reference unknown templates: " + ", ".join(missing[:8]))
        return self


@dataclass(frozen=True)
class CompileResult:
    snapshot: ProductionInput
    receipt: dict


class _Compiler:
    def __init__(self, project: AuthoringProject):
        self.project = project
        self.assets = set(project.assets)
        self.variables = {name: item.value for name, item in project.variables.items()}
        self.expansions = 0
        self.nodes = 0
        self.components_used: set[str] = set()

    def _count(self, *, expansion: bool = False) -> None:
        self.nodes += 1
        if self.nodes > MAX_TEMPLATE_NODES:
            raise CompositionError("Authoring template node budget exceeded.")
        if expansion:
            self.expansions += 1
            if self.expansions > MAX_EXPANSIONS:
                raise CompositionError("Authoring expansion budget exceeded.")

    def _reference(
        self,
        value: dict[str, JsonValue],
        params: dict[str, JsonValue],
        kinds: dict[str, ValueKind],
    ) -> JsonValue:
        key, name = next(iter(value.items()))
        if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
            raise CompositionError("Authoring references require a valid identifier.")
        if key == "$var":
            if name not in self.variables:
                raise CompositionError(f"Unknown variable: {name}.")
            return self.variables[name]
        if name not in params:
            raise CompositionError(f"Unknown parameter: {name}.")
        if key == "$asset":
            if kinds.get(name) != "asset":
                raise CompositionError("$asset may reference only a parameter declared as asset.")
            resolved = params[name]
            try:
                _kind_value("asset", resolved, self.assets)
            except ValueError as error:
                raise CompositionError(str(error)) from error
            return resolved
        if kinds.get(name) == "asset":
            raise CompositionError("Asset parameters must use the explicit $asset reference.")
        return params[name]

    def resolve(
        self,
        value: JsonValue,
        params: dict[str, JsonValue] | None = None,
        kinds: dict[str, ValueKind] | None = None,
        depth: int = 0,
    ) -> JsonValue:
        self._count()
        if depth > MAX_COMPONENT_DEPTH * 2:
            raise CompositionError("Authoring value nesting exceeds the supported depth.")
        params = {} if params is None else params
        kinds = {} if kinds is None else kinds
        if isinstance(value, dict):
            if len(value) == 1 and next(iter(value)) in _REFERENCE_KEYS:
                return self._reference(value, params, kinds)
            if any(isinstance(key, str) and key.startswith("$") for key in value):
                raise CompositionError("Unknown or ambiguous authoring reference object.")
            return {
                key: self.resolve(item, params, kinds, depth + 1) for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.resolve(item, params, kinds, depth + 1) for item in value]
        return value

    def bind(
        self,
        specs: dict[str, ParameterSpec],
        supplied: dict[str, JsonValue],
        parent: dict[str, JsonValue],
        parent_kinds: dict[str, ValueKind],
    ) -> tuple[dict[str, JsonValue], dict[str, ValueKind]]:
        unknown = sorted(set(supplied) - set(specs))
        if unknown:
            raise CompositionError("Unknown parameter bindings: " + ", ".join(unknown[:8]))
        values: dict[str, JsonValue] = {}
        kinds: dict[str, ValueKind] = {}
        for name, spec in specs.items():
            if name in supplied:
                raw = supplied[name]
            elif spec.default is not None:
                raw = spec.default
            else:
                raise CompositionError(f"Missing required parameter: {name}.")
            resolved = self.resolve(raw, parent, parent_kinds)
            try:
                _kind_value(
                    spec.type,
                    resolved,
                    self.assets if spec.type == "asset" else None,
                )
            except ValueError as error:
                raise CompositionError(f"Parameter {name}: {error}") from error
            values[name] = resolved
            kinds[name] = spec.type
        return values, kinds

    @staticmethod
    def _join(*parts: str) -> str:
        return ".".join(part for part in parts if part)

    @staticmethod
    def _merged(base: dict[str, JsonValue], extra: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {**base, **extra}

    def _expand_component(
        self,
        name: str,
        prefix: str,
        supplied: dict[str, JsonValue],
        parent: dict[str, JsonValue],
        parent_kinds: dict[str, ValueKind],
        stack: tuple[str, ...],
    ) -> list[dict]:
        if name not in self.project.components:
            raise CompositionError(f"Unknown component: {name}.")
        if name in stack:
            cycle = " -> ".join((*stack, name))
            raise CompositionError("Component cycle detected: " + cycle)
        if len(stack) >= MAX_COMPONENT_DEPTH:
            raise CompositionError("Component nesting exceeds the supported depth.")
        self._count(expansion=True)
        self.components_used.add(name)
        component = self.project.components[name]
        values, kinds = self.bind(component.parameters, supplied, parent, parent_kinds)
        return self._expand_items(component.items, prefix, values, kinds, (*stack, name))

    def _expand_items(
        self,
        items: list[TemplateItem],
        prefix: str,
        params: dict[str, JsonValue],
        kinds: dict[str, ValueKind],
        stack: tuple[str, ...],
    ) -> list[dict]:
        layers: list[dict] = []
        for item in items:
            if isinstance(item, LayerTemplate):
                self._count(expansion=True)
                value = self.resolve(item.template, params, kinds)
                if not isinstance(value, dict):
                    raise CompositionError("Layer template must resolve to an object.")
                layers.append({"id": self._join(prefix, item.id), **value})
                continue
            repeats: Sequence[RepeatBinding | None] = item.repeat or [None]
            for repeat in repeats:
                bindings = item.bindings
                suffix = ""
                if repeat is not None:
                    bindings = self._merged(bindings, repeat.bindings)
                    suffix = repeat.id
                child_prefix = self._join(prefix, item.id, suffix)
                layers.extend(
                    self._expand_component(
                        item.component,
                        child_prefix,
                        bindings,
                        params,
                        kinds,
                        stack,
                    )
                )
        return layers

    def _scene(self, use: SceneUse, suffix: str, supplied: dict[str, JsonValue]) -> dict:
        template = self.project.scene_templates[use.template]
        values, kinds = self.bind(template.parameters, supplied, {}, {})
        layers = self._expand_items(template.items, "", values, kinds, ())
        scene_id = self._join(use.id, suffix)
        return {
            "id": scene_id,
            "frames": self.resolve(template.frames, values, kinds),
            "background": self.resolve(template.background, values, kinds),
            "caption": self.resolve(template.caption, values, kinds),
            "layers": layers,
        }

    def compile(self) -> tuple[Production, dict]:
        scenes = []
        for use in self.project.scenes:
            repeats: Sequence[RepeatBinding | None] = use.repeat or [None]
            for repeat in repeats:
                supplied = use.bindings
                suffix = ""
                if repeat is not None:
                    supplied = self._merged(supplied, repeat.bindings)
                    suffix = repeat.id
                self._count(expansion=True)
                scenes.append(self._scene(use, suffix, supplied))
        value = {
            "schema": "ai-video-project/v2",
            "title": self.resolve(self.project.title),
            "canvas": self.resolve(self.project.canvas),
            "assets": {
                name: asset.model_dump(by_alias=True) for name, asset in self.project.assets.items()
            },
            "audio": (self.resolve(self.project.audio) if self.project.audio is not None else None),
            "scenes": scenes,
        }
        try:
            plan = Production.model_validate(value)
        except ValidationError as error:
            detail = "; ".join(
                f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()[:8]
            )
            raise CompositionError("Compiled production is invalid: " + detail) from error
        stats = {
            "variables": len(self.project.variables),
            "components_defined": len(self.project.components),
            "components_used": sorted(self.components_used),
            "scene_templates": len(self.project.scene_templates),
            "compiled_scenes": len(plan.scenes),
            "compiled_layers": sum(len(scene.layers) for scene in plan.scenes),
            "expansions": self.expansions,
            "template_nodes": self.nodes,
        }
        return plan, stats


def parse_authoring(data: bytes) -> AuthoringProject:
    try:
        return AuthoringProject.model_validate(read_json(data))
    except ValidationError as error:
        detail = "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors()[:8]
        )
        raise CompositionError("Invalid authoring project: " + detail) from error


def _source(source: Path) -> tuple[Path, bytes]:
    folder = source if source.is_dir() else source.parent
    name = "authoring.json" if source.is_dir() else source.name
    if Path(name).suffix.lower() != ".json":
        raise CompositionError(
            "Authoring input must be a JSON file or directory with authoring.json."
        )
    return folder, _read_member(folder, name)


def compile_source(source: Path) -> CompileResult:
    folder, data = _source(source)
    document = read_json(data)
    if isinstance(document, dict) and document.get("schema") == "ai-video-authoring/v4":
        from .footage_compile import compile_footage_document

        return compile_footage_document(folder, document)
    if isinstance(document, dict) and document.get("schema") == "ai-video-authoring/v3":
        from .audio_compile import compile_audio_document

        return compile_audio_document(folder, document)
    if isinstance(document, dict) and document.get("schema") == "ai-video-authoring/v2":
        from .style_compile import compile_styled_document

        return compile_styled_document(folder, document)
    authoring = parse_authoring(data)
    compiler = _Compiler(authoring)
    plan, stats = compiler.compile()
    files = {"project.json": plan.encoded()}
    total = len(files["project.json"])
    for ref in plan.references():
        if ref.path not in files:
            files[ref.path] = _read_member(folder, ref.path)
            total += len(files[ref.path])
            if total > 128 * 1024 * 1024:
                raise CompositionError("Compiled production exceeds the input byte budget.")
    snapshot = validate_files(files)
    receipt = {
        "schema": "ai-video-compile-receipt/v1",
        "authoring_schema": authoring.schema_name,
        "project_schema": snapshot.plan.schema_name,
        "authoring_sha256": digest(canonical(authoring.model_dump(by_alias=True))),
        "plan_sha256": digest(snapshot.plan.encoded()),
        "media": snapshot.receipt_inputs(),
        "stats": stats,
    }
    return CompileResult(snapshot, receipt)


def check_compile(source: Path) -> dict:
    """Compile and validate without writing a project."""
    return compile_source(source).receipt


def compile_authoring(
    source: Path, destination: Path, *, _input_guard: Callable[[dict], None] | None = None
) -> dict:
    """Compile to ordinary v2. The returned object is the compile receipt."""
    result = compile_source(source)
    if _input_guard is not None:
        _input_guard(result.receipt)
    publish_production(result.snapshot, destination)
    return result.receipt
