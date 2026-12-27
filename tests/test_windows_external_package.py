"""Adversarial external-media integrity; synthetic fixtures are not native acceptance."""

from __future__ import annotations

import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import windows_external_package as external, windows_package as legacy
from tests import test_windows_package as legacy_tests


package_tree = legacy_tests.package_tree
pe_bytes = legacy_tests.pe_bytes


def refresh(root, manifest):
    owners = {item["path"]: item["owner"] for item in manifest["inventory"]}
    manifest["inventory"] = [
        {
            "path": name,
            "size": path.stat().st_size,
            "sha256": legacy.file_hash(path),
            "owner": owners[name],
        }
        for name, path in legacy.tree_files(root).items()
        if name != legacy.MANIFEST
    ]
    manifest["payload_bytes"] = sum(item["size"] for item in manifest["inventory"])
    for wheel in manifest["components"]["wheels"]:
        wheel["files_sha256"] = legacy.group_hash(manifest["inventory"], wheel["name"])
    manifest["components"]["workbench"]["files_sha256"] = legacy.group_hash(
        manifest["inventory"], "workbench"
    )
    (root / legacy.MANIFEST).write_bytes(legacy.canonical(manifest))


@pytest.fixture
def external_tree(package_tree):
    root, old = package_tree
    manifest = copy.deepcopy(old)
    for name in ("ffmpeg", "ffprobe"):
        (root / "media" / (name + ".exe")).unlink()
        del manifest["components"][name]
    (root / "media").rmdir()
    (root / "metadata/windows-package-v1.schema.json").unlink()
    manifest.update(
        schema=external.SCHEMA,
        windows="Windows 11 x64",
        variant="external-media",
        package_revision=1,
        media=copy.deepcopy(external.MEDIA),
        limitations=external.LIMITATIONS,
    )
    manifest["inventory"] = [
        i
        for i in manifest["inventory"]
        if not i["path"].startswith("media/") and "windows-package-v1" not in i["path"]
    ]

    def put(name, content, owner="support"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        if not any(i["path"] == name for i in manifest["inventory"]):
            manifest["inventory"].append({"path": name, "owner": owner})

    for name, content in external.launchers().items():
        put(name, content)
    put("SETUP.md", b"Use independently reviewed external tools. No release approval.")
    put("metadata/windows-package-v2.schema.json", legacy.canonical(external.package_schema()))
    put(
        "metadata/source.json",
        legacy.canonical(
            {"revision": manifest["source_revision"], "source_sha256": manifest["source_sha256"]}
        ),
    )
    for source, standalone in ((external, "verify_package.py"), (legacy, "windows_package.py")):
        content = Path(source.__file__).read_bytes()
        put(standalone, content)
        put(legacy.SITE + "app/" + Path(source.__file__).name, content, "video-studio")
    refresh(root, manifest)
    return root, manifest


def test_formats_are_strictly_separate(external_tree):
    root, manifest = external_tree
    assert external.verify_package(root)["status"] == "PASS"
    with pytest.raises(ValueError):
        legacy.verify_package(root)
    old = copy.deepcopy(manifest)
    old["schema"] = legacy.SCHEMA
    with pytest.raises(ValueError):
        external.validate_manifest(old)
    assert legacy.package_schema()["properties"]["windows"] == {"const": "Windows 10/11 x64"}
    assert "ffmpeg" in legacy.package_schema()["properties"]["components"]["required"]


def test_v2_schema_and_independent_verifier(external_tree, tmp_path):
    root, _ = external_tree
    source = Path(__file__).resolve().parents[1]
    assert (source / "contracts/windows-package-v2.schema.json").read_bytes() == legacy.canonical(
        external.package_schema()
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(root / "verify_package.py"), str(root)],
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert legacy.read_json(result.stdout)["schema"].endswith("/v2")


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema", legacy.SCHEMA),
        ("variant", "bundled"),
        ("package_revision", True),
        ("package_revision", 2),
        ("signed", True),
        ("windows", "Windows 10/11 x64"),
        ("source_revision", "bad"),
        ("source_sha256", "A" * 64),
        ("unknown", 1),
        ("media", {**external.MEDIA, "ffmpeg_sha256": "0" * 64}),
    ],
)
def test_manifest_cannot_overstate_or_mix_formats(external_tree, field, value):
    root, manifest = external_tree
    manifest[field] = value
    (root / legacy.MANIFEST).write_bytes(legacy.canonical(manifest))
    with pytest.raises(ValueError):
        external.verify_package(root)


