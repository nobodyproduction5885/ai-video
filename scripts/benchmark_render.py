"""Measure render-stage wall time without changing the production engine.

The harness timestamps the existing --progress stream from outside app.composition.
It creates owned 720p/1080p benchmark inputs and new render destinations under an
evidence directory outside the checkout. Source examples remain byte-identical.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import queue
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from statistics import median
from typing import Literal


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DEFAULT_SOURCE = ROOT / "examples" / "rules" / "character"
MAX_COPY_BYTES = 256 * 1024 * 1024
MAX_COPY_FILES = 2000
MAX_LOG_BYTES = 8 * 1024 * 1024
FrameTransport = Literal["png", "pipe"]


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _regular_tree(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Benchmark source must be a regular directory.")
    files: list[Path] = []
    pending = [root]
    total = 0
    while pending:
        current = pending.pop()
        for path in current.iterdir():
            info = path.lstat()
            if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Benchmark inputs cannot contain links or reparse points.")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                files.append(path)
                total += info.st_size
                if len(files) > MAX_COPY_FILES or total > MAX_COPY_BYTES:
                    raise ValueError("Benchmark source exceeds the fixture copy budget.")
            else:
                raise ValueError("Benchmark inputs cannot contain special files.")
    return sorted(files)


def inventory(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): digest(path.read_bytes()) for path in _regular_tree(root)
    }


def copy_regular_tree(source: Path, destination: Path) -> None:
    files = _regular_tree(source)
    destination.mkdir(parents=True, exist_ok=False)
    for path in files:
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())


def prepare_case(source: Path, destination: Path, width: int, height: int) -> dict:
    copy_regular_tree(source, destination)
    project = destination / "project.json"
    value = json.loads(project.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema") != "ai-video-project/v2":
        raise ValueError("Performance benchmark requires the accepted v2 character fixture.")
    canvas = value.get("canvas")
    if not isinstance(canvas, dict):
        raise ValueError("Benchmark project canvas is missing.")
    if any(type(canvas.get(name)) is not int for name in ("width", "height", "fps")) or (
        canvas.get("width"),
        canvas.get("height"),
        canvas.get("fps"),
    ) != (1280, 720, 24):
        raise ValueError("Benchmark source must be the 1280x720, 24 fps character fixture.")
    canvas["width"] = width
    canvas["height"] = height
    if (width, height) != (1280, 720):
        project.write_bytes(canonical(value) + b"\n")
    frames = sum(
        scene["frames"]
        for scene in value.get("scenes", [])
        if isinstance(scene, dict) and type(scene.get("frames")) is int
    )
    fps = canvas.get("fps")
    if type(fps) is not int or fps <= 0 or frames <= 0:
        raise ValueError("Benchmark project has invalid timeline metadata.")
    return {
        "width": width,
        "height": height,
        "fps": fps,
        "frames": frames,
        "duration_seconds": frames / fps,
        "input_inventory_sha256": digest(canonical(inventory(destination))),
    }


def _stage_timings(
    events: list[dict], process_seconds: float, frame_transport: FrameTransport = "png"
) -> dict:
    if frame_transport not in ("png", "pipe"):
        raise ValueError("Unsupported benchmark frame transport.")
    if not math.isfinite(process_seconds) or process_seconds < 0:
        raise ValueError("Benchmark process time must be finite and nonnegative.")
    first: dict[str, float] = {}
    for item in events:
        event = item.get("event")
        elapsed = item.get("elapsed_seconds")
        if (
            isinstance(event, dict)
            and event.get("schema") == "ai-video-progress/v1"
            and event.get("operation") == "render"
            and isinstance(event.get("stage"), str)
            and isinstance(elapsed, (int, float))
            and not isinstance(elapsed, bool)
            and math.isfinite(elapsed)
            and elapsed >= 0
        ):
            first.setdefault(event["stage"], float(elapsed))
    required = ("validating", "compositing", "encoding", "verifying", "complete")
    missing = [stage for stage in required if stage not in first]
    if missing:
        raise ValueError("Missing benchmark progress stage(s): " + ", ".join(missing))
    ordered = [first[stage] for stage in required]
    if ordered != sorted(ordered) or process_seconds < ordered[-1]:
        raise ValueError("Benchmark progress events are not monotonic.")
    return {
        "startup_seconds": first["validating"],
        "validation_load_seconds": first["compositing"] - first["validating"],
        "compositing_png_seconds"
        if frame_transport == "png"
        else "compositing_feed_seconds": first["encoding"] - first["compositing"],
        "encoding_seconds": first["verifying"] - first["encoding"],
        "verification_seconds": first["complete"] - first["verifying"],
        "completion_tail_seconds": process_seconds - first["complete"],
        "process_seconds": process_seconds,
    }


def _stop_process_tree(process: subprocess.Popen[str]) -> None:
    if os.name == "nt" and process.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def run_render(
    source: Path,
    destination: Path,
    evidence: Path,
    *,
    timeout_seconds: float,
    frame_transport: FrameTransport = "png",
) -> dict:
    if frame_transport not in ("png", "pipe"):
        raise ValueError("Unsupported benchmark frame transport.")
    stdout_path = evidence.with_suffix(".stdout.json")
    stderr_path = evidence.with_suffix(".progress.jsonl")
    command = [
        sys.executable,
        "-m",
        "app.composition",
        "render",
        str(source),
        str(destination),
        "--timeout",
        str(timeout_seconds),
        "--progress",
        "--frame-transport",
        frame_transport,
    ]
    environment = dict(os.environ)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    events: list[dict] = []
    with (
        stdout_path.open("x", encoding="utf-8") as stdout,
        stderr_path.open("x", encoding="utf-8") as log,
    ):
        started = time.perf_counter()
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=False,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name == "posix",
        )
        stderr = process.stderr
        assert stderr is not None
        lines: queue.Queue[tuple[float, str]] = queue.Queue()
        exits: queue.Queue[tuple[int, float]] = queue.Queue()

        def read_progress() -> None:
            for line in stderr:
                lines.put((time.perf_counter(), line))

        def wait_for_exit() -> None:
            return_code = process.wait()
            exits.put((return_code, time.perf_counter()))

        reader = threading.Thread(target=read_progress, daemon=True)
        waiter = threading.Thread(target=wait_for_exit, daemon=True)
        reader.start()
        waiter.start()
        raw_bytes = 0
        ceiling = started + timeout_seconds + 60
        try:
            while waiter.is_alive() or reader.is_alive() or not lines.empty():
                if time.perf_counter() > ceiling:
                    raise TimeoutError("Benchmark subprocess exceeded its outer time budget.")
                try:
                    observed, line = lines.get(timeout=0.05)
                except queue.Empty:
                    continue
                raw_bytes += len(line.encode("utf-8", errors="replace"))
                if raw_bytes > MAX_LOG_BYTES:
                    raise ValueError("Benchmark progress log exceeded its byte budget.")
                log.write(line)
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    events.append(
                        {
                            "elapsed_seconds": observed - started,
                            "event": event,
                        }
                    )
            return_code, finished = exits.get_nowait()
        except BaseException:
            _stop_process_tree(process)
            raise
        finally:
            reader.join(timeout=5)
            waiter.join(timeout=5)
            stderr.close()
    if return_code != 0:
        raise RuntimeError(f"Benchmark render failed with exit code {return_code}.")
    result = json.loads(stdout_path.read_text(encoding="utf-8"))
    if not isinstance(result, dict) or result.get("schema") != "ai-video-receipt/v1":
        raise ValueError("Benchmark render did not return a production receipt.")
    recipe = result.get("recipe")
    if not isinstance(recipe, dict) or recipe.get("frame_transport") != frame_transport:
        raise ValueError("Benchmark receipt does not confirm the selected frame transport.")
    timings = _stage_timings(events, finished - started, frame_transport)
    return {
        "frame_transport": frame_transport,
        "timings": timings,
        "plan_sha256": result["plan_sha256"],
        "composited_rgb_sha256": result["composited_rgb_sha256"],
        "audio_hash": result["audio_hash"],
        "video_sha256": result["files"]["video.mp4"]["sha256"],
        "video_bytes": result["files"]["video.mp4"]["size"],
        "validation": result["validation"],
        "events": events,
    }


def aggregate(runs: list[dict]) -> dict:
    if not runs:
        raise ValueError("At least one benchmark run is required.")
    semantic = {
        (
            run["plan_sha256"],
            run["composited_rgb_sha256"],
            run["audio_hash"],
        )
        for run in runs
    }
    if len(semantic) != 1:
        raise ValueError("Repeated benchmark runs changed semantic output identity.")
    metrics = tuple(runs[0]["timings"])
    medians = {name: median(run["timings"][name] for run in runs) for name in metrics}
    return {
        "runs": len(runs),
        "median_seconds": medians,
        "min_process_seconds": min(run["timings"]["process_seconds"] for run in runs),
        "max_process_seconds": max(run["timings"]["process_seconds"] for run in runs),
        "semantic_identity_stable": True,
        "encoded_video_sha256_stable": len({run["video_sha256"] for run in runs}) == 1,
    }


def git_revision() -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        value = result.stdout.strip()
        return value if result.returncode == 0 and len(value) == 40 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--frame-transport", choices=("png", "pipe"), default="png")
    args = parser.parse_args()

    output = args.output.resolve()
    source = args.source.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error("Benchmark evidence must be outside the source checkout.")
    if not 1 <= args.repeat <= 10:
        parser.error("--repeat must be between 1 and 10.")
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600:
        parser.error("--timeout must be positive and at most 3600 seconds.")

    from app.composition.identity import engine_identity
    from app.media_runtime import runtime_status

    before = inventory(source)
    output.mkdir(parents=True, exist_ok=False)
    report: dict = {
        "schema": "ai-video-performance-benchmark/v1",
        "state": "running",
        "repository_revision": git_revision(),
        "engine_identity": engine_identity(),
        "environment": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "media": runtime_status(),
        },
        "source": {
            "path": "examples/rules/character"
            if source == DEFAULT_SOURCE.resolve()
            else "<explicit-source>",
            "inventory_sha256": digest(canonical(before)),
            "files": len(before),
        },
        "repeat": args.repeat,
        "frame_transport": args.frame_transport,
        "timing_semantics": {
            "compositing": "frame generation and feed, overlapping FFmpeg encoding"
            if args.frame_transport == "pipe"
            else "frame generation and temporary PNG staging",
            "encoding": "encoder drain and finalization after frame feed"
            if args.frame_transport == "pipe"
            else "FFmpeg encoding of staged PNG frames",
        },
        "cases": {},
    }
    (output / "summary.json").write_bytes(canonical(report) + b"\n")

    try:
        media = report["environment"]["media"]
        if not isinstance(media, dict) or not media.get("tools_ready"):
            report.update(state="blocked", reason="Required FFmpeg/FFprobe tools are unavailable.")
            return 2

        cases_root = output / "inputs"
        cases_root.mkdir()
        specs = (
            ("character-720p", 1280, 720),
            ("character-1080p", 1920, 1080),
        )
        for label, width, height in specs:
            case_source = cases_root / label
            metadata = prepare_case(source, case_source, width, height)
            runs = []
            for index in range(args.repeat):
                run = run_render(
                    case_source,
                    output / f"{label}-render-{index + 1}",
                    output / f"{label}-run-{index + 1}",
                    timeout_seconds=args.timeout,
                    frame_transport=args.frame_transport,
                )
                runs.append(run)
                report["cases"][label] = {
                    "input": metadata,
                    "runs": runs,
                    "aggregate": aggregate(runs),
                }
                (output / "summary.json").write_bytes(canonical(report) + b"\n")

        after = inventory(source)
        report["source"]["inventory_after_sha256"] = digest(canonical(after))
        if after != before:
            raise ValueError("Benchmark mutated the repository source fixture.")
        report.update(state="passed", source_unchanged=True)
        return 0
    except Exception as error:
        report.update(state="failed", error_type=type(error).__name__, reason=str(error))
        return 1
    except KeyboardInterrupt:
        report.update(state="interrupted")
        return 130
    finally:
        (output / "summary.json").write_bytes(canonical(report) + b"\n")
        print(
            json.dumps(
                {
                    "state": report["state"],
                    "summary": str(output / "summary.json"),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    raise SystemExit(main())
