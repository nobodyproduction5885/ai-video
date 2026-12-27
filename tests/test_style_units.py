"""Typography raster, geometry and font-boundary tests independent of render examples."""

from __future__ import annotations

import struct

import pytest
from PIL import Image
from pydantic import ValidationError
from scripts.style_fixture import synthetic_font

from app.composition.font_assets import validate_font
from app.composition.packages import CompositionError, digest
from app.composition.style_raster import (
    paint_image,
    render_cropped_image,
    render_panel,
    render_text,
)
from app.composition.style_types import (
    FontSpec,
    Gradient,
    LayoutBox,
    Panel,
    StyledImage,
    StyledText,
)


@pytest.fixture
def font_data():
    return synthetic_font()


@pytest.fixture
def font(font_data):
    return validate_font(
        font_data,
        FontSpec(path="fonts/test.ttf", sha256=digest(font_data), rights_acknowledged=True),
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"sha256": "wrong"},
        {"rights_acknowledged": False},
        {"rights_acknowledged": 1},
        {"path": "Arial"},
        {"path": "../font.ttf"},
        {"path": "C:/fonts/test.ttf"},
        {"path": "https://example/font.ttf"},
        {"path": "fonts/test.woff2"},
    ],
)
def test_font_declaration_fails_closed(font_data, patch):
    value = {"path": "test.ttf", "sha256": digest(font_data), "rights_acknowledged": True}
    with pytest.raises(ValidationError):
        FontSpec.model_validate({**value, **patch})


def test_font_byte_identity_and_missing_glyph(font, font_data):
    assert font.sha256 == digest(font_data)
    assert font_data == synthetic_font()
    font.require_glyphs("Test é Ω Ж")
    with pytest.raises(CompositionError, match="U\\+4E2D"):
        font.require_glyphs("中")


@pytest.mark.parametrize("corrupt", ["hash", "magic", "short", "directory", "offset", "overlap"])
def test_invalid_font_bytes_are_controlled(font_data, corrupt):
    data = bytearray(font_data)
    if corrupt == "magic":
        data[:4] = b"wOF2"
    if corrupt == "short":
        data = bytearray(b"short")
    if corrupt == "directory":
        struct.pack_into(">H", data, 4, 129)
    if corrupt == "offset":
        struct.pack_into(">I", data, 20, len(data) + 1)
    if corrupt == "overlap":
        data[36:44] = data[20:28]
    pinned = digest(font_data) if corrupt == "hash" else digest(bytes(data))
    if corrupt == "hash":
        data[-1] ^= 1
    with pytest.raises(CompositionError):
        validate_font(
            bytes(data), FontSpec(path="test.ttf", sha256=pinned, rights_acknowledged=True)
        )


def test_no_raqm_fallback(font, monkeypatch):
    import app.composition.font_assets as module

    monkeypatch.setattr(module.features, "check_feature", lambda _: False)
    with pytest.raises(CompositionError, match="no fallback"):
        font.face(20, "raqm")


@pytest.mark.parametrize(
    "patch",
    [
        {"text": "a\tbad"},
        {"text": "a\x00bad"},
        {"text": "a\ud800"},
        {"text": "a\u0301"},
        {"text": "مرحبا"},
        {"text": "\n" * 33 + "A"},
        {"text": "abc", "direction": "rtl"},
        {"layout": "raqm", "letter_spacing": 0.1},
        {"overflow": "guess"},
        {"font_size": float("nan")},
        {"line_height": 0.1},
        {"padding": 1},
        {"letter_spacing": True},
    ],
)
def test_unsupported_text_and_shaping_are_explicit(patch):
    with pytest.raises(ValidationError):
        StyledText.model_validate({"type": "styled-text", "text": "Test", "font": "body", **patch})


def text_result(font, **values):
    return render_text(
        StyledText.model_validate(
            {
                "type": "styled-text",
                "text": "Test é Ω Ж",
                "font": "body",
                "padding": 0,
                "font_size": 0.1,
                "vertical": "top",
                **values,
            }
        ),
        font,
        (240, 100),
        200,
    )


def test_unicode_local_font_renders_pixels(font):
    result = text_result(font)
    assert result.image.getbbox() is not None
    assert result.diagnostics["font_sha256"] == font.sha256
    assert not result.diagnostics["overflowed"]
    assert result.diagnostics["rendered_lines"] == 1


