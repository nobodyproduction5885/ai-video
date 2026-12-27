"""Build the distinct offline Windows 11 package WITHOUT FFmpeg/FFprobe inputs."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_windows_package import MissingInput, assemble  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("python-embed", "wheel", "wheelhouse", "workbench-dist", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--source-revision", required=True)
    args = parser.parse_args()
    try:
        report = assemble(args, external_media=True)
    except MissingInput as error:
        print(json.dumps({"status": "BLOCKED", "reason": str(error)}))
        return 2
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
