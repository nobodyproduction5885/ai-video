"""Package integrity is independent of an installed engine or provisioned binaries."""

from __future__ import annotations

import base64
import csv
import io
import json
import shutil
import stat
import struct
import sys
import zipfile
from pathlib import Path

import pytest
from scripts import audit_windows_redistribution as redistribution

from app import windows_package as package


def pe_bytes():
    data = bytearray(512)
    data[:2] = b"MZ"
    data[60:64] = (128).to_bytes(4, "little")
    data[128:134] = b"PE\0\0\x64\x86"
    return bytes(data)


@pytest.fixture
def package_tree(tmp_path):
    """Text/synthetic integrity fixture, explicitly NOT an executable Windows runtime."""
    root = tmp_path / "synthetic package with spaces"
    root.mkdir()
    owners = {}

    def put(name, data, owner):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        owners[name] = owner

    python_version = "3.14.6"
    put("runtime/python.exe", pe_bytes(), "python")
    put("runtime/python314.zip", b"synthetic-stdlib", "python")
    put("runtime/python314._pth", b"python314.zip\n.\nLib/site-packages\n", "python")
    put(package.SITE + "app/__init__.py", b"# synthetic app", "video-studio")
    engine_files = {"__init__.py": package.digest(b"# synthetic app")}
    engine = {
        "version": "0.12.0",
        "files": engine_files,
        "source_sha256": package.digest(package.canonical(engine_files)[:-1]),
    }
    put("metadata/integration.json", package.canonical({"engine": engine}), "support")
    put(
        "metadata/windows-package-v1.schema.json",
        package.canonical(package.package_schema()),
        "support",
    )
    from scripts.build_windows_package import launchers

    for name, data in launchers().items():
        put(name, data, "support")
    put("verify_package.py", b"# synthetic verifier", "support")
    put("workbench/dist/index.html", b"<html>synthetic</html>", "workbench")
    components = {}
    for name in ("ffmpeg", "ffprobe"):
        put("media/" + name + ".exe", pe_bytes(), name)
        components[name] = {
            "input": package.artifact(root / "media" / (name + ".exe")),
            "version_line": name + " version synthetic",
        }
    wheels = []
    for name in sorted(package.RUNTIME_NAMES):
        version = "0.12.0" if name == "video-studio" else "1.0.0"
        metadata = package.SITE + name.replace("-", "_") + "-" + version + ".dist-info/METADATA"
        put(metadata, f"Name: {name}\nVersion: {version}\n".encode(), name)
        wheels.append(
            {
                "name": name,
                "version": version,
                "metadata": metadata,
                "input": {"filename": name + ".whl", "size": 1, "sha256": "0" * 64},
            }
        )
    inventory = [
        {
            "path": name,
            "size": path.stat().st_size,
            "sha256": package.file_hash(path),
            "owner": owners[name],
        }
        for name, path in package.tree_files(root).items()
    ]
    for wheel in wheels:
        wheel["files_sha256"] = package.group_hash(inventory, wheel["name"])
    components.update(
        {
            "python": {
                "version": python_version,
                "input": {
                    "filename": "python-3.14.6-embed-amd64.zip",
                    "size": 1,
                    "sha256": "0" * 64,
                },
                "pth": "runtime/python314._pth",
                "executable_sha256": package.digest(pe_bytes()),
                "stdlib_sha256": package.digest(b"synthetic-stdlib"),
            },
            "wheels": wheels,
            "workbench": {
                "version": "0.1.0",
                "node": "24.18.0",
                "pnpm": "10.24.0",
                "files_sha256": package.group_hash(inventory, "workbench"),
            },
        }
    )
    manifest = {
        "schema": package.SCHEMA,
        "product": "ai-video",
        "version": "0.12.0",
        "architecture": "x64",
        "windows": "Windows 10/11 x64",
        "signed": False,
        "source_revision": "1" * 40,
        "source_sha256": "2" * 64,
        "engine": engine,
        "integration_sha256": package.file_hash(root / "metadata/integration.json"),
        "components": components,
        "inventory": inventory,
        "payload_bytes": sum(item["size"] for item in inventory),
        "limitations": package.LIMITATIONS,
    }
    (root / package.MANIFEST).write_bytes(package.canonical(manifest))
    return root, manifest


def test_full_synthetic_inventory_verifies_without_engine_imports(package_tree):
    root, manifest = package_tree
    result = package.verify_package(root)
    assert result["status"] == "PASS" and result["signed"] is False
    assert result["files"] == len(manifest["inventory"])
    assert result["manifest_sha256"] == package.file_hash(root / package.MANIFEST)


