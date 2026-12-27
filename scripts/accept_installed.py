"""Offline installed-application acceptance, NOT fresh dependency restoration.

Build only copied package source, install only the resulting local wheel into a
new venv, reuse existing third-party dependencies explicitly, and replay a frozen
production from outside the repository. No downloads or Actions are performed.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import zipfile
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.validate_local import run_check, save_summary  # noqa: E402


MAX_SOURCE_BYTES = 128 * 1024 * 1024
MAX_SOURCE_FILES = 2000


class PrerequisiteMissing(RuntimeError):
    """Environment cannot execute the check; not an application success or failure."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def packaging_files(root: Path) -> dict[str, bytes]:
    """Copy the declared source package without caches, symlinks or user profiles."""
    files: dict[str, bytes] = {}
    total = 0
    pending = [root / "app"]
    for name in ("pyproject.toml", "README.md", "LICENSE", "MANIFEST.in", "setup.cfg"):
        path = root / name
        if name in {"pyproject.toml", "README.md"} or path.exists() or path.is_symlink():
            pending.append(path)
    while pending:
        path = pending.pop()
        if (
            path.name in {"__pycache__", ".git", ".venv", "build", "dist", "logs"}
            or path.suffix == ".pyc"
        ):
            continue
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Packaging inputs cannot be links or reparse points.")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Packaging inputs must be ordinary files.")
        name = path.relative_to(root).as_posix()
        if path.name == ".env" or path.suffix.lower() in {
            ".log",
            ".ttf",
            ".otf",
            ".woff",
            ".woff2",
        }:
            raise ValueError("Refusing private profiles, logs or font files in packaging inputs.")
        if len(files) >= MAX_SOURCE_FILES or info.st_size + total > MAX_SOURCE_BYTES:
            raise ValueError("Packaging source exceeds the acceptance copy budget.")
        with path.open("rb") as stream:
            data = stream.read(MAX_SOURCE_BYTES - total + 1)
        total += len(data)
        if total > MAX_SOURCE_BYTES:
            raise ValueError("Packaging source grew beyond its byte budget.")
        files[name] = data
    return files


def source_manifest(files: dict[str, bytes]) -> dict:
    return {name: digest(content) for name, content in sorted(files.items())}


def dependency_roots() -> list[Path]:
    """Reused import roots, never copied libraries or downloaded replacements."""
    roots = set()
    for name in (
        "PIL",
        "pydantic",
        "pydantic_core",
        "annotated_types",
        "typing_extensions",
        "typing_inspection",
        "fontTools",
    ):
        spec = importlib.util.find_spec(name)
        if spec is None or spec.origin is None:
            raise PrerequisiteMissing("Required existing dependency is missing: " + name)
        path = Path(spec.origin).resolve()
        parent = path.parent.parent if spec.submodule_search_locations else path.parent
        if parent == ROOT or ROOT in parent.parents:
            raise PrerequisiteMissing(
                "Acceptance dependencies must be installed outside this checkout."
            )
        if "\n" in str(parent) or "\r" in str(parent):
            raise ValueError("Unsupported dependency search path.")
        roots.add(parent)
    return sorted(roots)


def audit_wheel(path: Path, files: dict[str, bytes]) -> dict:
    """Prove all copied Python modules are present as the exact expected wheel bytes."""
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
        if len(names) != len(set(names)) or wheel.testzip() is not None:
            raise ValueError("Invalid wheel archive.")
        expected = {n: b for n, b in files.items() if n.startswith("app/") and n.endswith(".py")}
        actual = {n for n in names if n.startswith("app/") and n.endswith(".py")}
        if set(expected) != actual:
            raise ValueError("Wheel Python modules do not match copied package source.")
        for name, content in expected.items():
            if wheel.read(name) != content:
                raise ValueError("Wheel changed a source module: " + name)
        entrypoints = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if (
            len(entrypoints) != 1
            or "ai-video = app.composition.__main__:main" not in wheel.read(entrypoints[0]).decode()
            or "ai-video-workbench = app.workbench.server:main"
            not in wheel.read(entrypoints[0]).decode()
        ):
            raise ValueError("Wheel is missing an ai-video production entry point.")
    return {
        "filename": path.name,
        "sha256": digest(path.read_bytes()),
        "bytes": path.stat().st_size,
        "python_modules": len(expected),
    }


