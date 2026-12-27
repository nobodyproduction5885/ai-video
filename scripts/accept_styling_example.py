"""Local style compile -> font-free v2 -> render/decode acceptance; no hosted execution."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.prepare_styling_example import prepare_example  # noqa: E402
from scripts.style_fixture import synthetic_font  # noqa: E402

from app.composition.bundles import load_production, pack_production  # noqa: E402
from app.composition.compiler import compile_authoring  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.render import render_project, verify_output  # noqa: E402
from app.composition.style_review import contact_sheet  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("example", choices=["title", "lower-third", "crop-card"])
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    source = args.output / "source"
    prepare_example(args.example, source, synthetic_font(), ".ttf", acknowledge_rights=True)
    compiled = args.output / "compiled"
    compilation = compile_authoring(source, compiled)
    (args.output / "compile-receipt.json").write_bytes(canonical(compilation))
    snapshot = load_production(compiled)
    if any(name.lower().endswith((".ttf", ".otf")) for name in snapshot.media):
        raise AssertionError("Resolved production contains a font file.")
    shutil.rmtree(source)  # No font or high-level source remains for playback.
    pack_production(compiled, args.output / "production.zip")
    receipt = render_project(args.output / "production.zip", args.output / "render")
    if verify_output(args.output / "render", decode=True) != receipt:
        raise AssertionError("Deep verification changed the receipt.")
    review = contact_sheet(compiled, args.output / "review")
    result = {
        "example": args.example,
        "font_source_removed_before_render": True,
        "compilation": compilation,
        "render_validation": receipt["validation"],
        "video_sha256": receipt["files"]["video.mp4"]["sha256"],
        "review": review,
        "font_kind": "synthetic diagnostic outlines, not artistic proof",
    }
    (args.output / "acceptance.json").write_bytes(canonical(result))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