@pytest.mark.parametrize(
    "change", ["missing", "additional", "same-size-tamper", "size", "empty-dir"]
)
def test_closed_inventory_rejects_tampering(package_tree, change):
    root, _ = package_tree
    target = root / "workbench/dist/index.html"
    if change == "missing":
        target.unlink()
    elif change == "additional":
        (root / "extra.txt").write_bytes(b"unowned")
    elif change == "same-size-tamper":
        target.write_bytes(b"x" * target.stat().st_size)
    elif change == "size":
        target.write_bytes(b"different size")
    else:
        (root / "unowned").mkdir()
    with pytest.raises(ValueError):
        package.verify_package(root)


@pytest.mark.parametrize(
    "change",
    [
        "schema",
        "version",
        "signed",
        "unknown",
        "inventory-case",
        "payload-size",
        "component-hash",
        "python-version",
        "wheel-version",
        "engine",
        "integration",
        "canonical",
        "manifest-pin",
    ],
)
def test_manifest_and_component_mismatches_fail(package_tree, change):
    root, manifest = package_tree
    if change == "schema":
        manifest["schema"] = "ai-video-windows-package/v2"
    elif change == "version":
        manifest["version"] = "1.0.0"
    elif change == "signed":
        manifest["signed"] = True
    elif change == "unknown":
        manifest["unknown"] = 1
    elif change == "inventory-case":
        manifest["inventory"].append({**manifest["inventory"][0], "path": "AI-VIDEO.CMD"})
    elif change == "payload-size":
        manifest["payload_bytes"] += 1
    elif change == "component-hash":
        manifest["components"]["ffmpeg"]["input"]["sha256"] = "0" * 64
    elif change == "python-version":
        manifest["components"]["python"]["version"] = "3.13.0"
    elif change == "wheel-version":
        manifest["components"]["wheels"][0]["version"] = "9.0.0"
    elif change == "engine":
        manifest["engine"]["source_sha256"] = "0" * 64
    elif change == "integration":
        manifest["integration_sha256"] = "0" * 64
    data = package.canonical(manifest)
    if change == "canonical":
        data += b" "
    (root / package.MANIFEST).write_bytes(data)
    with pytest.raises(ValueError):
        package.verify_package(root, "0" * 64 if change == "manifest-pin" else None)


def make_wheel(path, extra=None):
    name = "pillow-1.0.0.dist-info/"
    files = {
        name + "METADATA": b"Name: Pillow\nVersion: 1.0.0\n",
        name + "WHEEL": b"Wheel-Version: 1.0\n",
        "PIL/__init__.py": b"# owned",
    }
    files.update(extra or {})
    record = io.StringIO(newline="")
    writer = csv.writer(record)
    for filename, data in files.items():
        sha = base64.urlsafe_b64encode(bytes.fromhex(package.digest(data))).decode().rstrip("=")
        writer.writerow([filename, "sha256=" + sha, len(data)])
    writer.writerow([name + "RECORD", "", ""])
    files[name + "RECORD"] = record.getvalue().encode()
    with zipfile.ZipFile(path, "w") as archive:
        for filename, data in files.items():
            archive.writestr(filename, data)


def test_wheel_record_verified_before_installation(tmp_path):
    from scripts.build_windows_package import inspect_wheel

    wheel = tmp_path / "pillow.whl"
    make_wheel(wheel)
    info, payload = inspect_wheel(wheel)
    assert info["name"] == "pillow"
    assert payload["PIL/__init__.py"] == b"# owned"
    bad = tmp_path / "bad.whl"
    with zipfile.ZipFile(bad, "w") as archive:
        for name, data in payload.items():
            archive.writestr(name, b"# tampered" if name == "PIL/__init__.py" else data)
    with pytest.raises(ValueError, match="RECORD"):
        inspect_wheel(bad)


@pytest.mark.parametrize(
    "name", ["host.pth", "sitecustomize.py", "usercustomize.py", "thing.data/scripts/run"]
)
def test_wheel_rejects_startup_hooks_and_unimplemented_relocation(tmp_path, name):
    from scripts.build_windows_package import inspect_wheel

    wheel = tmp_path / "pillow.whl"
    make_wheel(wheel, {name: b"bad"})
    with pytest.raises(ValueError, match="startup hook|relocation"):
        inspect_wheel(wheel)


def test_wheel_share_data_is_owned_and_record_is_relocated(tmp_path):
    from scripts.build_windows_package import inspect_wheel, installed_payload

    wheel = tmp_path / "pillow.whl"
    make_wheel(wheel, {"pillow-1.0.0.data/data/share/man/man1/example.1": b"owned manual"})
    info, files = inspect_wheel(wheel)
    payload = installed_payload(info, files)
    assert payload["runtime/share/man/man1/example.1"] == b"owned manual"
    record = payload[package.SITE + "pillow-1.0.0.dist-info/RECORD"]
    assert b"../../share/man/man1/example.1,sha256=" in record
    assert b".data/" not in record