# Isolated Python deliberately receives no checkout on sys.path. It imports every
# production module from the venv and compares exact source identity, not only version.
ORIGIN_PROBE = r"""
import importlib, json, sys
from pathlib import Path
from importlib.metadata import distribution
import app
from app.composition.identity import ENGINE_FILES, engine_identity
prefix = Path(sys.argv[1]).resolve()
expected = json.loads(Path(sys.argv[2]).read_text())
paths = {}
for name in ENGINE_FILES:
    modname = 'app.' + name[:-3].replace('/', '.')
    if modname.endswith('.__init__'):
        modname = modname[:-9]
    module = importlib.import_module(modname)
    origin = Path(module.__file__).resolve()
    if prefix not in origin.parents:
        raise AssertionError('Production module came from outside the new venv: ' + modname)
    paths[modname] = origin.relative_to(prefix).as_posix()
identity = engine_identity()
if identity != expected:
    raise AssertionError('Installed production identity differs from the copied source')
dist = distribution('video-studio')
dist_root = Path(dist.locate_file('')).resolve()
if prefix not in dist_root.parents and dist_root != prefix:
    raise AssertionError('Distribution metadata is not from the new venv')
if dist.version != identity['version']:
    raise AssertionError('Distribution and production version disagree')
print(json.dumps({
    'identity': identity, 'module_origins': paths, 'distribution': dist.metadata['Name']
}))
"""


def accept_styling(
    checked: Callable[[str, list[str | Path], Path], Path],
    console: Path,
    python: Path,
    detached: Path,
    output: Path,
) -> dict:
    """Exercise installed compilation and replay with source-only diagnostic fonts."""
    from scripts.prepare_styling_example import prepare_example
    from scripts.style_fixture import synthetic_font

    results = {}
    for name in ("title", "lower-third", "crop-card"):
        folder = output / ("styling-" + name)
        folder.mkdir()
        source = folder / "authoring source with spaces"
        expected = prepare_example(name, source, synthetic_font(), ".ttf", acknowledge_rights=True)
        prefix = "installed-style-" + name
        check_log = checked(prefix + "-check", [console, "check-compile", source], detached)
        compiled = folder / "compiled"
        compile_log = checked(prefix + "-compile", [console, "compile", source, compiled], detached)
        compilation = json.loads(compile_log.read_text(encoding="utf-8"))
        if compilation != expected or compilation != json.loads(
            check_log.read_text(encoding="utf-8")
        ):
            raise ValueError("Source and installed check-compile/compile receipts disagree.")
        if any(path.suffix.lower() in {".ttf", ".otf"} for path in compiled.rglob("*")):
            raise ValueError("Installed compilation included a source font.")
        shutil.rmtree(source)  # Only this acceptance's owned copied authoring/font source.
        if source.exists():
            raise ValueError("Copied styling source survived removal.")
        archive = folder / "production.zip"
        checked(prefix + "-pack", [console, "pack", compiled, archive], detached)
        with zipfile.ZipFile(archive) as packed:
            if any(Path(member).suffix.lower() in {".ttf", ".otf"} for member in packed.namelist()):
                raise ValueError("Installed production archive included a source font.")
        render = folder / "render"
        replay = folder / "replay"
        for label, production, destination in (
            ("render", archive, render),
            ("replay", compiled, replay),
        ):
            checked(prefix + "-" + label, [console, "render", production, destination], detached)
            checked(
                prefix + "-verify-" + label,
                [python, "-I", "-m", "app.composition", "verify-output", destination, "--decode"],
                detached,
            )
        receipt = json.loads((render / "result/receipt.json").read_bytes())
        repeated = json.loads((replay / "result/receipt.json").read_bytes())
        if any(
            receipt[key] != repeated[key]
            for key in ("plan_sha256", "composited_rgb_sha256", "files")
        ):
            raise ValueError("Installed styling archive/directory replays differ.")
        if receipt["plan_sha256"] != compilation["plan_sha256"]:
            raise ValueError("Installed styling render differs from its compiled plan.")
        results[name] = {
            "font_kind": "synthetic diagnostic outlines, not artistic proof",
            "font_source_removed_before_render": True,
            "fonts_in_compiled_project_or_archive": False,
            "compilation": compilation,
            "render_validation": receipt["validation"],
            "video_sha256": receipt["files"]["video.mp4"]["sha256"],
            "composited_rgb_sha256": receipt["composited_rgb_sha256"],
            "plan_sha256": receipt["plan_sha256"],
            "same_toolchain_replay": "exact plan, RGB and MP4 match",
            "same_toolchain_source_compile": "exact compile receipt match",
        }
    return results


