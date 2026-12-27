"""Assemble an unsigned Windows x64 portable ZIP from explicit offline local inputs.

No dependency fetches, copied venvs or host site-packages. pip is used only as a
build-time, no-index wheel resolver; wheel installation itself uses audited ZIP bytes.
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Sequence
from email.parser import BytesParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.windows_package import (  # noqa: E402
    LIMITATIONS,
    MANIFEST,
    RUNTIME_NAMES,
    SCHEMA,
    SITE,
    archive_members,
    artifact,
    canonical,
    digest,
    extract_zip,
    file_hash,
    group_hash,
    package_schema,
    plain_path,
    read_json,
    require_x64_pe,
    tree_files,
    validate_names,
    verify_package,
    write_zip,
)


class MissingInput(ValueError):
    """A required local input/tool is absent; never fetch a replacement."""


def local_file(path: Path) -> Path:
    if not path.exists():
        raise MissingInput("Required local file is absent: " + str(path.absolute()))
    path = plain_path(path)
    if not path.is_file():
        raise ValueError("Expected a regular local input file: " + path.name)
    return path


def run(command: Sequence[str | Path], cwd: Path, *, env: dict | None = None) -> str:
    result = subprocess.run(
        [str(p) for p in command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=300,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            f"Offline build command failed (exit {result.returncode}, "
            f"0x{result.returncode & 0xFFFFFFFF:08X}): {command[0]}\n"
            + (result.stderr or result.stdout)[-4000:]
        )
    return result.stdout


def isolated_environment(temporary: Path, media: Path | None = None) -> dict[str, str]:
    """Allow Windows OS tools only; exclude host Python/Node/pnpm/Git/media and Python env."""
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    paths = [str(system / "System32"), str(system)]
    if media is not None:
        paths.insert(0, str(media))
    return {
        "SystemRoot": str(system),
        "WINDIR": str(system),
        "COMSPEC": str(system / "System32/cmd.exe"),
        "PATH": os.pathsep.join(paths),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "TEMP": str(temporary),
        "TMP": str(temporary),
        "USERPROFILE": str(temporary),
        "LOCALAPPDATA": str(temporary),
        "APPDATA": str(temporary),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_CONFIG_FILE": os.devnull,
        "NO_PROXY": "127.0.0.1,localhost",
    }


def launchers() -> dict[str, bytes]:
    preamble = (
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
        'if not exist "%~dp0runtime\\python.exe" exit /b 2\r\n'
        'if not exist "%~dp0media\\ffmpeg.exe" exit /b 2\r\n'
        'if not exist "%~dp0media\\ffprobe.exe" exit /b 2\r\n'
        'set "PATH=%~dp0media;%SystemRoot%\\System32;%SystemRoot%"\r\n'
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


def inspect_wheel(path: Path) -> tuple[dict, dict[str, bytes]]:
    """Check every wheel RECORD hash before publishing any wheel file.

    Console scripts are provided by our launchers, never host shebangs. The small
    installer supports purelib/platlib and package-relative share data relocation;
    scripts, headers, startup hooks and other relocation layouts fail closed.
    """
    with zipfile.ZipFile(path) as wheel:
        infos = archive_members(wheel)
        if len(infos) > 5000 or sum(item.file_size for item in infos) > 128 * 1024**2:
            raise ValueError("Wheel exceeds the bounded installer budget.")
        files = {info.filename: wheel.read(info) for info in infos}
    metadata = [name for name in files if name.endswith(".dist-info/METADATA")]
    if len(metadata) != 1:
        raise ValueError("Wheel requires exactly one metadata directory.")
    prefix = metadata[0].removesuffix("METADATA")
    if {n.split("/")[0] for n in files if ".dist-info/" in n} != {prefix.rstrip("/")}:
        raise ValueError("Wheel contains competing distribution metadata.")
    parsed = BytesParser().parsebytes(files[metadata[0]])
    name = re.sub(r"[-_.]+", "-", str(parsed.get("Name", ""))).lower()
    version = str(parsed.get("Version", ""))
    if name not in RUNTIME_NAMES or not version:
        raise ValueError("Wheel is outside the explicit production dependency closure.")
    record_name = prefix + "RECORD"
    if record_name not in files or prefix + "WHEEL" not in files:
        raise ValueError("Wheel lacks RECORD/WHEEL metadata.")
    rows = list(csv.reader(io.StringIO(files[record_name].decode("utf-8"))))
    recorded = set()
    for row in rows:
        if len(row) != 3 or row[0] in recorded or row[0] not in files:
            raise ValueError("Malformed/duplicate wheel RECORD.")
        target, sha, size = row
        recorded.add(target)
        if target == record_name:
            if sha or size:
                raise ValueError("Wheel RECORD must not hash itself.")
        else:
            expected = "sha256=" + base64.urlsafe_b64encode(
                bytes.fromhex(digest(files[target]))
            ).decode().rstrip("=")
            if sha != expected or size != str(len(files[target])):
                raise ValueError("Wheel RECORD size/hash mismatch.")
    if recorded != set(files):
        raise ValueError("Wheel contains unrecorded files.")
    for filename in files:
        if filename.lower().endswith((".pth", ".pyc")) or filename.lower().split("/")[-1] in {
            "sitecustomize.py",
            "usercustomize.py",
        }:
            raise ValueError("Unsupported wheel relocation or Python startup hook.")
    info = {
        "name": name,
        "version": version,
        "input": artifact(path),
        "metadata": SITE + metadata[0],
    }
    installed_payload(info, files)  # Validate relocation before resolver/publication.
    return info, files


def installed_payload(info: dict, files: dict[str, bytes]) -> dict[str, bytes]:
    prefix = info["metadata"].removeprefix(SITE).removesuffix("METADATA")
    data_prefix = prefix.removesuffix(".dist-info/") + ".data/"
    result: dict[str, bytes] = {}
    names = {}
    for name, content in files.items():
        target = SITE + name
        if any(part.endswith(".data") for part in name.split("/")):
            if not name.startswith(data_prefix):
                raise ValueError("Foreign wheel relocation directory.")
            scheme, separator, relative = name[len(data_prefix) :].partition("/")
            if not separator or not relative:
                raise ValueError("Invalid wheel relocation path.")
            if scheme in {"purelib", "platlib"}:
                target = SITE + relative
            elif scheme == "data" and relative.startswith("share/"):
                target = "runtime/" + relative
            else:
                raise ValueError("Unsupported wheel relocation scheme.")
        validate_names([*result, target])
        result[target] = content
        names[name] = posixpath.relpath(target, SITE.rstrip("/"))
    if any(name.startswith(data_prefix) for name in files):
        record = io.StringIO(newline="")
        writer = csv.writer(record, lineterminator="\n")
        original = files[prefix + "RECORD"].decode("utf-8")
        for name, sha, size in csv.reader(io.StringIO(original)):
            writer.writerow([names[name], sha, size])
        result[SITE + prefix + "RECORD"] = record.getvalue().encode("utf-8")
    return result


def resolve_wheels(wheel: Path, wheelhouse: Path, python_version: str, scratch: Path) -> list[Path]:
    """Resolve in an audited flat wheelhouse; URLs in dependencies cannot fetch anything."""
    candidates = tree_files(wheelhouse)
    if not candidates:
        raise MissingInput("Local runtime wheelhouse is empty: " + str(wheelhouse))
    for name, path in candidates.items():
        if "/" in name or not name.endswith(".whl"):
            raise ValueError("Runtime wheelhouse must contain only flat wheel files.")
        _, payload = inspect_wheel(path)
        metadata = next(data for n, data in payload.items() if n.endswith(".dist-info/METADATA"))
        for requirement in BytesParser().parsebytes(metadata).get_all("Requires-Dist", []):
            if "@" in requirement or "://" in requirement:
                raise ValueError("Wheel dependencies cannot contain direct URLs.")
    _, app_payload = inspect_wheel(wheel)
    for data in [v for k, v in app_payload.items() if k.endswith(".dist-info/METADATA")]:
        if any(
            "@" in r or "://" in r
            for r in BytesParser().parsebytes(data).get_all("Requires-Dist", [])
        ):
            raise ValueError("Application dependencies cannot contain direct URLs.")
    report = scratch / "resolution.json"
    digits = "".join(python_version.split(".")[:2])
    command = [
        sys.executable,
        "-I",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "install",
        "--dry-run",
        "--ignore-installed",
        "--no-index",
        "--only-binary=:all:",
        "--find-links",
        str(wheelhouse),
        "--report",
        str(report),
        "--platform",
        "win_amd64",
        "--implementation",
        "cp",
        "--python-version",
        python_version,
        "--abi",
        "cp" + digits,
        str(wheel) + "[typography]",
    ]
    try:
        run(command, scratch, env=isolated_environment(scratch))
    except ValueError as error:
        if "No matching distribution found" in str(error) or "Could not find a version" in str(
            error
        ):
            raise MissingInput(
                "Compatible local runtime wheels are missing: " + str(error)
            ) from error
        raise
    resolved = read_json(report.read_bytes())
    allowed = {path.absolute(): artifact(path) for path in [wheel, *candidates.values()]}
    selected = []
    names = []
    for item in resolved["install"]:
        info = item["download_info"]
        url = urllib.parse.urlsplit(info["url"])
        if url.scheme != "file" or url.netloc:
            raise ValueError("Resolver selected a non-local artifact.")
        path = Path(urllib.request.url2pathname(url.path)).absolute()
        if (
            path not in allowed
            or info["archive_info"]["hashes"].get("sha256") != allowed[path]["sha256"]
        ):
            raise ValueError("Resolved artifact changed or escaped the explicit inputs.")
        names.append(re.sub(r"[-_.]+", "-", item["metadata"]["name"]).lower())
        selected.append(path)
    if len(names) != len(RUNTIME_NAMES) or set(names) != RUNTIME_NAMES or wheel not in selected:
        raise ValueError("Resolved wheels differ from the production/typography closure.")
    return selected


PROBE = r"""
import importlib, json, os, platform, shutil, struct, sys
from importlib.metadata import version
from pathlib import Path
from app.composition.identity import ENGINE_FILES, engine_identity
from app.composition.integration import integration_bytes
root = Path(sys.executable).resolve().parent.parent
origins = {}
for filename in ENGINE_FILES:
    name = "app." + filename[:-3].replace("/", ".")
    if name.endswith(".__init__"):
        name = name[:-9]
    module = importlib.import_module(name)
    path = Path(module.__file__).resolve()
    assert root in path.parents, "Production module escaped package"
    origins[name] = path.relative_to(root).as_posix()