def test_wheel_relocation_cannot_alias_existing_module(tmp_path):
    from scripts.build_windows_package import inspect_wheel

    wheel = tmp_path / "pillow.whl"
    make_wheel(wheel, {"pillow-1.0.0.data/purelib/PIL/__init__.py": b"collision"})
    with pytest.raises(ValueError, match="collision|colliding"):
        inspect_wheel(wheel)


def test_offline_resolver_rejects_url_metadata_before_subprocess(tmp_path, monkeypatch):
    from scripts import build_windows_package as builder

    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    wheel = wheelhouse / "pillow.whl"
    make_wheel(
        wheel,
        {
            "pillow-1.0.0.dist-info/METADATA": (
                b"Name: Pillow\nVersion: 1.0.0\n"
                b"Requires-Dist: unsafe @ https://invalid.example/x.whl\n"
            )
        },
    )

    def unexpected(*args, **kwargs):
        pytest.fail("Direct dependency URL reached a subprocess")

    monkeypatch.setattr(builder, "run", unexpected)
    with pytest.raises(ValueError, match="direct URLs"):
        builder.resolve_wheels(wheel, wheelhouse, "3.14.6", tmp_path)


def test_launchers_and_sanitized_environment_are_package_relative(tmp_path, monkeypatch):
    from scripts.build_windows_package import isolated_environment, launchers

    monkeypatch.setenv("PYTHONPATH", "outside")
    monkeypatch.setenv("PATH", "host-tools")
    environment = isolated_environment(tmp_path)
    assert "PYTHONPATH" not in environment
    assert "host-tools" not in environment["PATH"]
    for data in launchers().values():
        assert b"setlocal DisableDelayedExpansion" in data
        assert b'"%~dp0runtime\\python.exe" -I -B ' in data
        assert b"setx" not in data.lower()
    assert b'--dist "%~dp0workbench\\dist"' in launchers()["ai-video-workbench.cmd"]


@pytest.mark.parametrize(
    "name",
    [
        "/escape",
        "../escape",
        "a/../b",
        "C:/escape",
        "a\\b",
        "a//b",
        "a/./b",
        "NUL.txt",
        "con",
        "a:stream",
        "trailing.",
        "trailing ",
        "a\x00b",
        "a\nb",
    ],
)
def test_windows_paths_fail_closed(name):
    with pytest.raises(ValueError):
        package.safe_name(name)


@pytest.mark.parametrize("names", [["A/x", "a/y"], ["a", "a/b"], ["a", "A"]])
def test_windows_aliases_and_file_directory_collisions(names):
    with pytest.raises(ValueError):
        package.validate_names(names)


def test_archive_validation_precedes_extraction(tmp_path):
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("good", "good")
        stream.writestr("../escape", "bad")
    output = tmp_path / "output"
    with pytest.raises(ValueError):
        package.extract_zip(archive, output)
    assert not output.exists()
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("kind", ["symlink", "duplicate", "case", "oversized"])
def test_archive_rejects_special_members(tmp_path, kind, monkeypatch):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        if kind == "symlink":
            info = zipfile.ZipInfo("linked")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            stream.writestr(info, "outside")
        else:
            stream.writestr("file", "content")
            if kind == "duplicate":
                with pytest.warns(UserWarning):
                    stream.writestr("file", "second")
            elif kind == "case":
                stream.writestr("FILE", "second")
            else:
                monkeypatch.setattr(package, "MAX_BYTES", 2)
    with pytest.raises(ValueError):
        package.extract_zip(archive, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_schema_snapshot_is_runtime_schema():
    root = Path(__file__).resolve().parents[1]
    assert (root / "contracts/windows-package-v1.schema.json").read_bytes() == package.canonical(
        package.package_schema()
    )


def test_canonical_json_rejects_duplicates_and_nonfinite_numbers():
    for data in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}'):
        with pytest.raises(ValueError):
            package.read_json(data)


def test_deterministic_zip_and_no_clobber(tmp_path):
    root = tmp_path / "payload"
    root.mkdir()
    (root / "z").write_bytes(b"last")
    (root / "a").write_bytes(b"first")
    first, second = tmp_path / "one.zip", tmp_path / "two.zip"
    package.write_zip(root, first)
    package.write_zip(root, second)
    assert first.read_bytes() == second.read_bytes()
    with pytest.raises(FileExistsError):
        package.write_zip(root, first)


def test_pe_header_requires_amd64(tmp_path):
    path = tmp_path / "binary.exe"
    data = bytearray(512)
    data[:2] = b"MZ"
    data[60:64] = (128).to_bytes(4, "little")
    data[128:132] = b"PE\0\0"
    data[132:134] = (0x8664).to_bytes(2, "little")
    path.write_bytes(data)
    package.require_x64_pe(path)
    data[132:134] = (0x14C).to_bytes(2, "little")
    path.write_bytes(data)
    with pytest.raises(ValueError, match="x64"):
        package.require_x64_pe(path)


