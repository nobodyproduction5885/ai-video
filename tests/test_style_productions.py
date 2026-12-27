"""Full local validator collects these compile/render/installed-boundary checks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_styling_contract_snapshots():
    from scripts.check_style_contract import main

    main()


@pytest.mark.parametrize("name", ["title", "lower-third", "crop-card"])
def test_styling_compiles_then_renders_without_font_sources(name, tmp_path):
    from app.media_runtime import runtime_status

    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required for full styling production acceptance")
    output = tmp_path / ("style production " + name)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/accept_styling_example.py"), name, str(output)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((output / "acceptance.json").read_bytes())
    assert report["font_source_removed_before_render"] is True
    assert report["render_validation"]["full_decode"] == "passed"
    assert report["compilation"]["project_schema"] == "ai-video-project/v2"
    assert all(path.suffix.lower() not in {".ttf", ".otf"} for path in output.rglob("*"))
