"""Invented, offline acceptance inputs; not generated art or real narration."""

from __future__ import annotations

import io
import math
import struct
import tempfile
import wave
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

from .packages import canonical, digest
from .project import Project, import_asset, import_audio, init_project, save_project


def fixture_package(*, animated: bool = True) -> bytes:
    media = {}
    hashes = []
    for color in ((230, 40, 60, 180), (35, 95, 235, 180)) if animated else ((40, 40, 40, 70),):
        image = Image.new("RGBA", (64, 64))
        draw = ImageDraw.Draw(image)
        if animated:
            draw.rectangle((8, 8, 55, 55), fill=color)
            draw.ellipse((23, 20, 29, 26), fill=(255, 255, 255, 255))
            draw.ellipse((37, 20, 43, 26), fill=(255, 255, 255, 255))
        else:
            draw.line((0, 55, 63, 55), fill=color, width=2)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        content = buffer.getvalue()
        hashes.append(digest(content))
        media[f"media/{hashes[-1]}.png"] = content
    clips = (
        [
            {
                "id": "blink",
                "name": "Synthetic two-pose clip",
                "fps": 4,
                "frames": [{"hash": key, "ticks": 4} for key in hashes],
                "entry_state": "pose-a",
                "exit_state": "pose-b",
                "loop_requested": False,
            }
        ]
        if animated
        else []
    )
    manifest = {
        "schema": "asset-package/v1",
        "contract_status": "proposed; consumer conformance required",
        "asset": {
            "id": "synthetic-character" if animated else "synthetic-background",
            "name": "Synthetic character" if animated else "Synthetic background",
            "version": "1.0.0",
            "class": "character.2d" if animated else "background.2d",
            "representation": "flipbook.rgba" if animated else "static.rgba",
            "source_revision": 1,
        },
        "capabilities": ["transform.2d", "clip.play"] if animated else ["transform.2d"],
        "coordinates": {
            "origin": "top-left",
            "x_direction": "right",
            "y_direction": "down",
            "units": "normalized",
        },
        "anchor_hash": hashes[0],
        "anchors": [{"name": "center", "x": 0.5, "y": 0.5}],
        "clips": clips,
        "semantics": {
            "depiction": "fictional",
            "technical_review": "not_verified",
            "source_notes": "Invented acceptance input; no factual claim.",
        },
        "rights": {"status": "user_reviewed", "publication_acknowledged": True},
        "integrity": "files.json",
        "provenance": "provenance.json",
    }
    files = {
        **media,
        "manifest.json": canonical(manifest),
        "provenance.json": canonical(
            {"records": [{"origin": "synthetic-test"}], "private_details_included": False}
        ),
    }
    files["files.json"] = canonical(
        {name: {"sha256": digest(data), "size": len(data)} for name, data in sorted(files.items())}
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    return output.getvalue()


def fixture_wav(seconds: int = 24) -> bytes:
    """Quiet tone markers, one per second; deliberately not represented as speech."""
    buffer = io.BytesIO()
    rate = 8000
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        frames = bytearray()
        for sample in range(seconds * rate):
            amplitude = 3000 if sample % rate < rate // 10 else 0
            frames += struct.pack(
                "<h", round(amplitude * math.sin(2 * math.pi * 440 * sample / rate))
            )
        audio.writeframes(frames)
    return buffer.getvalue()


def create_demo(root: Path, *, seconds_per_scene: int = 8) -> Project:
    if type(seconds_per_scene) is not int or not 1 <= seconds_per_scene <= 8:
        raise ValueError("Demo scene length must be from one to eight seconds.")
    init_project(root, "Synthetic three-scene acceptance production")
    with tempfile.TemporaryDirectory(prefix=".demo-inputs-", dir=root) as temporary:
        source = Path(temporary)
        for alias, animated in (("character", True), ("background", False)):
            package = source / f"{alias}.sketchasset"
            package.write_bytes(fixture_package(animated=animated))
            import_asset(root, package, alias, acknowledge_rights=True)
        narration = source / "synthetic-tone-markers.wav"
        narration.write_bytes(fixture_wav(seconds_per_scene * 3))
        import_audio(root, narration)
    from .project import load_project

    plan = load_project(root)
    value = plan.model_dump(by_alias=True)
    value.update(width=320, height=180, fps=12)
    value["scenes"] = [
        {
            "frames": seconds_per_scene * 12,
            "color": color,
            "layers": [
                {"asset": "background"},
                {
                    "asset": "character",
                    "clip": "blink",
                    "end_mode": "loop",
                    "x": x,
                    "y": 0.15,
                    "width": 0.25,
                    "height": 0.6,
                },
            ],
            "caption": caption,
        }
        for color, x, caption in (
            ("#FFFFFF", 0.05, "Synthetic assets. No model generation."),
            ("#204060", 0.35, "Approved bytes, explicit placement and timing."),
            ("#D7EFE8", 0.65, "Tone markers are test audio, not spoken narration."),
        )
    ]
    plan = Project.model_validate(value)
    save_project(root, plan, digest((root / "project.json").read_bytes()))
    return plan
