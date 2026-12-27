"""Local authoring helpers that publish new projects without rewriting their sources."""

from __future__ import annotations

from pathlib import Path

from .bundles import (
    ProductionInput,
    load_production,
    publish_production,
    read_image,
    validate_files,
)
from .packages import CompositionError, bounded_read, canonical, digest
from .rules import ImageAsset, Production


def new_production(
    destination: Path,
    *,
    title: str = "Untitled production",
    width: int = 640,
    height: int = 360,
    fps: int = 24,
    frames: int = 120,
) -> ProductionInput:
    """Create a renderable v2 starter, with editable JSON and no required image assets."""
    value = {
        "schema": "ai-video-project/v2",
        "title": title,
        "canvas": {"width": width, "height": height, "fps": fps},
        "assets": {},
        "scenes": [{"id": "scene-1", "frames": frames, "background": "#FFFFFF", "layers": []}],
    }
    return publish_production(validate_files({"project.json": canonical(value)}), destination)


def image_variant(
    source: Path,
    alias: str,
    image: Path,
    destination: Path,
    *,
    replace: bool = False,
) -> ProductionInput:
    """Add or replace one still-image alias in a new project; preserve shared originals.

    Scene references keep using the alias. Sequence edits remain explicit JSON;
    this operation never silently flattens a sequence into a still image.
    """
    snapshot = load_production(source)
    previous = snapshot.plan.assets.get(alias)
    if replace:
        if not isinstance(previous, ImageAsset):
            raise CompositionError("Replacement requires an existing still-image alias.")
    elif previous is not None:
        raise CompositionError("Asset alias already exists; use replace-image explicitly.")
    content = bounded_read(image)
    with read_image(content, image.name):
        pass
    suffix = ".png" if image.suffix.lower() == ".png" else ".jpg"
    path = f"assets/{digest(content)}{suffix}"
    if path in snapshot.media and snapshot.media[path] != content:
        raise CompositionError("Stored media conflicts with the new content hash.")
    value = snapshot.plan.model_dump(by_alias=True)
    value["assets"][alias] = {"type": "image", "path": path, "sha256": digest(content)}
    candidate = Production.model_validate(value)
    media = {**snapshot.media, path: content}
    referenced = {ref.path for ref in candidate.references()}
    files = {"project.json": candidate.encoded(), **{name: media[name] for name in referenced}}
    return publish_production(validate_files(files), destination)


def inspect_production(source: Path) -> dict:
    """Inspect validated plans and pinned input identities without creating a job."""
    snapshot = load_production(source)
    plan = snapshot.plan
    scenes = []
    start = 0
    for scene in plan.scenes:
        scenes.append(
            {
                "id": scene.id,
                "start_frame": start,
                "end_frame": start + scene.frames,
                "layers": len(scene.layers),
                "keyframes": sum(len(layer.keyframes) for layer in scene.layers),
            }
        )
        start += scene.frames
    return {
        "schema": plan.schema_name,
        "title": plan.title,
        "plan_sha256": digest(plan.encoded()),
        "canvas": plan.canvas.model_dump(),
        "total_frames": start,
        "duration_seconds": start / plan.fps,
        "scenes": scenes,
        "assets": {alias: asset.model_dump() for alias, asset in plan.assets.items()},
        "media": snapshot.receipt_inputs(),
        "audio": plan.audio.model_dump() if plan.audio else None,
    }
