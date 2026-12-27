"""Strict offline verifier and launch contract for the external-media Windows package.

The copied verifier loads only its adjacent, inventoried stdlib helper. It does
not import the engine, discover tools, execute media, or make network requests.
Hashes establish integrity relative to a caller's pin, not publisher trust.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from email.parser import BytesParser
from pathlib import Path


if __package__:
    from . import windows_package as shared
else:
    _spec = importlib.util.spec_from_file_location(
        "_ai_video_package_helpers", Path(__file__).with_name("windows_package.py")
    )
    if _spec is None or _spec.loader is None:
        raise ImportError("Missing package verification helper.")
    shared = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(shared)

SCHEMA = "ai-video-windows-package/v2"
REVISION = 1
MEDIA = {
    "mode": "user-supplied",
    "configuration_schema": "ai-video-media-selection/v1",
    "configuration_environment": "AI_VIDEO_MEDIA_CONFIG",
    "required": True,
    "bundled": False,
}
LIMITATIONS = [
    "Unsigned: hashes provide integrity, not authentication or publisher signing.",
    "Windows 11 x64 only; platform and browser acceptance are separate evidence.",
    "User-supplied pinned local FFmpeg and FFprobe are required for media operations.",
    "Projects, configuration, tools, deliveries and caches belong outside the application.",
    "No downloads, self-updater, network service, global PATH change or cloud backup.",
    "Component notices, rights and redistribution require separate approval.",
]


def package_name(version: str) -> str:
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise ValueError("Invalid application version.")
    return f"ai-video-{version}-windows11-x64-external-media-r{REVISION}"


def package_schema() -> dict:
    # Independent schema instance: do not loosen or mutate the legacy contract.
    schema = shared.package_schema()
    props = schema["properties"]
    props["schema"] = {"const": SCHEMA}
    props["windows"] = {"const": "Windows 11 x64"}
    props["variant"] = {"const": "external-media"}
    props["package_revision"] = {"const": REVISION}
    props["media"] = {
        "type": "object",
        "additionalProperties": False,
        "required": sorted(MEDIA),
        "properties": {key: {"const": value} for key, value in MEDIA.items()},
    }
    props["limitations"] = {"const": LIMITATIONS}
    components = props["components"]
    for name in ("ffmpeg", "ffprobe"):
        del components["properties"][name]
        components["required"].remove(name)
    props["inventory"]["items"]["properties"]["owner"]["enum"] = sorted(
        shared.RUNTIME_NAMES | {"python", "workbench", "support"}
    )
    schema["required"] = sorted(props)
    return schema


def launchers() -> dict[str, bytes]:
    preamble = (
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
        'if not exist "%~dp0runtime\\python.exe" exit /b 2\r\n'
        'set "PATH=%SystemRoot%\\System32;%SystemRoot%"\r\n'
        'set "AI_VIDEO_REQUIRE_PINNED_MEDIA=1"\r\n'
    )
    commands = {
        "ai-video.cmd": "-m app.composition %*",
        "ai-video-workbench.cmd": '-u -m app.workbench %* --dist "%~dp0workbench\\dist"',
        "verify-package.cmd": '"%~dp0verify_package.py" "%~dp0." %*',
    }
    return {
        name: (
            preamble
            + '"%~dp0runtime\\python.exe" -I -B '
            + command
            + "\r\nexit /b %errorlevel%\r\n"
        ).encode("ascii")
        for name, command in commands.items()
    }


def validate_manifest(manifest: dict) -> None:
    schema = package_schema()
    shared.validate_value(manifest, schema, schema)
    inventory = manifest["inventory"]
    names = [item["path"] for item in inventory]
    shared.validate_names(names)
    if names != sorted(names) or shared.MANIFEST in names:
        raise ValueError("Inventory must be sorted and exclude its manifest.")
    if sum(item["size"] for item in inventory) != manifest["payload_bytes"]:
        raise ValueError("Payload byte total mismatch.")
    engine = manifest["engine"]
    shared.validate_names(list(engine["files"]))
    if (
        engine["version"] != manifest["version"]
        or shared.digest(shared.canonical(engine["files"])[:-1]) != engine["source_sha256"]
    ):
        raise ValueError("Engine component identity mismatch.")
    wheels = manifest["components"]["wheels"]
    if [item["name"] for item in wheels] != sorted(shared.RUNTIME_NAMES):
        raise ValueError("Package requires exactly the production/typography wheel closure.")
    metadata_names = [item["metadata"] for item in wheels]
    shared.validate_names(metadata_names)
    for wheel in wheels:
        shared.safe_name(wheel["input"]["filename"])
        if (
            "/" in wheel["input"]["filename"]
            or not wheel["input"]["filename"].endswith(".whl")
            or not wheel["metadata"].startswith(shared.SITE)
            or not wheel["metadata"].endswith(".dist-info/METADATA")
            or shared.group_hash(inventory, wheel["name"]) != wheel["files_sha256"]
        ):
            raise ValueError("Wheel inventory identity mismatch.")
    python_input = manifest["components"]["python"]["input"]["filename"]
    shared.safe_name(python_input)
    if "/" in python_input or not python_input.endswith(".zip"):
        raise ValueError("Invalid Python input artifact name.")
    if (
        shared.group_hash(inventory, "workbench")
        != manifest["components"]["workbench"]["files_sha256"]
    ):
        raise ValueError("Workbench inventory identity mismatch.")


def reject_media_payload(name: str, path: Path) -> None:
    """Exclude executables even when renamed or assigned a plausible owner."""
    lower = name.lower()
    if "media" in lower.split("/") or Path(lower).name in {"ffmpeg.exe", "ffprobe.exe"}:
        raise ValueError("External-media packages cannot contain media tools/directories.")
    allowed_exe = {"runtime/python.exe", "runtime/pythonw.exe"}
    if lower.endswith((".exe", ".com", ".scr", ".bat", ".ps1")) and name not in allowed_exe:
        raise ValueError("Unexpected executable in external-media package.")
    if lower.endswith(".cmd") and name not in launchers():
        raise ValueError("Unexpected command launcher.")
    if path.stat().st_nlink != 1:
        raise ValueError("Package files cannot have hard-link aliases.")
    with path.open("rb") as stream:
        header = stream.read(64)
        if header[:2] != b"MZ":
            if lower.endswith((".exe", ".dll", ".pyd")):
                raise ValueError("Invalid native package file.")
            return
        shared.require_x64_pe(path)
        if name in allowed_exe:
            return
        offset = int.from_bytes(header[60:64], "little")
        stream.seek(offset + 22)
        characteristics = stream.read(2)
        if not lower.endswith((".dll", ".pyd")) or not (
            int.from_bytes(characteristics, "little") & 0x2000
        ):
            raise ValueError("Disguised executable in external-media package.")


def verify_package(root: Path, expected_manifest: str | None = None) -> dict:
    files = shared.tree_files(root)
    path = files.get(shared.MANIFEST)
    if path is None or path.stat().st_size > shared.MAX_MANIFEST:
        raise ValueError("Missing or oversized package manifest.")
    data = path.read_bytes()
    if expected_manifest is not None and shared.digest(data) != expected_manifest:
        raise ValueError("Expected package manifest identity mismatch.")
    manifest = shared.read_json(data)
    validate_manifest(manifest)
    if shared.canonical(manifest) != data:
        raise ValueError("Package manifest is not canonical JSON.")
    inventory = {item["path"]: item for item in manifest["inventory"]}
    if set(files) != {shared.MANIFEST, *inventory}:
        raise ValueError("Missing or unowned additional package files.")
    support = {
        *launchers(),
        "verify_package.py",
        "windows_package.py",
        "SETUP.md",
        "metadata/integration.json",
        "metadata/windows-package-v2.schema.json",
        "metadata/source.json",
    }
    for name, item in inventory.items():
        if (
            files[name].stat().st_size != item["size"]
            or shared.file_hash(files[name]) != item["sha256"]
        ):
            raise ValueError("Package file size/hash mismatch: " + name)
        reject_media_payload(name, files[name])
        owner = item["owner"]
        permitted = (
            name in support
            if owner == "support"
            else name.startswith("workbench/dist/")
            if owner == "workbench"
            else name.startswith("runtime/") and "/" not in name[len("runtime/") :]
            if owner == "python"
            else name.startswith((shared.SITE, "runtime/share/"))
        )
        if not permitted:
            raise ValueError("Component path ownership mismatch.")
        if name.lower().endswith((".pyc", ".pth")) or "/__pycache__/" in name.lower():
            raise ValueError("Unexpected Python startup hook or bytecode.")

    def identity(name: str, sha: str, owner: str) -> None:
        item = inventory.get(name)
        if item is None or item["sha256"] != sha or item["owner"] != owner:
            raise ValueError("Component identity mismatch: " + name)

    python = manifest["components"]["python"]
    digits = "".join(python["version"].split(".")[:2])
    pth = f"runtime/python{digits}._pth"
    if python["pth"] != pth or any(n.endswith("._pth") and n != pth for n in files):
        raise ValueError("Python runtime boundary mismatch.")
    identity(pth, shared.digest(f"python{digits}.zip\n.\nLib/site-packages\n".encode()), "python")
    identity("runtime/python.exe", python["executable_sha256"], "python")
    identity(f"runtime/python{digits}.zip", python["stdlib_sha256"], "python")
    for wheel in manifest["components"]["wheels"]:
        metadata = wheel["metadata"]
        if metadata not in files or inventory[metadata]["owner"] != wheel["name"]:
            raise ValueError("Missing owned wheel metadata.")
        parsed = BytesParser().parsebytes(files[metadata].read_bytes())
        name = re.sub(r"[-_.]+", "-", str(parsed.get("Name", ""))).lower()
        if (
            name != wheel["name"]
            or parsed.get("Version") != wheel["version"]
            or (name == "video-studio" and wheel["version"] != manifest["version"])
        ):
            raise ValueError("Installed wheel metadata identity mismatch.")
    for name, sha in manifest["engine"]["files"].items():
        identity(shared.SITE + "app/" + name, sha, "video-studio")
    identity("metadata/integration.json", manifest["integration_sha256"], "support")
    integration = shared.read_json(files["metadata/integration.json"].read_bytes())
    if integration.get("engine", {}).get("source_sha256") != manifest["engine"]["source_sha256"]:
        raise ValueError("Integration/engine identity mismatch.")
    identity(
        "metadata/windows-package-v2.schema.json",
        shared.digest(shared.canonical(package_schema())),
        "support",
    )
    identity(
        "metadata/source.json",
        shared.digest(
            shared.canonical(
                {
                    "revision": manifest["source_revision"],
                    "source_sha256": manifest["source_sha256"],
                }
            )
        ),
        "support",
    )
    for name, content in launchers().items():
        identity(name, shared.digest(content), "support")
    for standalone, installed in (
        ("verify_package.py", "windows_external_package.py"),
        ("windows_package.py", "windows_package.py"),
    ):
        installed = shared.SITE + "app/" + installed
        if installed not in inventory:
            raise ValueError("Missing installed package verifier.")
        identity(installed, inventory[installed]["sha256"], "video-studio")
        identity(standalone, inventory[installed]["sha256"], "support")
    if not support.issubset(files) or "workbench/dist/index.html" not in files:
        raise ValueError("Missing package entry point or setup instructions.")
    if not files["SETUP.md"].stat().st_size:
        raise ValueError("Empty package setup instructions.")
    return {
        "schema": "ai-video-windows-package-verification/v2",
        "status": "PASS",
        "version": manifest["version"],
        "variant": "external-media",
        "package_revision": REVISION,
        "signed": False,
        "manifest_sha256": shared.digest(data),
        "files": len(inventory),
        "payload_bytes": manifest["payload_bytes"],
        "engine_source_sha256": manifest["engine"]["source_sha256"],
        "integration_sha256": manifest["integration_sha256"],
        "media_setup_required": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--expected-manifest-sha256")
    args = parser.parse_args()
    try:
        result = verify_package(args.root, args.expected_manifest_sha256)
    except (OSError, ValueError, KeyError, RecursionError) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
