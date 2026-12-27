"""Compile supplied footage, delete source MP4, then replay only resolved v2 media."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.prepare_footage_example import prepare_example  # noqa: E402

from app.composition.bundles import load_production, pack_production  # noqa: E402
from app.composition.compiler import check_compile, compile_authoring  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.render import render_project, verify_output  # noqa: E402
from app.composition.rules import SequenceAsset  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)

    source = args.output / "source"
    fixture = prepare_example(source)
    checked = check_compile(source)
    compiled = args.output / "compiled"
    compilation = compile_authoring(source, compiled)
    if compilation != checked or check_compile(source) != checked:
        raise AssertionError("Repeated footage check-compile/compile receipts differ.")

    footage = compilation["footage"]
    if footage["source_clips_packaged"] is not False or footage["runtime_mp4_decoder"] is not False:
        raise AssertionError("Footage receipt overstates the resolved playback surface.")
    if len(footage["clips"]) != 1 or footage["clips"][0]["generated_frames"] != 36:
        raise AssertionError("Footage fixture did not compile the expected visual trim.")
    clip = footage["clips"][0]
    if (
        clip["sha256"] != fixture["source_mp4_sha256"]
        or clip["codec"] != "h264"
        or clip["pixel_format"] != "yuv420p"
        or clip["fps"] != 24
        or clip["source_frames"] != 48
        or clip["trim_start_frame"] != 6
        or clip["trim_end_frame"] != 42
        or clip["audio"]["codec"] != "aac"
    ):
        raise AssertionError("Source footage profile or exact trim differs from the fixture.")

    snapshot = load_production(compiled)
    asset = snapshot.plan.assets.get("clip")
    if not isinstance(asset, SequenceAsset) or asset.fps != 24 or len(asset.frames) != 36:
        raise AssertionError("Resolved footage is not the expected ordinary v2 sequence.")
    if any(path.suffix.lower() == ".mp4" for path in compiled.rglob("*")):
        raise AssertionError("Source MP4 entered the resolved project.")
    generated_pngs = sorted((compiled / "assets/footage/clip").glob("*.png"))
    if len(generated_pngs) != 36:
        raise AssertionError("Resolved footage frame inventory is incomplete.")

    mix = compilation.get("audio_mix")
    if not isinstance(mix, dict) or [track["id"] for track in mix["tracks"]] != [
        "music",
        "clip-audio",
    ]:
        raise AssertionError("Footage audio did not enter the deterministic #9 mix.")
    wavs = [path for path in compiled.rglob("*") if path.suffix.lower() == ".wav"]
    if wavs != [compiled / mix["compiled_path"]]:
        raise AssertionError("Resolved project must contain only the generated final mix WAV.")

    shutil.rmtree(source)
    if source.exists():
        raise AssertionError("Owned source footage survived source removal.")

    archive = args.output / "production.zip"
    pack_production(compiled, archive)
    with zipfile.ZipFile(archive) as packed:
        names = packed.namelist()
        if any(name.lower().endswith(".mp4") for name in names):
            raise AssertionError("Production ZIP contains source footage.")
        if [name for name in names if name.lower().endswith(".wav")] != [mix["compiled_path"]]:
            raise AssertionError("Production ZIP must contain exactly one prepared WAV.")

    first = render_project(archive, args.output / "render")
    second = render_project(compiled, args.output / "replay")
    if verify_output(args.output / "render", decode=True) != first:
        raise AssertionError("Deep footage output verification changed the receipt.")
    if verify_output(args.output / "replay", decode=True) != second:
        raise AssertionError("Deep footage replay verification changed the receipt.")
    for key in ("plan_sha256", "audio_hash", "composited_rgb_sha256", "files"):
        if first[key] != second[key]:
            raise AssertionError("Footage archive and directory replays differ.")
    if first["audio_hash"] != mix["output_wav_sha256"]:
        raise AssertionError("Footage render audio differs from the compile-time mix.")
    if first["plan_sha256"] != compilation["plan_sha256"]:
        raise AssertionError("Footage render differs from its compiled plan.")

    record = {
        "schema": "ai-video-footage-acceptance/v1",
        "fixture": fixture,
        "compilation": compilation,
        "source_removed_before_render": True,
        "source_mp4_in_compiled_project_or_archive": False,
        "intermediate_audio_in_compiled_project_or_archive": False,
        "deterministic_compile_receipts": True,
        "resolved_sequence_frames": len(asset.frames),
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
