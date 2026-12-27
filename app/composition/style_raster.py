"""Rasterize bounded style sources once, before the unchanged v2 renderer runs."""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageOps

from .font_assets import FontAsset
from .packages import CompositionError
from .style_types import BoxStyle, Paint, Panel, StyledImage, StyledText


@dataclass
class RasterResult:
    image: Image.Image
    diagnostics: dict


def _size(size: tuple[int, int]) -> None:
    if any(type(n) is not int or not 1 <= n <= 4096 for n in size):
        raise CompositionError("Invalid styling raster dimensions.")
    if size[0] * size[1] > 4_194_304:
        raise CompositionError("Styling raster exceeds the four-megapixel source limit.")


def _rgba(color: str) -> tuple[int, int, int, int]:
    value = ImageColor.getcolor(color, "RGBA")
    if not isinstance(value, tuple) or len(value) != 4:
        raise CompositionError("Styling colors must resolve to four RGBA channels.")
    return value[0], value[1], value[2], value[3]


def paint_image(paint: Paint, size: tuple[int, int]) -> Image.Image:
    """Two-stop gradient, interpolated in premultiplied sRGB; no transparent-color halo."""
    _size(size)
    if isinstance(paint, str):
        return Image.new("RGBA", size, ImageColor.getcolor(paint, "RGBA"))
    first = _rgba(paint.start)
    last = _rgba(paint.end)
    length = size[0] if paint.axis == "horizontal" else size[1]
    colors = []
    for i in range(length):
        t = i / max(1, length - 1)
        alpha = first[3] * (1 - t) + last[3] * t
        rgb = tuple(
            round((first[c] * first[3] * (1 - t) + last[c] * last[3] * t) / alpha) if alpha else 0
            for c in range(3)
        )
        colors.append((*rgb, round(alpha)))
    strip = Image.new("RGBA", (length, 1) if paint.axis == "horizontal" else (1, length))
    strip.putdata(colors)
    return strip.resize(size, Image.Resampling.NEAREST)


def _mask(size: tuple[int, int], radius: float, ellipse: bool = False) -> Image.Image:
    mask = Image.new("L", size)
    draw = ImageDraw.Draw(mask)
    bounds = (0, 0, size[0] - 1, size[1] - 1)
    if ellipse:
        draw.ellipse(bounds, fill=255)
    else:
        draw.rounded_rectangle(bounds, radius=round(radius * min(size)), fill=255)
    return mask


def _box(box: BoxStyle, size: tuple[int, int], ellipse: bool = False) -> Image.Image:
    result = paint_image(box.fill, size)
    mask = _mask(size, box.radius, ellipse)
    result.putalpha(ImageChops.multiply(result.getchannel("A"), mask))
    stroke = round(box.border_width * min(size))
    if stroke:
        drawing = ImageDraw.Draw(result)
        bounds = (0, 0, size[0] - 1, size[1] - 1)
        if ellipse:
            drawing.ellipse(bounds, outline=box.border_color, width=stroke)
        else:
            drawing.rounded_rectangle(
                bounds, radius=round(box.radius * min(size)), outline=box.border_color, width=stroke
            )
    return result


def _shadow(
    mask: Image.Image, size: tuple[int, int], color: str, dx: int, dy: int, blur: float
) -> Image.Image:
    shifted = Image.new("L", size)
    shifted.paste(mask, (dx, dy))
    if blur:
        shifted = shifted.filter(ImageFilter.GaussianBlur(blur))
    rgba = _rgba(color)
    result = Image.new("RGBA", size, rgba)
    result.putalpha(shifted.point([round(a * rgba[3] / 255) for a in range(256)]))
    return result