def test_letter_spacing_line_height_and_alignment(font):
    normal = text_result(font, text="Test")
    tracked = text_result(font, text="Test", letter_spacing=0.5)
    assert tracked.image.getbbox()[2] > normal.image.getbbox()[2]
    right = text_result(font, text="Test", align="right")
    assert right.image.getbbox()[0] > normal.image.getbbox()[0]
    two = text_result(font, text="Test\nTest", line_height=2)
    assert two.diagnostics["baselines_pixels"][1] - two.diagnostics["baselines_pixels"][0] == 40


def test_baseline_and_overflow_policies(font):
    baseline = text_result(font, text="Test", vertical="baseline", baseline=0.5)
    assert baseline.diagnostics["baselines_pixels"] == [50]
    with pytest.raises(CompositionError):
        text_result(font, text="Test", vertical="baseline", baseline=0)
    with pytest.raises(CompositionError, match="overflows"):
        text_result(font, text="A" * 100, wrap="none")
    clipped = text_result(font, text="A" * 100, wrap="none", overflow="clip")
    shortened = text_result(font, text="A" * 100, wrap="none", overflow="ellipsis")
    assert clipped.diagnostics["overflowed"] and shortened.diagnostics["overflowed"]
    assert shortened.image.getbbox()[2] <= 240


def test_vertical_ellipsis_and_word_wrapping(font):
    result = text_result(font, text="Test " * 80, overflow="ellipsis")
    assert result.diagnostics["source_line_count"] > result.diagnostics["rendered_lines"]
    assert result.diagnostics["overflowed"]


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_premultiplied_gradient_endpoints(axis):
    size = (3, 1) if axis == "horizontal" else (1, 3)
    image = paint_image(Gradient(start="#FF000000", end="#0000FFFF", axis=axis), size)
    colors = [image.getpixel((i, 0) if axis == "horizontal" else (0, i)) for i in range(3)]
    assert colors == [(0, 0, 0, 0), (0, 0, 255, 128), (0, 0, 255, 255)]


def test_panel_rounding_border_and_shadow():
    result = render_panel(
        Panel(
            type="panel",
            fill="#FF0000",
            radius=0.2,
            border_color="#00FF00",
            border_width=0.05,
            shadow={"blur": 0.02, "x": 0.01, "y": 0.01},
        ),
        (200, 100),
    )
    assert result.image.getpixel((100, 50))[:3] == (255, 0, 0)
    assert result.image.getpixel((0, 0))[3] == 0
    assert result.diagnostics["shadow_inset_pixels"] > 0


def test_crop_focus_and_contain_alignment():
    image = Image.new("RGBA", (100, 50), "red")
    image.paste("blue", (50, 0, 100, 50))
    left = render_cropped_image(
        StyledImage(type="styled-image", asset="photo", fit="cover", anchor_x=0), image, (40, 40)
    )
    right = render_cropped_image(
        StyledImage(type="styled-image", asset="photo", fit="cover", anchor_x=1), image, (40, 40)
    )
    assert left.image.getpixel((10, 20)) == (255, 0, 0, 255)
    assert right.image.getpixel((30, 20)) == (0, 0, 255, 255)
    cropped = render_cropped_image(
        StyledImage(type="styled-image", asset="photo", crop={"left": 0.5}, fit="stretch"),
        image,
        (40, 40),
    )
    assert cropped.image.getpixel((20, 20)) == (0, 0, 255, 255)
    contained = render_cropped_image(
        StyledImage(type="styled-image", asset="photo", anchor_y=1), image, (100, 100)
    )
    assert contained.image.getpixel((0, 0))[3] == 0
    assert contained.image.getpixel((10, 80)) == (255, 0, 0, 255)


@pytest.mark.parametrize(
    "patch",
    [
        {"rows": 0},
        {"columns": True},
        {"rows": 2, "row": 2},
        {"columns": 2, "gap_x": 1},
        {"width": 0},
        {"anchor_x": 2},
        {"x": float("inf")},
    ],
)
def test_invalid_layout_boxes(patch):
    with pytest.raises(ValidationError):
        LayoutBox.model_validate(patch)


def test_grid_and_anchor_compile_to_plain_transforms():
    box = LayoutBox(
        x=0.5,
        y=0.5,
        width=0.8,
        height=0.4,
        anchor_x=0.5,
        anchor_y=0.5,
        columns=3,
        column=1,
        gap_x=0.1,
    )
    actual = box.transform()
    assert actual == pytest.approx({"x": 0.4, "y": 0.3, "width": 0.2, "height": 0.4})


@pytest.mark.parametrize("size", [(0, 1), (1, -1), (5000, 2), (4096, 4096), (True, 3)])
def test_raster_limits_precede_allocations(size):
    with pytest.raises(CompositionError):
        paint_image("#FFFFFF", size)
