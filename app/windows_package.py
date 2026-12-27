"""Offline, standard-library-only Windows package integrity verifier.

The builder copies this file to verify_package.py so verification does not import
the engine or any third-party dependency. A matching hash is NOT authentication.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import zipfile
from email.parser import BytesParser
from pathlib import Path


SCHEMA = "ai-video-windows-package/v1"
MANIFEST = "package-manifest.json"
SITE = "runtime/Lib/site-packages/"
MAX_FILES = 50_000
MAX_BYTES = 4 * 1024**3
MAX_MANIFEST = 32 * 1024**2
RUNTIME_NAMES = frozenset(
    {
        "video-studio",
        "pillow",
        "pydantic",
        "pydantic-core",
        "annotated-types",
        "typing-extensions",
        "typing-inspection",
        "fonttools",
    }
)
LIMITATIONS = [
    "Unsigned: hashes provide integrity, not authentication or publisher signing.",
    "Windows x64 only; platform and browser acceptance are separate evidence.",
    "Projects, deliveries and scene caches belong outside the application directory.",
    "No self-updater, network service or cloud backup.",
]


def canonical(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        + "\n"
    ).encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_hash(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def read_json(data: bytes):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key: " + key)
            result[key] = value
        return result

    def invalid(value):
        raise ValueError("Nonfinite JSON number: " + value)

    return json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)


def safe_name(name: str) -> str:
    if not isinstance(name, str) or not name or len(name) > 240:
        raise ValueError("Invalid package path length.")
    for part in name.split("/"):
        if (
            not part
            or part in {".", ".."}
            or part[-1] in " ."
            or re.search(r'[<>:"\\|?*\x00-\x1f\x7f-\uffff]', part)
            or any(ord(char) > 126 for char in part)
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\..*)?", part)
        ):
            raise ValueError("Unsafe Windows package path: " + repr(name))
    return name


def validate_names(names: list[str]) -> None:
    files: set[str] = set()
    spellings: dict[str, str] = {}
    directories: set[str] = set()
    for name in names:
        safe_name(name)
        key = name.casefold()
        if key in files or key in directories:
            raise ValueError("Duplicate/case-colliding or file/directory package paths.")
        parts = name.split("/")
        for count in range(1, len(parts) + 1):
            prefix = "/".join(parts[:count])
            folded = prefix.casefold()
            if folded in spellings and spellings[folded] != prefix:
                raise ValueError("Case-colliding package directory or file.")
            spellings[folded] = prefix
            if count != len(parts):
                if folded in files:
                    raise ValueError("File/directory package path collision.")
                directories.add(folded)
        files.add(key)


def plain_path(path: Path, *, missing: bool = False) -> Path:
    """Check ancestry BEFORE resolve; Windows junctions are not ordinary directories."""
    path = Path(os.path.abspath(path))
    for parent in [*reversed(path.parents), path]:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Package paths cannot follow links or reparse points.")
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("Package paths cannot contain special files.")
    return path


def tree_files(root: Path) -> dict[str, Path]:
    root = plain_path(root)
    if not root.is_dir():
        raise ValueError("Package root must be an ordinary directory.")
    files: dict[str, Path] = {}
    total = 0
    pending = [root]
    directories = []
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            name = path.relative_to(root).as_posix()
            safe_name(name)
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Package contains a link or reparse point.")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                directories.append(name)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                files[name] = path
            else:
                raise ValueError("Package contains a special file.")
            if len(files) + len(directories) > MAX_FILES or total > MAX_BYTES:
                raise ValueError("Package exceeds inventory budget.")
    validate_names(list(files))
    # Empty directories are not inventoried. Reject them instead of leaving unowned state.
    for directory in directories:
        if not any(name.startswith(directory + "/") for name in files):
            raise ValueError("Unowned empty directory in package.")
    return dict(sorted(files.items()))


def artifact(path: Path) -> dict:
    path = plain_path(path)
    if not path.is_file():
        raise ValueError("Input must be an ordinary file.")
    return {
        "filename": safe_name(path.name),
        "sha256": file_hash(path),
        "size": path.stat().st_size,
    }


def archive_members(stream: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = stream.infolist()
    if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_BYTES:
        raise ValueError("Archive exceeds package budget.")
    names = []
    explicit: set[str] = set()
    files = []
    for info in infos:
        name = info.filename[:-1] if info.is_dir() else info.filename
        safe_name(name)
        if info.orig_filename != info.filename or name.casefold() in explicit:
            raise ValueError("Duplicate/case-colliding or NUL archive member.")
        explicit.add(name.casefold())
        mode = (info.external_attr >> 16) & 0o170000
        allowed = {0, stat.S_IFDIR} if info.is_dir() else {0, stat.S_IFREG}
        if mode not in allowed or info.external_attr & 0x400 or info.flag_bits & 1:
            raise ValueError("Linked, reparse, encrypted or special archive member.")
        if not info.is_dir():
            names.append(name)
            files.append(info)
    validate_names(names)
    for info in infos:
        if info.is_dir() and not any(n.startswith(info.filename) for n in names):
            raise ValueError("Unowned or case-colliding archive directory.")
    return files


def extract_zip(archive: Path, destination: Path) -> None:
    plain_path(archive)
    destination = plain_path(destination, missing=True)
    with zipfile.ZipFile(archive) as stream:
        infos = archive_members(stream)
        destination.mkdir(parents=True, exist_ok=False)
        try:
            for info in infos:
                target = destination / info.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with stream.open(info) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
                if target.stat().st_size != info.file_size:
                    raise ValueError("Archive member size mismatch.")
        except BaseException:
            shutil.rmtree(destination)  # Only our newly created, prevalidated extraction.
            raise


def write_zip(root: Path, destination: Path) -> None:
    files = tree_files(root)
    destination = plain_path(destination, missing=True)
    with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED, compresslevel=9) as stream:
        for name, path in files.items():
            info = zipfile.ZipInfo(root.name + "/" + name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with path.open("rb") as source, stream.open(info, "w") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)


def require_x64_pe(path: Path) -> None:
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("Expected an x64 PE executable.")
        offset = int.from_bytes(header[60:64], "little")
        if not 64 <= offset <= min(path.stat().st_size - 6, 1024 * 1024):
            raise ValueError("Invalid x64 PE header offset.")
        stream.seek(offset)
        if stream.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("Expected an x64 PE executable.")


def package_schema() -> dict:
    def obj(properties):
        return {
            "type": "object",
            "additionalProperties": False,
            "required": sorted(properties),
            "properties": properties,
        }

    sha = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    version = {"type": "string", "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$"}
    string = {"type": "string", "minLength": 1, "maxLength": 240}
    size = {"type": "integer", "minimum": 0, "maximum": MAX_BYTES}
    ref = {"$ref": "#/$defs/artifact"}
    wheel = obj(
        {
            "name": {"enum": sorted(RUNTIME_NAMES)},
            "version": string,
            "input": ref,
            "metadata": string,
            "files_sha256": sha,
        }
    )
    media = obj(
        {"input": ref, "version_line": {"type": "string", "minLength": 1, "maxLength": 1024}}
    )
    schema = obj(
        {
            "schema": {"const": SCHEMA},
            "product": {"const": "ai-video"},
            "version": version,
            "architecture": {"const": "x64"},
            "windows": {"const": "Windows 10/11 x64"},
            "signed": {"const": False},
            "source_revision": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
            "source_sha256": sha,
            "engine": obj(
                {
                    "version": version,
                    "source_sha256": sha,
                    "files": {"type": "object", "minProperties": 1, "additionalProperties": sha},
                }
            ),
            "integration_sha256": sha,
            "components": obj(
                {
                    "python": obj(
                        {
                            "version": version,
                            "input": ref,
                            "pth": string,
                            "executable_sha256": sha,
                            "stdlib_sha256": sha,
                        }
                    ),
                    "wheels": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": len(RUNTIME_NAMES),
                        "items": wheel,
                    },
                    "ffmpeg": media,
                    "ffprobe": media,
                    "workbench": obj(
                        {
                            "version": version,
                            "node": {"type": "string", "pattern": "^24\\.[0-9]+\\.[0-9]+$"},
                            "pnpm": {"const": "10.24.0"},
                            "files_sha256": sha,
                        }
                    ),
                }
            ),
            "inventory": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_FILES,
                "items": obj(
                    {
                        "path": string,
                        "size": size,
                        "sha256": sha,
                        "owner": {
                            "enum": sorted(
                                RUNTIME_NAMES
                                | {"python", "ffmpeg", "ffprobe", "workbench", "support"}
                            )
                        },
                    }
                ),
            },
            "payload_bytes": size,
            "limitations": {"const": LIMITATIONS},
        }
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"artifact": obj({"filename": string, "size": size, "sha256": sha})},
        **schema,
    }


def validate_value(value, rule: dict, schema: dict) -> None:
    """Interpret ONLY the small JSON Schema subset emitted above; no third-party import."""
    if "$ref" in rule:
        rule = schema["$defs"][rule["$ref"].removeprefix("#/$defs/")]
    if "const" in rule and (type(value) is not type(rule["const"]) or value != rule["const"]):
        raise ValueError("Package schema constant mismatch.")
    if "enum" in rule and value not in rule["enum"]:
        raise ValueError("Unknown package component.")
    kind = rule.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int}
    if kind and type(value) is not types[kind]:
        raise ValueError("Wrong package manifest value type.")
    if kind == "object":
        props = rule.get("properties", {})
        if not set(rule.get("required", [])).issubset(value) or len(value) < rule.get(
            "minProperties", 0
        ):
            raise ValueError("Missing package manifest fields.")
        for key, item in value.items():
            child = props.get(key, rule.get("additionalProperties", False))
            if child is False:
                raise ValueError("Unknown package manifest field: " + key)
            validate_value(item, child, schema)
    elif kind == "array":
        if not rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", MAX_FILES):
            raise ValueError("Invalid package list length.")
        for item in value:
            validate_value(item, rule["items"], schema)
    elif kind == "string":
        if not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", MAX_MANIFEST) or (
            "pattern" in rule and re.fullmatch(rule["pattern"], value) is None
        ):
            raise ValueError("Invalid package manifest string.")
    elif kind == "integer" and not rule.get("minimum", 0) <= value <= rule.get(
        "maximum", MAX_BYTES
    ):
        raise ValueError("Invalid package manifest size.")


def group_hash(inventory: list[dict], owner: str) -> str:
    return digest(canonical([item for item in inventory if item["owner"] == owner]))


def validate_manifest(manifest: dict) -> None:
    schema = package_schema()
    validate_value(manifest, schema, schema)
    inventory = manifest["inventory"]
    names = [item["path"] for item in inventory]
    validate_names(names)
    if names != sorted(names) or MANIFEST in names:
        raise ValueError("Inventory must be sorted and exclude its own manifest.")
    if sum(item["size"] for item in inventory) != manifest["payload_bytes"]:
        raise ValueError("Payload byte total mismatch.")
    engine = manifest["engine"]
    if engine["version"] != manifest["version"]:
        raise ValueError("Engine/package version mismatch.")
    validate_names(list(engine["files"]))
    # Engine canonical hashing predates this manifest and intentionally has no newline.
    if digest(canonical(engine["files"])[:-1]) != engine["source_sha256"]:
        raise ValueError("Engine component identity mismatch.")
    components = manifest["components"]
    wheels = components["wheels"]
    wheel_names = [wheel["name"] for wheel in wheels]
    if set(wheel_names) != RUNTIME_NAMES or wheel_names != sorted(RUNTIME_NAMES):
        raise ValueError("Package must contain exactly the production/typography wheel closure.")
    for wheel in wheels:
        safe_name(wheel["input"]["filename"])
        safe_name(wheel["metadata"])
        if (
            not wheel["metadata"].startswith(SITE)
            or not wheel["metadata"].endswith(".dist-info/METADATA")
            or group_hash(inventory, wheel["name"]) != wheel["files_sha256"]
        ):
            raise ValueError("Wheel component inventory identity mismatch.")
    if group_hash(inventory, "workbench") != components["workbench"]["files_sha256"]:
        raise ValueError("Workbench component identity mismatch.")
    for name in ("python", "ffmpeg", "ffprobe"):
        safe_name(components[name]["input"]["filename"])


def verify_package(root: Path, expected_manifest: str | None = None) -> dict:
    files = tree_files(root)
    path = files.get(MANIFEST)
    if path is None or path.stat().st_size > MAX_MANIFEST:
        raise ValueError("Missing or oversized package manifest.")
    data = path.read_bytes()
    if expected_manifest is not None and digest(data) != expected_manifest:
        raise ValueError("Expected package manifest identity mismatch.")
    manifest = read_json(data)
    validate_manifest(manifest)
    if canonical(manifest) != data:
        raise ValueError("Package manifest is not canonical JSON.")
    inventory = {item["path"]: item for item in manifest["inventory"]}
    if set(files) != {MANIFEST, *inventory}:
        raise ValueError("Missing or unowned additional package files.")
    for name, item in inventory.items():
        if files[name].stat().st_size != item["size"] or file_hash(files[name]) != item["sha256"]:
            raise ValueError("Package file size/hash mismatch: " + name)
        owner = item["owner"]
        prefix = (
            SITE
            if owner in RUNTIME_NAMES
            else "runtime/"
            if owner == "python"
            else "workbench/dist/"
            if owner == "workbench"
            else "media/"
            if owner in {"ffmpeg", "ffprobe"}
            else ""
        )
        if not name.startswith(prefix) and not (
            owner in RUNTIME_NAMES and name.startswith("runtime/share/")
        ):
            raise ValueError("Component path ownership mismatch.")
        if owner == "support" and name not in {
            "ai-video.cmd",
            "ai-video-workbench.cmd",
            "verify-package.cmd",
            "verify_package.py",
            "metadata/integration.json",
            "metadata/windows-package-v1.schema.json",
        }:
            raise ValueError("Unowned support file.")

    def identity(name: str, sha: str, owner: str | None = None):
        item = inventory.get(name)
        if item is None or item["sha256"] != sha or (owner and item["owner"] != owner):
            raise ValueError("Component identity mismatch: " + name)

    components = manifest["components"]
    python = components["python"]
    digits = "".join(python["version"].split(".")[:2])
    pth = "runtime/python" + digits + "._pth"
    if python["pth"] != pth:
        raise ValueError("Python runtime boundary mismatch.")
    expected_pth = f"python{digits}.zip\n.\nLib/site-packages\n".encode()
    identity(pth, digest(expected_pth), "python")
    identity("runtime/python.exe", python["executable_sha256"], "python")
    identity(f"runtime/python{digits}.zip", python["stdlib_sha256"], "python")
    for name in files:
        if name.endswith("._pth") and name != pth:
            raise ValueError("Unexpected Python path override.")
        if name.lower().endswith((".pyc", ".pth")) or "/__pycache__/" in name.lower():
            raise ValueError("Unexpected Python startup hook or bytecode.")
    for name in ("ffmpeg", "ffprobe"):
        component = components[name]
        target = "media/" + name + ".exe"
        identity(target, component["input"]["sha256"], name)
        if inventory[target]["size"] != component["input"]["size"] or not component[
            "version_line"
        ].startswith(name + " version "):
            raise ValueError("Media component identity mismatch.")
        require_x64_pe(files[target])
    require_x64_pe(files["runtime/python.exe"])
    for wheel in components["wheels"]:
        metadata = wheel["metadata"]
        if metadata not in files or inventory[metadata]["owner"] != wheel["name"]:
            raise ValueError("Missing owned wheel metadata.")
        parsed = BytesParser().parsebytes(files[metadata].read_bytes())
        name = re.sub(r"[-_.]+", "-", str(parsed.get("Name", ""))).lower()
        if name != wheel["name"] or parsed.get("Version") != wheel["version"]:
            raise ValueError("Installed wheel metadata identity mismatch.")
        if name == "video-studio" and wheel["version"] != manifest["version"]:
            raise ValueError("Application wheel/package version mismatch.")
    for name, sha in manifest["engine"]["files"].items():
        identity(SITE + "app/" + name, sha, "video-studio")
    identity("metadata/integration.json", manifest["integration_sha256"], "support")
    integration = read_json(files["metadata/integration.json"].read_bytes())
    if integration.get("engine", {}).get("source_sha256") != manifest["engine"]["source_sha256"]:
        raise ValueError("Integration/engine identity mismatch.")
    identity(
        "metadata/windows-package-v1.schema.json", digest(canonical(package_schema())), "support"
    )
    for name in (
        "ai-video.cmd",
        "ai-video-workbench.cmd",
        "verify-package.cmd",
        "verify_package.py",
        "workbench/dist/index.html",
    ):
        if name not in files:
            raise ValueError("Missing package entry point: " + name)
    return {
        "schema": "ai-video-windows-package-verification/v1",
        "status": "PASS",
        "version": manifest["version"],
        "signed": False,
        "manifest_sha256": digest(data),
        "files": len(inventory),
        "payload_bytes": manifest["payload_bytes"],
        "engine_source_sha256": manifest["engine"]["source_sha256"],
        "integration_sha256": manifest["integration_sha256"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--expected-manifest-sha256")
    args = parser.parse_args()
    try:
        result = verify_package(args.root, args.expected_manifest_sha256)
    except (OSError, ValueError, KeyError, RecursionError, zipfile.BadZipFile) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