def accept_audio_timeline(
    checked: Callable[[str, list[str | Path], Path], Path],
    console: Path,
    python: Path,
    detached: Path,
    output: Path,
) -> dict:
    """Prove installed v3 compilation is source-independent after mixing."""
    from scripts.prepare_audio_example import prepare_example

    from app.composition.compiler import check_compile, compile_authoring

    folder = output / "audio-timeline"
    folder.mkdir()
    source = folder / "authoring source with spaces"
    prepare_example(source)
    expected = check_compile(source)
    if compile_authoring(source, folder / "source-compiled") != expected:
        raise ValueError("Source audio check-compile/compile receipts disagree.")
    check_log = checked("installed-audio-check", [console, "check-compile", source], detached)
    compiled = folder / "compiled"
    compile_log = checked(
        "installed-audio-compile", [console, "compile", source, compiled], detached
    )
    checked_receipt = json.loads(check_log.read_text(encoding="utf-8"))
    compilation = json.loads(compile_log.read_text(encoding="utf-8"))
    if checked_receipt != expected or compilation != expected:
        raise ValueError("Installed/source audio timeline compile receipts disagree.")
    mix_path = compilation["audio_mix"]["compiled_path"]
    compiled_wavs = [path for path in compiled.rglob("*") if path.suffix.lower() == ".wav"]
    if compiled_wavs != [compiled / mix_path]:
        raise ValueError("Compiled audio project did not contain exactly one generated mix.")
    shutil.rmtree(source)
    if source.exists():
        raise ValueError("Copied audio authoring source survived removal.")
    archive = folder / "production.zip"
    checked("installed-audio-pack", [console, "pack", compiled, archive], detached)
    with zipfile.ZipFile(archive) as packed:
        wav_names = [name for name in packed.namelist() if name.lower().endswith(".wav")]
        if wav_names != [mix_path]:
            raise ValueError("Audio production archive contains source tracks.")
    render = folder / "render"
    replay = folder / "replay"
    for label, production, destination in (
        ("render", archive, render),
        ("replay", compiled, replay),
    ):
        checked("installed-audio-" + label, [console, "render", production, destination], detached)
        checked(
            "installed-audio-verify-" + label,
            [python, "-I", "-m", "app.composition", "verify-output", destination, "--decode"],
            detached,
        )
    receipt = json.loads((render / "result/receipt.json").read_bytes())
    repeated = json.loads((replay / "result/receipt.json").read_bytes())
    if any(
        receipt[key] != repeated[key]
        for key in ("plan_sha256", "audio_hash", "composited_rgb_sha256", "files")
    ):
        raise ValueError("Installed audio archive/directory replays differ.")
    if receipt["plan_sha256"] != compilation["plan_sha256"]:
        raise ValueError("Installed audio render differs from its compiled plan.")
    if receipt["audio_hash"] != compilation["audio_mix"]["output_wav_sha256"]:
        raise ValueError("Installed audio render differs from its compiled mix identity.")
    return {
        "source_removed_before_render": True,
        "source_tracks_in_compiled_project_or_archive": False,
        "compilation": compilation,
        "render_validation": receipt["validation"],
        "audio_hash": receipt["audio_hash"],
        "video_sha256": receipt["files"]["video.mp4"]["sha256"],
        "composited_rgb_sha256": receipt["composited_rgb_sha256"],
        "plan_sha256": receipt["plan_sha256"],
        "same_toolchain_replay": "exact plan, RGB, audio and output-file identities",
        "same_toolchain_source_compile": "exact compile receipt match",
    }


