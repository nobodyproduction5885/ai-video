"""Compile-time styling contracts; no changes to the resolved v2 render contract."""

from __future__ import annotations

import unicodedata
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from .packages import Hash, Identifier, StrictModel
from .rules import Color, FileRef


MAX_FONT_BYTES = 8 * 1024 * 1024
MAX_FONTS = 8
MAX_STYLED_LAYERS = 64
MAX_STYLE_PIXELS = 32_000_000


class FontSpec(FileRef):
    sha256: Hash
    rights_acknowledged: bool

    @model_validator(mode="after")
    def explicit_font(self):
        if not self.path.lower().endswith((".ttf", ".otf")):
            raise ValueError("Fonts must be explicit TTF or OTF files.")
        if not self.rights_acknowledged:
            raise ValueError("Acknowledge font usage rights explicitly.")
        return self


class Gradient(StrictModel):
    start: Color
    end: Color
    axis: Literal["horizontal", "vertical"] = "vertical"


Paint = Color | Gradient


class Shadow(StrictModel):
    color: Color = "#00000060"
    x: float = Field(default=0.01, ge=-0.1, le=0.1)
    y: float = Field(default=0.02, ge=-0.1, le=0.1)
    blur: float = Field(default=0.015, ge=0, le=0.05)


class BoxStyle(StrictModel):
    fill: Paint = "#00000000"
    radius: float = Field(default=0.0, ge=0, le=0.5)
    border_color: Color = "#00000000"
    border_width: float = Field(default=0.0, ge=0, le=0.1)


class StyledText(StrictModel):
    type: Literal["styled-text"]
    text: str = Field(min_length=1, max_length=1000)
    font: Identifier
    font_size: float = Field(default=0.06, ge=0.01, le=0.25)
    color: Color = "#FFFFFF"
    align: Literal["left", "center", "right"] = "left"
    vertical: Literal["top", "center", "bottom", "baseline"] = "center"
    baseline: float = Field(default=0.8, ge=0, le=1)
    line_height: float = Field(default=1.2, ge=1, le=3)
    letter_spacing: float = Field(default=0.0, ge=0, le=1)
    padding: float = Field(default=0.04, ge=0, le=0.3)
    wrap: Literal["word", "none"] = "word"
    overflow: Literal["error", "clip", "ellipsis"] = "error"
    layout: Literal["basic", "raqm"] = "basic"
    direction: Literal["ltr", "rtl"] = "ltr"
    stroke_color: Color = "#00000000"
    stroke_width: float = Field(default=0.0, ge=0, le=0.2)
    shadow: Shadow | None = None
    box: BoxStyle = Field(default_factory=BoxStyle)

    @field_validator("text")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if not value.strip() or len(value.split("\n")) > 32:
            raise ValueError("Text requires content and at most 32 explicit lines.")
        if any(unicodedata.category(c).startswith("C") for c in value if c != "\n"):
            raise ValueError("Control, surrogate and formatting characters are not supported.")
        return value

    @model_validator(mode="after")
    def shaping(self):
        if self.layout == "raqm" and self.letter_spacing:
            raise ValueError("RAQM shaping requires zero letter_spacing; do not split clusters.")
        if self.layout == "basic":
            if self.direction != "ltr":
                raise ValueError("RTL text requires explicit RAQM layout.")
            if any(
                unicodedata.category(c).startswith("M")
                or unicodedata.bidirectional(c) in {"R", "AL", "AN"}
                or 0x0900 <= ord(c) <= 0x0FFF
                for c in self.text
            ):
                raise ValueError("This text requires explicit RAQM shaping.")
        return self


class Panel(StrictModel):
    type: Literal["panel"]
    shape: Literal["rectangle", "ellipse"] = "rectangle"
    fill: Paint = "#FFFFFF"
    radius: float = Field(default=0.0, ge=0, le=0.5)
    border_color: Color = "#00000000"
    border_width: float = Field(default=0.0, ge=0, le=0.1)
    shadow: Shadow | None = None


