"""Bounded contact sheets for resolved projects; no external fonts or UI server."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TypedDict

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .bundles import load_production
from .packages import canonical, digest
from .project import atomic_write
from .raster import RulesCompositor


MAX_SHEET_SAMPLES = 48


class FrameSample(TypedDict):
    scene: str
    scene_index: int
    frame: int
    global_frame: int


def contact_sheet(source: Path, destination: Path) -> dict:
    snapshot = load_production(source)
    plan = snapshot.plan
    candidates: list[FrameSample] = []
    offset = 0
    for index, scene in enumerate(plan.scenes):
        frames = {0, scene.frames // 2, scene.frames - 1}
        for layer in scene.layers:
            frames.add(layer.start)
            frames.update(layer.start + key.frame for key in layer.keyframes)
        for number in sorted(frames):
            candidates.append(
                {
                    "scene": scene.id,
                    "scene_index": index,
                    "frame": number,
                    "global_frame": offset + number,
                }
            )
        offset += scene.frames
    samples = candidates
    if len(samples) > MAX_SHEET_SAMPLES:
        indexes = [
            round(i * (len(samples) - 1) / (MAX_SHEET_SAMPLES - 1))
            for i in range(MAX_SHEET_SAMPLES)
        ]
        samples = [samples[i] for i in indexes]
    columns = min(3, len(samples))
    cell_width, cell_height = 320, 208
    rows = (len(samples) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "#18212B")
    pen = ImageDraw.Draw(sheet)
    # This built-in review label font is tooling only, not a substituted production font.
    label_font = ImageFont.load_default(size=12)
    compositor = RulesCompositor(snapshot)
    try:
        for index, sample in enumerate(samples):
            x, y = index % columns * cell_width, index // columns * cell_height
            with compositor.frame(sample["scene_index"], sample["frame"]) as image:
                with ImageOps.contain(image, (312, 176)) as thumbnail:
                    sheet.paste(
                        thumbnail,
                        (
                            x + (cell_width - thumbnail.width) // 2,
                            y + (180 - thumbnail.height) // 2,
                        ),
                    )
            label = f"{sample['scene'][:28]} | f{sample['frame']}"
            pen.text((x + 8, y + 184), label, font=label_font, fill="#E6EFF4")
    finally:
        compositor.close()
    destination.mkdir(parents=True, exist_ok=False)
    committed = False
    try:
        target = destination / "contact-sheet.png"
        sheet.save(target, format="PNG")
        record = {
            "schema": "ai-video-review-sheet/v1",
            "plan_sha256": digest(plan.encoded()),
            "samples": samples,
            "candidate_frames": len(candidates),
            "omitted_frames": len(candidates) - len(samples),
            "image_sha256": digest(target.read_bytes()),
            "limitation": "Selected frames only; not an artistic assessment or full playback test.",
        }
        atomic_write(destination / "review.json", canonical(record))
        committed = True
        return record
    finally:
        sheet.close()
        if not committed:
            shutil.rmtree(destination, ignore_errors=True)