def test_strict_schema_rejects_unknown_fields_and_bool_sizes():
    schema = package.package_schema()["$defs"]["artifact"]
    valid = {"filename": "input.whl", "size": 1, "sha256": "0" * 64}
    package.validate_value(valid, schema, package.package_schema())
    for changed in ({**valid, "extra": 1}, {**valid, "size": True}, {**valid, "sha256": "no"}):
        with pytest.raises(ValueError):
            package.validate_value(changed, schema, package.package_schema())


def test_manifest_wrong_schema_version_and_signed_status():
    # Shape failure must be rejected before any files or runtime code are touched.
    for value in ({}, {"schema": "ai-video-windows-package/v2"}, {"signed": True}):
        with pytest.raises(ValueError):
            package.validate_manifest(value)


def test_inventory_rejects_linked_root(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "sentinel").write_bytes(b"keep")
    linked = tmp_path / "linked"
    if __import__("sys").platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(linked))
    else:
        linked.symlink_to(target, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match="reparse|link"):
            package.tree_files(linked)
        assert (target / "sentinel").read_bytes() == b"keep"
    finally:
        if linked.is_symlink():
            linked.unlink()
        else:
            linked.rmdir()


def test_missing_inputs_block_before_allocating_output(tmp_path):
    import argparse

    from scripts.build_windows_package import MissingInput, assemble

    args = argparse.Namespace(
        python_version="3.14.6", source_revision="0" * 40, output=tmp_path / "unpublished"
    )
    for name in ("wheel", "python_embed", "ffmpeg", "ffprobe", "wheelhouse", "workbench_dist"):
        setattr(args, name, tmp_path / name)
    with pytest.raises(MissingInput):
        assemble(args)
    assert not args.output.exists()


def test_extraction_crc_failure_does_not_publish_partial_tree(tmp_path):
    archive = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as stream:
        stream.writestr("file", b"unique payload bytes")
    archive.write_bytes(
        archive.read_bytes().replace(b"unique payload bytes", b"broken payload bytes")
    )
    target = tmp_path / "unpublished"
    with pytest.raises(zipfile.BadZipFile):
        package.extract_zip(archive, target)
    assert not target.exists()


def test_archive_does_not_clobber_existing_destination(tmp_path):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("file", b"new")
    destination = tmp_path / "existing"
    destination.mkdir()
    sentinel = destination / "file"
    sentinel.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        package.extract_zip(archive, destination)
    assert sentinel.read_bytes() == b"keep"


def test_long_form_fixture_compiles_owned_1080p_72_second_inputs(tmp_path):
    from scripts.windows_package_fixture import prepare

    from app.composition.compiler import check_compile, compile_authoring
    from app.composition.render import production_inputs

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or shutil.which("ffprobe") is None:
        if __import__("os").environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail("Required local media tools are absent")
        pytest.skip("Local media tools required for fixture compilation")
    source = tmp_path / "owned source"
    details = prepare(source, Path(ffmpeg))
    before = {n: package.file_hash(p) for n, p in package.tree_files(source).items()}
    assert details["duration_seconds"] == 72 and details["frames"] == 864
    checked = check_compile(source)
    compiled = tmp_path / "compiled"
    assert compile_authoring(source, compiled) == checked
    plan, _, _, compositor, _ = production_inputs(compiled)
    try:
        assert (plan.width, plan.height, plan.fps) == (1920, 1080, 12)
        assert len(plan.scenes) == 3 and sum(scene.frames for scene in plan.scenes) == 864
        with compositor.frame(0, 12) as frame:
            assert frame.size == (1920, 1080)
    finally:
        compositor.close()
    assert {n: package.file_hash(p) for n, p in package.tree_files(source).items()} == before
    assert not list(compiled.rglob("*.mp4")), "Supplied footage is compile-time only"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command launchers")
def test_workbench_driver_on_development_host_is_not_package_acceptance(tmp_path):
    """Qualify HTTP orchestration using the installed checkout; no embeddable claim."""
    from scripts.accept_windows_package import Runner, packaged_workbench

    source_root = Path(__file__).resolve().parents[1]
    dist = source_root / "workbench/dist"
    if not (dist / "index.html").is_file():
        pytest.skip("Build Workbench before exercising the development-host driver")
    output = tmp_path / "driver evidence"
    output.mkdir()
    root = tmp_path / "development host harness"
    root.mkdir()
    shutil.copytree(dist, root / "workbench/dist")
    (root / "media").mkdir()
    # References to installed development tools are confined to this test harness.
    # The shipping builder never copies a host installation or generates these launchers.
    media = Path(shutil.which("ffmpeg") or "missing").parent
    for filename, module in (
        ("ai-video.cmd", "app.composition"),
        ("ai-video-workbench.cmd", "app.workbench"),
    ):
        body = (
            f'@echo off\nsetlocal\nset "PATH={media};%PATH%"\n'
            f'"{sys.executable}" -I -B -u -m {module} %*'
        )
        if module == "app.workbench":
            body += ' --dist "%~dp0workbench\\dist"'
        (root / filename).write_text(body + "\nexit /b %errorlevel%\n", encoding="utf-8")
    source = output / "authoring"
    shutil.copytree(source_root / "examples/authoring/brand-cards", source)
    report = {"checks": []}
    result = packaged_workbench(Runner(output, root, report), source)
    assert result["status"] == "PASS"
    assert result["browser_native"] == "NOT RUN"
    assert result["cancel"] and result["export_reopen"] and result["source_preserved"]