@pytest.mark.parametrize("mode", ["missing", "extra", "tampered", "duplicate-json", "noncanonical"])
def test_closed_inventory_and_json(external_tree, mode):
    root, manifest = external_tree
    if mode == "missing":
        (root / "ai-video.cmd").unlink()
    elif mode == "extra":
        (root / "extra.txt").write_text("x")
    elif mode == "tampered":
        (root / "workbench/dist/index.html").write_text("bad")
    elif mode == "duplicate-json":
        (root / legacy.MANIFEST).write_bytes(
            legacy.canonical(manifest).replace(
                b'{"architecture"', b'{"signed":false,"architecture"'
            )
        )
    else:
        (root / legacy.MANIFEST).write_bytes(legacy.canonical(manifest) + b"\n")
    with pytest.raises(ValueError):
        external.verify_package(root)


@pytest.mark.parametrize(
    "name",
    [
        "media/ffmpeg.exe",
        "runtime/ffprobe.exe",
        "workbench/dist/hidden.exe",
        "workbench/dist/image.png",
        legacy.SITE + "app/hidden.dll",
    ],
)
def test_reinventoried_media_and_disguised_executables_rejected(external_tree, name):
    root, manifest = external_tree
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(pe_bytes())
    owner = (
        "video-studio"
        if name.startswith(legacy.SITE)
        else ("workbench" if name.startswith("workbench/") else "python")
    )
    manifest["inventory"].append({"path": name, "owner": owner})
    refresh(root, manifest)
    with pytest.raises(ValueError):
        external.verify_package(root)


@pytest.mark.parametrize(
    "name",
    [
        "ai-video.cmd",
        "ai-video-workbench.cmd",
        "verify-package.cmd",
        "verify_package.py",
        "windows_package.py",
        "metadata/source.json",
        "metadata/windows-package-v2.schema.json",
    ],
)
def test_reinventoried_contract_changes_rejected(external_tree, name):
    root, manifest = external_tree
    target = root / name
    target.write_bytes(target.read_bytes() + b"changed")
    refresh(root, manifest)
    with pytest.raises(ValueError):
        external.verify_package(root)


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "runtime/CON",
        "runtime/x:stream",
        "runtime/x.",
        "runtime\\alias",
        "runtime/\u00e9",
    ],
)
def test_unsafe_inventory_paths(external_tree, name):
    _, manifest = external_tree
    manifest["inventory"][0]["path"] = name
    with pytest.raises(ValueError):
        external.validate_manifest(manifest)


def test_hard_link_alias_rejected(external_tree, tmp_path):
    root, _ = external_tree
    os.link(root / "SETUP.md", tmp_path / "alias")
    with pytest.raises(ValueError, match="hard-link"):
        external.verify_package(root)


def test_manifest_pin_is_required_to_authenticate_expected_content(external_tree):
    root, _ = external_tree
    with pytest.raises(ValueError, match="manifest identity"):
        external.verify_package(root, "0" * 64)


def test_v2_launchers_guard_and_restore_process_environment():
    for name, value in external.launchers().items():
        assert b"setlocal DisableDelayedExpansion" in value
        assert b"AI_VIDEO_REQUIRE_PINNED_MEDIA=1" in value
        assert b'"%~dp0runtime\\python.exe" -I -B' in value
        assert b"setx" not in value and b"%~dp0media" not in value
        assert name in {"ai-video.cmd", "ai-video-workbench.cmd", "verify-package.cmd"}


