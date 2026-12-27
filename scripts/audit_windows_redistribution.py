"""Read-only evidence inventory for an existing ai-video Windows package.

This is a package-specific engineering aid, NOT a redistribution rights decision.
It never modifies the package, invokes bundled executables or fetches sources.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import sys
import zipfile
import zlib
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import BinaryIO

from app.windows_package import (
    MANIFEST,
    MAX_BYTES,
    plain_path,
    read_json,
    safe_name,
    validate_names,
    verify_package,
)


SCHEMA = "ai-video-redistribution-audit/v1"
FACTS_SCHEMA = "ai-video-redistribution-facts/v1"
MAX_FACT_BYTES = 1024 * 1024
MAX_METADATA_BYTES = 262144
MAX_SUPPLIER_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_SUPPLIER_MEDIA_BYTES = 512 * 1024 * 1024
MAX_SUPPLIER_ARCHIVE_ENTRIES = 4096
SUPPLIER_MEDIA_PATH = re.compile(
    r"(?:[A-Za-z0-9][A-Za-z0-9._-]{0,119}/)?bin/(ffmpeg|ffprobe)\.exe\Z"
)
NOTICE_NAME = re.compile(
    r"^(?:licen[sc]e|notice|copying|copyright)(?:[._-][a-z0-9][a-z0-9._-]*)?$",
    re.IGNORECASE,
)
# Candidate filenames only: avoid treating a license-named script/media file as a legal notice.
NON_NOTICE_SUFFIXES = (
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".exe",
    ".dll",
    ".pyd",
    ".so",
    ".mp4",
    ".png",
)


def is_notice_path(name: str) -> bool:
    filename = name.rsplit("/", 1)[-1]
    return NOTICE_NAME.fullmatch(filename) is not None and not filename.casefold().endswith(
        NON_NOTICE_SUFFIXES
    )


def wheel_license_headers(path: Path) -> dict:
    """Read bounded wheel METADATA headers, not installed modules or payload code."""
    path = plain_path(path)
    if not path.is_file() or path.stat().st_size > MAX_METADATA_BYTES:
        raise ValueError("Missing or oversized wheel METADATA.")
    message = BytesHeaderParser().parsebytes(path.read_bytes())
    expression = message.get("License-Expression") or message.get("License")
    if expression is not None:
        expression = str(expression).strip()
        if not expression or len(expression) > 160 or "\n" in expression:
            expression = None
    files = message.get_all("License-File", [])
    if len(files) > 32 or any(len(str(item)) > 240 for item in files):
        raise ValueError("Unbounded wheel License-File metadata.")
    return {
        "declaration": expression,
        "declared_files": sorted(str(item) for item in files),
    }


def read_facts(path: Path) -> dict:
    path = plain_path(path)
    if not path.is_file() or path.stat().st_size > MAX_FACT_BYTES:
        raise ValueError("Missing or oversized redistribution facts.")
    facts = read_json(path.read_bytes())
    if not isinstance(facts, dict) or facts.get("Schema") != FACTS_SCHEMA:
        raise ValueError("Unexpected redistribution facts schema.")
    return facts


def bound_media_facts(manifest: dict, manifest_sha256: str, facts: dict | None) -> list[dict]:
    """Bind previously collected media output to exact packaged executable hashes."""
    if facts is not None:
        if (
            facts.get("PackageManifestSha256") != manifest_sha256
            or facts.get("PackageSourceRevision") != manifest["source_revision"]
            or facts.get("PackageModified") is not False
        ):
            raise ValueError("Redistribution facts do not match the immutable package.")
        media = facts.get("Media")
        if not isinstance(media, list) or len(media) != 2:
            raise ValueError("Media facts require exactly two executable records.")
        by_name = {item.get("Name"): item for item in media if isinstance(item, dict)}
        if set(by_name) != {"ffmpeg", "ffprobe"}:
            raise ValueError("Missing, duplicate or unexpected media facts.")
    else:
        by_name = {}

    records = []
    for name in ("ffmpeg", "ffprobe"):
        expected = manifest["components"][name]
        sha = expected["input"]["sha256"]
        observed = by_name.get(name)
        if observed is None:
            records.append({"name": name, "sha256": sha, "evidence": "UNKNOWN"})
            continue
        first_line = str(observed.get("VersionText", "")).splitlines()
        if (
            observed.get("Sha256") != sha
            or not first_line
            or first_line[0].strip() != expected["version_line"]
        ):
            raise ValueError("Media facts differ from the package identity: " + name)
        version_text = str(observed.get("VersionText", ""))
        license_text = str(observed.get("LicenseText", ""))
        if len(version_text) > 131072 or len(license_text) > 131072:
            raise ValueError("Unbounded media output in redistribution facts.")
        gpl = bool(
            re.search(r"GNU General Public License", license_text, re.IGNORECASE)
            and re.search(r"version 3", license_text, re.IGNORECASE)
        )
        records.append(
            {
                "name": name,
                "sha256": sha,
                "evidence": "BOUND_TO_MANIFEST",
                "gpl_version_3_text_observed": gpl,
                "reported_flags": {
                    flag: flag in version_text
                    for flag in ("--enable-gpl", "--enable-version3", "--enable-libx264")
                },
                "corresponding_source": "NOT_VERIFIED",
            }
        )
    return records


def _hash_supplier_archive(stream: BinaryIO) -> str:
    """Hash the held supplier file without trusting an earlier size observation."""
    stream.seek(0)
    checksum = hashlib.sha256()
    size = 0
    while block := stream.read(min(1024 * 1024, MAX_SUPPLIER_ARCHIVE_BYTES + 1 - size)):
        size += len(block)
        if size > MAX_SUPPLIER_ARCHIVE_BYTES:
            raise ValueError("Supplier archive exceeds the byte budget.")
        checksum.update(block)
    if not size:
        raise ValueError("Supplier archive is empty.")
    return checksum.hexdigest()


def _supplier_members(supplier: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Apply shared Windows path rules while allowing harmless empty vendor directories."""
    members = supplier.infolist()
    if len(members) > MAX_SUPPLIER_ARCHIVE_ENTRIES:
        raise ValueError("Supplier archive exceeds the member limit.")
    if sum(member.file_size for member in members) > MAX_BYTES:
        raise ValueError("Supplier archive exceeds the declared size budget.")
    explicit: dict[str, str] = {}
    directories = []
    files = []
    for member in members:
        name = member.filename[:-1] if member.is_dir() else member.filename
        safe_name(name)
        if member.orig_filename != member.filename or name.casefold() in explicit:
            raise ValueError("Duplicate, case-colliding or NUL supplier member.")
        explicit[name.casefold()] = name
        mode = (member.external_attr >> 16) & 0o170000
        allowed = {0, stat.S_IFDIR} if member.is_dir() else {0, stat.S_IFREG}
        if mode not in allowed or member.external_attr & 0x400 or member.flag_bits & 1:
            raise ValueError("Linked, reparse, encrypted or special supplier member.")
        if member.is_dir():
            if name.rsplit("/", 1)[-1].casefold() in {"ffmpeg.exe", "ffprobe.exe"}:
                raise ValueError("Supplier media member cannot be a directory.")
            directories.append(name)
        else:
            if member.external_attr & 0x10:
                raise ValueError("Supplier file carries a directory attribute.")
            files.append(member)
    leaves = [member.filename for member in files]
    for directory in directories:
        descendants = [
            name
            for folded, name in explicit.items()
            if folded.startswith(directory.casefold() + "/")
        ]
        if any(not name.startswith(directory + "/") for name in descendants):
            raise ValueError("Case-colliding supplier directory.")
        if not descendants:
            leaves.append(directory)
    validate_names(leaves)
    return files


