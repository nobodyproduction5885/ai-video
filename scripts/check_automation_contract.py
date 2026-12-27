"""Non-mutating parity checks for local automation and normalized production inputs."""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.audio_compile import audio_authoring_schema  # noqa: E402
from app.composition.audio_types import AudioTimeline  # noqa: E402
from app.composition.bundles import load_production, validate_files  # noqa: E402
from app.composition.capabilities import capabilities  # noqa: E402
from app.composition.compiler import AuthoringProject, compile_source  # noqa: E402
from app.composition.footage_compile import footage_authoring_schema  # noqa: E402
from app.composition.footage_types import FootageClip  # noqa: E402
from app.composition.packages import bounded_read, canonical  # noqa: E402
from app.composition.rules import Production  # noqa: E402
from app.composition.variants import (  # noqa: E402
    ProductionVariation,
    apply_variation,
    parse_variation,
)


def main() -> None:
    expected = {
        "project-v2.schema.json": Production.model_json_schema(by_alias=True),
        "variation-v1.schema.json": ProductionVariation.model_json_schema(by_alias=True),
        "authoring-v1.schema.json": AuthoringProject.model_json_schema(by_alias=True),
        "audio-timeline-v1.schema.json": AudioTimeline.model_json_schema(by_alias=True),
        "authoring-v3.schema.json": audio_authoring_schema(),
        "footage-v1.schema.json": FootageClip.model_json_schema(by_alias=True),
        "authoring-v4.schema.json": footage_authoring_schema(),
        "capabilities-v1.json": capabilities(),
    }
    for name, value in expected.items():
        if (ROOT / "contracts" / name).read_bytes() != canonical(value) + b"\n":
            raise SystemExit("Automation contract drift: " + name)
    for name, changes in (("presentation", "presentation-dark"), ("diagram", "diagram-warm")):
        source = load_production(ROOT / "examples/rules" / name)
        normalized = validate_files(source.files())
        if source.plan.encoded() != normalized.plan.encoded():
            raise SystemExit("Repeated validation changes the production identity: " + name)
        variation = parse_variation(
            bounded_read(ROOT / "examples/variations" / (changes + ".json"))
        )
        _, receipt = apply_variation(source, variation)
        if not receipt["media_unchanged"]:
            raise SystemExit("JSON-only variation unexpectedly changed media.")
    authoring_hashes = set()
    for path in sorted((ROOT / "examples/authoring").glob("*/authoring.json")):
        first = compile_source(path)
        second = compile_source(path)
        if first.receipt != second.receipt:
            raise SystemExit("Repeated authoring compilation changed identity: " + path.parent.name)
        authoring_hashes.add(first.receipt["plan_sha256"])
    if len(authoring_hashes) != 3:
        raise SystemExit("Authoring examples must compile to three distinct production plans.")
    print("Production/variation/authoring/capability snapshots and normalization parity: passed.")


if __name__ == "__main__":
    main()
