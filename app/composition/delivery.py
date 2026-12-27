"""Self-contained production handoff: frozen inputs, outputs, review, and verification."""

from __future__ import annotations

import html
import math
import re
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageOps

from app.media_runtime import check_stop, runtime_status

from .bundles import (
    ProductionInput,
    load_production,
    pack_production,
    prepare_audio,
    publish_production,
)
from .identity import engine_identity
from .packages import CompositionError, bounded_read, canonical, digest, read_json
from .progress import emit_progress
from .project import atomic_write
from .raster import RulesCompositor
from .render import captions_srt, file_digest, render_project, verify_output


MAX_DELIVERY_BYTES = 1024 * 1024 * 1024
MAX_REVIEW_BYTES = 64 * 1024 * 1024
_FIXED_FILES = {
    "production.zip",
    "runtime.json",
    "README.txt",
    "review/index.html",
    "review/index.json",
    "render/job.json",
    "render/result/video.mp4",
    "render/result/plan.json",
    "render/result/captions.srt",
    "render/result/receipt.json",
}


def _samples(snapshot: ProductionInput) -> list[dict]:
    samples = []
    offset = 0
    for index, scene in enumerate(snapshot.plan.scenes):
        for frame in sorted({0, scene.frames // 2, scene.frames - 1}):
            samples.append(
                {
                    "scene": scene.id,
                    "scene_index": index,
                    "frame": frame,
                    "global_frame": offset + frame,
                    "file": f"review/s{index:03d}-f{frame:06d}.png",
                }
            )
        offset += scene.frames
    return samples


def _review(
    snapshot: ProductionInput, output: Path, deadline: float, cancel_file: Path | None
) -> None:
    (output / "review").mkdir()
    samples = _samples(snapshot)
    size = 0
    compositor = RulesCompositor(snapshot)
    cards = []
    try:
        for sample in samples:
            check_stop(deadline, cancel_file)
            with compositor.frame(sample["scene_index"], sample["frame"]) as frame:
                with ImageOps.contain(frame, (480, 480), Image.Resampling.LANCZOS) as thumb:
                    target = output / sample["file"]
                    thumb.save(target, format="PNG")
            size += target.stat().st_size
            if size > MAX_REVIEW_BYTES:
                raise CompositionError("Delivery review exceeds the thumbnail budget.")
            caption = html.escape(f"{sample['scene']} / frame {sample['frame']}")
            filename = sample["file"].removeprefix("review/")
            cards.append(
                f'<figure><img src="{filename}" alt="{caption}">'
                f"<figcaption>{caption}</figcaption></figure>"
            )
    finally:
        compositor.close()
    title = html.escape(snapshot.plan.title)
    document = (
        f"<!doctype html>\n"
        f'<html lang="en"><meta charset="utf-8"><meta name="viewport"'
        f' content="width=device-width,initial-scale=1">\n'
        f"<title>{title}</title>\n"
        f"<style>body{{font:16px system-ui,sans-serif;max-width:1100px;margin:36px"
        f" auto;padding:0 24px;background:#111820;color:#edf2f5}}\n"
        f"video{{width:100%;max-height:65vh;background:#000}}section{{display:grid;"
        f"grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:18px}}\n"
        f"figure{{margin:0}}img{{width:100%;"
        f"object-fit:contain}}figcaption,p{{color:#b9c7d2}}a{{color:#88d8cc}}</style>\n"
        f"<h1>{title}</h1><p>Frozen production review. No server or network required."
        f" Technical verification does not assess artistic quality.</p>\n"
        f'<video controls preload="metadata" src="../render/result/video.mp4"></video>\n'
        f'<p><a href="../production.zip">Production inputs</a> · <a'
        f' href="../render/result/captions.srt">Captions</a> ·\n'
        f'<a href="../render/result/receipt.json">Render receipt</a></p>\n'
        f"<section>{''.join(cards)}</section>\n"
        f"<p>Selected thumbnails are not exhaustive. Watch the full video before"
        f" distribution.</p></html>"
    )
    atomic_write(output / "review/index.html", document.encode("utf-8"))
    atomic_write(output / "review/index.json", canonical(samples))


def _inventory(output: Path, *, assembling: bool = False) -> dict:
    """Enumerate only regular, bounded delivery files; never follow links/reparse points."""
    if (
        output.is_symlink()
        or not output.is_dir()
        or getattr(output.lstat(), "st_file_attributes", 0) & 0x400
    ):
        raise CompositionError("Delivery root must be a regular directory.")
    files = {}
    total = 0
    count = 0
    pending = [output]
    while pending:
        parent = pending.pop()
        for entry in parent.iterdir():
            count += 1
            if count > 512:
                raise CompositionError("Delivery exceeds entry count limit.")
            info = entry.lstat()
            if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise CompositionError("Delivery cannot contain links or reparse points.")
            name = entry.relative_to(output).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if name not in {"review", "render", "render/result"}:
                    raise CompositionError("Unexpected delivery directory.")
                pending.append(entry)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise CompositionError("Delivery contains a special file.")
            if name == ".assembling":
                if assembling:
                    continue
                raise CompositionError("Delivery is incomplete; no accepted handoff is available.")
            total += info.st_size
            if total > MAX_DELIVERY_BYTES:
                raise CompositionError("Delivery exceeds its byte budget.")
            if name == "manifest.json":
                if info.st_size > 2_000_000:
                    raise CompositionError("Delivery manifest exceeds metadata limit.")
                continue
            if name not in _FIXED_FILES and not re.fullmatch(
                r"review/s[0-9]{3}-f[0-9]{6}\.png", name
            ):
                raise CompositionError("Unexpected delivery file.")
            files[name] = {"sha256": file_digest(entry), "size": info.st_size}
    return files


def _verify(
    output: Path,
    *,
    decode: bool,
    require_engine_match: bool,
    assembling: bool = False,
    timeout: float = 300,
    cancel_file: Path | None = None,
) -> dict:
    files = _inventory(output, assembling=assembling)
    manifest = read_json(bounded_read(output / "manifest.json", 2_000_000))
    expected_keys = {
        "schema",
        "state",
        "plan_sha256",
        "engine_source_sha256",
        "files",
        "assessment",
    }
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected_keys
        or manifest.get("schema") != "ai-video-delivery/v1"
        or manifest.get("state") != "complete"
        or manifest.get("assessment")
        != {"technical": "verified", "artistic": "not_assessed_by_command"}
        or not isinstance(manifest.get("files"), dict)
        or set(manifest["files"]) != set(files)
    ):
        raise CompositionError("Invalid delivery manifest.")
    for name, entry in files.items():
        record = manifest["files"][name]
        if (
            not isinstance(record, dict)
            or set(record) != {"sha256", "size"}
            or type(record.get("size")) is not int
            or record != entry
        ):
            raise CompositionError("Delivery integrity mismatch: " + name)
    snapshot = load_production(output / "production.zip")
    expected = _FIXED_FILES | {sample["file"] for sample in _samples(snapshot)}
    if set(files) != expected:
        raise CompositionError("Delivery file set does not match its production.")
    if read_json(bounded_read(output / "review/index.json", 2_000_000)) != _samples(snapshot):
        raise CompositionError("Review index does not match the production timeline.")
    plan = snapshot.plan.encoded()
    recorded = bounded_read(output / "render/result/plan.json", 2_000_000)
    if recorded != plan or digest(plan) != manifest["plan_sha256"]:
        raise CompositionError("Delivered input and rendered plan are different.")
    receipt = verify_output(
        output / "render", decode=decode, timeout=timeout, cancel_file=cancel_file
    )
    audio = prepare_audio(snapshot)
    if (
        receipt.get("project_schema") != snapshot.plan.schema_name
        or receipt.get("plan_sha256") != digest(plan)
        or receipt.get("inputs") != snapshot.receipt_inputs()
        or receipt.get("audio_hash") != (digest(audio) if audio is not None else None)
        or bounded_read(output / "render/result/captions.srt", 2_000_000)
        != captions_srt(snapshot.plan)
    ):
        raise CompositionError("Rendered input identities do not match the delivered production.")
    runtime = read_json(bounded_read(output / "runtime.json", 2_000_000))
    if (
        not isinstance(runtime, dict)
        or set(runtime) != {"schema", "version", "source_sha256", "files", "environment"}
        or runtime.get("schema") != "ai-video-engine/v1"
        or not isinstance(runtime.get("version"), str)
        or runtime.get("version") != receipt.get("engine")
        or not isinstance(runtime.get("environment"), dict)
        or set(runtime["environment"]) != {"python", "pillow", "pydantic"}
        or any(not isinstance(v, str) or not v for v in runtime["environment"].values())
        or not isinstance(runtime.get("files"), dict)
        or not 1 <= len(runtime["files"]) <= 256
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z_]+(?:/[a-z_]+)*\.py", name)
            or not isinstance(value, str)
            or not re.fullmatch(r"[0-9a-f]{64}", value)
            for name, value in runtime["files"].items()
        )
        or digest(canonical(runtime["files"])) != runtime.get("source_sha256")
        or runtime != receipt.get("engine_identity")
        or runtime.get("source_sha256") != manifest["engine_source_sha256"]
    ):
        raise CompositionError("Runtime identity is inconsistent with the render.")
    if require_engine_match:
        current = engine_identity()
        if runtime != current or runtime_status()["versions"] != receipt["environment"]["tools"]:
            raise CompositionError("Installed engine or toolchain does not match this delivery.")
    return manifest