def verify_supplier_archive(
    archive_path: Path, expected_archive_sha256: str, manifest: dict
) -> dict:
    """Read only two closed media members of one caller-pinned supplier ZIP.

    This proves executable byte equality, not publisher authenticity,
    complete corresponding source, legal obligations, or release approval.
    """

    if re.fullmatch(r"[0-9a-f]{64}", expected_archive_sha256) is None:
        raise ValueError("A reviewed lowercase supplier archive SHA-256 is required.")
    archive_path = plain_path(archive_path)
    if (
        not archive_path.is_file()
        or not 0 < archive_path.stat().st_size <= MAX_SUPPLIER_ARCHIVE_BYTES
    ):
        raise ValueError("Missing or oversized supplier archive.")
    observed_hashes = {}
    try:
        with archive_path.open("rb") as archive_stream:
            if _hash_supplier_archive(archive_stream) != expected_archive_sha256:
                raise ValueError("Supplier archive differs from its reviewed SHA-256.")
            archive_stream.seek(0)
            with zipfile.ZipFile(archive_stream) as supplier:
                try:
                    members = _supplier_members(supplier)
                except ValueError as error:
                    raise ValueError("Supplier archive has invalid members or paths.") from error
                selected = {}
                for member in members:
                    match = SUPPLIER_MEDIA_PATH.fullmatch(member.filename)
                    if match is None:
                        if member.filename.rsplit("/", 1)[-1].casefold() in {
                            "ffmpeg.exe",
                            "ffprobe.exe",
                        }:
                            raise ValueError("Supplier media member has an unsupported path.")
                        continue
                    name = match.group(1)
                    if name in selected:
                        raise ValueError("Ambiguous supplier media member: " + name)
                    if (
                        member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or not 0 < member.file_size <= MAX_SUPPLIER_MEDIA_BYTES
                    ):
                        raise ValueError("Invalid supplier media member: " + name)
                    selected[name] = member
                if set(selected) != {"ffmpeg", "ffprobe"}:
                    raise ValueError("Supplier archive must contain exactly two media executables.")
                if len({member.filename.rsplit("/", 1)[0] for member in selected.values()}) != 1:
                    raise ValueError("Supplier media executables must share one release directory.")
                for name in ("ffmpeg", "ffprobe"):
                    checksum = hashlib.sha256()
                    read_bytes = 0
                    with supplier.open(selected[name]) as member_stream:
                        for block in iter(lambda: member_stream.read(1024 * 1024), b""):
                            read_bytes += len(block)
                            if read_bytes > MAX_SUPPLIER_MEDIA_BYTES:
                                raise ValueError("Supplier media member exceeds the byte budget.")
                            checksum.update(block)
                    if read_bytes != selected[name].file_size:
                        raise ValueError("Supplier media member length changed: " + name)
                    actual = checksum.hexdigest()
                    expected = manifest["components"][name]["input"]["sha256"]
                    if actual != expected:
                        raise ValueError(
                            "Supplier executable differs from accepted package: " + name
                        )
                    observed_hashes[name] = actual
            if _hash_supplier_archive(archive_stream) != expected_archive_sha256:
                raise ValueError("Supplier archive changed during comparison.")
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        OSError,
        RuntimeError,
    ) as error:
        raise ValueError("Supplier archive is unreadable or corrupt.") from error

    return {
        "evidence": "CALLER_PINNED_BINARY_MATCH",
        "archive_sha256": expected_archive_sha256,
        "media_sha256": observed_hashes,
        "corresponding_source": "NOT_VERIFIED",
        "redistribution_approval": "NOT_DETERMINED",
    }


