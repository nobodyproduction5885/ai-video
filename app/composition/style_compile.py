"""Compile explicit local typography and styling into hash-pinned ordinary PNG layers."""

from __future__ import annotations

import copy
import io
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, TypeAdapter, ValidationError

from .font_assets import FontAsset, typography_environment, validate_font
from .packages import CompositionError, Identifier, bounded_read, canonical, digest
from .style_raster import render_cropped_image, render_panel, render_text
from .style_types import (
    MAX_FONT_BYTES,
    MAX_FONTS,
    MAX_STYLE_PIXELS,
    MAX_STYLED_LAYERS,
    STYLE_ADAPTER,
    FontSpec,
    LayoutBox,
    Panel,
    StyledImage,
    StyledText,
)


if TYPE_CHECKING:
    from .compiler import CompileResult


FONT_ADAPTER: TypeAdapter[dict[str, FontSpec]] = TypeAdapter(
    Annotated[dict[Identifier, FontSpec], Field(max_length=MAX_FONTS)]
)


def read_local_font(root: Path, name: str) -> bytes:
    from .rules import safe_path

    safe_path(name)
    current = root
    if not current.is_dir():
        raise CompositionError("Font root must be an existing directory.")
    for part in (None, *name.split("/")):
        if part is not None:
            current /= part
        if current.is_symlink() or (
            current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400
        ):
            raise CompositionError("Fonts cannot traverse symlinks or reparse points.")
    return bounded_read(current, MAX_FONT_BYTES)


def styling_schema() -> dict:
    from .compiler import AuthoringProject

    schema = copy.deepcopy(AuthoringProject.model_json_schema(by_alias=True))
    fonts = FONT_ADAPTER.json_schema()
    schema["$defs"].update(fonts.pop("$defs", {}))
    schema["properties"]["fonts"] = fonts
    schema["properties"]["schema"]["const"] = "ai-video-authoring/v2"
    schema["title"] = "StyledAuthoringProject"
    return schema


