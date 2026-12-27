"""Explicit in-memory font validation. No search paths, fallback fonts or downloads."""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from importlib.metadata import version

from PIL import ImageFont, features

from .packages import CompositionError, digest
from .style_types import MAX_FONT_BYTES, FontSpec


@dataclass(frozen=True)
class FontAsset:
    data: bytes
    sha256: str
    codepoints: frozenset[int]

    def require_glyphs(self, text: str) -> None:
        missing = sorted({ord(c) for c in text if c != "\n"} - self.codepoints)
        if missing:
            codes = ", ".join(f"U+{cp:04X}" for cp in missing[:8])
            raise CompositionError("Supplied font has no mapped glyph for " + codes)

    def face(self, size: int, layout: str) -> ImageFont.FreeTypeFont:
        if not 1 <= size <= 1024:
            raise CompositionError("Font size exceeds the bounded raster profile.")
        if layout not in {"basic", "raqm"}:
            raise CompositionError("Unknown font layout engine.")
        if layout == "raqm" and not features.check_feature("raqm"):
            raise CompositionError("Requested RAQM shaping is unavailable; no fallback was used.")
        engine = ImageFont.Layout.RAQM if layout == "raqm" else ImageFont.Layout.BASIC
        try:
            return ImageFont.truetype(io.BytesIO(self.data), size=size, layout_engine=engine)
        except (OSError, ValueError) as error:
            raise CompositionError("Supplied font cannot be loaded by FreeType.") from error


def validate_font(data: bytes, spec: FontSpec) -> FontAsset:
    """Bound the SFNT directory before invoking fontTools or FreeType parsers."""
    spec = FontSpec.model_validate(spec.model_dump())
    if len(data) > MAX_FONT_BYTES or len(data) < 12 or digest(data) != spec.sha256:
        raise CompositionError("Font is oversized, truncated, or does not match its pinned hash.")
    expected = b"OTTO" if spec.path.lower().endswith(".otf") else b"\x00\x01\x00\x00"
    if data[:4] != expected:
        raise CompositionError("Font content does not match its TTF/OTF declaration.")
    count = struct.unpack_from(">H", data, 4)[0]
    end = 12 + count * 16
    if not 1 <= count <= 128 or end > len(data):
        raise CompositionError("Invalid font table directory.")
    tags = set()
    spans = []
    for index in range(count):
        tag, _, offset, length = struct.unpack_from(">4sIII", data, 12 + index * 16)
        if tag in tags or offset < end or offset + length > len(data):
            raise CompositionError("Invalid, duplicate or out-of-bounds font table.")
        tags.add(tag)
        if length:
            spans.append((offset, offset + length))
    spans.sort()
    if any(left[1] > right[0] for left, right in zip(spans, spans[1:], strict=False)):
        raise CompositionError("Overlapping font tables are not supported.")
    unsupported = {b"fvar", b"CFF2", b"COLR", b"SVG ", b"sbix", b"CBDT", b"EBDT"}
    if tags & unsupported or not {b"cmap", b"head", b"hhea", b"hmtx", b"maxp"} <= tags:
        raise CompositionError("Use a static outline font, not a variable/color/bitmap font.")
    if not ({b"glyf", b"loca"} <= tags or b"CFF " in tags):
        raise CompositionError("Font must contain static TrueType or CFF outlines.")
    try:
        from fontTools.ttLib import TTFont
    except ImportError as error:
        raise CompositionError(
            "Font validation requires the explicitly installed typography extra."
        ) from error
    try:
        with TTFont(io.BytesIO(data), lazy=False, recalcTimestamp=False) as font:
            glyphs = set(font.getGlyphOrder())
            mapping = font.getBestCmap()
            if not glyphs or len(glyphs) > 65535 or not mapping:
                raise CompositionError("Font has no usable Unicode character map.")
            if any(name not in glyphs for name in mapping.values()):
                raise CompositionError("Font character map references missing glyphs.")
            points = frozenset(cp for cp, name in mapping.items() if name != ".notdef")
        asset = FontAsset(bytes(data), spec.sha256, points)
        asset.face(16, "basic")
        return asset
    except CompositionError:
        raise
    except Exception as error:
        # Decoder failures must remain controlled input errors, never an accepted workspace.
        raise CompositionError("Invalid font tables or outline data.") from error


def typography_environment() -> dict:
    return {
        "fonttools": version("fonttools"),
        "freetype": features.version_module("freetype2"),
        "raqm": features.version_feature("raqm") if features.check_feature("raqm") else None,
        "raster_profile": "compiled-style/v1",
    }