def accept_footage(
    checked: Callable[[str, list[str | Path], Path], Path],
    console: Path,
    python: Path,
    detached: Path,
    output: Path,
) -> dict:
    """Prove installed v4 footage compilation replays without its source MP4."""
    from scripts.prepare_footage_example import prepare_example

    from app.composition.compiler import check_compile, compile_authoring

    folder = output / "footage"
    folder.mkdir()
    source = folder / "authoring source with spaces"
    prepare_example(source)
    expected = check_compile(source)
    if compile_authoring(source, folder / "source-compiled") != expected:
        raise ValueError("Source footage check-compile/compile receipts disagree.")
    check_log = checked("installed-footage-check", [console, "check-compile", source], detached)
    compiled = folder / "compiled"
    compile_log = checked(
        "installed-footage-compile", [console, "compile", source, compiled], detached
    )
    checked_receipt = json.loads(check_log.read_text(encoding="utf-8"))
    compilation = json.loads(compile_log.read_text(encoding="utf-8"))
    if checked_receipt != compilation or compilation != expected:
        raise ValueError("Installed/source footage check-compile/compile receipts disagree.")
    if any(path.suffix.lower() == ".mp4" for path in compiled.rglob("*")):
        raise ValueError("Installed footage compilation included its source MP4.")
    if len(list((compiled / "assets/footage/clip").glob("*.png"))) != 36:
        raise ValueError("Installed footage compilation produced an unexpected frame inventory.")
    mix = compilation["audio_mix"]
    wavs = [path for path in compiled.rglob("*") if path.suffix.lower() == ".wav"]
    if wavs != [compiled / mix["compiled_path"]]:
        raise ValueError("Installed footage must contain only its final mixed WAV.")
    shutil.rmtree(source)
    if source.exists():
        raise ValueError("Copied footage source survived removal.")
    archive = folder / "production.zip"
    checked("installed-footage-pack", [console, "pack", compiled, archive], detached)
    with zipfile.ZipFile(archive) as packed:
        if any(name.lower().endswith(".mp4") for name in packed.namelist()):
            raise ValueError("Installed footage archive included its source MP4.")
        wav_names = [name for name in packed.namelist() if name.lower().endswith(".wav")]
        if wav_names != [mix["compiled_path"]]:
            raise ValueError("Installed footage archive included intermediate audio.")
    render = folder / "render"
    replay = folder / "replay"
    for label, production, destination in (
        ("render", archive, render),
        ("replay", compiled, replay),
    ):
        checked(
            "installed-footage-" + label, [console, "render", production, destination], detached
        )
        checked(
            "installed-footage-verify-" + label,
            [python, "-I", "-m", "app.composition", "verify-output", destination, "--decode"],
            detached,
        )
    receipt = json.loads((render / "result/receipt.json").read_bytes())
    repeated = json.loads((replay / "result/receipt.json").read_bytes())
    if any(
        receipt[key] != repeated[key]
        for key in ("plan_sha256", "audio_hash", "composited_rgb_sha256", "files")
    ):
        raise ValueError("Installed footage archive/directory replays differ.")
    if receipt["plan_sha256"] != compilation["plan_sha256"]:
        raise ValueError("Installed footage replay differs from its compiled plan.")
    if receipt["audio_hash"] != mix["output_wav_sha256"]:
        raise ValueError("Installed footage replay differs from its compiled audio mix.")
    return {
        "source_removed_before_render": True,
        "source_mp4_in_compiled_project_or_archive": False,
        "intermediate_audio_in_compiled_project_or_archive": False,
        "same_toolchain_source_compile": "exact check-compile/compile receipt match",
        "compilation": compilation,
        "render_validation": receipt["validation"],
        "audio_hash": receipt["audio_hash"],
        "video_sha256": receipt["files"]["video.mp4"]["sha256"],
        "composited_rgb_sha256": receipt["composited_rgb_sha256"],
        "plan_sha256": receipt["plan_sha256"],
        "same_toolchain_replay": "exact plan, RGB, audio and output-file identities",
    }