for name in ("PIL", "pydantic", "pydantic_core", "fontTools", "typing_extensions",
             "typing_inspection", "annotated_types"):
    path = Path(importlib.import_module(name).__file__).resolve()
    assert root in path.parents, "Dependency escaped package"
    origins[name] = path.relative_to(root).as_posix()
assert struct.calcsize("P") == 8 and sys.flags.isolated and sys.flags.dont_write_bytecode
assert sys.flags.no_site and sys.flags.no_user_site
assert all(root == Path(p).resolve() or root in Path(p).resolve().parents for p in sys.path)
assert version("video-studio") == engine_identity()["version"]
media = {}
if os.environ.get("AI_VIDEO_REQUIRE_PINNED_MEDIA") == "1":
    assert all(shutil.which(n) is None for n in ("ffmpeg", "ffprobe"))
    from app.media_runtime import runtime_status
    assert not runtime_status()["tools_ready"], "Unconfigured external media became ready"
else:
    for name in ("ffmpeg", "ffprobe"):
        path = Path(shutil.which(name)).resolve()
        assert path == root / "media" / (name + ".exe"), "Media tool escaped package"
        media[name] = path.relative_to(root).as_posix()
print(json.dumps({"python": platform.python_version(), "executable": "runtime/python.exe",
                  "origins": origins, "media": media, "engine": engine_identity(),
                  "integration": json.loads(integration_bytes()),
                  "sys_path": [Path(p).relative_to(root).as_posix() for p in sys.path]}))
