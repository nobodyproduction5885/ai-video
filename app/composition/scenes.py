"""Explicit, verified scene iteration; never a production delivery or final assembly."""

from __future__ import annotations

import hashlib
import io
import math
import os
import shutil
import stat
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError

from app.media_runtime import (
    MediaError,
    RenderCancelled,
    check_stop,
    probe_media,
    run_frame_tool,
    run_tool,
)
from app.media_selection import MediaSelectionError, media_pins

from .identity import engine_identity
from .packages import (
    CompositionError,
    Hash,
    Identifier,
    StrictModel,
    bounded_read,
    canonical,
    digest,
    read_json,
)
from .progress import emit_progress
from .project import Project, Scene, atomic_write
from .render import _verify_streams, captions_srt, production_inputs
from .rules import Canvas, Production, RuleScene
from .scene_cache import SceneCache


MAX_SCENE_VIDEO_BYTES = 256 * 1024 * 1024
SCENE_RECIPE = {
    "revision": 1,
    "frame_transport": "pipe",
    "video": "libx264/crf18/medium/yuv420p/threads1",
    "audio": "prepared PCM scene sample interval; AAC/128k; pad to scene duration",
    "captions": "selected scene caption; scene-local mov_text",
    "assembly": False,
}


class SceneSelection(StrictModel):
    index: int = Field(ge=0, le=99)
    id: Identifier | None
    frames: int = Field(ge=1, le=18_000)
    start_frame: int = Field(ge=0, le=18_000)


class SceneEngine(StrictModel):
    schema_name: Literal["ai-video-engine/v1"] = Field(alias="schema")
    version: str
    source_sha256: Hash
    files: dict[str, Hash]
    environment: dict[str, str]


class SceneRecipe(StrictModel):
    revision: Literal[1]
    frame_transport: Literal["pipe"]
    video: Literal["libx264/crf18/medium/yuv420p/threads1"]
    audio: Literal["prepared PCM scene sample interval; AAC/128k; pad to scene duration"]
    captions: Literal["selected scene caption; scene-local mov_text"]
    assembly: Literal[False]


class SceneBinding(StrictModel):
    schema_name: Literal["ai-video-scene-key/v1"] = Field(alias="schema")
    revision: Literal[1]
    engine_identity: SceneEngine
    tools: dict[str, str]
    production_schema: Literal["ai-video-project/v1", "ai-video-project/v2"]
    canvas: Canvas
    selected_scene: SceneSelection
    scene: RuleScene | Scene
    assets: dict
    inputs: dict
    audio_hash: Hash | None
    recipe: SceneRecipe


class SceneVideo(StrictModel):
    sha256: Hash
    size: int = Field(ge=1, le=MAX_SCENE_VIDEO_BYTES)


class SceneValidation(StrictModel):
    video_frames: int = Field(ge=1, le=18_000)
    width: int = Field(ge=16, le=1920)
    height: int = Field(ge=16, le=1920)
    fps: int = Field(ge=4, le=60)
    duration_seconds: float = Field(gt=0, le=301)
    audio: bool
    captions: bool
    full_decode: Literal["passed"]


class SceneContent(StrictModel):
    """Cache-independent content. The current complete source plan lives in the receipt."""

    key_material: SceneBinding
    cache_key: Hash
    scene_semantic_sha256: Hash
    composited_rgb_sha256: Hash
    audio_hash: Hash | None
    video: SceneVideo
    validation: SceneValidation
    artifact_sha256: Hash


class SceneCacheObservation(StrictModel):
    status: Literal["disabled", "miss", "hit"]
    reason: str = Field(min_length=1, max_length=80)
    bytes: int = Field(ge=0)
    max_bytes: int | None = Field(ge=1)


class SceneReceipt(SceneContent):
    schema_name: Literal["ai-video-scene-artifact/v1"] = Field(alias="schema")
    state: Literal["verified"]
    purpose: Literal["iteration-review"]
    source_plan_sha256: Hash
    selected_scene: SceneSelection
    engine_identity: SceneEngine
    inputs: dict
    cache: SceneCacheObservation


def scene_artifact_schema() -> dict:
    return SceneReceipt.model_json_schema(by_alias=True)