def verify_delivery(
    output: Path, *, decode: bool = False, require_engine_match: bool = False
) -> dict:
    """Verify handoff consistency. This is not a signature or proof of artistic quality."""
    return _verify(output, decode=decode, require_engine_match=require_engine_match)


def create_delivery(
    source: Path,
    destination: Path,
    *,
    timeout: float = 300,
    cancel_file: Path | None = None,
    _input_guard: Callable[[dict], None] | None = None,
) -> dict:
    """Freeze v2 inputs once and publish an accepted delivery only after all checks pass."""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise CompositionError("Delivery timeout must be positive and at most 3600 seconds.")
    deadline = time.monotonic() + timeout
    check_stop(deadline, cancel_file)
    emit_progress("delivery", "validating")
    snapshot = load_production(source)
    if _input_guard is not None:
        _input_guard(
            {
                "project_schema": snapshot.plan.schema_name,
                "plan_sha256": digest(snapshot.plan.encoded()),
                "inputs": snapshot.receipt_inputs(),
            }
        )
    runtime = engine_identity()
    check_stop(deadline, cancel_file)
    destination.mkdir(parents=True, exist_ok=False)
    committed = False
    try:
        atomic_write(destination / ".assembling", b"incomplete")
        # Both the packed inputs and the render come from the same owned snapshot.
        emit_progress("delivery", "freezing")
        staged = destination / ".snapshot"
        publish_production(snapshot, staged)
        pack_production(staged, destination / "production.zip")
        shutil.rmtree(staged)
        check_stop(deadline, cancel_file)
        render_project(
            destination / "production.zip",
            destination / "render",
            timeout=deadline - time.monotonic(),
            cancel_file=cancel_file,
        )
        emit_progress("delivery", "reviewing")
        _review(snapshot, destination, deadline, cancel_file)
        if engine_identity() != runtime:
            raise CompositionError("Engine source changed while building the delivery.")
        atomic_write(destination / "runtime.json", canonical(runtime))
        instructions = (
            "AI-VIDEO PRODUCTION DELIVERY\n\n"
            "Open review/index.html for a local video and thumbnail review.\n"
            "The source ZIP, not this delivery folder, is the production import input.\n"
            "With the recorded ai-video engine and FFmpeg/FFprobe installed, from this folder:\n\n"
            "python -m app.composition verify-delivery . --decode\n"
            "python -m app.composition verify-delivery . --require-engine-match\n"
            "python -m app.composition import-production production.zip ../new-project\n"
            "python -m app.composition render ../new-project ../new-render\n"
            "python -m app.composition verify-output ../new-render --decode\n\n"
            "Use new destinations. No code, fonts, runtime installers, "
            "or credentials are included.\n"
            "Runtime source hashes and dependency versions are in runtime.json.\n"
            "This is integrity/technical verification, not a signature, "
            "rights clearance, or visual approval.\n"
            "Raw assets may retain metadata. Review inputs before distributing the full folder.\n"
        )
        atomic_write(destination / "README.txt", instructions.encode())
        manifest = {
            "schema": "ai-video-delivery/v1",
            "state": "complete",
            "plan_sha256": digest(snapshot.plan.encoded()),
            "engine_source_sha256": runtime["source_sha256"],
            "files": _inventory(destination, assembling=True),
            "assessment": {"technical": "verified", "artistic": "not_assessed_by_command"},
        }
        atomic_write(destination / "manifest.json", canonical(manifest))
        emit_progress("delivery", "verifying")
        _verify(
            destination,
            decode=True,
            require_engine_match=False,
            assembling=True,
            timeout=deadline - time.monotonic(),
            cancel_file=cancel_file,
        )
        check_stop(deadline, cancel_file)
        (destination / ".assembling").unlink()
        committed = True
        emit_progress("delivery", "complete")
        return manifest
    finally:
        if not committed:
            shutil.rmtree(destination, ignore_errors=True)
