"""Render an example through ZIP export/import, then check the actual output.

Run each case separately on constrained runners. This script supplies no drawing
or scene instructions: all production choices live in examples/rules/*/project.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.bundles import (  # noqa: E402
    import_production,
    load_production,
    pack_production,
)
from app.composition.raster import RulesCompositor  # noqa: E402
from app.composition.render import render_project, verify_output  # noqa: E402


def inspect_frames(source: Path, video: Path) -> dict:
    """Independent decoder checks selected pre/post-cut and animation-boundary samples."""
    import cv2
    import numpy as np

    snapshot = load_production(source)
    compositor = RulesCompositor(snapshot)
    capture = cv2.VideoCapture(str(video))
    offset = 0
    differences = []
    try:
        if not capture.isOpened():
            raise AssertionError("Independent decoder cannot open the output.")
        for scene_index, scene in enumerate(snapshot.plan.scenes):
            samples = {0, 1, scene.frames // 2, scene.frames - 1}
            for layer in scene.layers:
                samples.add(layer.start)
                for key in layer.keyframes:
                    samples.add(layer.start + key.frame)
            for frame in sorted(number for number in samples if 0 <= number < scene.frames):
                capture.set(cv2.CAP_PROP_POS_FRAMES, offset + frame)
                ok, decoded = capture.read()
                if not ok:
                    raise AssertionError(f"Missing encoded frame {offset + frame}.")
                with compositor.frame(scene_index, frame) as image:
                    expected = np.asarray(image).astype(np.int16)
                actual = decoded[:, :, ::-1].astype(np.int16)
                error = float(np.abs(actual - expected).mean())
                if error > 4:
                    raise AssertionError(
                        f"Encoded frame {offset + frame} differs: MAE {error:.3f}."
                    )
                differences.append(error)
            offset += scene.frames
    finally:
        capture.release()
        compositor.close()
    return {"sampled_frames": len(differences), "maximum_mean_absolute_error": max(differences)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("example", choices=["character", "presentation", "diagram"])
    parser.add_argument("output", type=Path, help="New directory only")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    source = ROOT / "examples" / "rules" / args.example
    archive = args.output / "production.zip"
    packed = pack_production(source, archive)
    workspace = args.output / "workspace"
    imported = import_production(archive, workspace)
    start = time.perf_counter()
    receipt = render_project(workspace, args.output / "render")
    elapsed = time.perf_counter() - start
    if verify_output(args.output / "render") != receipt:
        raise AssertionError("Output verification changed the receipt.")
    expected_frames = sum(scene.frames for scene in imported.plan.scenes)
    if receipt["validation"]["video_frames"] != expected_frames:
        raise AssertionError("Frame count does not match the recipe.")
    pixels = inspect_frames(workspace, args.output / "render" / "result" / "video.mp4")
    record = {
        "example": args.example,
        "seconds": elapsed,
        "bundle": packed,
        "validation": receipt["validation"],
        "independent_pixel_checks": pixels,
        "video_sha256": receipt["files"]["video.mp4"]["sha256"],
    }
    (args.output / "acceptance.json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