def audit_package(
    root: Path,
    manifest_sha256: str,
    facts: dict | None = None,
    supplier_archive: Path | None = None,
    expected_supplier_sha256: str | None = None,
) -> dict:
    """Verify the immutable package before reading bounded, declared metadata files."""
    if (supplier_archive is None) != (expected_supplier_sha256 is None):
        raise ValueError("Supplier archive and its reviewed SHA-256 must be supplied together.")
    root = plain_path(root)
    verified = verify_package(root, manifest_sha256)
    manifest = read_json((root / MANIFEST).read_bytes())
    notices = [
        {"path": item["path"], "owner": item["owner"], "sha256": item["sha256"]}
        for item in manifest["inventory"]
        if is_notice_path(item["path"])
    ]
    notices.sort(key=lambda item: item["path"])
    by_owner: dict[str, list[str]] = {}
    for notice in notices:
        by_owner.setdefault(notice["owner"], []).append(notice["path"])

    wheels = []
    gaps = []
    for wheel in manifest["components"]["wheels"]:
        headers = wheel_license_headers(root / wheel["metadata"])
        matched = by_owner.get(wheel["name"], [])
        wheels.append(
            {
                "name": wheel["name"],
                "version": wheel["version"],
                "license_declaration": headers["declaration"],
                "license_files_declared": headers["declared_files"],
                "notice_paths_observed": matched,
            }
        )
        if not matched:
            gaps.append("NO_LICENSE_NAMED_FILE: " + wheel["name"])
        if not headers["declaration"]:
            gaps.append("LICENSE_DECLARATION_UNCONFIRMED: " + wheel["name"])

    if not by_owner.get("python"):
        gaps.append("CPYTHON_NOTICE_NOT_OBSERVED")
    if not by_owner.get("workbench"):
        gaps.append("WORKBENCH_NOTICE_NOT_OBSERVED")
    if not by_owner.get("ffmpeg") or not by_owner.get("ffprobe"):
        gaps.append("FFMPEG_NOTICE_NOT_OBSERVED")
    if facts is None:
        gaps.append("EXACT_MEDIA_LICENSE_OUTPUT_NOT_BOUND")
    gaps.extend(
        [
            "CORRESPONDING_SOURCE_AND_LICENSE_OBLIGATIONS_NOT_VERIFIED",
            "PLATFORM_SUPPORT_AND_SIGNING_NOT_QUALIFIED_BY_THIS_AUDIT",
        ]
    )

    result = {
        "schema": SCHEMA,
        "status": "COLLECTED",
        "redistribution_approval": "NOT_DETERMINED",
        "package": {
            "version": manifest["version"],
            "source_revision": manifest["source_revision"],
            "manifest_sha256": verified["manifest_sha256"],
            "windows_manifest_claim": manifest["windows"],
            "signed": manifest["signed"],
        },
        "license_named_inventory": notices,
        "wheels": wheels,
        "media": bound_media_facts(manifest, verified["manifest_sha256"], facts),
        "unresolved": gaps,
    }
    if supplier_archive is not None and expected_supplier_sha256 is not None:
        result["supplier_archive"] = verify_supplier_archive(
            supplier_archive, expected_supplier_sha256, manifest
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--facts", type=Path)
    parser.add_argument("--supplier-archive", type=Path)
    parser.add_argument("--expected-supplier-sha256")
    args = parser.parse_args(argv)
    if re.fullmatch(r"[0-9a-f]{64}", args.expected_manifest_sha256) is None:
        parser.error("An exact lowercase manifest SHA-256 is required.")
    try:
        facts = read_facts(args.facts) if args.facts is not None else None
        result = audit_package(
            args.package,
            args.expected_manifest_sha256,
            facts,
            supplier_archive=args.supplier_archive,
            expected_supplier_sha256=args.expected_supplier_sha256,
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(json.dumps({"status": "FAIL", "reason": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
