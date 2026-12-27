"""Non-mutating v2 schema/example parity check. Not a comprehensive security audit."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.bundles import load_production  # noqa: E402
from app.composition.packages import canonical  # noqa: E402
from app.composition.rules import Production  # noqa: E402


def main() -> None:
    expected = canonical(Production.model_json_schema(by_alias=True)) + b"\n"
    if (ROOT / "contracts/project-v2.schema.json").read_bytes() != expected:
        raise SystemExit("V2 schema drift; regenerate explicitly and review the diff.")
    for path in sorted((ROOT / "examples/rules").glob("*/project.json")):
        plan = load_production(path).plan
        print(
            f"{path.parent.name}: {len(plan.scenes)} scenes, "
            f"{sum(s.frames for s in plan.scenes)} frames"
        )
    for name in (
        "rules.py",
        "bundles.py",
        "raster.py",
        "compiler.py",
        "audio_types.py",
        "audio_mix.py",
        "audio_compile.py",
        "footage_types.py",
        "footage_compile.py",
    ):
        path = ROOT / "app/composition" / name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"eval", "exec"}
            ):
                raise SystemExit(f"Executable input in {name}.")
    json.loads(expected)
    print("V2 schema, example inputs and expression-execution check passed.")


if __name__ == "__main__":
    main()