def test_package_acceptance_missing_zip_is_blocked(tmp_path):
    from scripts.accept_windows_package import accept

    output = tmp_path / "evidence"
    assert accept(tmp_path / "missing.zip", output) == 2
    report = package.read_json((output / "summary.json").read_bytes())
    assert report["state"] == "blocked"
    assert report["counts"]["PASS"] == 0


def test_semantic_comparison_reports_mp4_separately():
    from scripts.accept_windows_package import compare_semantics

    first = {
        "plan_sha256": "plan",
        "composited_rgb_sha256": "rgb",
        "audio_hash": "audio",
        "files": {"video.mp4": "first"},
    }
    second = {**first, "files": {"video.mp4": "second"}}
    assert compare_semantics(first, second)["mp4_bytes_equal"] is False
    with pytest.raises(ValueError):
        compare_semantics(first, {**second, "audio_hash": "changed"})


def test_redistribution_audit_is_read_only_and_never_approves(package_tree):
    root, _ = package_tree
    pinned = package.file_hash(root / package.MANIFEST)
    before = {name: package.file_hash(path) for name, path in package.tree_files(root).items()}
    report = redistribution.audit_package(root, pinned)
    assert report["schema"] == "ai-video-redistribution-audit/v1"
    assert report["status"] == "COLLECTED"
    assert report["redistribution_approval"] == "NOT_DETERMINED"
    assert len(report["wheels"]) == 8
    assert report["license_named_inventory"] == []
    assert any(item.startswith("NO_LICENSE_NAMED_FILE") for item in report["unresolved"])
    assert report["media"][0]["evidence"] == "UNKNOWN"
    after = {name: package.file_hash(path) for name, path in package.tree_files(root).items()}
    assert after == before


def test_redistribution_audit_recognizes_exact_notice_names():
    assert redistribution.is_notice_path("runtime/LICENSE.txt")
    assert redistribution.is_notice_path("a.dist-info/licenses/LICENSE.external")
    assert redistribution.is_notice_path("a/NOTICE.md")
    assert not redistribution.is_notice_path("a/license_reader.py")
    assert not redistribution.is_notice_path("a/licensed-video.mp4")
    assert redistribution.is_notice_path("a/LICENSE_MIT.txt")
    assert redistribution.is_notice_path("a/Copying")


@pytest.mark.parametrize(
    "filename",
    [
        "license-reader.py",
        "NOTICE.md.py",
        "LICENSE.ts",
        "NOTICE.js",
        "COPYING.exe",
        "LICENSE.dll",
        "LICENSE.mp4",
        "copyright.png",
    ],
)
def test_redistribution_audit_rejects_code_and_media_lookalikes(filename):
    assert not redistribution.is_notice_path("vendor/" + filename)


def test_redistribution_audit_bounded_metadata(tmp_path):
    metadata = tmp_path / "METADATA"
    metadata.write_text(
        "Name: video-studio\nVersion: 0.12.0\nLicense-Expression: MIT\n"
        "License-File: LICENSE\n\nA long description\n",
        encoding="utf-8",
    )
    value = redistribution.wheel_license_headers(metadata)
    assert value == {"declaration": "MIT", "declared_files": ["LICENSE"]}
    metadata.write_bytes(b"x" * (redistribution.MAX_METADATA_BYTES + 1))
    with pytest.raises(ValueError, match="oversized"):
        redistribution.wheel_license_headers(metadata)


def _synthetic_redistribution_facts(manifest, pinned):
    return {
        "Schema": "ai-video-redistribution-facts/v1",
        "PackageManifestSha256": pinned,
        "PackageSourceRevision": manifest["source_revision"],
        "PackageModified": False,
        "Media": [
            {
                "Name": name,
                "Sha256": manifest["components"][name]["input"]["sha256"],
                "VersionText": (
                    manifest["components"][name]["version_line"]
                    + "\nconfiguration: --enable-gpl --enable-version3 --enable-libx264"
                ),
                "LicenseText": "GNU General Public License, either version 3 of the License",
            }
            for name in ("ffmpeg", "ffprobe")
        ],
    }


