"""Make a tiny invented font in memory for local tests; no font files are distributed."""

from __future__ import annotations

import io


def synthetic_font() -> bytes:
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    points = list(range(32, 127)) + [0xE9, 0x3A9, 0x416]
    names = [".notdef"] + [f"u{point:04X}" for point in points]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({point: f"u{point:04X}" for point in points})
    glyphs = {}
    for i, name in enumerate(names):
        pen = TTGlyphPen(None)
        if name != "u0020":
            # Deliberately a diagnostic glyph, not a production typeface.
            pen.moveTo((80, 0))
            pen.lineTo((500, 0))
            pen.lineTo((500, 700 if i % 2 else 600))
            pen.lineTo((80, 700 if i % 2 else 600))
            pen.closePath()
        glyphs[name] = pen.glyph()
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics({name: (600, 80) for name in names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable(
        {
            "familyName": "Synthetic Test Only",
            "styleName": "Regular",
            "uniqueFontIdentifier": "ai-video-test",
            "fullName": "Synthetic Test Only",
            "psName": "SyntheticTestOnly",
        }
    )
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    builder.setupMaxp()
    builder.font["head"].created = 3406620153
    builder.font["head"].modified = 3406620153
    buffer = io.BytesIO()
    builder.save(buffer)
    return buffer.getvalue()
