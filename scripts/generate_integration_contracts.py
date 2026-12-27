"""Explicitly regenerate the integration and public local job contract snapshots."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.integration import integration_bytes, integration_schema  # noqa: E402
from app.composition.jobs import job_request_schema, job_result_schema  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.scene_cache import cache_schema  # noqa: E402
from app.composition.scenes import scene_artifact_schema  # noqa: E402


def snapshots() -> dict[str, bytes]:
    return {
        "integration-v1.schema.json": canonical(integration_schema()) + b"\n",
        "integration-v1.json": integration_bytes() + b"\n",
        "job-request-v1.schema.json": canonical(job_request_schema()) + b"\n",
        "job-result-v1.schema.json": canonical(job_result_schema()) + b"\n",
        "scene-artifact-v1.schema.json": canonical(scene_artifact_schema()) + b"\n",
        "scene-cache-v1.schema.json": canonical(cache_schema()) + b"\n",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write only integration and job schema/export snapshots. Otherwise print sizes.",
    )
    args = parser.parse_args()
    values = snapshots()
    if not args.write:
        for name, data in values.items():
            print(f"{name}: {len(data)} bytes")
        return
    for name, data in values.items():
        path = ROOT / "contracts" / name
        path.write_bytes(data)
        print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