def compile_styled_document(
    folder: Path, document: dict, *, media_overrides: dict[str, bytes] | None = None
) -> CompileResult:
    """One snapshot per input; font files are source-only and never enter a production ZIP."""
    from .bundles import _names, _read_member, read_image, validate_files
    from .compiler import AuthoringProject, CompileResult, _Compiler
    from .rules import MAX_BYTES, ImageAsset, RuleLayer

    if document.get("schema") != "ai-video-authoring/v2":
        raise CompositionError("Styled authoring must declare ai-video-authoring/v2.")
    overrides = dict(media_overrides or {})
    _names(overrides)

    def read_media(path: str) -> bytes:
        return overrides[path] if path in overrides else _read_member(folder, path)

    original = copy.deepcopy(document)
    value = copy.deepcopy(document)
    value["schema"] = "ai-video-authoring/v1"
    try:
        fonts: dict[str, FontSpec] = FONT_ADAPTER.validate_python(value.pop("fonts", {}))
        project = AuthoringProject.model_validate(value)
    except ValidationError as error:
        raise CompositionError("Invalid styled authoring: " + str(error)) from error
    _names({font.path for font in fonts.values()})
    for alias in project.assets:
        if alias.startswith("style_"):
            raise CompositionError("The style_ asset prefix is reserved for compiled images.")

    class StyledCompiler(_Compiler):
        def __init__(self):
            super().__init__(project.model_copy(deep=True))
            from .rules import Canvas

            try:
                self.canvas = Canvas.model_validate(self.resolve(self.project.canvas))
            except ValidationError as error:
                raise CompositionError("Invalid styled canvas.") from error
            self.media: dict[str, bytes] = {}
            self.faces: dict[str, FontAsset] = {}
            self.font_records: dict[str, dict] = {}
            self.prepared: list[dict] = []
            self.generated_pixels = 0
            self.font_bytes = 0

        def font(self, alias: str) -> FontAsset:
            if alias not in fonts:
                raise CompositionError("Unknown supplied font alias: " + alias)
            if alias not in self.faces:
                spec = fonts[alias]
                data = read_local_font(folder, spec.path)
                self.font_bytes += len(data)
                if self.font_bytes + sum(map(len, self.media.values())) > MAX_BYTES:
                    raise CompositionError("Styled source exceeds its combined input budget.")
                self.faces[alias] = validate_font(data, spec)
                self.font_records[alias] = {
                    "path": spec.path,
                    "sha256": spec.sha256,
                    "size": len(data),
                    "rights_acknowledged": True,
                    "packaged_in_production": False,
                }
            return self.faces[alias]

        def image(self, alias: str):
            asset = self.project.assets.get(alias)
            if not isinstance(asset, ImageAsset) or alias.startswith("style_"):
                raise CompositionError("styled-image requires a declared still-image asset.")
            if asset.path not in self.media:
                data = read_media(asset.path)
                if asset.sha256 is not None and digest(data) != asset.sha256:
                    raise CompositionError("Styled image does not match its pinned source hash.")
                self.media[asset.path] = data
            return read_image(self.media[asset.path], asset.path)

        def prepare_layer(self, layer: dict) -> dict:
            # Called once for each new style source, even through nested component expansion.
            layer = copy.deepcopy(layer)
            layout = layer.pop("layout", None)
            if layout is not None:
                try:
                    box = LayoutBox.model_validate(layout)
                except ValidationError as error:
                    raise CompositionError("Invalid layout box.") from error
                transform = layer.get("transform", {})
                if not isinstance(transform, dict) or set(transform) & {
                    "x",
                    "y",
                    "width",
                    "height",
                }:
                    raise CompositionError(
                        "Layout and explicit box transforms cannot both set geometry."
                    )
                layer["transform"] = {**transform, **box.transform()}
            source = layer.get("source", {})
            if not isinstance(source, dict) or source.get("type") not in {
                "styled-text",
                "panel",
                "styled-image",
            }:
                return layer
            if len(self.prepared) >= MAX_STYLED_LAYERS:
                raise CompositionError("Too many styled layers in one compilation.")
            try:
                styled = STYLE_ADAPTER.validate_python(source)
                proxy = RuleLayer.model_validate(
                    {**layer, "source": {"type": "asset", "asset": "style_validation_placeholder"}}
                )
            except ValidationError as error:
                raise CompositionError(
                    "Invalid style source or layer timing: " + str(error)
                ) from error
            # Style is rasterized at the base box. Keyframes scale this approved artwork;
            # they do not trigger frame-by-frame text reflow or hidden font work.
            size = (
                max(1, round(proxy.transform.width * self.canvas.width)),
                max(1, round(proxy.transform.height * self.canvas.height)),
            )
            self.generated_pixels += size[0] * size[1]
            if self.generated_pixels > MAX_STYLE_PIXELS:
                raise CompositionError("Compiled styling pixel budget exceeded.")
            if isinstance(styled, StyledText):
                result = render_text(styled, self.font(styled.font), size, self.canvas.height)
            elif isinstance(styled, Panel):
                result = render_panel(styled, size)
            elif isinstance(styled, StyledImage):
                with self.image(styled.asset) as image:
                    result = render_cropped_image(styled, image, size)
            else:
                raise CompositionError("Unsupported styling source.")
            with result.image as image:
                raw_hash = digest(image.tobytes())
                buffer = io.BytesIO()
                image.save(buffer, format="PNG")
            data = buffer.getvalue()
            content_hash = digest(data)
            alias = "style_" + content_hash
            path = "assets/styled/" + content_hash + ".png"
            if path in self.media and self.media[path] != data:
                raise CompositionError("Generated image identity collision.")
            self.media[path] = data
            self.project.assets[alias] = ImageAsset(type="image", path=path, sha256=content_hash)
            if len(self.project.assets) > 64:
                raise CompositionError("Compiled asset count exceeds the resolved v2 limit.")
            if sum(map(len, self.media.values())) + self.font_bytes > MAX_BYTES:
                raise CompositionError("Compiled styling exceeds its input/generated byte budget.")
            self.prepared.append(
                {
                    "layer": layer["id"],
                    "asset": alias,
                    "width": size[0],
                    "height": size[1],
                    "rgba_sha256": raw_hash,
                    "png_sha256": content_hash,
                    **result.diagnostics,
                }
            )
            layer["source"] = {"type": "asset", "asset": alias, "fit": "stretch"}
            return layer

        def _expand_items(self, items, prefix, params, kinds, stack):
            return [
                self.prepare_layer(layer)
                for layer in super()._expand_items(items, prefix, params, kinds, stack)
            ]

    compiler = StyledCompiler()
    plan, stats = compiler.compile()
    media = dict(compiler.media)
    total = len(plan.encoded()) + compiler.font_bytes + sum(map(len, media.values()))
    for ref in plan.references():
        if ref.path not in media:
            media[ref.path] = read_media(ref.path)
            total += len(media[ref.path])
            if total > MAX_BYTES:
                raise CompositionError("Styled production exceeds the combined input budget.")
    snapshot = validate_files({"project.json": plan.encoded(), **media})
    return CompileResult(
        snapshot,
        {
            "schema": "ai-video-compile-receipt/v1",
            "authoring_schema": "ai-video-authoring/v2",
            "project_schema": snapshot.plan.schema_name,
            "authoring_sha256": digest(canonical(original)),
            "plan_sha256": digest(snapshot.plan.encoded()),
            "media": snapshot.receipt_inputs(),
            "stats": stats,
            "fonts": compiler.font_records,
            "typography_environment": typography_environment() if compiler.faces else None,
            "styled_layers": compiler.prepared,
            "limitations": [
                "Compiled text is raster artwork; size keyframes scale it without reflow.",
                "Font files are never included in the resolved project or delivery.",
                "Rights acknowledgment and input hashes are not legal clearance or signatures.",
            ],
        },
    )