def _safe_path(path: Path) -> Path:
    """Inspect lexical ancestry before resolving; Windows junctions are not symlinks."""
    if ".." in path.parts:
        raise CompositionError("Scene paths must not contain parent traversal.")
    path = Path(os.path.abspath(path))
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise CompositionError("Scene paths cannot traverse links or reparse points.")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise CompositionError("Scene paths must be ordinary files or directories.")
    # Resolve only after the lexical link checks. Windows 8.3 aliases must compare
    # as the same physical source/cache/output ancestry in the overlap guard.
    return path.resolve()


def _overlap(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def _deadline(timeout: float) -> float:
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise CompositionError("Scene timeout must be positive and at most 3600 seconds.")
    return time.monotonic() + timeout


def _scene_tool_versions(deadline: float, cancel_file: Path | None) -> dict[str, str]:
    """Bind tool versions within this operation's deadline, including on cache hits.

    A cache hit needs probing and decoding, not encoder discovery. A miss proves
    the required codecs by actually encoding and verifying the bounded artifact.
    """

    def version(name: str) -> str:
        check_stop(deadline, cancel_file)
        output = run_tool([name, "-version"], deadline - time.monotonic(), cancel_file)
        lines = output.splitlines()
        if not lines or not lines[0].strip():
            raise MediaError("Required scene media tool did not report its version.")
        return lines[0]

    names = ("ffmpeg", "ffprobe")
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="scene-versions") as pool:
        versions = dict(zip(names, pool.map(version, names), strict=True))
    check_stop(deadline, cancel_file)
    try:
        pins = media_pins(check=lambda: check_stop(deadline, cancel_file))
    except MediaSelectionError as error:
        raise MediaError(str(error)) from error
    if pins is not None:
        labels = []
        for name in ("ffmpeg", "ffprobe"):
            prefix = name + " version "
            label = versions[name].removeprefix(prefix).split()
            if not versions[name].startswith(prefix) or not label:
                raise MediaError("Configured scene media tool version line is invalid.")
            labels.append(label[0])
        if labels[0] != labels[1]:
            raise MediaError("Configured FFmpeg and FFprobe versions do not match.")
        # Same version labels do not imply identical encoder bytes.
        for name in ("ffmpeg", "ffprobe"):
            versions[name] += " sha256:" + pins[name]
    return versions


def _selection(plan: Project | Production, index: int | None, identifier: str | None) -> dict:
    if (index is None) == (identifier is None):
        raise CompositionError("Select exactly one explicit scene index or scene id.")
    if identifier is not None:
        if not isinstance(identifier, str) or not identifier:
            raise CompositionError("Scene id must be an explicit nonempty string.")
        matches = [
            i for i, scene in enumerate(plan.scenes) if getattr(scene, "id", None) == identifier
        ]
        if len(matches) != 1:
            raise CompositionError("Scene id is missing or ambiguous; v1 requires a scene index.")
        index = matches[0]
    if type(index) is not int or not 0 <= index < len(plan.scenes):
        raise CompositionError("Scene index is out of range.")
    scene = plan.scenes[index]
    return {
        "index": index,
        "id": getattr(scene, "id", None),
        "frames": scene.frames,
        "start_frame": sum(item.frames for item in plan.scenes[:index]),
    }


def _scene_audio(audio: bytes | None, selected: dict, fps: int) -> bytes | None:
    if audio is None:
        return None
    # The existing engine already validated/prepared this PCM track. Integer sample
    # boundaries preserve the original production timeline without seeking a codec.
    with wave.open(io.BytesIO(audio), "rb") as source:
        channels, width, rate = source.getnchannels(), source.getsampwidth(), source.getframerate()
        start = selected["start_frame"] * rate // fps
        end = (selected["start_frame"] + selected["frames"]) * rate // fps
        source.setpos(min(start, source.getnframes()))
        pcm = source.readframes(end - start)
    silence = b"\x80" if width == 1 else b"\0"
    pcm += silence * ((end - start) * channels * width - len(pcm))
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(width)
        target.setframerate(rate)
        target.writeframes(pcm)
    return output.getvalue()


def _semantic(binding: dict) -> str:
    return digest(
        canonical(
            {
                key: value
                for key, value in binding.items()
                if key not in ("schema", "revision", "engine_identity", "tools")
            }
        )
    )


def _content_hash(content: dict) -> str:
    return digest(
        canonical({key: value for key, value in content.items() if key != "artifact_sha256"})
    )


