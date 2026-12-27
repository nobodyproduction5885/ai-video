"""Optional styling tools; compilation and rendering keep using the normal engine CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from .font_assets import validate_font
from .packages import CompositionError, digest
from .style_compile import read_local_font, styling_schema
from .style_review import contact_sheet
from .style_types import STYLE_ADAPTER, FontSpec, LayoutBox


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    schema = commands.add_parser("schema")
    schema.add_argument("--kind", choices=("authoring", "sources", "layout"), default="authoring")
    font = commands.add_parser("inspect-font", help="Validate an explicitly supplied local font.")
    font.add_argument("font", type=Path)
    font.add_argument(
        "--root", type=Path, required=True, help="Authoring directory containing the font."
    )
    font.add_argument("--acknowledge-rights", action="store_true")
    sheet = commands.add_parser(
        "sheet", help="Create a bounded review sheet from a resolved v2 project."
    )
    sheet.add_argument("source", type=Path)
    sheet.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "schema":
            value = (
                styling_schema()
                if args.kind == "authoring"
                else (
                    STYLE_ADAPTER.json_schema()
                    if args.kind == "sources"
                    else LayoutBox.model_json_schema()
                )
            )
        elif args.command == "sheet":
            value = contact_sheet(args.source, args.destination)
        else:
            if not args.acknowledge_rights:
                raise CompositionError(
                    "Explicit --acknowledge-rights is required; no license is inferred."
                )
            root = args.root.absolute()
            name = args.font.absolute().relative_to(root).as_posix()
            data = read_local_font(root, name)
            spec = FontSpec(path=name, sha256=digest(data), rights_acknowledged=True)
            asset = validate_font(data, spec)
            value = {
                "font": spec.model_dump(),
                "mapped_codepoints": len(asset.codepoints),
                "font_bytes_copied": False,
                "legal_clearance": "not_assessed",
            }
        print(json.dumps(value, indent=2))
        return 0
    except (CompositionError, ValidationError, OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