def accept_job_envelope(
    checked: Callable[[str, list[str | Path], Path], Path],
    console: Path,
    python: Path,
    detached: Path,
    output: Path,
) -> dict:
    """Replay a public-data-only consumer with source and isolated installed CLIs."""
    script = ROOT / "scripts/accept_job_envelope.py"
    source_output = output / "source-job-consumer"
    installed_output = output / "installed-job-consumer"
    checked(
        "source-job-envelope",
        [sys.executable, script, "--output", source_output],
        detached,
    )
    copied_script = detached / "external-job-consumer.py"
    with copied_script.open("xb") as stream:
        stream.write(script.read_bytes())
    checked(
        "installed-job-envelope",
        [
            python,
            "-I",
            copied_script,
            "--output",
            installed_output,
            "--console",
            console,
        ],
        detached,
    )
    source = json.loads((source_output / "summary.json").read_bytes())
    installed = json.loads((installed_output / "summary.json").read_bytes())
    if source["state"] != "passed" or installed["state"] != "passed":
        raise ValueError("Source or installed external job consumer did not pass.")
    if (
        source["semantic_results"] != installed["semantic_results"]
        or source["engine_source_sha256"] != installed["engine_source_sha256"]
    ):
        raise ValueError("Source and installed job semantic inputs/receipts differ.")
    return {
        "state": "passed",
        "source_checks": len(source["checks"]),
        "installed_checks": len(installed["checks"]),
        "source_summary": source_output.relative_to(output).as_posix() + "/summary.json",
        "installed_summary": installed_output.relative_to(output).as_posix() + "/summary.json",
        "consumer_script_sha256": digest(copied_script.read_bytes()),
        "consumer_engine_imports": False,
        "installed_consumer_outside_checkout": True,
        "same_semantic_inputs_and_results": True,
        "engine_source_sha256": installed["engine_source_sha256"],
        "video_sha256": installed["video_sha256"],
        "composited_rgb_sha256": installed["composited_rgb_sha256"],
        "plan_sha256": installed["plan_sha256"],
    }


def accept_scene_iteration(
    checked: Callable[[str, list[str | Path], Path], Path],
    console: Path,
    python: Path,
    detached: Path,
    output: Path,
) -> dict:
    """Compare source and installed scene/cache semantics through a copied CLI consumer."""
    from scripts.accept_scene_iteration import copy_source

    script = ROOT / "scripts/accept_scene_iteration.py"
    source = detached / "supplied-scene-fixture"
    copy_source(ROOT / "examples/rules/character", source)
    source_output = output / "source-scene-consumer"
    installed_output = output / "installed-scene-consumer"
    checked(
        "source-scene-iteration",
        [sys.executable, script, "--output", source_output, "--source", source, "--smoke"],
        detached,
    )
    copied_script = detached / "external-scene-consumer.py"
    with copied_script.open("xb") as stream:
        stream.write(script.read_bytes())
    checked(
        "installed-scene-iteration",
        [
            python,
            "-I",
            copied_script,
            "--output",
            installed_output,
            "--source",
            source,
            "--smoke",
            "--console",
            console,
        ],
        detached,
    )
    source_report = json.loads((source_output / "summary.json").read_bytes())
    installed = json.loads((installed_output / "summary.json").read_bytes())
    if (
        source_report["state"] != "passed"
        or installed["state"] != "passed"
        or source_report["semantic_results"] != installed["semantic_results"]
        or source_report["engine_source_sha256"] != installed["engine_source_sha256"]
        or source_report["source_unchanged"] is not True
        or installed["source_unchanged"] is not True
    ):
        raise ValueError("Source and installed scene iteration did not preserve exact semantics.")
    return {
        "state": "passed",
        "source_checks": len(source_report["checks"]),
        "installed_checks": len(installed["checks"]),
        "source_summary": source_output.relative_to(output).as_posix() + "/summary.json",
        "installed_summary": installed_output.relative_to(output).as_posix() + "/summary.json",
        "consumer_script_sha256": digest(copied_script.read_bytes()),
        "consumer_engine_imports": False,
        "installed_consumer_outside_checkout": True,
        "same_semantic_inputs_and_results": True,
        "source_unchanged": True,
        "engine_source_sha256": installed["engine_source_sha256"],
        "semantic_results": installed["semantic_results"],
        "performance_gate": "not-run: installed semantic smoke only",
    }


