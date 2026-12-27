"""Explicitly regenerate only the machine-readable capabilities snapshot."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.capabilities import capabilities  # noqa: E402
from app.composition.packages import canonical  # noqa: E402


def snapshot() -> bytes:
    return canonical(capabilities()) + b"\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write only contracts/capabilities-v1.json. Otherwise print its size.",
    )
    args = parser.parse_args()
    data = snapshot()
    if not args.write:
        print(f"capabilities-v1.json: {len(data)} bytes")
        return
    path = ROOT / "contracts" / "capabilities-v1.json"
    path.write_bytes(data)
    print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