def test_redistribution_audit_binds_gpl_evidence_to_binary_hashes(package_tree):
    root, manifest = package_tree
    pinned = package.file_hash(root / package.MANIFEST)
    report = redistribution.audit_package(
        root, pinned, _synthetic_redistribution_facts(manifest, pinned)
    )
    assert [item["name"] for item in report["media"]] == ["ffmpeg", "ffprobe"]
    assert all(item["evidence"] == "BOUND_TO_MANIFEST" for item in report["media"])
    assert all(item["gpl_version_3_text_observed"] for item in report["media"])
    assert all(all(item["reported_flags"].values()) for item in report["media"])
    assert report["redistribution_approval"] == "NOT_DETERMINED"


@pytest.mark.parametrize("tamper", ["manifest", "source", "binary", "duplicate"])
def test_redistribution_audit_rejects_unbound_or_duplicate_media(package_tree, tamper):
    root, manifest = package_tree
    pinned = package.file_hash(root / package.MANIFEST)
    facts = _synthetic_redistribution_facts(manifest, pinned)
    if tamper == "manifest":
        facts["PackageManifestSha256"] = "0" * 64
    elif tamper == "source":
        facts["PackageSourceRevision"] = "9" * 40
    elif tamper == "binary":
        facts["Media"][0]["Sha256"] = "0" * 64
    else:
        facts["Media"][1]["Name"] = "ffmpeg"
    with pytest.raises(ValueError):
        redistribution.audit_package(root, pinned, facts)


def test_redistribution_audit_rejects_tampered_package(package_tree):
    root, _ = package_tree
    pinned = package.file_hash(root / package.MANIFEST)
    (root / "workbench/dist/index.html").write_bytes(b"tampered")
    with pytest.raises(ValueError):
        redistribution.audit_package(root, pinned)


def _supplier_fixture_zip(tmp_path, package_root, *, variant="valid"):
    archive = tmp_path / "reviewed-vendor.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as stream:
        stream.writestr(
            "ffmpeg-9.0-full_build/bin/ffmpeg.exe",
            (package_root / "media/ffmpeg.exe").read_bytes(),
        )
        if variant != "missing":
            probe = (package_root / "media/ffprobe.exe").read_bytes()
            stream.writestr(
                "ffmpeg-9.0-full_build/bin/ffprobe.exe",
                b"tampered" if variant == "tampered" else probe,
            )
        if variant == "duplicate":
            stream.writestr(
                "other/bin/ffmpeg.exe", (package_root / "media/ffmpeg.exe").read_bytes()
            )
    return archive


def test_redistribution_audit_matches_explicit_supplier_archive_without_approval(
    tmp_path, package_tree
):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    before_manifest = package.file_hash(root / package.MANIFEST)
    before_archive = package.file_hash(archive)
    observed = redistribution.audit_package(
        root,
        before_manifest,
        supplier_archive=archive,
        expected_supplier_sha256=before_archive,
    )
    assert observed["status"] == "COLLECTED"
    assert observed["redistribution_approval"] == "NOT_DETERMINED"
    assert observed["supplier_archive"] == {
        "evidence": "CALLER_PINNED_BINARY_MATCH",
        "archive_sha256": before_archive,
        "media_sha256": {
            "ffmpeg": package.file_hash(root / "media/ffmpeg.exe"),
            "ffprobe": package.file_hash(root / "media/ffprobe.exe"),
        },
        "corresponding_source": "NOT_VERIFIED",
        "redistribution_approval": "NOT_DETERMINED",
    }
    assert package.file_hash(root / package.MANIFEST) == before_manifest
    assert package.file_hash(archive) == before_archive
    assert not (tmp_path / "ffmpeg-9.0-full_build").exists()


@pytest.mark.parametrize("variant", ["tampered", "duplicate", "missing"])
def test_redistribution_audit_refuses_unmatched_supplier_media(tmp_path, package_tree, variant):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root, variant=variant)
    with pytest.raises(ValueError, match="[Ss]upplier"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=archive,
            expected_supplier_sha256=package.file_hash(archive),
        )


def test_redistribution_audit_refuses_unreviewed_archive_hash(tmp_path, package_tree):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    with pytest.raises(ValueError, match="reviewed SHA-256"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=archive,
            expected_supplier_sha256="0" * 64,
        )


@pytest.mark.parametrize("archive_only", [True, False])
def test_redistribution_audit_requires_supplier_archive_and_pin_together(
    tmp_path, package_tree, archive_only
):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    with pytest.raises(ValueError, match="must be supplied together"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=archive if archive_only else None,
            expected_supplier_sha256=None if archive_only else package.file_hash(archive),
        )


def test_redistribution_audit_refuses_invalid_supplier_zip_without_extraction(
    tmp_path, package_tree
):
    root, _ = package_tree
    bogus = tmp_path / "bogus-supplier.zip"
    bogus.write_bytes(b"not a ZIP")
    before_files = sorted(path.name for path in tmp_path.iterdir())
    with pytest.raises(ValueError, match="Supplier archive"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=bogus,
            expected_supplier_sha256=package.file_hash(bogus),
        )
    assert sorted(path.name for path in tmp_path.iterdir()) == before_files


