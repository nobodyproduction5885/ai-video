"""Compile, remove source tracks, render and deeply verify the multi-track audio example."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import wave
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.prepare_audio_example import prepare_example  # noqa: E402

from app.composition.bundles import pack_production  # noqa: E402
from app.composition.compiler import check_compile, compile_authoring  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.render import render_project, verify_output  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    source = args.output / "source"
    prepare_example(source)
    checked = check_compile(source)
    compiled = args.output / "compiled"
    compilation = compile_authoring(source, compiled)
    if compilation != checked or check_compile(source) != checked:
        raise AssertionError("Repeated check-compile/compile receipts differ.")
    mix = compilation["audio_mix"]
    mix_path = compiled / mix["compiled_path"]
    wavs = [path for path in compiled.rglob("*") if path.suffix.lower() == ".wav"]
    if wavs != [mix_path]:
        raise AssertionError("Compiled production must contain exactly its generated mix WAV.")
    with wave.open(str(mix_path), "rb") as stream:
        if (
            stream.getsampwidth() != 2
            or stream.getframerate() != mix["sample_rate"]
            or stream.getnchannels() != mix["channels"]
            or stream.getnframes() != mix["output_sample_frames"]
        ):
            raise AssertionError("Compiled mixed WAV differs from its receipt.")
    shutil.rmtree(source)
    if source.exists():
        raise AssertionError("Owned source tracks survived source removal.")
    archive = args.output / "production.zip"
    pack_production(compiled, archive)
    with zipfile.ZipFile(archive) as packed:
        wav_names = [name for name in packed.namelist() if name.lower().endswith(".wav")]
        if wav_names != [mix["compiled_path"]]:
            raise AssertionError("Production ZIP must contain exactly its generated mix WAV.")
    first = render_project(archive, args.output / "render")
    second = render_project(compiled, args.output / "replay")
    if verify_output(args.output / "render", decode=True) != first:
        raise AssertionError("Deep output verification changed the receipt.")
    if verify_output(args.output / "replay", decode=True) != second:
        raise AssertionError("Deep replay verification changed the receipt.")
    if first["audio_hash"] != mix["output_wav_sha256"]:
        raise AssertionError("Rendered audio hash differs from the compiled mix receipt.")
    for key in ("plan_sha256", "audio_hash", "composited_rgb_sha256", "files"):
        if first[key] != second[key]:
            raise AssertionError("Archive and directory audio replays differ.")
    record = {
        "schema": "ai-video-audio-acceptance/v1",
        "compilation": compilation,
        "source_removed_before_render": True,
        "source_tracks_in_compiled_project": False,
        "source_tracks_in_archive": False,
        "deterministic_compile_receipts": True,
        "validation": first["validation"],
        "audio_hash": first["audio_hash"],
        "video_sha256": first["files"]["video.mp4"]["sha256"],
        "composited_rgb_sha256": first["composited_rgb_sha256"],
        "plan_sha256": first["plan_sha256"],
    }
    (args.output / "acceptance.json").write_bytes(canonical(record) + b"\n")
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
