"""Read-only styling schema parity; no font download or implicit fixture rewrite."""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.packages import canonical  # noqa: E402
from app.composition.style_compile import styling_schema  # noqa: E402
from app.composition.style_types import STYLE_ADAPTER, LayoutBox  # noqa: E402


def main() -> None:
    expected = {
        "authoring-v2.schema.json": styling_schema(),
        "style-source-v1.schema.json": STYLE_ADAPTER.json_schema(),
        "style-layout-v1.schema.json": LayoutBox.model_json_schema(),
    }
    for name, schema in expected.items():
        if (ROOT / "contracts" / name).read_bytes() != canonical(schema) + b"\n":
            raise SystemExit("Styling schema drift: " + name)
    print("Styling schema parity: passed.")


if __name__ == "__main__":
    main()
