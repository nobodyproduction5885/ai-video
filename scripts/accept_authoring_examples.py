"""Compile, render and verify shipped higher-level authoring examples locally."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.compiler import compile_authoring  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.render import render_project, verify_output  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("example", choices=["brand-cards", "metric-grid", "photo-story"])
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    source = ROOT / "examples" / "authoring" / args.example
    workspace = args.output / "compiled"
    compile_receipt = compile_authoring(source, workspace)
    render_receipt = render_project(workspace, args.output / "render")
    if verify_output(args.output / "render", decode=True) != render_receipt:
        raise AssertionError("Deep verification changed the render receipt.")
    record = {
        "example": args.example,
        "compile": compile_receipt,
        "validation": render_receipt["validation"],
        "video_sha256": render_receipt["files"]["video.mp4"]["sha256"],
        "composited_rgb_sha256": render_receipt["composited_rgb_sha256"],
    }
    (args.output / "acceptance.json").write_bytes(canonical(record) + b"\n")
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
