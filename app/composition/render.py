"""Small offline compositor with bounded jobs and atomic result publication."""

from __future__ import annotations

import functools
import hashlib
import math
import platform
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import PIL
from PIL import Image

from app.media_runtime import (
    MediaError,
    RenderCancelled,
    check_stop,
    parse_frame_rate,
    probe_media,
    run_frame_tool,
    run_tool,
    runtime_status,
)

from . import __version__
from .identity import engine_identity
from .packages import (
    PRODUCER_REVISION,
    AssetPackage,
    CompositionError,
    bounded_read,
    canonical,
    digest,
    frame_hash_at,
    read_json,
)
from .progress import emit_progress
from .project import Project, atomic_write, validate_project


if TYPE_CHECKING:
    from .rules import Production


MAX_FRAME_BYTES = 512 * 1024 * 1024
DEFAULT_FRAME_TRANSPORT = "pipe"


class Compositor:
    def __init__(self, plan: Project, packages: dict[str, AssetPackage]):
        self.plan = plan
        self.packages = packages
        self._image = functools.lru_cache(maxsize=8)(self._resize)

    def _resize(self, alias: str, key: str, width: int, height: int) -> Image.Image:
        image = self.packages[alias].image(key)
        with image:
            return image.resize((width, height), Image.Resampling.LANCZOS)

    def frame(self, scene_index: int, frame_index: int) -> Image.Image:
        if not 0 <= scene_index < len(self.plan.scenes):
            raise CompositionError("Scene index is out of range.")
        scene = self.plan.scenes[scene_index]
        if not 0 <= frame_index < scene.frames:
            raise CompositionError("Frame index is out of range.")
        image = Image.new("RGBA", (self.plan.width, self.plan.height), scene.color)
        for layer in scene.layers:
            manifest = self.packages[layer.asset].manifest
            key = manifest.anchor_hash
            if layer.clip is not None:
                clip = next(clip for clip in manifest.clips if clip.id == layer.clip)
                key = frame_hash_at(clip, frame_index, self.plan.fps, layer.end_mode)
            width = max(1, round(layer.width * self.plan.width))
            height = max(1, round(layer.height * self.plan.height))
            transformed = self._image(layer.asset, key, width, height)
            image.alpha_composite(
                transformed, (round(layer.x * self.plan.width), round(layer.y * self.plan.height))
            )
        return image.convert("RGB")

    def close(self) -> None:
        self._image.cache_clear()


def captions_srt(plan: Project | Production) -> bytes:
    def timestamp(frame: int) -> str:
        milliseconds = frame * 1000 // plan.fps
        seconds, milliseconds = divmod(milliseconds, 1000)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"

    rows: list[str] = []
    start = 0
    for scene in plan.scenes:
        if scene.caption:
            rows.append(
                f"{len(rows) + 1}\n{timestamp(start)} --> {timestamp(start + scene.frames)}"
                f"\n{scene.caption}\n"
            )
        start += scene.frames
    return ("\n".join(rows) + ("\n" if rows else "")).encode("utf-8")


def _verify_streams(data: dict, plan: Project | Production, audio: bool, captions: bool) -> dict:
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("streams"), list)
        or not isinstance(data.get("format"), dict)
        or any(not isinstance(stream, dict) for stream in data["streams"])
    ):
        raise MediaError("Rendered output has malformed metadata.")
    videos = [stream for stream in data["streams"] if stream.get("codec_type") == "video"]
    audios = [stream for stream in data["streams"] if stream.get("codec_type") == "audio"]
    subtitles = [stream for stream in data["streams"] if stream.get("codec_type") == "subtitle"]
    total = sum(scene.frames for scene in plan.scenes)
    try:
        if len(videos) != 1:
            raise MediaError("Rendered output must have exactly one video stream.")
        video = videos[0]
        if (
            video["codec_name"] != "h264"
            or video["width"] != plan.width
            or video["height"] != plan.height
            or video.get("pix_fmt") != "yuv420p"
            or int(video["nb_read_frames"]) != total
            or parse_frame_rate(video["avg_frame_rate"]) != plan.fps
        ):
            raise MediaError("Rendered video does not match the scene plan.")
        duration = float(data["format"]["duration"])
        if (
            not math.isfinite(duration)
            or duration <= 0
            or abs(duration - total / plan.fps) > 1 / plan.fps + 0.05
        ):
            raise MediaError("Rendered duration does not match the timeline.")
        if len(audios) != int(audio) or (audio and audios[0]["codec_name"] != "aac"):
            raise MediaError("Narration stream is missing or unexpected.")
        if len(subtitles) != int(captions) or (
            captions and subtitles[0]["codec_name"] != "mov_text"
        ):
            raise MediaError("Caption stream is missing or unexpected.")
        return {
            "video_frames": total,
            "width": plan.width,
            "height": plan.height,
            "fps": plan.fps,
            "duration_seconds": duration,
            "audio": audio,
            "captions": captions,
            "full_decode": "passed",
        }
    except (ValueError, KeyError, TypeError) as error:
        raise MediaError("Rendered output has incomplete metadata.") from error


