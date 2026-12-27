"""Check schema parity and narrow offline-engine invariants; not a security audit."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from pydantic import BaseModel


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.composition.packages import AssetManifest, canonical  # noqa: E402
from app.composition.project import Project  # noqa: E402


def main() -> None:
    schemas: dict[str, type[BaseModel]] = {
        "asset-package-v1.schema.json": AssetManifest,
        "project-v1.schema.json": Project,
    }
    for filename, model in schemas.items():
        expected = canonical(model.model_json_schema(by_alias=True)) + b"\n"
        if (ROOT / "contracts" / filename).read_bytes() != expected:
            raise SystemExit(f"Schema drift: regenerate and review contracts/{filename}.")
    files = [
        *sorted((ROOT / "app" / "composition").glob("*.py")),
        ROOT / "app" / "media_runtime.py",
        ROOT / "app" / "video_processing.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in {"eval", "exec"}:
                    raise SystemExit(f"Expression execution is not permitted in {path.name}.")
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = (
                    [item.name for item in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                )
                if any(
                    name.split(".")[0]
                    in {"requests", "httpx", "urllib", "socket", "ollama", "openai", "sketchbook"}
                    for name in names
                ):
                    raise SystemExit(f"Network/producer-runtime dependency in {path.name}.")
    print("Contract parity, syntax and narrow offline-engine invariants: passed.")


if __name__ == "__main__":
    main()
