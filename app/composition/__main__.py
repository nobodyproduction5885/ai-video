"""One local command surface for v1 projects and reusable v2 production inputs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pydantic import BaseModel, ValidationError

from app.media_runtime import MediaError, RenderCancelled, runtime_status

from . import __version__
from .audio_compile import audio_authoring_schema
from .audio_types import AudioTimeline
from .authoring import image_variant, inspect_production, new_production
from .bundles import import_production, load_production, pack_production
from .capabilities import capabilities
from .compiler import AuthoringProject, check_compile, compile_authoring
from .delivery import create_delivery, verify_delivery
from .footage_compile import footage_authoring_schema
from .footage_types import FootageClip
from .identity import engine_identity
from .integration import export_integration, integration_bytes
from .jobs import job_exit_code, job_request_schema, job_result_schema, run_job_file
from .packages import CompositionError, bounded_read, canonical
from .progress import emit_progress, jsonl_sink, reset_progress_sink, set_progress_sink
from .project import import_asset, import_audio, init_project
from .render import DEFAULT_FRAME_TRANSPORT, production_inputs, render_project, verify_output
from .rules import Production
from .scene_cache import cache_schema
from .scenes import render_scene, scene_artifact_schema, verify_scene
from .variants import ProductionVariation, apply_variation, create_variation, parse_variation


def review_frames(source: Path, output: Path) -> dict:
    plan, _, _, compositor, _ = production_inputs(source)
    images = []
    try:
        output.mkdir(parents=True, exist_ok=False)
        for index, scene in enumerate(plan.scenes):
            for number in sorted({0, scene.frames // 2, scene.frames - 1}):
                name = f"scene-{index:03d}-frame-{number:06d}.png"
                with compositor.frame(index, number) as image:
                    image.save(output / name)
                images.append(name)
    finally:
        compositor.close()
    return {"frames": images, "note": "Selected frames only; not a substitute for playback review."}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rule-based local video production; no model calls."
    )
    parser.add_argument("--version", action="version", version=f"ai-video {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "capabilities", help="Report the implemented rule vocabulary and limits as JSON."
    )
    commands.add_parser("doctor", help="Check media tools, not a completed render.")
    schema = commands.add_parser("schema", help="Print a production or variation JSON Schema.")
    schema.add_argument(
        "--kind",
        choices=(
            "production",
            "variation",
            "authoring",
            "audio-timeline",
            "authoring-v3",
            "footage",
            "authoring-v4",
            "job-request",
            "job-result",
            "scene-artifact",
            "scene-cache",
        ),
        default="production",
    )
    commands.add_parser(
        "engine-identity", help="Identify installed engine source and dependencies."
    )
    commands.add_parser("integration", help="Emit canonical product integration evidence as JSON.")
    integration_export = commands.add_parser(
        "integration-export", help="Write canonical product integration evidence to a new file."
    )
    integration_export.add_argument("destination", type=Path)
    job = commands.add_parser(
        "job", help="Execute one bounded local job from an absolute request JSON path."
    )
    job.add_argument("request", type=Path)
    for name in ("compile", "check-compile"):
        authoring = commands.add_parser(
            name, help="Compile higher-level authoring into ordinary resolved v2 JSON."
        )
        authoring.add_argument("source", type=Path)
        if name == "compile":
            authoring.add_argument("destination", type=Path)
    for name in ("variant", "check-variation"):
        tuning = commands.add_parser(
            name, help="Apply or validate pinned rule changes by scene/layer id."
        )
        tuning.add_argument("source", type=Path)
        tuning.add_argument("instructions", type=Path)
        if name == "variant":
            tuning.add_argument("destination", type=Path)
    deliver = commands.add_parser(
        "deliver", help="Freeze inputs, render, review and verify a complete handoff."
    )
    deliver.add_argument("source", type=Path)
    deliver.add_argument("destination", type=Path)
    deliver.add_argument("--timeout", type=float, default=300)
    deliver.add_argument("--cancel-file", type=Path)
    deliver.add_argument(
        "--progress", action="store_true", help="Write optional JSONL progress to stderr."
    )
    handoff = commands.add_parser(
        "verify-delivery", help="Verify input/output and runtime consistency."
    )
    handoff.add_argument("output", type=Path)
    handoff.add_argument("--decode", action="store_true")
    handoff.add_argument("--require-engine-match", action="store_true")
    create = commands.add_parser("new-production", help="Create a v2 JSON project.")
    create.add_argument("destination", type=Path)
    create.add_argument("--title", default="Untitled production")
    for name, default in (("width", 640), ("height", 360), ("fps", 24), ("frames", 120)):
        create.add_argument("--" + name, type=int, default=default)
    inspect = commands.add_parser("inspect", help="Inspect a v2 project without rendering.")
    inspect.add_argument("source", type=Path)
    for name in ("add-image", "replace-image"):
        variant = commands.add_parser(name, help="Create a new variant; preserve the source.")
        variant.add_argument("source", type=Path)
        variant.add_argument("alias")
        variant.add_argument("image", type=Path)
        variant.add_argument("destination", type=Path)
    for name in ("init", "demo", "validate"):
        command = commands.add_parser(name)
        command.add_argument("project", type=Path)
    for name in ("import-production", "pack", "review"):
        command = commands.add_parser(name)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
        if name == "import-production":
            command.add_argument(
                "--assets-dir", type=Path, help="Resolve JSON asset paths under this directory."
            )
    package = commands.add_parser(
        "import", help="Legacy v1 .sketchasset import; not required for v2."
    )
    package.add_argument("project", type=Path)
    package.add_argument("source", type=Path)
    package.add_argument("--alias", required=True)
    package.add_argument("--acknowledge-rights", action="store_true")
    audio = commands.add_parser(
        "audio", help="Legacy v1 audio import; v2 declares audio in its JSON."
    )
    audio.add_argument("project", type=Path)
    audio.add_argument("source", type=Path)
    render = commands.add_parser("render")
    render.add_argument("project", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--timeout", type=float, default=300)
    render.add_argument("--cancel-file", type=Path)
    render.add_argument(
        "--frame-transport",
        choices=("png", "pipe"),
        default=DEFAULT_FRAME_TRANSPORT,
        help="Select PNG compatibility staging or bounded raw RGB piping to FFmpeg.",
    )
    render.add_argument(
        "--progress", action="store_true", help="Write optional JSONL progress to stderr."
    )
    scene_render = commands.add_parser(
        "scene-render",
        help="Render one explicit scene for iteration, optionally using an owned cache.",
    )
    scene_render.add_argument("source", type=Path)
    scene_render.add_argument("destination", type=Path)
    selection = scene_render.add_mutually_exclusive_group(required=True)
    selection.add_argument("--scene-index", type=int)
    selection.add_argument("--scene-id")
    scene_render.add_argument("--cache-dir", type=Path)
    scene_render.add_argument("--cache-max-bytes", type=int)
    scene_render.add_argument("--timeout", type=float, default=300)
    scene_render.add_argument("--cancel-file", type=Path)
    scene_render.add_argument("--progress", action="store_true")
    scene_verify = commands.add_parser(
        "verify-scene", help="Fully decode and verify a scene artifact."
    )
    scene_verify.add_argument("output", type=Path)
    scene_verify.add_argument("--timeout", type=float, default=300)
    scene_verify.add_argument("--cancel-file", type=Path)
    verify = commands.add_parser("verify-output")
    verify.add_argument("output", type=Path)
    verify.add_argument(
        "--decode", action="store_true", help="Recheck streams and fully decode output."
    )
    preview = commands.add_parser("preview")
    preview.add_argument("project", type=Path)
    preview.add_argument("output", type=Path)
    preview.add_argument("--scene", type=int, default=0)
    preview.add_argument("--frame", type=int, default=0)
    arguments = parser.parse_args()
    streaming = getattr(arguments, "progress", False)
    progress_token = set_progress_sink(jsonl_sink(sys.stderr) if streaming else None)
    try:
        command = arguments.command
        if command == "doctor":
            value = runtime_status()
            print(json.dumps(value, indent=2))
            return 0 if value["tools_ready"] else 1
        if command == "capabilities":
            value = capabilities()
        elif command == "schema":
            models: dict[str, type[BaseModel]] = {
                "production": Production,
                "variation": ProductionVariation,
                "authoring": AuthoringProject,
                "audio-timeline": AudioTimeline,
                "footage": FootageClip,
            }
            if arguments.kind == "authoring-v3":
                value = audio_authoring_schema()
            elif arguments.kind == "authoring-v4":
                value = footage_authoring_schema()
            elif arguments.kind == "job-request":
                value = job_request_schema()
            elif arguments.kind == "job-result":
                value = job_result_schema()
            elif arguments.kind == "scene-artifact":
                value = scene_artifact_schema()
            elif arguments.kind == "scene-cache":
                value = cache_schema()
            else:
                value = models[arguments.kind].model_json_schema(by_alias=True)
        elif command == "engine-identity":
            value = engine_identity()
        elif command == "integration":
            sys.stdout.buffer.write(integration_bytes() + b"\n")
            return 0
        elif command == "integration-export":
            value = export_integration(arguments.destination)
        elif command == "job":
            result = run_job_file(arguments.request)
            envelope = result.model_dump(mode="json", by_alias=True, exclude_none=True)
            envelope["request_sha256"] = result.request_sha256
            envelope["operation"] = result.operation
            envelope["engine_source_sha256"] = result.engine_source_sha256
            sys.stdout.buffer.write(canonical(envelope) + b"\n")
            return job_exit_code(result)
        elif command == "compile":
            value = compile_authoring(arguments.source, arguments.destination)
        elif command == "check-compile":
            value = check_compile(arguments.source)
        elif command == "variant":
            value = create_variation(
                arguments.source, arguments.instructions, arguments.destination
            )
        elif command == "check-variation":
            _, value = apply_variation(
                load_production(arguments.source),
                parse_variation(bounded_read(arguments.instructions, 2_000_000)),
            )
        elif command == "deliver":
            value = create_delivery(
                arguments.source,
                arguments.destination,
                timeout=arguments.timeout,
                cancel_file=arguments.cancel_file,
            )
        elif command == "verify-delivery":
            value = verify_delivery(
                arguments.output,
                decode=arguments.decode,
                require_engine_match=arguments.require_engine_match,
            )
        elif command == "new-production":
            snapshot = new_production(
                arguments.destination,
                title=arguments.title,
                width=arguments.width,
                height=arguments.height,
                fps=arguments.fps,
                frames=arguments.frames,
            )
            value = {"schema": snapshot.plan.schema_name, "title": snapshot.plan.title}
        elif command == "inspect":
            value = inspect_production(arguments.source)
        elif command in {"add-image", "replace-image"}:
            snapshot = image_variant(
                arguments.source,
                arguments.alias,
                arguments.image,
                arguments.destination,
                replace=command == "replace-image",
            )
            value = {
                "schema": snapshot.plan.schema_name,
                "asset": snapshot.plan.assets[arguments.alias].model_dump(),
            }
        elif command == "init":
            value = init_project(arguments.project).model_dump(by_alias=True)
        elif command == "demo":
            from .demo import create_demo

            value = create_demo(arguments.project).model_dump(by_alias=True)
        elif command == "import-production":
            snapshot = import_production(
                arguments.source, arguments.destination, assets_root=arguments.assets_dir
            )
            value = {
                "project": str(arguments.destination),
                "title": snapshot.plan.title,
                "schema": snapshot.plan.schema_name,
                "media_files": len(snapshot.media),
            }
        elif command == "pack":
            value = pack_production(arguments.source, arguments.destination)
        elif command == "review":
            value = review_frames(arguments.source, arguments.destination)
        elif command == "import":
            value = import_asset(
                arguments.project,
                arguments.source,
                arguments.alias,
                acknowledge_rights=arguments.acknowledge_rights,
            ).model_dump()
        elif command == "audio":
            value = import_audio(arguments.project, arguments.source).model_dump()
        elif command == "validate":
            plan, _, audio_data, compositor, inputs = production_inputs(arguments.project)
            compositor.close()
            value = {
                "valid": True,
                "schema": plan.schema_name,
                "scenes": len(plan.scenes),
                "frames": sum(scene.frames for scene in plan.scenes),
                "audio": audio_data is not None,
                "inputs": inputs,
            }
        elif command == "render":
            value = render_project(
                arguments.project,
                arguments.output,
                timeout=arguments.timeout,
                cancel_file=arguments.cancel_file,
                frame_transport=arguments.frame_transport,
            )
        elif command == "scene-render":
            value = render_scene(
                arguments.source,
                arguments.destination,
                scene_index=arguments.scene_index,
                scene_id=arguments.scene_id,
                cache_dir=arguments.cache_dir,
                cache_max_bytes=arguments.cache_max_bytes,
                timeout=arguments.timeout,
                cancel_file=arguments.cancel_file,
            )
        elif command == "verify-scene":
            value = verify_scene(
                arguments.output, timeout=arguments.timeout, cancel_file=arguments.cancel_file
            )
        elif command == "verify-output":
            value = verify_output(arguments.output, decode=arguments.decode)
        else:
            _, _, _, compositor, _ = production_inputs(arguments.project)
            try:
                with compositor.frame(arguments.scene, arguments.frame) as image:
                    with arguments.output.open("xb") as stream:
                        image.save(stream, format="PNG")
            finally:
                compositor.close()
            value = {"preview": str(arguments.output)}
        print(json.dumps(value, indent=2))
        return 0
    except (RenderCancelled, KeyboardInterrupt):
        if streaming:
            emit_progress("command", "cancelled")
        else:
            print("Cancelled; no new accepted production.", file=sys.stderr)
        return 130
    except (CompositionError, MediaError, OSError, ValidationError) as error:
        if streaming:
            emit_progress("command", "failed", error_type=type(error).__name__)
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        reset_progress_sink(progress_token)


if __name__ == "__main__":
    raise SystemExit(main())