def file_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def render_project(
    root: Path,
    output: Path,
    *,
    timeout: float = 300,
    cancel_file: Path | None = None,
    frame_transport: str = DEFAULT_FRAME_TRANSPORT,
    _input_guard: Callable[[dict], None] | None = None,
) -> dict:
    """Own a new job directory; only result/ is a completed, verified production."""
    if frame_transport not in ("png", "pipe"):
        raise CompositionError("Frame transport must be png or pipe.")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise CompositionError("Render timeout must be between zero and 3600 seconds.")
    deadline = time.monotonic() + timeout
    check_stop(deadline, cancel_file)
    emit_progress("render", "validating")
    identity = engine_identity()
    plan, packages, audio, compositor, input_receipt = production_inputs(root)
    working = None
    started = False
    try:
        if _input_guard is not None:
            _input_guard(
                {
                    "project_schema": plan.schema_name,
                    "plan_sha256": digest(plan.encoded()),
                    "inputs": input_receipt,
                    "audio_hash": digest(audio) if audio is not None else None,
                }
            )
        tools = runtime_status(deadline=deadline, cancel_file=cancel_file)
        if not tools["tools_ready"]:
            raise MediaError("Required media tools are not ready: " + "; ".join(tools["errors"]))
        check_stop(deadline, cancel_file)
        output.mkdir(parents=True, exist_ok=False)
        started = True
        working = output / ".working"
        atomic_write(output / "job.json", canonical({"state": "rendering"}))
        working.mkdir()
        frames = working / "frames"
        if frame_transport == "png":
            frames.mkdir()
        result = working / "result"
        result.mkdir()
        frame_number = 0
        frame_bytes = 0
        raw_hash = hashlib.sha256()
        total_frames = sum(scene.frames for scene in plan.scenes)

        def generate_frames() -> Iterator[bytes]:
            nonlocal frame_number, frame_bytes
            for scene_index, scene in enumerate(plan.scenes):
                for frame_index in range(scene.frames):
                    check_stop(deadline, cancel_file)
                    with compositor.frame(scene_index, frame_index) as image:
                        if image.mode != "RGB" or image.size != (plan.width, plan.height):
                            raise MediaError("Compositor returned an invalid RGB frame.")
                        raw = image.tobytes()
                        raw_hash.update(raw)
                        if frame_transport == "png":
                            target = frames / f"{frame_number:06d}.png"
                            image.save(target, format="PNG")
                            frame_bytes += target.stat().st_size
                            if frame_bytes > MAX_FRAME_BYTES:
                                raise MediaError("Intermediate frame storage budget exceeded.")
                    frame_number += 1
                    if frame_number % plan.fps == 0 or frame_number == total_frames:
                        emit_progress(
                            "render",
                            "compositing",
                            completed_frames=frame_number,
                            total_frames=total_frames,
                        )
                    yield raw

        captions = captions_srt(plan)
        (result / "captions.srt").write_bytes(captions)
        (result / "plan.json").write_bytes(plan.encoded())
        arguments = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-n",
        ]
        if frame_transport == "png":
            arguments += [
                "-protocol_whitelist",
                "file",
                "-f",
                "image2",
                "-framerate",
                str(plan.fps),
                "-start_number",
                "0",
                "-i",
                str((frames / "%06d.png").resolve()),
            ]
        else:
            arguments += [
                "-protocol_whitelist",
                "pipe",
                "-f",
                "rawvideo",
                "-pixel_format",
                "rgb24",
                "-video_size",
                f"{plan.width}x{plan.height}",
                "-framerate",
                str(plan.fps),
                "-i",
                "pipe:0",
            ]
        if audio is not None:
            (working / "narration.wav").write_bytes(audio)
            arguments += [
                "-protocol_whitelist",
                "file",
                "-f",
                "wav",
                "-i",
                str((working / "narration.wav").resolve()),
            ]
        if captions:
            arguments += [
                "-protocol_whitelist",
                "file",
                "-f",
                "srt",
                "-i",
                str((result / "captions.srt").resolve()),
            ]
        arguments += ["-map", "0:v:0"]
        duration = total_frames / plan.fps
        if audio is not None:
            arguments += [
                "-map",
                "1:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-af",
                f"apad,atrim=duration={duration:.9f},asetpts=PTS-STARTPTS",
            ]
        if captions:
            arguments += ["-map", f"{2 if audio is not None else 1}:s:0", "-c:s", "mov_text"]
        arguments += [
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            "-fps_mode",
            "cfr",
            "-t",
            f"{duration:.9f}",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-movflags",
            "+faststart",
            str((result / "video.mp4").resolve()),
        ]
        emit_progress("render", "compositing", completed_frames=0, total_frames=total_frames)
        if frame_transport == "png":
            for _ in generate_frames():
                pass
            emit_progress("render", "encoding")
            run_tool(arguments, deadline - time.monotonic(), cancel_file)
        else:
            run_frame_tool(
                arguments,
                generate_frames(),
                frame_bytes=plan.width * plan.height * 3,
                timeout=deadline - time.monotonic(),
                cancel_file=cancel_file,
                input_complete=lambda: emit_progress("render", "encoding"),
            )
        emit_progress("render", "verifying")
        metadata = probe_media(
            result / "video.mp4",
            count_frames=True,
            timeout=deadline - time.monotonic(),
            cancel_file=cancel_file,
        )
        validation = _verify_streams(metadata, plan, audio is not None, bool(captions))
        # Frame counts alone cannot establish that every encoded stream decodes.
        run_tool(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-i",
                str((result / "video.mp4").resolve()),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-f",
                "null",
                "-",
            ],
            deadline - time.monotonic(),
            cancel_file,
        )
        receipt = {
            "schema": "ai-video-receipt/v1",
            "state": "validated",
            "engine": __version__,
            "project_schema": plan.schema_name,
            "engine_identity": identity,
            "plan_sha256": digest(plan.encoded()),
            "producer_contract_revision": PRODUCER_REVISION
            if plan.schema_name.endswith("/v1")
            else None,
            "environment": {
                "system": platform.system(),
                "python": platform.python_version(),
                "pillow": PIL.__version__,
                "tools": tools["versions"],
            },
            "recipe": {
                "frame_transport": frame_transport,
                "video": "libx264/crf18/medium/yuv420p/threads1",
                "audio": "aac/128k",
                "captions": "mov_text plus SRT; not burned in",
                "clip_timing": "integer sample-and-hold; scene-local start; explicit hold/loop",
                "transforms": "normalized top-left translation and explicit stretched size",
                "audio_timing": "starts at zero; shorter narration padded; no implicit trimming",
            },
            "inputs": input_receipt,
            "audio_hash": digest(audio) if audio is not None else None,
            "composited_rgb_sha256": raw_hash.hexdigest(),
            "validation": validation,
            "files": {
                name: {"sha256": file_digest(result / name), "size": (result / name).stat().st_size}
                for name in ("video.mp4", "captions.srt", "plan.json")
            },
            "limitations": [
                "Hash integrity is not a signature or a factual/rights verification.",
                "No promise of identical encoded bytes across toolchains.",
            ],
        }
        if plan.schema_name.endswith("/v2"):
            receipt["recipe"].update(
                clip_timing="layer-local integer rational playback; hold/loop/hide",
                transforms=(
                    "normalized boxes; contain/cover/stretch; center rotation; sparse keyframes"
                ),
                audio_timing="one PCM track; explicit frame offset/trim/gain; shorter audio padded",
                text="Pillow built-in font; printable ASCII; wraps or rejects overflow",
            )
        if engine_identity() != identity:
            raise CompositionError("Engine source changed during rendering.")
        (result / "receipt.json").write_bytes(canonical(receipt))
        check_stop(deadline, cancel_file)
        result.rename(output / "result")
        atomic_write(output / "job.json", canonical({"state": "complete"}))
        emit_progress(
            "render", "complete", completed_frames=frame_number, total_frames=total_frames
        )
        return receipt
    except BaseException as error:
        state = "cancelled" if isinstance(error, (RenderCancelled, KeyboardInterrupt)) else "failed"
        emit_progress("render", state, error_type=type(error).__name__)
        if started:
            atomic_write(
                output / "job.json", canonical({"state": state, "error_type": type(error).__name__})
            )
        raise
    finally:
        compositor.close()
        if working is not None:
            shutil.rmtree(working, ignore_errors=True)