def test_external_builder_missing_inputs_blocks_before_publication(tmp_path, monkeypatch):
    import argparse
    from types import SimpleNamespace

    from scripts import build_windows_package as builder

    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(
        builder.sys, "getwindowsversion", lambda: SimpleNamespace(build=26300), raising=False
    )
    monkeypatch.setattr(builder.shutil, "which", lambda name: sys.executable)
    args = argparse.Namespace(
        python_version="3.14.6",
        source_revision="a" * 40,
        output=tmp_path / "new-output",
        wheel=tmp_path / "app.whl",
        python_embed=tmp_path / "python.zip",
        wheelhouse=tmp_path / "wheels",
        workbench_dist=tmp_path / "dist",
    )
    with pytest.raises(builder.MissingInput, match="Required local inputs are absent"):
        builder.assemble(args, external_media=True)
    assert not args.output.exists()


def test_external_builder_never_clobbers_existing_output(tmp_path, monkeypatch):
    import argparse
    from types import SimpleNamespace

    from scripts import build_windows_package as builder

    monkeypatch.setattr(builder.sys, "platform", "win32")
    monkeypatch.setattr(
        builder.sys, "getwindowsversion", lambda: SimpleNamespace(build=26300), raising=False
    )
    monkeypatch.setattr(builder.shutil, "which", lambda name: sys.executable)
    wheel, runtime, dist, wheels, output = (
        tmp_path / n for n in ("app.whl", "python.zip", "dist", "wheels", "existing")
    )
    wheel.write_bytes(b"not reached")
    runtime.write_bytes(b"not reached")
    wheels.mkdir()
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("offline")
    (dist / "assets/app.js").write_text("offline")
    output.mkdir()
    marker = output / "keep.txt"
    marker.write_bytes(b"preserve")
    args = argparse.Namespace(
        python_version="3.14.6",
        source_revision="a" * 40,
        output=output,
        wheel=wheel,
        python_embed=runtime,
        wheelhouse=wheels,
        workbench_dist=dist,
    )
    with pytest.raises(ValueError, match="NEW directory"):
        builder.assemble(args, external_media=True)
    assert marker.read_bytes() == b"preserve"
    assert list(output.iterdir()) == [marker]


def test_required_media_refuses_before_any_subprocess(monkeypatch):
    from app import media_runtime, media_selection

    monkeypatch.delenv(media_selection.CONFIG_ENV, raising=False)
    monkeypatch.setenv(media_selection.REQUIRED_ENV, "1")

    def forbidden(*args, **kwargs):
        pytest.fail("Unconfigured media launched a subprocess")

    monkeypatch.setattr(media_runtime.subprocess, "Popen", forbidden)
    with pytest.raises(media_runtime.MediaError, match="AI_VIDEO_MEDIA_CONFIG"):
        media_runtime.run_tool(["ffmpeg", "-version"])


def test_owned_fixture_never_falls_back_without_explicit_selection(tmp_path, monkeypatch):
    from scripts.windows_package_fixture import prepare

    from app import media_selection

    monkeypatch.delenv(media_selection.CONFIG_ENV, raising=False)
    monkeypatch.delenv(media_selection.REQUIRED_ENV, raising=False)
    destination = tmp_path / "not created"
    with pytest.raises(ValueError, match="verified external selection"):
        prepare(destination, None, seconds=6)
    assert not destination.exists()


def test_owned_fixture_uses_selected_external_ffmpeg(tmp_path, monkeypatch):
    import shutil

    from scripts.windows_package_fixture import prepare

    from app import media_selection

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("Local approved media needed for fixture generation")
    monkeypatch.setattr(
        media_selection,
        "configured_media",
        lambda: {"ffmpeg": (Path(ffmpeg), "0" * 64)},
    )
    destination = tmp_path / "external media fixture"
    result = prepare(destination, None, seconds=6)
    assert result["duration_seconds"] == 6
    assert (destination / "footage/owned.mp4").stat().st_size > 0
