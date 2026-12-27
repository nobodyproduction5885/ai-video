"""Pure frame composition for v2 rules; no knowledge of example titles or asset names."""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from .packages import CompositionError, canonical
from .rules import AssetSource, ImageAsset, RuleLayer, SequenceAsset, TextSource


if TYPE_CHECKING:
    from .bundles import ProductionInput


def states(layer: RuleLayer) -> list[tuple[int, dict]]:
    current = layer.transform.model_dump()
    result = []
    for key in layer.keyframes:
        current = {
            **current,
            **{
                name: value
                for name, value in key.model_dump().items()
                if name != "frame" and value is not None
            },
        }
        result.append((key.frame, dict(current)))
    return result or [(0, current)]


def state_at(layer: RuleLayer, frame: int) -> dict:
    return _state_at(states(layer), layer.easing, frame)


def _state_at(keys: list[tuple[int, dict]], easing: str, frame: int) -> dict:
    if frame <= keys[0][0]:
        return keys[0][1]
    for (left, first), (right, second) in zip(keys, keys[1:], strict=False):
        if frame < right:
            amount = (frame - left) / (right - left)
            if easing == "step":
                amount = 0.0
            elif easing == "ease_in_out":
                amount = amount * amount * (3 - 2 * amount)
            return {name: first[name] + amount * (second[name] - first[name]) for name in first}
    return keys[-1][1]


def sequence_path(asset: SequenceAsset, source: AssetSource, frame: int, fps: int) -> str | None:
    tick = source.offset_ticks + frame * asset.fps * source.speed_num // (fps * source.speed_den)
    total = sum(drawing.ticks for drawing in asset.frames)
    if source.end_mode == "loop":
        tick %= total
    elif tick >= total:
        if source.end_mode == "hide":
            return None
        tick = total - 1
    for drawing in asset.frames:
        if tick < drawing.ticks:
            return drawing.path
        tick -= drawing.ticks
    raise CompositionError("Invalid sequence timing.")


