"""Generate owned long-form inputs. Executed by bundled Python during package acceptance."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import struct
import subprocess
import wave
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def authoring(video_hash: str, image_hash: str, audio_hash: str, *, seconds: int = 72) -> dict:
    if seconds not in {6, 72}:
        raise ValueError("Fixture profiles are a six-second test or 72-second acceptance.")
    # 72 * 12 * 1920 * 1080 = 1,791,590,400, below the accepted 2e9 budget.
    frames = seconds * 12 // 3
    templates = {}
    for index, (title, color) in enumerate(
        (
            ("OWNED LOCAL MEDIA", "#142B3B"),
            ("DECLARATIVE MOTION", "#203934"),
            ("PORTABLE REPLAY", "#322C41"),
        )
    ):
        layers: list[dict] = [
            {
                "id": "photo",
                "source": {"type": "asset", "asset": "raster", "fit": "cover"},
                "transform": {"x": 0.05, "y": 0.23, "width": 0.40, "height": 0.60},
                "keyframes": [{"frame": 0, "rotation": -3}, {"frame": frames - 1, "rotation": 3}],
            },
            {
                "id": "title",
                "source": {"type": "text", "text": title, "font_size": 0.055, "color": "#EFF6F2"},
                "transform": {"x": 0.06, "y": 0.06, "width": 0.87, "height": 0.12},
            },
            {
                "id": "bar",
                "source": {"type": "rectangle", "fill": "#47CFAC"},
                "transform": {"x": 0.06, "y": 0.88, "width": 0.08, "height": 0.02},
                "keyframes": [{"frame": 0, "x": 0.06}, {"frame": frames - 1, "x": 0.86}],
            },
            {
                "id": "orbit",
                "source": {"type": "ellipse", "fill": "#EAAD56"},
                "transform": {"x": 0.68, "y": 0.62, "width": 0.10, "height": 0.16},
                "keyframes": [
                    {"frame": 0, "y": 0.62},
                    {"frame": frames // 2, "y": 0.35},
                    {"frame": frames - 1, "y": 0.62},
                ],
                "easing": "ease_in_out",
            },
            {
                "id": "clip",
                "source": {"type": "asset", "asset": "clip", "end_mode": "loop"},
                "transform": {"x": 0.51, "y": 0.23, "width": 0.43, "height": 0.35},
            },
        ]
        templates["scene" + str(index)] = {
            "frames": frames,
            "background": color,
            "caption": title + " - owned synthetic package acceptance",
            "items": [
                {
                    "type": "layer",
                    "id": layer["id"],
                    "template": {k: v for k, v in layer.items() if k != "id"},
                }
                for layer in layers
            ],
        }
    return {
        "schema": "ai-video-authoring/v4",
        "title": "Owned Windows package long-form acceptance",
        "canvas": {"width": 1920, "height": 1080, "fps": 12},
        "assets": {"raster": {"type": "image", "path": "images/owned.png", "sha256": image_hash}},
        "scene_templates": templates,
        "scenes": [{"id": name, "template": name} for name in templates],
        "footage": {
            "clip": {
                "path": "footage/owned.mp4",
                "sha256": video_hash,
                "trim_start_frame": 0,
                "trim_end_frame": 24,
                "audio": {"mode": "mute"},
            }
        },
        "audio_timeline": {
            "schema": "ai-video-audio-timeline/v1",
            "tracks": [
                {
                    "id": "owned-audio",
                    "role": "music",
                    "path": "audio/owned.wav",
                    "sha256": audio_hash,
                    "gain": 0.6,
                    "fade_in_frames": 12,
                    "fade_out_frames": 12,
                }
            ],
            "normalization": "attenuate-peak",
            "target_peak": 0.9,
            "clipping": "error",
        },
    }


def prepare(destination: Path, ffmpeg: Path | None, *, seconds: int = 72) -> dict:
    from PIL import Image, ImageDraw

    if ffmpeg is None:
        from app.media_selection import configured_media

        selected = configured_media()
        if selected is None:
            raise ValueError("Fixture requires explicit FFmpeg or verified external selection.")
        ffmpeg = selected["ffmpeg"][0]
    # Validate the profile before creating any workspace.
    authoring("0" * 64, "0" * 64, "0" * 64, seconds=seconds)
    destination.mkdir(parents=True, exist_ok=False)
    committed = False
    try:
        for name in ("images", "audio", "footage"):
            (destination / name).mkdir()
        image = destination / "images/owned.png"
        with Image.new("RGB", (640, 360), "#173A4D") as raster:
            draw = ImageDraw.Draw(raster)
            for index in range(12):
                draw.rectangle(
                    (index * 54, 0, index * 54 + 45, 360),
                    fill=(25 + 15 * index, 65 + 7 * index, 105 + 9 * index),
                )
            draw.ellipse((170, 45, 470, 320), fill="#E9BE6F", outline="#FAF3E7", width=8)
            raster.save(image)
        audio = destination / "audio/owned.wav"
        # Integer square waves: repeatable PCM bytes, no random source or synth provider.
        with wave.open(str(audio), "wb") as stream:
            stream.setparams((1, 2, 48_000, 0, "NONE", "not compressed"))
            for second in range(seconds):
                period = (240, 192, 160)[(second // 8) % 3]
                block = b"".join(
                    struct.pack("<h", 1800 if (i % period) < period // 2 else -1800)
                    for i in range(48_000)
                )
                stream.writeframesraw(block)
        video = destination / "footage/owned.mp4"
        subprocess.run(
            [
                str(ffmpeg),
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=12:duration=2",
                "-an",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-map_metadata",
                "-1",
                str(video),
            ],
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=60,
        )
        document = authoring(sha(video), sha(image), sha(audio), seconds=seconds)
        (destination / "authoring.json").write_text(
            json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        committed = True
        return {
            "owned_synthetic_inputs": True,
            "width": 1920,
            "height": 1080,
            "fps": 12,
            "frames": seconds * 12,
            "duration_seconds": seconds,
            "scenes": 3,
            "footage_sha256": sha(video),
            "raster_sha256": sha(image),
            "audio_sha256": sha(audio),
        }
    finally:
        if not committed:
            shutil.rmtree(destination)  # Only the newly allocated task-owned fixture.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument(
        "--ffmpeg", type=Path, help="Legacy bundled input; otherwise require pinned selection."
    )
    args = parser.parse_args()
    print(json.dumps(prepare(args.destination, args.ffmpeg), indent=2))