"""


def assemble(args: argparse.Namespace, *, external_media: bool = False) -> dict:
    if sys.platform != "win32":
        raise MissingInput("Package construction/probes require a Windows x64 build host.")
    if not re.fullmatch(r"3\.(?:1[0-9])\.[0-9]+", args.python_version):
        raise ValueError("Expected a supported CPython 3.10+ release version.")
    from app import windows_external_package as external

    if external_media:
        if sys.getwindowsversion().build < 22000:
            raise MissingInput("External-media construction requires Windows 11 x64.")
        missing_tools = [name for name in ("git", "node", "pnpm") if shutil.which(name) is None]
        if missing_tools:
            raise MissingInput("Required local build tools are absent: " + ", ".join(missing_tools))
    format_schema = external.package_schema if external_media else package_schema
    format_verify = external.verify_package if external_media else verify_package
    format_launchers = external.launchers if external_media else launchers
    # Preflight ALL input existence before allocating a build/publication directory.
    missing = [
        str(path.absolute())
        for path in (
            args.wheel,
            args.python_embed,
            *(() if external_media else (args.ffmpeg, args.ffprobe)),
            args.wheelhouse,
            args.workbench_dist,
        )
        if not path.exists()
    ]
    if missing:
        raise MissingInput("Required local inputs are absent: " + "; ".join(missing))
    wheel = local_file(args.wheel)
    runtime = local_file(args.python_embed)
    media_inputs = (
        {} if external_media else {n: local_file(getattr(args, n)) for n in ("ffmpeg", "ffprobe")}
    )
    wheelhouse = plain_path(args.wheelhouse)
    dist = plain_path(args.workbench_dist)
    dist_files = tree_files(dist)
    if "index.html" not in dist_files or not any(n.startswith("assets/") for n in dist_files):
        raise MissingInput("Workbench dist needs its built index.html and assets.")
    for name in dist_files:
        if Path(name).suffix.lower() not in {
            ".html",
            ".js",
            ".css",
            ".svg",
            ".png",
            ".ico",
            ".woff2",
            ".map",
        }:
            raise ValueError("Workbench dist contains non-client build content.")
    output = plain_path(args.output, missing=True)
    if output == ROOT or ROOT in output.parents or output.exists():
        raise ValueError("Build output must be a NEW directory outside the checkout.")
    source_revision = run(["git", "rev-parse", "HEAD"], ROOT).strip()
    if (
        source_revision != args.source_revision
        or run(["git", "status", "--porcelain=v1"], ROOT).strip()
    ):
        raise ValueError("Build requires the exact declared clean source revision.")
    from scripts.accept_installed import audit_wheel, packaging_files
    from scripts.validate_local import source_state

    source_before = source_state(ROOT)
    audit_wheel(wheel, packaging_files(ROOT))
    run([sys.executable, "scripts/check_workbench_toolchain.py"], ROOT)
    # Rebuild locally with the accepted toolchain; do not download or install Node packages.
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise MissingInput("Required local pnpm 10.24.0 is absent.")
    run([pnpm, "--dir", ROOT / "workbench", "build"], ROOT)
    built = tree_files(ROOT / "workbench/dist")
    if {n: file_hash(p) for n, p in dist_files.items()} != {
        n: file_hash(p) for n, p in built.items()
    }:
        raise ValueError("Supplied Workbench dist differs from the fresh accepted source build.")
    node_version = run(["node", "--version"], ROOT).strip().removeprefix("v")
    workbench_version = read_json((ROOT / "workbench/package.json").read_bytes())["version"]
    for path in media_inputs.values():
        require_x64_pe(path)
    inputs = {"python": artifact(runtime), **{n: artifact(p) for n, p in media_inputs.items()}}
    output.parent.mkdir(parents=True, exist_ok=True)
    # Publish the entire result directory with one no-clobber rename, after all verification.
    with tempfile.TemporaryDirectory(prefix=".ai-video-package-", dir=output.parent) as temporary:
        scratch = Path(temporary)
        selected = resolve_wheels(wheel, wheelhouse, args.python_version, scratch)
        app_info, _ = inspect_wheel(wheel)
        version = app_info["version"]
        if app_info["name"] != "video-studio" or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+", version
        ):
            raise ValueError("Invalid application wheel version.")
        publication = scratch / "publication"
        publication.mkdir()
        root = publication / (
            external.package_name(version) if external_media else f"ai-video-{version}-windows-x64"
        )
        root.mkdir()
        extract_zip(runtime, root / "runtime")
        digits = "".join(args.python_version.split(".")[:2])
        pth_name = f"runtime/python{digits}._pth"
        for name in (
            "runtime/python.exe",
            f"runtime/python{digits}.dll",
            f"runtime/python{digits}.zip",
            pth_name,
        ):
            if not (root / name).is_file():
                raise ValueError("Input is not the declared CPython embeddable runtime: " + name)
        runtime_files = tree_files(root / "runtime")
        if any(
            "/" in n or (n.endswith("._pth") and n != Path(pth_name).name) for n in runtime_files
        ):
            raise ValueError("Unexpected embeddable runtime layout/path override.")
        require_x64_pe(root / "runtime/python.exe")
        require_x64_pe(root / f"runtime/python{digits}.dll")
        (root / pth_name).write_bytes(f"python{digits}.zip\n.\nLib/site-packages\n".encode())
        owners = {"runtime/" + name: "python" for name in runtime_files}

        def put(name: str, data: bytes, owner: str):
            validate_names([*owners, name])
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
            owners[name] = owner

        wheels = []
        for path in selected:
            info, contents = inspect_wheel(path)
            for name, data in installed_payload(info, contents).items():
                put(name, data, info["name"])
            wheels.append(info)
        for name, path in media_inputs.items():
            put("media/" + name + ".exe", path.read_bytes(), name)
        for name, path in dist_files.items():
            put("workbench/dist/" + name, path.read_bytes(), "workbench")
        for name, data in format_launchers().items():
            put(name, data, "support")
        verifier = "windows_external_package.py" if external_media else "windows_package.py"
        put("verify_package.py", (ROOT / "app" / verifier).read_bytes(), "support")
        if external_media:
            put("windows_package.py", (ROOT / "app/windows_package.py").read_bytes(), "support")
            put("SETUP.md", (ROOT / "docs/WINDOWS_EXTERNAL_MEDIA_SETUP.md").read_bytes(), "support")
            put(
                "metadata/source.json",
                canonical({k: source_before[k] for k in ("revision", "source_sha256")}),
                "support",
            )
        env = isolated_environment(scratch, None if external_media else root / "media")
        if external_media:
            env["AI_VIDEO_REQUIRE_PINNED_MEDIA"] = "1"
        probe = read_json(
            run([root / "runtime/python.exe", "-I", "-B", "-c", PROBE], scratch, env=env).encode()
        )
        if probe["python"] != args.python_version or probe["engine"]["version"] != version:
            raise ValueError("Embedded Python/application version mismatch.")
        from app.composition.identity import engine_identity

        expected_engine = engine_identity()
        if probe["engine"]["source_sha256"] != expected_engine["source_sha256"]:
            raise ValueError("Packaged engine differs from exact clean source.")
        put("metadata/integration.json", canonical(probe["integration"]), "support")
        schema_name = (
            "windows-package-v2.schema.json" if external_media else "windows-package-v1.schema.json"
        )
        put("metadata/" + schema_name, canonical(format_schema()), "support")
        inventory: list[dict] = [
            {"path": n, "size": p.stat().st_size, "sha256": file_hash(p), "owner": owners[n]}
            for n, p in tree_files(root).items()
        ]
        for item in wheels:
            item["files_sha256"] = group_hash(inventory, item["name"])
        components: dict = {
            "python": {
                "version": args.python_version,
                "input": inputs["python"],
                "pth": pth_name,
                "executable_sha256": file_hash(root / "runtime/python.exe"),
                "stdlib_sha256": file_hash(root / f"runtime/python{digits}.zip"),
            },
            "wheels": sorted(wheels, key=lambda x: x["name"]),
            "workbench": {
                "version": workbench_version,
                "node": node_version,
                "pnpm": "10.24.0",
                "files_sha256": group_hash(inventory, "workbench"),
            },
        }
        for name in media_inputs:
            line = run(
                [root / "media" / (name + ".exe"), "-version"], scratch, env=env
            ).splitlines()[0]
            components[name] = {"input": inputs[name], "version_line": line}
        manifest = {
            "schema": external.SCHEMA if external_media else SCHEMA,
            "product": "ai-video",
            "version": version,
            "architecture": "x64",
            "windows": "Windows 11 x64" if external_media else "Windows 10/11 x64",
            "signed": False,
            "source_revision": source_revision,
            "source_sha256": source_before["source_sha256"],
            "engine": {key: probe["engine"][key] for key in ("version", "source_sha256", "files")},
            "integration_sha256": file_hash(root / "metadata/integration.json"),
            "components": components,
            "inventory": inventory,
            "payload_bytes": sum(item["size"] for item in inventory),
            "limitations": external.LIMITATIONS if external_media else LIMITATIONS,
        }
        if external_media:
            manifest.update(
                variant="external-media", package_revision=external.REVISION, media=external.MEDIA
            )
        (root / MANIFEST).write_bytes(canonical(manifest))
        verified = format_verify(root)
        packaged = read_json(
            run(
                [root / "runtime/python.exe", "-I", "-B", root / "verify_package.py", root],
                scratch,
                env=env,
            ).encode()
        )
        if packaged != verified:
            raise ValueError("Bundled and build-time verifiers disagree.")
        archive = publication / (root.name + ".zip")
        write_zip(root, archive)
        source_after = source_state(ROOT)
        if source_after != source_before:
            raise ValueError("Source changed during package construction.")
        report = {
            "schema": "ai-video-windows-build/v2"
            if external_media
            else "ai-video-windows-build/v1",
            "state": "built-not-accepted",
            "package": artifact(archive),
            "verification": verified,
            "runtime_probe": probe,
            "source_before": source_before,
            "source_after": source_after,
        }
        (publication / "build-report.json").write_bytes(canonical(report))
        # Windows rename refuses an existing destination; never replace another build.
        publication.rename(output)
        return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in (
        "python-embed",
        "wheel",
        "wheelhouse",
        "ffmpeg",
        "ffprobe",
        "workbench-dist",
        "output",
    ):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--source-revision", required=True)
    args = parser.parse_args()
    try:
        report = assemble(args)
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