class RulesCompositor:
    def __init__(self, snapshot: ProductionInput) -> None:
        # The renderer owns an input snapshot; callers can edit their plan independently.
        from .bundles import ProductionInput

        self.snapshot = ProductionInput(snapshot.plan.model_copy(deep=True), dict(snapshot.media))
        self.plan = self.snapshot.plan
        self._compiled = {
            (index, layer.id): (states(layer), canonical(layer.source.model_dump()))
            for index, scene in enumerate(self.plan.scenes)
            for layer in scene.layers
        }
        self._asset_image = lru_cache(maxsize=4)(self._load_asset)
        self._tile = lru_cache(maxsize=8)(self._make_tile)

    def _load_asset(self, path: str) -> Image.Image:
        from .bundles import read_image

        return read_image(self.snapshot.media[path], path)

    def _make_tile(
        self, source_json: bytes, path: str | None, width: int, height: int
    ) -> Image.Image:
        import json

        source = json.loads(source_json)
        tile = Image.new("RGBA", (width, height))
        if path is not None:
            original = self._asset_image(path)
            fit = source["fit"]
            if fit == "cover":
                return ImageOps.fit(original, (width, height), Image.Resampling.LANCZOS)
            if fit == "stretch":
                return original.resize((width, height), Image.Resampling.LANCZOS)
            contained = ImageOps.contain(original, (width, height), Image.Resampling.LANCZOS)
            tile.alpha_composite(
                contained, ((width - contained.width) // 2, (height - contained.height) // 2)
            )
            return tile
        draw = ImageDraw.Draw(tile)
        kind = source["type"]
        if kind == "text":
            size = max(1, round(source["font_size"] * self.plan.height))
            font = ImageFont.load_default(size=size)
            lines = []
            for paragraph in source["text"].split("\n"):
                line = ""
                for word in paragraph.split(" "):
                    candidate = word if not line else line + " " + word
                    if draw.textlength(word, font=font) > width - 4:
                        raise CompositionError(
                            "Text word exceeds its layer width; reduce font_size or enlarge layer."
                        )
                    if line and draw.textlength(candidate, font=font) > width - 4:
                        lines.append(line)
                        line = word
                    else:
                        line = candidate
                lines.append(line)
            text = "\n".join(lines)
            bounds = draw.multiline_textbbox(
                (0, 0), text, font=font, spacing=4, align=source["align"]
            )
            text_width, text_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
            if text_height > height - 4 or text_width > width - 4:
                raise CompositionError(
                    "Text exceeds its layer; enlarge height or reduce font_size."
                )
            x = 2 if source["align"] == "left" else (width - text_width) // 2
            if source["align"] == "right":
                x = width - text_width - 2
            draw.multiline_text(
                (x - bounds[0], (height - text_height) // 2 - bounds[1]),
                text,
                font=font,
                fill=source["color"],
                spacing=4,
                align=source["align"],
            )
            return tile
        fill = ImageColor.getcolor(source["fill"], "RGBA")
        outline = ImageColor.getcolor(source["stroke"], "RGBA")
        stroke = round(source["stroke_width"] * min(width, height))
        if kind == "rectangle":
            draw.rounded_rectangle(
                (0, 0, width - 1, height - 1),
                radius=round(source["radius"] * min(width, height)),
                fill=fill,
                outline=outline if stroke else None,
                width=max(1, stroke),
            )
        elif kind == "ellipse":
            draw.ellipse(
                (0, 0, width - 1, height - 1),
                fill=fill,
                outline=outline if stroke else None,
                width=max(1, stroke),
            )
        elif kind == "line":
            draw.line((0, height // 2, width - 1, height // 2), fill=fill, width=max(1, stroke))
        else:  # The discriminated schema restricts this to arrow.
            mid = height // 2
            neck = round(width * 0.70)
            half = max(1, height // 7)
            draw.polygon(
                [
                    (0, mid - half),
                    (neck, mid - half),
                    (neck, 0),
                    (width - 1, mid),
                    (neck, height - 1),
                    (neck, mid + half),
                    (0, mid + half),
                ],
                fill=fill,
            )
        return tile

    def preflight(self) -> None:
        operations = 0
        for scene in self.plan.scenes:
            for layer in scene.layers:
                keys = states(layer)
                max_width = max(values["width"] for _, values in keys)
                max_height = max(values["height"] for _, values in keys)
                frames = (scene.frames if layer.end is None else layer.end) - layer.start
                operations += frames * self.plan.width * self.plan.height * max_width * max_height
                if isinstance(layer.source, TextSource):
                    # Independent minima also cover differing width/height interpolation endpoints.
                    width = max(1, round(min(v["width"] for _, v in keys) * self.plan.width))
                    height = max(1, round(min(v["height"] for _, v in keys) * self.plan.height))
                    self._tile(canonical(layer.source.model_dump()), None, width, height)
        if operations > 8_000_000_000:
            raise CompositionError("Layer pixel-frame work budget exceeded.")

    def frame(self, scene_index: int, frame_index: int) -> Image.Image:
        if not 0 <= scene_index < len(self.plan.scenes):
            raise CompositionError("Scene index is out of range.")
        scene = self.plan.scenes[scene_index]
        if not 0 <= frame_index < scene.frames:
            raise CompositionError("Frame index is out of range.")
        image = Image.new("RGBA", (self.plan.width, self.plan.height), scene.background)
        for layer in scene.layers:
            end = scene.frames if layer.end is None else layer.end
            if not layer.start <= frame_index < end:
                continue
            local = frame_index - layer.start
            keys, source_json = self._compiled[(scene_index, layer.id)]
            state = _state_at(keys, layer.easing, local)
            if state["opacity"] <= 0:
                continue
            path = None
            if isinstance(layer.source, AssetSource):
                asset = self.plan.assets[layer.source.asset]
                path = (
                    asset.path
                    if isinstance(asset, ImageAsset)
                    else sequence_path(asset, layer.source, local, self.plan.fps)
                )
                if path is None:
                    continue
            width = max(1, round(state["width"] * self.plan.width))
            height = max(1, round(state["height"] * self.plan.height))
            tile = self._tile(source_json, path, width, height)
            if state["opacity"] < 1:
                tile = tile.copy()
                tile.putalpha(
                    tile.getchannel("A").point(
                        [round(alpha * state["opacity"]) for alpha in range(256)]
                    )
                )
            if state["rotation"]:
                tile = tile.rotate(
                    state["rotation"], resample=Image.Resampling.BICUBIC, expand=True
                )
            # Rotate about the center of the unrotated box; translation is top-left normalized.
            x = round(state["x"] * self.plan.width + (width - tile.width) / 2)
            y = round(state["y"] * self.plan.height + (height - tile.height) / 2)
            image.alpha_composite(tile, (x, y))
        return image.convert("RGB")

    def close(self) -> None:
        self._tile.cache_clear()
        self._asset_image.cache_clear()