def verify_output(
    output: Path, *, decode: bool = False, timeout: float = 300, cancel_file: Path | None = None
) -> dict:
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise CompositionError("Verification timeout must be positive and at most 3600 seconds.")
    deadline = time.monotonic() + timeout
    check_stop(deadline, cancel_file)
    if output.is_symlink() or (output / "result").is_symlink():
        raise CompositionError("Output directories cannot be symlinks.")
    job = read_json(bounded_read(output / "job.json", 2_000_000))
    if job != {"state": "complete"}:
        raise CompositionError("Job is not complete.")
    result = output / "result"
    if output.is_symlink() or result.is_symlink():
        raise CompositionError("Result directory cannot be a symlink.")
    receipt = read_json(bounded_read(result / "receipt.json", 2_000_000))
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema") != "ai-video-receipt/v1"
        or receipt.get("state") != "validated"
        or not isinstance(receipt.get("files"), dict)
        or set(receipt["files"]) != {"video.mp4", "captions.srt", "plan.json"}
    ):
        raise CompositionError("Invalid production receipt.")
    for name, record in receipt["files"].items():
        target = result / name
        if (
            not isinstance(record, dict)
            or set(record) != {"sha256", "size"}
            or type(record.get("size")) is not int
            or record["size"] < 0
            or target.is_symlink()
            or not target.is_file()
            or record != {"sha256": file_digest(target), "size": target.stat().st_size}
        ):
            raise CompositionError("Production output integrity mismatch.")
    if decode:
        plan_value = read_json(bounded_read(result / "plan.json", 2_000_000))
        if not isinstance(plan_value, dict):
            raise CompositionError("Invalid recorded plan.")
        version = plan_value.get("schema")
        plan: Project | Production
        if version == "ai-video-project/v2":
            from .rules import parse_production

            plan = parse_production(canonical(plan_value))
        elif version == "ai-video-project/v1":
            plan = Project.model_validate(plan_value)
        else:
            raise CompositionError("Unsupported recorded plan schema.")
        if bounded_read(result / "captions.srt", 2_000_000) != captions_srt(plan):
            raise CompositionError("Recorded captions differ from the production plan.")
        metadata = probe_media(
            result / "video.mp4",
            count_frames=True,
            timeout=deadline - time.monotonic(),
            cancel_file=cancel_file,
        )
        _verify_streams(metadata, plan, plan.audio is not None, bool(captions_srt(plan)))
        run_tool(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-i",
                str((result / "video.mp4").resolve()),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-f",
                "null",
                "-",
            ],
            deadline - time.monotonic(),
            cancel_file,
        )
    return receipt


