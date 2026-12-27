"""Independent Windows 11 external-media package acceptance using explicit local tools."""

from __future__ import annotations

import argparse
import copy
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.windows_package import canonical, file_hash, plain_path, read_json  # noqa: E402


def exercise_external_selection(runner, config: Path) -> dict:
    """Use owned invalid fixtures; never change supplied tools or configuration."""
    config = plain_path(config)
    if runner.root == config or runner.root in config.parents:
        raise ValueError("Media configuration must be outside the application.")
    config_before = file_hash(config)
    supplied = read_json(config.read_bytes())
    if not isinstance(supplied, dict) or set(supplied) != {"schema", "ffmpeg", "ffprobe"}:
        raise ValueError("Expected an explicit media-selection/v1 configuration.")
    for name in ("ffmpeg", "ffprobe"):
        tool = plain_path(Path(supplied[name]["path"]))
        if runner.root in tool.parents:
            raise ValueError("User media tools must be outside the application.")
    runner.env.pop("AI_VIDEO_MEDIA_CONFIG", None)
    # Even an inherited attempt to disable the guard cannot change supported launchers.
    runner.env["AI_VIDEO_REQUIRE_PINNED_MEDIA"] = "0"
    unconfigured = read_json(runner.cli("unconfigured-doctor", "doctor", expected=1))
    if unconfigured["tools_ready"]:
        raise ValueError("Unconfigured launcher unexpectedly selected media.")
    runner.cli("unconfigured-capabilities", "capabilities")
    runner.cli(
        "unconfigured-render",
        "render",
        ROOT / "examples/rules/presentation",
        runner.output / "unconfigured render",
        expected=1,
    )
    if (runner.output / "unconfigured render/result/receipt.json").exists():
        raise ValueError("Unconfigured render published a receipt.")
    runner.env["AI_VIDEO_REQUIRE_PINNED_MEDIA"] = "1"
    invalid = runner.output / "owned invalid configurations"
    invalid.mkdir()
    cases = {
        "bad-pin": {
            **copy.deepcopy(supplied),
            "ffmpeg": {**supplied["ffmpeg"], "sha256": "0" * 64},
        },
        "missing-tool": {
            **copy.deepcopy(supplied),
            "ffmpeg": {**supplied["ffmpeg"], "path": str(invalid / "missing/ffmpeg.exe")},
        },
        "bad-schema": {**copy.deepcopy(supplied), "schema": "unsupported"},
    }
    # Copies are test-owned; supplied executable bytes remain immutable.
    copies = invalid / "copied tools"
    copies.mkdir()
    copied = copy.deepcopy(supplied)
    for name in ("ffmpeg", "ffprobe"):
        target = copies / (name + ".exe")
        shutil.copyfile(supplied[name]["path"], target)
        copied[name]["path"] = str(target)
    # Mutate only an owned copy, retaining the original pin.
    with (copies / "ffmpeg.exe").open("ab") as stream:
        stream.write(b"changed-test-copy")
    cases["mutated-tools"] = copy.deepcopy(copied)
    wrong_arch = invalid / "wrong architecture"
    wrong_arch.mkdir()
    for name in ("ffmpeg", "ffprobe"):
        data = bytearray(512)
        data[:2] = b"MZ"
        data[60:64] = (128).to_bytes(4, "little")
        data[128:134] = b"PE\0\0\x4c\x01"
        (wrong_arch / (name + ".exe")).write_bytes(data)
    wrong = copy.deepcopy(supplied)
    for name in ("ffmpeg", "ffprobe"):
        target = wrong_arch / (name + ".exe")
        wrong[name] = {"path": str(target), "sha256": file_hash(target)}
    cases["wrong-architecture"] = wrong
    for name, value in cases.items():
        path = invalid / (name + ".json")
        path.write_bytes(canonical(value))
        runner.env["AI_VIDEO_MEDIA_CONFIG"] = str(path)
        result = read_json(runner.cli(name + "-doctor", "doctor", expected=1))
        if result["tools_ready"]:
            raise ValueError("Invalid configuration became ready: " + name)
    shutil.copyfile(supplied["ffmpeg"]["path"], copies / "ffmpeg.exe")
    (copies / "ffprobe.exe").rename(copies / "moved-ffprobe.exe")
    moved = invalid / "moved-tools.json"
    moved.write_bytes(canonical(copied))
    runner.env["AI_VIDEO_MEDIA_CONFIG"] = str(moved)
    runner.cli("moved-tools-doctor", "doctor", expected=1)
    runner.env["AI_VIDEO_MEDIA_CONFIG"] = str(config)
    ready = read_json(runner.cli("configured-doctor", "doctor"))
    if not ready["tools_ready"]:
        raise ValueError("Approved external tools failed real codec readiness.")
    if file_hash(config) != config_before:
        raise ValueError("Caller configuration changed during acceptance.")
    return {
        "status": "PASS",
        "configuration_sha256": config_before,
        "pins": {name: supplied[name]["sha256"] for name in ("ffmpeg", "ffprobe")},
        "unconfigured_refused": True,
        "invalid_cases": [*cases, "moved-tools"],
        "configured_codecs": ready,
        "supplied_inputs_preserved": True,
    }


def main() -> int:
    from scripts.accept_windows_package import accept

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--media-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    return accept(args.package, args.output, external_media_config=args.media_config)


if __name__ == "__main__":
    raise SystemExit(main())