def _validated_content(value: dict, binding: dict | None = None) -> dict:
    try:
        content = SceneContent.model_validate(value).model_dump(by_alias=True)
    except ValidationError as error:
        raise CompositionError("Invalid scene artifact content.") from error
    material = content["key_material"]
    selected = material["selected_scene"]
    scene = material["scene"]
    if (
        (binding is not None and material != binding)
        or content["cache_key"] != digest(canonical(material))
        or content["scene_semantic_sha256"] != _semantic(material)
        or content["audio_hash"] != material["audio_hash"]
        or content["artifact_sha256"] != _content_hash(content)
        or selected["frames"] != scene["frames"]
        or selected["id"] != scene.get("id")
    ):
        raise CompositionError("Scene artifact identities do not match their binding.")
    return content


def _probe_plan(binding: dict) -> Project:
    canvas = binding["canvas"]
    return Project(
        width=canvas["width"],
        height=canvas["height"],
        fps=canvas["fps"],
        title="Scene iteration",
        scenes=[Scene(frames=binding["selected_scene"]["frames"])],
    )


def _video_identity(video: Path, deadline: float, cancel_file: Path | None) -> dict:
    check_stop(deadline, cancel_file)
    _safe_path(video)
    info = video.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not 0 < info.st_size <= MAX_SCENE_VIDEO_BYTES
    ):
        raise CompositionError("Scene video must be a bounded ordinary unlinked regular file.")
    sha256 = hashlib.sha256()
    size = 0
    with video.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            check_stop(deadline, cancel_file)
            size += len(block)
            if size > MAX_SCENE_VIDEO_BYTES:
                raise CompositionError("Scene video exceeds the byte budget.")
            sha256.update(block)
    if size != info.st_size:
        raise CompositionError("Scene video size changed during verification.")
    check_stop(deadline, cancel_file)
    return {"sha256": sha256.hexdigest(), "size": size}