def accept(output: Path, production: Path) -> int:
    if output == ROOT or ROOT in output.parents:
        raise ValueError("Installed acceptance output must be outside this checkout.")
    output.mkdir(parents=True, exist_ok=False)
    report: dict = {
        "schema": "ai-video-installed-acceptance/v1",
        "state": "running",
        "checks": [],
        "scope": {
            "application": "new venv, local non-editable wheel",
            "dependencies": "explicitly reused from the existing environment",
            "fresh_dependency_restore": False,
            "downloads": False,
            "platform": sys.platform,
            "browser_or_native_ui": False,
        },
    }
    save_summary(output / "summary.json", report)

    def checked(name, command, cwd):
        result = run_check(
            name, [str(x) for x in command], output, cwd=cwd, isolated=True, timeout=900
        )
        report["checks"].append(result)
        save_summary(output / "summary.json", report)
        if result["status"] == "BLOCKED":
            raise PrerequisiteMissing(result.get("reason", name))
        if result["status"] != "PASS":
            raise RuntimeError("Installed check failed: " + name)
        return output / (name + ".log")

    try:
        for module in ("pip", "setuptools", "venv", "PIL", "pydantic"):
            if importlib.util.find_spec(module) is None:
                raise PrerequisiteMissing("Missing local module: " + module)
        roots = dependency_roots()
        from app.composition.bundles import load_production, pack_production, publish_production
        from app.composition.identity import engine_identity
        from app.composition.integration import integration_bytes
        from app.media_runtime import runtime_status

        if not runtime_status()["tools_ready"]:
            raise PrerequisiteMissing("FFmpeg/FFprobe or required encoders are unavailable.")
        identity = engine_identity()
        files = packaging_files(ROOT)
        before = source_manifest(files)
        report["packaging_source_sha256"] = digest(json.dumps(before, sort_keys=True).encode())
        report["packaging_source_files"] = len(before)
        report["build_backend_version"] = version("setuptools")
        report["engine_identity"] = identity
        copied = output / "source"
        copied.mkdir()
        for name, content in files.items():
            target = copied / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        detached = output / "run with spaces"
        detached.mkdir()
        expected_path = detached / "expected-engine.json"
        expected_path.write_text(json.dumps(identity), encoding="utf-8")
        snapshot = load_production(production)
        publish_production(snapshot, output / "input-project")
        pack_production(output / "input-project", detached / "production.zip")
        wheel_dir = output / "wheels"
        wheel_dir.mkdir()
        checked(
            "build-wheel",
            [
                sys.executable,
                "-I",
                "-m",
                "pip",
                "wheel",
                "--no-index",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                wheel_dir,
                copied,
            ],
            detached,
        )
        wheels = list(wheel_dir.glob("*.whl"))
        if len(wheels) != 1:
            raise ValueError("Build must produce exactly one application wheel.")
        report["wheel"] = audit_wheel(wheels[0], files)
        env = output / "venv with spaces"
        checked(
            "create-venv",
            [sys.executable, "-I", "-m", "venv", "--system-site-packages", env],
            detached,
        )
        python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        console = env / ("Scripts/ai-video.exe" if os.name == "nt" else "bin/ai-video")
        site_log = checked(
            "venv-site",
            [python, "-I", "-c", 'import sysconfig; print(sysconfig.get_path("purelib"))'],
            detached,
        )
        site = Path(site_log.read_text().strip()).resolve()
        if env not in site.parents:
            raise ValueError("Venv installation path escaped its prefix.")
        # system-site-packages alone does not inherit packages of a parent venv.
        # Declare those existing roots explicitly; -I ignores ambient PYTHONPATH.
        (site / "_ai_video_acceptance_dependencies.pth").write_text(
            "".join(str(path) + "\n" for path in roots), encoding="utf-8"
        )
        checked(
            "install-wheel",
            [
                python,
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--ignore-installed",
                wheels[0],
            ],
            detached,
        )
        origin_log = checked(
            "installed-origins", [python, "-I", "-c", ORIGIN_PROBE, env, expected_path], detached
        )
        origins = json.loads(origin_log.read_text())
        report["installed_module_origins"] = origins["module_origins"]
        if "app.composition.jobs" not in origins["module_origins"]:
            raise ValueError("Installed job envelope module was not included in the origin audit.")
        if not {"app.composition.scenes", "app.composition.scene_cache"} <= set(
            origins["module_origins"]
        ):
            raise ValueError(
                "Installed scene production modules were not included in the origin audit."
            )
        capabilities_log = checked("installed-capabilities", [console, "capabilities"], detached)
        discovered = json.loads(capabilities_log.read_text())
        if discovered.get("engine_version") != identity["version"]:
            raise ValueError("Installed console command did not report the expected engine.")
        expected_integration = integration_bytes() + b"\n"
        integration_log = checked("installed-integration", [console, "integration"], detached)
        if integration_log.read_bytes() != expected_integration:
            raise ValueError("Installed integration export differs from source identity.")
        repeated_log = checked("installed-integration-repeat", [console, "integration"], output)
        if repeated_log.read_bytes() != expected_integration:
            raise ValueError("Installed integration export depends on working directory.")
        exported_integration = detached / "ai-video-integration.json"
        export_log = checked(
            "installed-integration-export",
            [console, "integration-export", exported_integration],
            detached,
        )
        export_receipt = json.loads(export_log.read_text(encoding="utf-8"))
        if (
            exported_integration.read_bytes() != expected_integration
            or export_receipt.get("overwrote") is not False
        ):
            raise ValueError("Installed integration file export differs from canonical bytes.")
        report["integration"] = {
            "deterministic_source_installed_match": True,
            "working_directory_independent": True,
            "file_export_match": True,
            "sha256": digest(integration_bytes()),
        }
        checked(
            "installed-delivery",
            [console, "deliver", detached / "production.zip", detached / "delivery"],
            detached,
        )
        checked(
            "installed-verify",
            [
                python,
                "-I",
                "-m",
                "app.composition",
                "verify-delivery",
                detached / "delivery",
                "--decode",
                "--require-engine-match",
            ],
            detached,
        )
        source_entry = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from app.composition.__main__ import main; raise SystemExit(main())"
        )
        checked(
            "source-replay",
            [
                sys.executable,
                "-I",
                "-c",
                source_entry,
                copied,
                "render",
                detached / "production.zip",
                detached / "source-replay",
            ],
            detached,
        )
        installed = json.loads((detached / "delivery/render/result/receipt.json").read_bytes())
        replay = json.loads((detached / "source-replay/result/receipt.json").read_bytes())
        if (
            installed["files"]["video.mp4"] != replay["files"]["video.mp4"]
            or installed["composited_rgb_sha256"] != replay["composited_rgb_sha256"]
            or installed["plan_sha256"] != replay["plan_sha256"]
        ):
            raise ValueError("Installed and copied-source productions differ under this toolchain.")
        report["styling"] = accept_styling(checked, console, python, detached, output)
        report["audio_timeline"] = accept_audio_timeline(checked, console, python, detached, output)
        report["footage"] = accept_footage(checked, console, python, detached, output)
        report["job_envelope"] = accept_job_envelope(checked, console, python, detached, output)
        report["scene_iteration"] = accept_scene_iteration(
            checked, console, python, detached, output
        )
        if source_manifest(packaging_files(ROOT)) != before or engine_identity() != identity:
            raise ValueError("Package source changed during installed acceptance.")
        report.update(
            state="passed",
            source_unchanged=True,
            installed_origin_verified=True,
            production=installed["validation"],
            plan_sha256=installed["plan_sha256"],
            video_sha256=installed["files"]["video.mp4"]["sha256"],
            same_toolchain_replay="exact RGB and MP4 match",
        )
        return 0
    except PrerequisiteMissing as error:
        report.update(state="blocked", reason=str(error))
        return 2
    except Exception as error:
        report.update(state="failed", error_type=type(error).__name__, reason=str(error))
        return 1
    except KeyboardInterrupt:
        report.update(state="interrupted")
        return 130
    finally:
        save_summary(output / "summary.json", report)
        print(
            json.dumps(
                {
                    "state": report["state"],
                    "scope": report["scope"],
                    "summary": str(output / "summary.json"),
                },
                indent=2,
            )
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", required=True, type=Path, help="New directory outside the checkout."
    )
    parser.add_argument("--production", type=Path, default=ROOT / "examples/rules/presentation")
    args = parser.parse_args()
    try:
        return accept(args.output.resolve(), args.production)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