def test_redistribution_audit_refuses_linked_supplier_member(tmp_path, package_tree):
    root, _ = package_tree
    archive = tmp_path / "linked-supplier.zip"
    linked = zipfile.ZipInfo("ffmpeg-9.0-full_build/bin/ffmpeg.exe")
    linked.create_system = 3
    linked.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr(linked, b"untrusted-link")
        stream.writestr(
            "ffmpeg-9.0-full_build/bin/ffprobe.exe",
            (root / "media/ffprobe.exe").read_bytes(),
        )
    with pytest.raises(ValueError, match="Supplier archive has invalid members"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=archive,
            expected_supplier_sha256=package.file_hash(archive),
        )


def test_redistribution_audit_enforces_supplier_member_budget(tmp_path, package_tree, monkeypatch):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    monkeypatch.setattr(redistribution, "MAX_SUPPLIER_MEDIA_BYTES", 1)
    with pytest.raises(ValueError, match="Invalid supplier media member"):
        redistribution.audit_package(
            root,
            package.file_hash(root / package.MANIFEST),
            supplier_archive=archive,
            expected_supplier_sha256=package.file_hash(archive),
        )


@pytest.mark.parametrize(
    "extra_name",
    [
        "../bin/ffmpeg.exe",
        "ffmpeg-9.0-full_build/bin/FFMPEG.EXE",
        "ffmpeg-9.0-full_build/bin/./ffmpeg.exe",
        "ffmpeg-9.0-full_build\\bin\\ffmpeg.exe",
        "ffmpeg-9.0-full_build/bin/ffmpeg.exe/child",
        "ffmpeg-9.0-full_build/bin/ffmpeg.exe/",
        "nested/other/bin/ffmpeg.exe",
        "other/bin/FFMPEG.EXE",
        "CON/bin/extra.txt",
        "release./bin/extra.txt",
    ],
)
def test_supplier_archive_refuses_unsafe_or_colliding_members(tmp_path, package_tree, extra_name):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    with zipfile.ZipFile(archive, "a") as stream:
        # ZipInfo normalizes native separators on Windows; preserve the malicious
        # archive spelling in both headers rather than merely testing a duplicate.
        stream.writestr(extra_name.replace("\\", "!"), b"ambiguous")
    if "\\" in extra_name:
        archive.write_bytes(
            archive.read_bytes().replace(
                extra_name.replace("\\", "!").encode(), extra_name.encode()
            )
        )
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


def test_supplier_archive_refuses_exact_duplicate(tmp_path, package_tree):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    with zipfile.ZipFile(archive, "a") as stream, pytest.warns(UserWarning, match="Duplicate"):
        stream.writestr("ffmpeg-9.0-full_build/bin/ffmpeg.exe", b"ambiguous")
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


def test_supplier_archive_refuses_nul_truncated_name(tmp_path, package_tree):
    root, manifest = package_tree
    archive = tmp_path / "nul-supplier.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("bin/ffmpeg.exe.bad", (root / "media/ffmpeg.exe").read_bytes())
        stream.writestr("bin/ffprobe.exe", (root / "media/ffprobe.exe").read_bytes())
    archive.write_bytes(archive.read_bytes().replace(b"ffmpeg.exe.bad", b"ffmpeg.exe\x00bad"))
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


def test_supplier_archive_requires_one_media_directory(tmp_path, package_tree):
    root, manifest = package_tree
    archive = tmp_path / "split-supplier.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("first/bin/ffmpeg.exe", (root / "media/ffmpeg.exe").read_bytes())
        stream.writestr("second/bin/ffprobe.exe", (root / "media/ffprobe.exe").read_bytes())
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


@pytest.mark.parametrize("attribute", ["reparse", "encrypted", "special", "directory"])
def test_supplier_archive_refuses_unsafe_member_attributes(tmp_path, package_tree, attribute):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    data = bytearray(archive.read_bytes())
    central = data.index(b"PK\x01\x02")
    if attribute == "encrypted":
        for offset in (6, central + 8):
            flags = struct.unpack_from("<H", data, offset)[0]
            struct.pack_into("<H", data, offset, flags | 1)
    else:
        flags = struct.unpack_from("<I", data, central + 38)[0]
        if attribute in {"reparse", "directory"}:
            flags |= 0x400 if attribute == "reparse" else 0x10
        else:
            flags = (stat.S_IFIFO | 0o600) << 16
        struct.pack_into("<I", data, central + 38, flags)
    archive.write_bytes(data)
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