def render_panel(source: Panel, size: tuple[int, int]) -> RasterResult:
    _size(size)
    inset = 0
    blur = 0.0
    dx = dy = 0
    if source.shadow:
        dx = round(source.shadow.x * size[0])
        dy = round(source.shadow.y * size[1])
        blur = source.shadow.blur * min(size)
        inset = math.ceil(3 * blur) + max(abs(dx), abs(dy))
    inner = (size[0] - 2 * inset, size[1] - 2 * inset)
    if min(inner) < 1:
        raise CompositionError("Panel shadow margins consume the entire box.")
    box = BoxStyle(
        fill=source.fill,
        radius=source.radius,
        border_color=source.border_color,
        border_width=source.border_width,
    )
    body = _box(box, inner, source.shape == "ellipse")
    result = Image.new("RGBA", size)
    if source.shadow:
        mask = Image.new("L", size)
        mask.paste(body.getchannel("A"), (inset, inset))
        result.alpha_composite(_shadow(mask, size, source.shadow.color, dx, dy, blur))
    result.alpha_composite(body, (inset, inset))
    return RasterResult(result, {"kind": "panel", "shadow_inset_pixels": inset})


def render_cropped_image(
    source: StyledImage, image: Image.Image, size: tuple[int, int]
) -> RasterResult:
    _size(size)
    c = source.crop
    bounds = (
        round(c.left * image.width),
        round(c.top * image.height),
        round(c.right * image.width),
        round(c.bottom * image.height),
    )
    if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise CompositionError("Crop collapses after source-pixel rounding.")
    cropped = image.convert("RGBA").crop(bounds)
    if source.fit == "cover":
        result = ImageOps.fit(
            cropped, size, Image.Resampling.LANCZOS, centering=(source.anchor_x, source.anchor_y)
        )
    elif source.fit == "stretch":
        result = cropped.resize(size, Image.Resampling.LANCZOS)
    else:
        contained = ImageOps.contain(cropped, size, Image.Resampling.LANCZOS)
        result = Image.new("RGBA", size)
        result.alpha_composite(
            contained,
            (
                round((size[0] - contained.width) * source.anchor_x),
                round((size[1] - contained.height) * source.anchor_y),
            ),
        )
    if source.radius:
        result.putalpha(ImageChops.multiply(result.getchannel("A"), _mask(size, source.radius)))
    return RasterResult(result, {"kind": "styled-image", "source_crop_pixels": list(bounds)})


def _clusters(text: str) -> list[str]:
    result: list[str] = []
    for char in text:
        if result and unicodedata.category(char).startswith("M"):
            result[-1] += char
        else:
            result.append(char)
    return result


