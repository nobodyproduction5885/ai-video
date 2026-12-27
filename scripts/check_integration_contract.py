"""Read-only parity checks for the product-owned organization integration export."""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.integration import (  # noqa: E402
    integration_bytes,
    integration_manifest,
    integration_schema,
    runtime_contracts,
)
from app.composition.packages import canonical, digest  # noqa: E402


def main() -> None:
    schema = canonical(integration_schema()) + b"\n"
    manifest = integration_bytes() + b"\n"
    expected = {
        "integration-v1.schema.json": schema,
        "integration-v1.json": manifest,
    }
    for name, data in expected.items():
        path = ROOT / "contracts" / name
        if not path.is_file() or path.read_bytes() != data:
            raise SystemExit("Integration contract drift: " + name)

    indexed = {record.filename: record for record in integration_manifest().contracts}
    if set(indexed) != {"integration-v1.schema.json", *runtime_contracts()}:
        raise SystemExit("Integration contract index does not exactly cover runtime contracts.")
    for filename, value in runtime_contracts().items():
        data = canonical(value)
        record = indexed[filename]
        if record.sha256 != digest(data) or record.bytes != len(data):
            raise SystemExit("Runtime contract identity mismatch: " + filename)
        checked = ROOT / "contracts" / filename
        if not checked.is_file() or checked.read_bytes() != data + b"\n":
            raise SystemExit("Checked-in contract differs from integration index: " + filename)
    integration_record = indexed["integration-v1.schema.json"]
    raw_schema = canonical(integration_schema())
    if integration_record.sha256 != digest(raw_schema) or integration_record.bytes != len(
        raw_schema
    ):
        raise SystemExit("Integration schema identity mismatch.")
    print("Integration export/schema/index parity: passed.")


if __name__ == "__main__":
    main()