def production_inputs(root: Path):
    """Dispatch by explicit schema; never reinterpret old projects under new rules."""
    version: object
    if root.is_file() and root.suffix.lower() == ".zip":
        version = "ai-video-project/v2"
    else:
        metadata = read_json(
            bounded_read(root / "project.json" if root.is_dir() else root, 2_000_000)
        )
        version = metadata.get("schema") if isinstance(metadata, dict) else None
    if version == "ai-video-project/v2":
        from .bundles import load_production, prepare_audio
        from .raster import RulesCompositor

        snapshot = load_production(root)
        return (
            snapshot.plan,
            {},
            prepare_audio(snapshot),
            RulesCompositor(snapshot),
            snapshot.receipt_inputs(),
        )
    if version != "ai-video-project/v1":
        raise CompositionError("Unsupported or missing production schema.")
    if root.is_file() and root.name != "project.json":
        raise CompositionError(
            "V1 file input must be named project.json; use its project directory."
        )
    plan, packages, audio = validate_project(root if root.is_dir() else root.parent)
    inputs = {
        alias: {
            "package_hash": package.hash,
            "asset": package.manifest.asset.model_dump(by_alias=True),
            "rights": package.manifest.rights.model_dump(),
            "depiction": package.manifest.semantics.depiction,
            "technical_review": package.manifest.semantics.technical_review,
        }
        for alias, package in packages.items()
    }
    return plan, packages, audio, Compositor(plan, packages), inputs