def _verify_video(video: Path, binding: dict, deadline: float, cancel_file: Path | None) -> dict:
    check_stop(deadline, cancel_file)
    _safe_path(video)
    info = video.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_SCENE_VIDEO_BYTES:
        raise CompositionError("Scene video exceeds the bounded regular artifact profile.")
    # These are independent read-only checks of the same bounded video. Each
    # process still revalidates the selected pair and observes the same stop file
    # and deadline. The worker is joined on success, failure and cancellation.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="scene-decode") as pool:
        decoded = pool.submit(
            run_tool,
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-i",
                str(video),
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
        metadata = probe_media(
            video, count_frames=True, timeout=deadline - time.monotonic(), cancel_file=cancel_file
        )
        result = _verify_streams(
            metadata,
            _probe_plan(binding),
            binding["audio_hash"] is not None,
            bool(binding["scene"]["caption"]),
        )
        decoded.result()
    return result


def _encode_scene(
    plan,
    compositor,
    selected: dict,
    audio: bytes | None,
    working: Path,
    deadline: float,
    cancel_file: Path | None,
) -> tuple[Path, str]:
    video = working / "video.mp4"
    index, count = selected["index"], selected["frames"]
    # Only the caption helper receives a single-scene view. The original compositor
    # and its original scene index are retained, including all clip/keyframe semantics.
    caption_plan = plan.model_copy(update={"scenes": [plan.scenes[index]]})
    captions = captions_srt(caption_plan)
    args = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-n",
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
        (working / "scene.wav").write_bytes(audio)
        args += ["-protocol_whitelist", "file", "-f", "wav", "-i", str(working / "scene.wav")]
    if captions:
        (working / "captions.srt").write_bytes(captions)
        args += ["-protocol_whitelist", "file", "-f", "srt", "-i", str(working / "captions.srt")]
    args += ["-map", "0:v:0"]
    duration = count / plan.fps
    if audio is not None:
        args += [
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
        args += ["-map", f"{2 if audio is not None else 1}:s:0", "-c:s", "mov_text"]
    args += [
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
        "-fs",
        str(MAX_SCENE_VIDEO_BYTES),
        str(video),
    ]
    rgb = hashlib.sha256()

    def frames():
        for number in range(count):
            check_stop(deadline, cancel_file)
            with compositor.frame(index, number) as image:
                if image.mode != "RGB" or image.size != (plan.width, plan.height):
                    raise MediaError("Compositor returned an invalid RGB frame.")
                raw = image.tobytes()
            rgb.update(raw)
            if (number + 1) % plan.fps == 0 or number + 1 == count:
                emit_progress(
                    "scene-render", "compositing", completed_frames=number + 1, total_frames=count
                )
            yield raw

    emit_progress("scene-render", "compositing", completed_frames=0, total_frames=count)
    run_frame_tool(
        args,
        frames(),
        frame_bytes=plan.width * plan.height * 3,
        timeout=deadline - time.monotonic(),
        cancel_file=cancel_file,
        input_complete=lambda: emit_progress("scene-render", "encoding"),
    )
    return video, rgb.hexdigest()


def _copy_video(source: Path, target: Path, deadline: float, cancel_file: Path | None) -> None:
    _safe_path(source)
    with source.open("rb") as reader, target.open("xb") as writer:
        count = 0
        while block := reader.read(1024 * 1024):
            check_stop(deadline, cancel_file)
            count += len(block)
            if count > MAX_SCENE_VIDEO_BYTES:
                raise CompositionError("Scene video exceeds the byte budget.")
            writer.write(block)


def render_scene(
    root: Path,
    output: Path,
    *,
    scene_index: int | None = None,
    scene_id: str | None = None,
    cache_dir: Path | None = None,
    cache_max_bytes: int | None = None,
    timeout: float = 300,
    cancel_file: Path | None = None,
) -> dict:
    deadline = _deadline(timeout)
    check_stop(deadline, cancel_file)
    if (cache_dir is None) != (cache_max_bytes is None):
        raise CompositionError(
            "An explicit cache directory and byte budget must be supplied together."
        )
    root, output = _safe_path(root), _safe_path(output)
    source_root = root if root.is_dir() or root.suffix.lower() == ".zip" else root.parent
    if _overlap(source_root, output):
        raise CompositionError("Scene destination must be outside the source production.")
    if output.exists():
        raise FileExistsError("Scene destination already exists.")
    if cache_dir is not None:
        cache_dir = _safe_path(cache_dir)
        if _overlap(cache_dir, source_root) or _overlap(cache_dir, output):
            raise CompositionError("Scene cache must be separate from source and output.")
    emit_progress("scene-render", "validating")
    identity = engine_identity()
    plan, _, audio, compositor, inputs = production_inputs(root)
    working = None
    started = False
    try:
        selected = _selection(plan, scene_index, scene_id)
        audio = _scene_audio(audio, selected, plan.fps)
        tools = _scene_tool_versions(deadline, cancel_file)
        binding = SceneBinding.model_validate(
            {
                "schema": "ai-video-scene-key/v1",
                "revision": 1,
                "engine_identity": identity,
                "tools": tools,
                "production_schema": plan.schema_name,
                "canvas": {"width": plan.width, "height": plan.height, "fps": plan.fps},
                "selected_scene": selected,
                "scene": plan.scenes[selected["index"]].model_dump(),
                "assets": {
                    name: asset.model_dump(by_alias=True)
                    for name, asset in sorted(plan.assets.items())
                },
                "inputs": inputs,
                "audio_hash": digest(audio) if audio is not None else None,
                "recipe": SCENE_RECIPE,
            }
        ).model_dump(by_alias=True)
        key = digest(canonical(binding))
        check_stop(deadline, cancel_file)
        manager = (
            SceneCache(cache_dir, cache_max_bytes, deadline=deadline, cancel_file=cancel_file)
            if cache_dir is not None and cache_max_bytes is not None
            else nullcontext(None)
        )
        with manager as cache:
            content = None
            cached_video = None
            status, reason = "disabled", "not-configured"
            if cache is not None:
                status = "miss"
                entry, reason = cache.lookup(key)
                if entry is None and reason != "absent":
                    cache.discard(key)
                if entry is not None:
                    try:
                        content = _validated_content(entry.artifact, binding)
                        actual = _verify_video(entry.video, binding, deadline, cancel_file)
                        if actual != content["validation"]:
                            raise CompositionError("Cached scene validation metadata changed.")
                        cached_video = entry.video
                        status = "hit"
                    except (CompositionError, MediaError):
                        check_stop(deadline, cancel_file)
                        cache.discard(key)
                        content = None
                        reason = "artifact-invalid"
            check_stop(deadline, cancel_file)
            output.mkdir(parents=True, exist_ok=False)
            started = True
            atomic_write(output / "job.json", canonical({"state": "rendering", "kind": "scene"}))
            working = output / ".working"
            working.mkdir()
            artifact = working / "artifact"
            artifact.mkdir()
            if content is None:
                video, rgb = _encode_scene(
                    plan, compositor, selected, audio, working, deadline, cancel_file
                )
                emit_progress("scene-render", "verifying")
                validation = _verify_video(video, binding, deadline, cancel_file)
                content = {
                    "key_material": binding,
                    "cache_key": key,
                    "scene_semantic_sha256": _semantic(binding),
                    "composited_rgb_sha256": rgb,
                    "audio_hash": binding["audio_hash"],
                    "video": _video_identity(video, deadline, cancel_file),
                    "validation": validation,
                }
                content["artifact_sha256"] = _content_hash(content)
                content = _validated_content(content, binding)
                if cache is not None:
                    cache.store(key, content, video)
                video.rename(artifact / "video.mp4")
            else:
                assert cached_video is not None
                _copy_video(cached_video, artifact / "video.mp4", deadline, cancel_file)
            if _video_identity(artifact / "video.mp4", deadline, cancel_file) != content["video"]:
                raise CompositionError("Scene artifact bytes changed before publication.")
            if engine_identity() != identity:
                raise CompositionError("Engine source changed during scene rendering.")
            sizes = cache.stats() if cache is not None else {"bytes": 0, "max_bytes": None}
            receipt = SceneReceipt.model_validate(
                {
                    **content,
                    "schema": "ai-video-scene-artifact/v1",
                    "state": "verified",
                    "purpose": "iteration-review",
                    "source_plan_sha256": digest(plan.encoded()),
                    "selected_scene": selected,
                    "engine_identity": identity,
                    "inputs": inputs,
                    "cache": {
                        "status": status,
                        "reason": reason,
                        "bytes": sizes["bytes"],
                        "max_bytes": sizes["max_bytes"],
                    },
                }
            ).model_dump(by_alias=True)
            (artifact / "receipt.json").write_bytes(canonical(receipt))
        # Cache IO, including lock release, must succeed before accepting output.
        check_stop(deadline, cancel_file)
        artifact.rename(output / "artifact")
        atomic_write(output / "job.json", canonical({"state": "complete", "kind": "scene"}))
        emit_progress(
            "scene-render",
            "complete",
            completed_frames=selected["frames"],
            total_frames=selected["frames"],
        )
        return receipt
    except BaseException as error:
        state = "cancelled" if isinstance(error, (RenderCancelled, KeyboardInterrupt)) else "failed"
        emit_progress("scene-render", state, error_type=type(error).__name__)
        if started:
            atomic_write(
                output / "job.json",
                canonical({"state": state, "kind": "scene", "error_type": type(error).__name__}),
            )
        raise
    finally:
        compositor.close()
        if working is not None:
            shutil.rmtree(working, ignore_errors=True)


def verify_scene(output: Path, *, timeout: float = 300, cancel_file: Path | None = None) -> dict:
    """Always deep-decode a scene artifact; this never certifies a production delivery."""
    deadline = _deadline(timeout)
    check_stop(deadline, cancel_file)
    output = _safe_path(output)
    job = _safe_path(output / "job.json")
    if read_json(bounded_read(job, 2_000_000)) != {"state": "complete", "kind": "scene"}:
        raise CompositionError("Scene operation is not complete.")
    artifact = _safe_path(output / "artifact")
    receipt_path = _safe_path(artifact / "receipt.json")
    try:
        receipt = SceneReceipt.model_validate(
            read_json(bounded_read(receipt_path, 2_000_000))
        ).model_dump(by_alias=True)
    except ValidationError as error:
        raise CompositionError("Invalid scene receipt.") from error
    content = _validated_content({key: receipt[key] for key in SceneContent.model_fields})
    binding = content["key_material"]
    if (
        receipt["selected_scene"] != binding["selected_scene"]
        or receipt["engine_identity"] != binding["engine_identity"]
        or receipt["inputs"] != binding["inputs"]
    ):
        raise CompositionError("Scene receipt binding mismatch.")
    video = _safe_path(artifact / "video.mp4")
    if _video_identity(video, deadline, cancel_file) != content["video"]:
        raise CompositionError("Scene video identity mismatch.")
    if _verify_video(video, binding, deadline, cancel_file) != content["validation"]:
        raise CompositionError("Scene validation metadata mismatch.")
    return receipt
