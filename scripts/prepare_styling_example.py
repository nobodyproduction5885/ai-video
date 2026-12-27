"""Bind one explicitly supplied local font to a styling recipe in a new directory."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.compiler import check_compile  # noqa: E402
from app.composition.font_assets import validate_font  # noqa: E402
from app.composition.packages import CompositionError, canonical, digest, read_json  # noqa: E402
from app.composition.style_compile import read_local_font  # noqa: E402
from app.composition.style_types import FontSpec  # noqa: E402


def prepare_example(
    example: str, output: Path, font_data: bytes, suffix: str, *, acknowledge_rights: bool
) -> dict:
    if example not in {"title", "lower-third", "crop-card"}:
        raise CompositionError("Unknown styling recipe.")
    if acknowledge_rights is not True or suffix.lower() not in {".ttf", ".otf"}:
        raise CompositionError("An explicit font format and rights acknowledgment are required.")
    spec = FontSpec(
        path="fonts/supplied" + suffix.lower(), sha256=digest(font_data), rights_acknowledged=True
    )
    validate_font(font_data, spec)
    source = ROOT / "examples/styling" / example
    value = read_json((source / "authoring.json").read_bytes())
    if not isinstance(value, dict):
        raise CompositionError("Styling recipe is not an object.")
    value["fonts"] = {"body": spec.model_dump()}
    output.mkdir(parents=True, exist_ok=False)
    committed = False
    try:
        target = output / spec.path
        target.parent.mkdir(parents=True)
        target.write_bytes(font_data)
        if example == "crop-card":
            (output / "assets").mkdir()
            shutil.copyfile(source / "assets/picture.png", output / "assets/picture.png")
        (output / "authoring.json").write_bytes(canonical(value))
        receipt = check_compile(output)
        committed = True
        return receipt
    finally:
        if not committed:
            shutil.rmtree(output, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("example", choices=["title", "lower-third", "crop-card"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--font", type=Path, required=True)
    parser.add_argument("--acknowledge-rights", action="store_true")
    args = parser.parse_args()
    data = read_local_font(args.font.parent, args.font.name)
    result = prepare_example(
        args.example,
        args.output,
        data,
        args.font.suffix,
        acknowledge_rights=args.acknowledge_rights,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
