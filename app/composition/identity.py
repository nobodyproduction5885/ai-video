"""Identify installed engine bytes without Git access, host paths, or network calls."""

from __future__ import annotations

import platform
from importlib.metadata import version
from pathlib import Path

from . import __version__
from .packages import canonical, digest


# This is the executable production surface, not the repository's unrelated legacy shell.
ENGINE_FILES = (
    "__init__.py",
    "media_runtime.py",
    "media_selection.py",
    "media_process.py",
    "composition/__init__.py",
    "composition/__main__.py",
    "composition/authoring.py",
    "composition/bundles.py",
    "composition/packages.py",
    "composition/project.py",
    "composition/raster.py",
    "composition/render.py",
    "composition/rules.py",
    "composition/identity.py",
    "composition/integration.py",
    "composition/jobs.py",
    "composition/scenes.py",
    "composition/scene_cache.py",
    "composition/variants.py",
    "composition/delivery.py",
    "composition/capabilities.py",
    "composition/compiler.py",
    "composition/progress.py",
    "composition/font_assets.py",
    "composition/style_types.py",
    "composition/style_raster.py",
    "composition/style_compile.py",
    "composition/style_review.py",
    "composition/style_tools.py",
    "composition/audio_types.py",
    "composition/audio_mix.py",
    "composition/audio_compile.py",
    "composition/footage_types.py",
    "composition/footage_compile.py",
    "workbench/__init__.py",
    "workbench/__main__.py",
    "workbench/server.py",
)


def engine_identity() -> dict:
    """Version is descriptive; source_sha256 identifies the actual source files installed."""
    root = Path(__file__).resolve().parents[1]
    files = {name: digest((root / name).read_bytes()) for name in ENGINE_FILES}
    return {
        "schema": "ai-video-engine/v1",
        "version": __version__,
        "source_sha256": digest(canonical(files)),
        "files": files,
        "environment": {
            "python": platform.python_version(),
            "pillow": version("Pillow"),
            "pydantic": version("pydantic"),
        },
    }
