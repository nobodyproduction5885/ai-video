"""Machine-readable production capabilities, not the legacy studio's aspirational list."""

from __future__ import annotations

from app.media_runtime import MAX_PIPE_FRAME_BYTES, PIPE_QUEUE_FRAMES

from . import __version__, compiler, rules
from .audio_types import audio_capabilities
from .footage_types import footage_capabilities
from .packages import MAX_METADATA_BYTES
from .render import DEFAULT_FRAME_TRANSPORT, MAX_FRAME_BYTES
from .scenes import MAX_SCENE_VIDEO_BYTES
from .style_types import styling_capabilities


def capabilities() -> dict:
    """Read primitive choices and field bounds from the schema used by validation."""
    schema = rules.Production.model_json_schema(by_alias=True)
    definitions = schema["$defs"]
    layer = definitions["RuleLayer"]["properties"]
    asset = definitions["AssetSource"]["properties"]
    return {
        "schema": "ai-video-capabilities/v1",
        "engine_version": __version__,
        "production_schemas": ["ai-video-project/v1", "ai-video-project/v2"],
        "variation_schema": "ai-video-variation/v1",
        "authoring_schema": "ai-video-authoring/v1",
        "authoring_schemas": [
            "ai-video-authoring/v1",
            "ai-video-authoring/v2",
            "ai-video-authoring/v3",
            "ai-video-authoring/v4",
        ],
        "styling": styling_capabilities(),
        "audio_timeline": audio_capabilities(),
        "footage": footage_capabilities(),
        "workbench": {
            "client": "TypeScript + React",
            "host": "loopback-only Python host with per-launch bearer token",
            "source_mutation": False,
            "open_modes": ["authoring-directory", "project-directory", "production-zip"],
            "editing": "in-memory draft with explicit JSON download",
            "preview_render": "delegates to the existing compiler/compositor/renderer",
            "progress": "existing ai-video-progress/v1 events",
            "public_job_envelope": False,
            "cloud_required": False,
            "second_renderer": False,
        },
        "job_envelope": {
            "request_schema": "ai-video-job-request/v1",
            "result_schema": "ai-video-job-result/v1",
            "command": "job",
            "operations": [
                "check-compile",
                "compile",
                "render",
                "deliver",
                "verify-output",
                "verify-delivery",
            ],
            "paths": "absolute local paths resolved by the consumer",
            "execution": "direct calls to existing engine functions; one request at a time",
            "input_pinning": "optional expected_input_sha256 checked before publication",
            "publication": "new-output destinations must be absent",
            "result_stream": "one JSON object on stdout for success, failure or cancellation",
            "exit_codes": {"succeeded": 0, "failed": 1, "cancelled": 130},
            "consumer_owns": [
                "authorization",
                "scheduling",
                "retries",
                "path selection and resolution",
                "process lifecycle",
                "orchestration",
            ],
            "organization_authority": False,
            "registry_mutation": False,
            "network_discovery": False,
            "shared_database_required": False,
            "daemon": False,
            "arbitrary_commands": False,
            "workbench_http_required": False,
        },
        "scene_iteration": {
            "command": "scene-render",
            "verification_command": "verify-scene",
            "artifact_schema": "ai-video-scene-artifact/v1",
            "cache_schema": "ai-video-scene-cache/v1",
            "selection": "exactly one explicit scene index or v2 stable scene id",
            "purpose": "iteration/review; not a production delivery",
            "frame_transport": "pipe",
            "max_video_bytes": MAX_SCENE_VIDEO_BYTES,
            "audio": "sample interval of the existing prepared production PCM track",
            "cache": "optional caller-owned directory with explicit total byte budget",
            "cache_identity": "engine, toolchain, canvas, scene, validated media and recipe",
            "eviction": "lexicographic cache key; no mtime or latest inference",
            "verification": "source validation and full video decode on every hit and miss",
            "final_production_assembly": False,
            "public_job_envelope": False,
            "implicit_cache": False,
            "organization_authority": False,
            "registry_mutation": False,
            "network_discovery": False,
            "shared_database_required": False,
        },
        "input_modes": [
            "project-directory",
            "json-and-assets-directory",
            "production-zip",
            "authoring-json-directory",
        ],
        "authoring": {
            "compiles_to": "ai-video-project/v2",
            "value_types": [
                "asset",
                "boolean",
                "color",
                "frames",
                "integer",
                "number",
                "text",
            ],
            "references": ["$var", "$param", "$asset"],
            "features": [
                "typed variables",
                "typed component parameters",
                "nested components",
                "scene templates",
                "repeated component instances",
                "repeated scene instances",
                "explicit asset slots",
            ],
            "limits": {
                "max_variables": compiler.MAX_VARIABLES,
                "max_components": compiler.MAX_COMPONENTS,
                "max_scene_templates": compiler.MAX_SCENE_TEMPLATES,
                "max_parameters": compiler.MAX_PARAMETERS,
                "max_repeat": compiler.MAX_REPEAT,
                "max_expansions": compiler.MAX_EXPANSIONS,
                "max_template_nodes": compiler.MAX_TEMPLATE_NODES,
                "max_component_depth": compiler.MAX_COMPONENT_DEPTH,
            },
        },
        "v2": {
            "image_formats": ["png", "jpg", "jpeg"],
            "image_sequences": True,
            "layer_sources": sorted(layer["source"]["discriminator"]["mapping"]),
            "easing": layer["easing"]["enum"],
            "fit": asset["fit"]["enum"],
            "clip_end_mode": asset["end_mode"]["enum"],
            "transform_fields": list(definitions["Transform"]["properties"]),
            "text": {"characters": "printable ASCII and newlines", "font": "Pillow built-in"},
            "audio": {
                "tracks": 1,
                "format": "16-bit PCM WAV",
                "channels": [1, 2],
                "placement": "explicit start_frame, trim_frames and gain",
            },
            "limits": {
                "canvas": definitions["Canvas"]["properties"],
                "max_canvas_pixels": rules.MAX_PIXELS,
                "max_bundle_bytes": rules.MAX_BYTES,
                "max_metadata_bytes": MAX_METADATA_BYTES,
                "max_bundle_entries": rules.MAX_FILES,
                "max_decoded_image_pixels": rules.MAX_DECODED_PIXELS,
                "max_intermediate_frame_bytes": MAX_FRAME_BYTES,
                "max_scenes": schema["properties"]["scenes"]["maxItems"],
                "max_layers_per_scene": definitions["RuleScene"]["properties"]["layers"][
                    "maxItems"
                ],
                "max_assets": schema["properties"]["assets"]["maxProperties"],
            },
        },
        "output": {
            "container": "mp4",
            "video": "h264",
            "audio": "aac",
            "captions": "optional mov_text plus SRT",
            "delivery": "ai-video-delivery/v1",
        },
        "render": {
            "frame_transport": {
                "default": DEFAULT_FRAME_TRANSPORT,
                "choices": ["png", "pipe"],
                "option": "--frame-transport",
                "png": {
                    "input": "image2 PNG frames",
                    "intermediate_png_frames": True,
                    "max_intermediate_frame_bytes": MAX_FRAME_BYTES,
                },
                "pipe": {
                    "input": "rawvideo RGB24 through owned FFmpeg stdin",
                    "intermediate_png_frames": False,
                    "queue_frames": PIPE_QUEUE_FRAMES,
                    "max_frame_bytes": MAX_PIPE_FRAME_BYTES,
                    "max_pending_rgb_frames": PIPE_QUEUE_FRAMES + 2,
                    "max_pending_rgb_bytes": (PIPE_QUEUE_FRAMES + 2) * MAX_PIPE_FRAME_BYTES,
                    "memory_scope": (
                        "RGB payloads held by producer, queue and writer; "
                        "compositor images, OS pipe and encoder memory are separate"
                    ),
                    "progress": {
                        "compositing": "frame generation and feed; encoding overlaps",
                        "encoding": "encoder drain/finalization after the final frame feed",
                    },
                },
            },
        },
        "progress": {
            "option": "--progress",
            "stream": "stderr",
            "format": "JSON Lines",
            "schema": "ai-video-progress/v1",
            "final_result": "stdout JSON",
        },
        "constraints": [
            "Declarative data only; no executable expressions or model calls.",
            "Footage is a bounded compile-time MP4/H.264 profile; "
            "no arbitrary codecs, live streaming or GPU requirement.",
            "Field schemas do not replace whole-project timing and resource validation.",
            "Hash verification is not authorship, rights clearance or artistic approval.",
            "Rendering is local; no dependency download or hosted validation is required.",
        ],
    }