def render_text(
    source: StyledText, asset: FontAsset, size: tuple[int, int], canvas_height: int
) -> RasterResult:
    """Word wrapping and visible overflow diagnostics; font bytes are never in the output."""
    _size(size)
    source = StyledText.model_validate(source.model_dump())
    asset.require_glyphs(source.text)
    font_size = max(1, round(source.font_size * canvas_height))
    face = asset.face(font_size, source.layout)
    ascent, descent = face.getmetrics()
    stroke = round(source.stroke_width * font_size)
    tracking = source.letter_spacing * font_size
    drawing = ImageDraw.Draw(Image.new("L", (1, 1)))

    def advance(text: str) -> float:
        if source.layout == "raqm":
            return float(face.getlength(text, direction=source.direction))
        return sum(float(face.getlength(c)) for c in text) + tracking * max(0, len(text) - 1)

    def bounds(text: str) -> tuple[float, float, float, float]:
        if source.layout == "raqm":
            left, top, right, bottom = drawing.textbbox(
                (0, 0),
                text,
                font=face,
                anchor="ls",
                stroke_width=stroke,
                direction=source.direction,
            )
            return float(left), float(top), float(right), float(bottom)
        x = 0.0
        boxes = []
        for char in text:
            left, top, right, bottom = face.getbbox(char, anchor="ls", stroke_width=stroke)
            boxes.append((left + x, top, right + x, bottom))
            x += float(face.getlength(char)) + tracking
        if not boxes:
            return (0, 0, 0, 0)
        return (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )

    def width(text: str) -> float:
        box = bounds(text)
        return max(advance(text), box[2]) - min(0, box[0])

    padding = round(source.padding * min(size))
    blur = source.shadow.blur * min(size) if source.shadow else 0
    dx = round(source.shadow.x * size[0]) if source.shadow else 0
    dy = round(source.shadow.y * size[1]) if source.shadow else 0
    margin = stroke + math.ceil(3 * blur) + max(abs(dx), abs(dy))
    left = top = padding + margin
    available_width = size[0] - 2 * left
    available_height = size[1] - 2 * top
    if available_width < 1 or available_height < ascent + descent:
        raise CompositionError("No complete text line fits the box and effect margins.")
    lines: list[str] = []
    for paragraph in source.text.split("\n"):
        if source.wrap == "none":
            lines.append(paragraph)
            continue
        line = ""
        for word in paragraph.split(" "):
            if not word:
                continue
            candidate = word if not line else line + " " + word
            if line and width(candidate) > available_width:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
    if len(lines) > 128:
        raise CompositionError("Wrapped text exceeds the bounded 128-line profile.")
    step = max(ascent + descent, round(font_size * source.line_height))
    max_lines = 1 + (available_height - ascent - descent) // step
    overflow = any(width(line) > available_width for line in lines) or len(lines) > max_lines
    original_count = len(lines)
    if overflow and source.overflow == "error":
        raise CompositionError(
            "Styled text overflows; enlarge the box or choose an explicit policy."
        )
    if source.overflow == "ellipsis" and overflow:
        asset.require_glyphs("...")
        hidden_lines = len(lines) > max_lines
        lines = lines[:max_lines]
        for index, line in enumerate(lines):
            if width(line) <= available_width and not (hidden_lines and index == len(lines) - 1):
                continue
            chars = _clusters(line)
            while chars and width("".join(chars) + "...") > available_width:
                chars.pop()
            if width("...") > available_width:
                raise CompositionError("Ellipsis cannot fit the requested text box.")
            lines[index] = "".join(chars) + "..."
    total_height = ascent + descent + (len(lines) - 1) * step
    y = float(top)
    if source.vertical == "center":
        y += max(0, (available_height - total_height) / 2)
    elif source.vertical == "bottom":
        y += max(0, available_height - total_height)
    baseline = source.baseline * size[1] if source.vertical == "baseline" else y + ascent
    glyphs = Image.new("RGBA", size)
    pen = ImageDraw.Draw(glyphs)
    baselines = []
    for index, line in enumerate(lines):
        box = bounds(line)
        line_width = width(line)
        x = left - min(0, box[0])
        if source.align == "center":
            x += (available_width - line_width) / 2
        elif source.align == "right":
            x += available_width - line_width
        line_baseline = baseline + index * step
        baselines.append(round(line_baseline, 4))
        if line_baseline + box[1] < top or line_baseline + box[3] > size[1] - top:
            overflow = True
            if source.overflow != "clip":
                raise CompositionError("Text baseline or glyph ink crosses its content box.")
        if source.layout == "raqm":
            pen.text(
                (x, line_baseline),
                line,
                font=face,
                anchor="ls",
                fill=source.color,
                stroke_width=stroke,
                stroke_fill=source.stroke_color,
                direction=source.direction,
            )
        else:
            for char in line:
                pen.text(
                    (x, line_baseline),
                    char,
                    font=face,
                    anchor="ls",
                    fill=source.color,
                    stroke_width=stroke,
                    stroke_fill=source.stroke_color,
                )
                x += float(face.getlength(char)) + tracking
    result = _box(source.box, size)
    if source.shadow:
        result.alpha_composite(
            _shadow(glyphs.getchannel("A"), size, source.shadow.color, dx, dy, blur)
        )
    result.alpha_composite(glyphs)
    # Intentional clipping is always reported; padding remains a clipping boundary.
    if source.overflow == "clip":
        layer = Image.new("RGBA", size)
        area = (padding, padding, size[0] - padding, size[1] - padding)
        layer.paste(result.crop(area), area[:2])
        result = layer
    return RasterResult(
        result,
        {
            "kind": "styled-text",
            "font_sha256": asset.sha256,
            "font_size_pixels": font_size,
            "layout": source.layout,
            "direction": source.direction,
            "overflow_policy": source.overflow,
            "overflowed": overflow,
            "source_line_count": original_count,
            "rendered_lines": len(lines),
            "baselines_pixels": baselines,
        },
    )