@pytest.mark.parametrize("corruption", ["deflate", "crc", "truncated"])
def test_supplier_archive_corruption_is_structured_cli_failure(
    tmp_path, package_tree, capsys, corruption
):
    root, _ = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    data = bytearray(archive.read_bytes())
    central = data.index(b"PK\x01\x02")
    if corruption == "deflate":
        name_size, extra_size = struct.unpack_from("<HH", data, 26)
        data[30 + name_size + extra_size] = 0xFF  # Reserved DEFLATE block type.
    elif corruption == "crc":
        for offset in (14, central + 16):
            crc = struct.unpack_from("<I", data, offset)[0]
            struct.pack_into("<I", data, offset, crc ^ 1)
    else:
        del data[-22:]
    archive.write_bytes(data)
    assert (
        redistribution.main(
            [
                "--package",
                str(root),
                "--expected-manifest-sha256",
                package.file_hash(root / package.MANIFEST),
                "--supplier-archive",
                str(archive),
                "--expected-supplier-sha256",
                package.file_hash(archive),
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["status"] == "FAIL"


@pytest.mark.parametrize(
    "limit", ["MAX_SUPPLIER_ARCHIVE_BYTES", "MAX_SUPPLIER_ARCHIVE_ENTRIES", "MAX_BYTES"]
)
def test_supplier_archive_enforces_archive_budgets(tmp_path, package_tree, monkeypatch, limit):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    monkeypatch.setattr(redistribution, limit, 1)
    with pytest.raises(ValueError, match="[Ss]upplier"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)


def test_supplier_archive_detects_mutation_during_comparison(tmp_path, package_tree, monkeypatch):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    pinned = package.file_hash(archive)
    original_open = zipfile.ZipFile.open
    changed = False

    def mutate_then_open(self, *args, **kwargs):
        nonlocal changed
        if not changed:
            with archive.open("ab") as stream:
                stream.write(b"changed after initial hash")
            changed = True
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", mutate_then_open)
    with pytest.raises(ValueError, match="Supplier"):
        redistribution.verify_supplier_archive(archive, pinned, manifest)


def test_supplier_options_preserve_original_audit_result_and_all_inputs(tmp_path, package_tree):
    root, manifest = package_tree
    pinned = package.file_hash(root / package.MANIFEST)
    facts = _synthetic_redistribution_facts(manifest, pinned)
    archive = _supplier_fixture_zip(tmp_path, root)
    before = {
        str(p.relative_to(tmp_path)): package.file_hash(p)
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    original = redistribution.audit_package(root, pinned, facts)
    assert set(original) == {
        "schema",
        "status",
        "redistribution_approval",
        "package",
        "license_named_inventory",
        "wheels",
        "media",
        "unresolved",
    }
    assert (
        redistribution.audit_package(
            root, pinned, facts, supplier_archive=None, expected_supplier_sha256=None
        )
        == original
    )
    matched = redistribution.audit_package(
        root,
        pinned,
        facts,
        supplier_archive=archive,
        expected_supplier_sha256=package.file_hash(archive),
    )
    assert matched.pop("supplier_archive")["evidence"] == "CALLER_PINNED_BINARY_MATCH"
    assert matched == original
    assert {
        str(p.relative_to(tmp_path)): package.file_hash(p)
        for p in tmp_path.rglob("*")
        if p.is_file()
    } == before


def test_supplier_archive_accepts_safe_vendor_directories(tmp_path, package_tree):
    root, manifest = package_tree
    archive = _supplier_fixture_zip(tmp_path, root)
    with zipfile.ZipFile(archive, "a") as stream:
        stream.writestr("ffmpeg-9.0-full_build/", b"")
        stream.writestr("ffmpeg-9.0-full_build/bin/", b"")
        stream.writestr("ffmpeg-9.0-full_build/doc/empty/", b"")
        stream.writestr("ffmpeg-9.0-full_build/doc/README.txt", b"vendor documentation")
    result = redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)
    assert result["evidence"] == "CALLER_PINNED_BINARY_MATCH"


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_supplier_archive_accepts_bare_bin_layout(tmp_path, package_tree, compression):
    root, manifest = package_tree
    archive = tmp_path / "bare-bin.zip"
    with zipfile.ZipFile(archive, "w", compression=compression) as stream:
        for name in ("ffmpeg", "ffprobe"):
            stream.writestr(f"bin/{name}.exe", (root / f"media/{name}.exe").read_bytes())
    assert (
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)[
            "evidence"
        ]
        == "CALLER_PINNED_BINARY_MATCH"
    )


def test_supplier_archive_refuses_unsupported_media_compression(tmp_path, package_tree):
    root, manifest = package_tree
    archive = tmp_path / "bzip2-media.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_BZIP2) as stream:
        for name in ("ffmpeg", "ffprobe"):
            stream.writestr(f"bin/{name}.exe", (root / f"media/{name}.exe").read_bytes())
    with pytest.raises(ValueError, match="Invalid supplier media member"):
        redistribution.verify_supplier_archive(archive, package.file_hash(archive), manifest)
