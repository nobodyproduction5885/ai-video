"""Prepare the source-only WAVs for the committed multi-track audio recipe."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.audio_fixture import audio_sources  # noqa: E402

from app.composition.packages import canonical, digest  # noqa: E402


def prepare_example(destination: Path) -> dict:
    recipe = json.loads((ROOT / "examples/audio/mix/authoring.json").read_bytes())
    expected = {track["path"]: track["sha256"] for track in recipe["audio_timeline"]["tracks"]}
    sources = audio_sources()
    if set(sources) != set(expected):
        raise ValueError("Audio fixture paths differ from the committed recipe.")
    for path, data in sources.items():
        if digest(data) != expected[path]:
            raise ValueError("Audio fixture bytes differ from the committed pinned hash.")
    destination.mkdir(parents=True, exist_ok=False)
    try:
        for path, data in sources.items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (destination / "authoring.json").write_bytes(canonical(recipe))
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return {"source_hashes": expected, "source_tracks": len(sources)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    report = prepare_example(args.destination)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
