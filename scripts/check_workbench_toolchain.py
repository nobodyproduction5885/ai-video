"""Require the pinned local Node/pnpm Workbench toolchain and committed lockfile."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "workbench"


def _version(command: list[str]) -> str:
    executable = shutil.which(command[0])
    if executable is None:
        raise SystemExit("Workbench toolchain executable unavailable: " + command[0])
    result = subprocess.run(
        [executable, *command[1:]],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit("Workbench toolchain command failed: " + " ".join(command))
    return result.stdout.strip()


def main() -> None:
    package = json.loads((WORKBENCH / "package.json").read_bytes())
    if package.get("packageManager") != "pnpm@10.24.0":
        raise SystemExit("Workbench packageManager must remain pnpm@10.24.0.")
    node = _version(["node", "--version"])
    pnpm = _version(["pnpm", "--version"])
    if not node.startswith("v24."):
        raise SystemExit("Workbench acceptance requires Node 24; found " + node)
    if pnpm != "10.24.0":
        raise SystemExit("Workbench acceptance requires pnpm 10.24.0; found " + pnpm)
    lockfile = WORKBENCH / "pnpm-lock.yaml"
    if not lockfile.is_file() or lockfile.stat().st_size == 0:
        raise SystemExit("Workbench pnpm-lock.yaml is missing; generate and review it explicitly.")
    print(f"Workbench toolchain: {node}; pnpm {pnpm}; lockfile present.")


if __name__ == "__main__":
    main()