class Crop(StrictModel):
    left: float = Field(default=0.0, ge=0, lt=1)
    top: float = Field(default=0.0, ge=0, lt=1)
    right: float = Field(default=1.0, gt=0, le=1)
    bottom: float = Field(default=1.0, gt=0, le=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.left >= self.right or self.top >= self.bottom:
            raise ValueError("Crop must have positive normalized width and height.")
        return self


class StyledImage(StrictModel):
    type: Literal["styled-image"]
    asset: Identifier
    crop: Crop = Field(default_factory=Crop)
    fit: Literal["contain", "cover", "stretch"] = "contain"
    anchor_x: float = Field(default=0.5, ge=0, le=1)
    anchor_y: float = Field(default=0.5, ge=0, le=1)
    radius: float = Field(default=0.0, ge=0, le=0.5)


StyleSource = Annotated[StyledText | Panel | StyledImage, Field(discriminator="type")]
STYLE_ADAPTER: TypeAdapter[StyleSource] = TypeAdapter(StyleSource)


class LayoutBox(StrictModel):
    """A grid cell and anchor resolve to one ordinary normalized v2 rectangle."""

    x: float = Field(default=0.0, ge=-2, le=2)
    y: float = Field(default=0.0, ge=-2, le=2)
    width: float = Field(default=1.0, gt=0, le=2)
    height: float = Field(default=1.0, gt=0, le=2)
    anchor_x: float = Field(default=0.0, ge=0, le=1)
    anchor_y: float = Field(default=0.0, ge=0, le=1)
    columns: int = Field(default=1, ge=1, le=24)
    rows: int = Field(default=1, ge=1, le=24)
    column: int = Field(default=0, ge=0, le=23)
    row: int = Field(default=0, ge=0, le=23)
    gap_x: float = Field(default=0.0, ge=0, le=1)
    gap_y: float = Field(default=0.0, ge=0, le=1)

    @model_validator(mode="after")
    def cell(self):
        if self.column >= self.columns or self.row >= self.rows:
            raise ValueError("Grid cell falls outside its declared grid.")
        if self.gap_x * (self.columns - 1) >= self.width:
            raise ValueError("Grid horizontal gaps consume its width.")
        if self.gap_y * (self.rows - 1) >= self.height:
            raise ValueError("Grid vertical gaps consume its height.")
        return self

    def transform(self) -> dict[str, float]:
        width = (self.width - self.gap_x * (self.columns - 1)) / self.columns
        height = (self.height - self.gap_y * (self.rows - 1)) / self.rows
        return {
            "x": self.x - self.anchor_x * self.width + self.column * (width + self.gap_x),
            "y": self.y - self.anchor_y * self.height + self.row * (height + self.gap_y),
            "width": width,
            "height": height,
        }


def styling_capabilities() -> dict:
    return {
        "authoring_schema": "ai-video-authoring/v2",
        "compiles_to": "ai-video-project/v2",
        "stage": "compile-only raster assets; no renderer changes",
        "sources": ["panel", "styled-image", "styled-text"],
        "font_formats": ["static-ttf", "static-otf"],
        "font_hash": "required SHA-256",
        "font_rights_acknowledgment": "required",
        "font_discovery": False,
        "font_downloads": False,
        "font_files_in_production": False,
        "optional_dependency_group": "typography",
        "text_layout": ["basic-ltr", "explicit-raqm-if-installed"],
        "overflow": ["error", "clip", "ellipsis"],
        "gradient_axes": ["horizontal", "vertical"],
        "layout": "bounded grids and normalized box anchors resolve to v2 transforms",
        "limits": {
            "fonts": MAX_FONTS,
            "font_bytes": MAX_FONT_BYTES,
            "styled_layers": MAX_STYLED_LAYERS,
            "raster_pixels": MAX_STYLE_PIXELS,
        },
    }
