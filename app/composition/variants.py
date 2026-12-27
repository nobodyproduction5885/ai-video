"""Explicit, pinned changes to existing rule sets; no template language or code execution."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Literal

from pydantic import Field, JsonValue, ValidationError, model_validator

from .bundles import ProductionInput, load_production, publish_production, validate_files
from .packages import (
    CompositionError,
    Hash,
    Identifier,
    StrictModel,
    bounded_read,
    canonical,
    digest,
    read_json,
)


class RuleChange(StrictModel):
    scope: Literal["production", "scene", "layer"]
    scene: Identifier | None = None
    layer: Identifier | None = None
    patch: dict[str, JsonValue] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def target(self):
        if self.scope == "production" and (self.scene is not None or self.layer is not None):
            raise ValueError("Production changes cannot select a scene or layer.")
        if self.scope == "scene" and (self.scene is None or self.layer is not None):
            raise ValueError("Scene changes require only a scene id.")
        if self.scope == "layer" and (self.scene is None or self.layer is None):
            raise ValueError("Layer changes require both scene and layer ids.")
        allowed = {
            "production": {"title", "canvas"},
            "scene": {"background", "caption", "frames"},
            "layer": {"source", "start", "end", "transform", "keyframes", "easing"},
        }[self.scope]
        if set(self.patch) - allowed:
            raise ValueError("Unsupported patch field for this scope.")
        return self


class ProductionVariation(StrictModel):
    schema_name: Literal["ai-video-variation/v1"] = Field(alias="schema")
    base_plan_sha256: Hash
    changes: list[RuleChange] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def unique_targets(self):
        targets = {(c.scope, c.scene, c.layer) for c in self.changes}
        if len(targets) != len(self.changes):
            raise ValueError("Combine edits to the same target into a single patch.")
        return self


def parse_variation(data: bytes) -> ProductionVariation:
    try:
        return ProductionVariation.model_validate(read_json(data))
    except ValidationError as error:
        detail = "; ".join(item["msg"] for item in error.errors()[:5])
        raise CompositionError("Invalid variation: " + detail) from error


def _merge(target: dict, patch: dict, depth: int = 0) -> None:
    """Merge existing object fields, replace arrays/scalars; never create unknown keys."""
    if depth > 16:
        raise CompositionError("Variation nesting exceeds the supported limit.")
    for key, value in patch.items():
        if key not in target:
            raise CompositionError(f"Unknown variation field: {key}.")
        if isinstance(value, dict) and isinstance(target[key], dict):
            _merge(target[key], value, depth + 1)
        else:
            target[key] = deepcopy(value)


def apply_variation(
    snapshot: ProductionInput, variation: ProductionVariation
) -> tuple[ProductionInput, dict]:
    """Pure operation: return a new validated snapshot and a before/after change receipt."""
    # Also protect callers who mutated a previously validated Pydantic object.
    snapshot = validate_files(snapshot.files())
    variation = parse_variation(canonical(variation.model_dump(by_alias=True)))
    before = digest(snapshot.plan.encoded())
    if before != variation.base_plan_sha256:
        raise CompositionError(
            "Variation targets a different plan; inspect the current source hash."
        )
    value = snapshot.plan.model_dump(by_alias=True)
    scenes = {scene["id"]: scene for scene in value["scenes"]}
    for change in variation.changes:
        if change.scope == "production":
            target = value
        else:
            if change.scene not in scenes:
                raise CompositionError(f"Unknown scene id: {change.scene}.")
            target = scenes[change.scene]
            if change.scope == "layer":
                layers = {layer["id"]: layer for layer in target["layers"]}
                if change.layer not in layers:
                    raise CompositionError(f"Unknown layer id: {change.scene}/{change.layer}.")
                target = layers[change.layer]
                source = change.patch.get("source")
                if (
                    isinstance(source, dict)
                    and source.get("type", target["source"]["type"]) != target["source"]["type"]
                ):
                    raise CompositionError(
                        "Variation cannot change a source type; edit the full project explicitly."
                    )
        _merge(target, change.patch)
    candidate = validate_files({"project.json": canonical(value), **snapshot.media})
    after = digest(candidate.plan.encoded())
    if before == after:
        raise CompositionError("Variation makes no change to the normalized production.")
    receipt = {
        "schema": "ai-video-variation-result/v1",
        "base_plan_sha256": before,
        "result_plan_sha256": after,
        "variation_sha256": digest(canonical(variation.model_dump(by_alias=True))),
        "changes": len(variation.changes),
        "media_unchanged": candidate.media == snapshot.media,
        "before": {
            "frames": sum(s.frames for s in snapshot.plan.scenes),
            "canvas": snapshot.plan.canvas.model_dump(),
        },
        "after": {
            "frames": sum(s.frames for s in candidate.plan.scenes),
            "canvas": candidate.plan.canvas.model_dump(),
        },
    }
    return candidate, receipt


def create_variation(source: Path, instructions: Path, destination: Path) -> dict:
    """Save a new project; keep the original project and variation instructions unchanged."""
    snapshot, receipt = apply_variation(
        load_production(source), parse_variation(bounded_read(instructions, 2_000_000))
    )
    publish_production(snapshot, destination)
    return receipt
