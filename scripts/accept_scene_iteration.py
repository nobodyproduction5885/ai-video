"""Measure explicit scene iteration using public CLI subprocesses and the standard library.

All edits, cache corruption and output files belong to a new evidence directory.
The repository fixture is only read. An installed console can run this copied
consumer outside the checkout; no production Python modules are imported here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from statistics import median


ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 128 * 1024 * 1024
MAX_FILES = 2000
MAX_LOG_BYTES = 8 * 1024 * 1024
CACHE_BUDGET = 64 * 1024 * 1024


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def inventory(root: Path) -> dict[str, str]:
    """Bounded, regular-file source evidence; never follow a link or junction."""
    pending = [root]
    files: dict[str, str] = {}
    total = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Scene acceptance inputs cannot be links or reparse points.")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
        elif stat.S_ISREG(info.st_mode):
            if len(files) >= MAX_FILES or total + info.st_size > MAX_BYTES:
                raise ValueError("Scene acceptance input exceeds its copy budget.")
            with path.open("rb") as stream:
                content = stream.read(MAX_BYTES - total + 1)
            total += len(content)
            require(total <= MAX_BYTES, "Scene acceptance input grew beyond its copy budget.")
            files[path.relative_to(root).as_posix()] = digest(content)
        else:
            raise ValueError("Scene acceptance inputs must be ordinary files.")
    return dict(sorted(files.items()))


def copy_source(source: Path, destination: Path) -> None:
    before = inventory(source)
    destination.mkdir(parents=True, exist_ok=False)
    for name in before:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write((source / name).read_bytes())
    require(inventory(destination) == before, "Copied scene fixture differs from its source.")


def smoke_project() -> dict:
    """Small ordinary production JSON, requiring no engine imports or fixture generator."""
    return {
        "schema": "ai-video-project/v2",
        "title": "Installed scene iteration",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {"supplied": {"type": "image", "path": "assets/supplied.png"}},
        "scenes": [
            {
                "id": name,
                "frames": 12,
                "background": "#102030",
                "layers": [
                    {
                        "id": "picture",
                        "source": {"type": "asset", "asset": "supplied", "fit": "contain"},
                        "transform": {"x": 0.1, "y": 0.1, "width": 0.7, "height": 0.7},
                    }
                ],
            }
            for name in ("scene-a", "scene-b")
        ],
    }


def prepare_source(source: Path, destination: Path, smoke: bool) -> dict:
    if smoke:
        files = inventory(source)
        png = next((name for name in files if name.endswith(".png")), None)
        require(png is not None, "Installed scene fixture requires one supplied PNG.")
        destination.mkdir(parents=True, exist_ok=False)
        (destination / "assets").mkdir()
        assert png is not None
        (destination / "assets/supplied.png").write_bytes((source / png).read_bytes())
        project = smoke_project()
        (destination / "project.json").write_bytes(canonical(project) + b"\n")
    else:
        copy_source(source, destination)
        project = json.loads((destination / "project.json").read_bytes())
        require(
            project.get("schema") == "ai-video-project/v2"
            and project.get("canvas") == {"width": 1280, "height": 720, "fps": 24}
            and len(project.get("scenes", [])) >= 2
            and project["scenes"][0]["frames"] >= 192,
            "Measured scene acceptance requires the accepted 720p character production.",
        )
    return project


def scene_identity(receipt: dict) -> dict:
    """Cache status and the unrelated full-plan identity are deliberately excluded."""
    fields = (
        "selected_scene",
        "scene_semantic_sha256",
        "composited_rgb_sha256",
        "audio_hash",
        "video",
        "cache_key",
        "artifact_sha256",
    )
    return {key: receipt[key] for key in fields}


def inspect_scene(receipt: dict, video: bytes, status: str) -> None:
    """Independently check the public artifact/key/file hashes without engine imports."""
    require(
        receipt.get("schema") == "ai-video-scene-artifact/v1"
        and receipt.get("state") == "verified"
        and receipt.get("purpose") == "iteration-review",
        "Scene output is not a verified iteration artifact.",
    )
    require(receipt["cache"]["status"] == status, "Unexpected scene cache outcome.")
    budget = receipt["cache"]["max_bytes"]
    require(
        receipt["cache"]["bytes"] == 0 and budget is None
        if status == "disabled"
        else type(budget) is int and 0 <= receipt["cache"]["bytes"] <= budget,
        "Scene cache exceeded its explicit byte budget.",
    )
    require(
        receipt["video"] == {"sha256": digest(video), "size": len(video)},
        "Scene artifact video identity is incorrect.",
    )
    content = {
        key: receipt[key]
        for key in (
            "key_material",
            "cache_key",
            "scene_semantic_sha256",
            "composited_rgb_sha256",
            "audio_hash",
            "video",
            "validation",
        )
    }
    require(
        receipt["artifact_sha256"] == digest(canonical(content))
        and receipt["cache_key"] == digest(canonical(receipt["key_material"])),
        "Scene content or cache key differs from its canonical public identity.",
    )


def timing_summary(cold: list[float], warm: list[float], measured: bool) -> dict:
    require(bool(cold) and len(cold) == len(warm), "Cold/warm measurement counts differ.")
    require(
        all(math.isfinite(value) and value > 0 for value in cold + warm),
        "Scene wall times must be finite and positive.",
    )
    cold_median, warm_median = median(cold), median(warm)
    improvement = (1 - warm_median / cold_median) * 100
    return {
        "cold_seconds": cold,
        "warm_seconds": warm,
        "cold_median_seconds": cold_median,
        "warm_median_seconds": warm_median,
        "warm_improvement_percent": improvement,
        "required_improvement_percent": 50,
        "gate": "PASS" if measured and improvement >= 50 else "FAIL" if measured else "not-run",
        "scope": "measured local scene wall time" if measured else "installed semantic smoke",
    }


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None and os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=10,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def accept(
    output: Path, source: Path, command: list[str], *, repeat: int = 3, smoke: bool = False
) -> int:
    require(1 <= repeat <= 10, "Scene measurement repeat count must be between 1 and 10.")
    require(smoke or repeat >= 3, "Measured scene acceptance needs at least three repetitions.")
    require(output != source and source not in output.parents, "Evidence cannot be inside source.")
    output.mkdir(parents=True, exist_ok=False)
    workdir = output / "consumer-working-directory"
    workdir.mkdir()
    report: dict = {
        "schema": "ai-video-scene-iteration-acceptance/v1",
        "state": "running",
        "scope": {
            "engine_imports": False,
            "standard_library_only": True,
            "public_cli_subprocess": True,
            "persistent_caller_owned_cache": True,
            "smoke": smoke,
            "cached_final_assembly": False,
        },
        "machine": {
            "system": platform.system(),
            "windows": platform.win32_ver(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
        },
        "checks": [],
        "runs": [],
        "semantic_results": {},
    }

    def save() -> None:
        (output / "summary.json").write_bytes(canonical(report) + b"\n")

    def invoke(name: str, arguments: list[str], *, success: bool = True) -> tuple[dict, float]:
        stdout_path, stderr_path = output / (name + ".json"), output / (name + ".stderr.log")
        environment = dict(os.environ)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"):
            environment.pop(key, None)
        with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
            started = time.perf_counter()
            process = subprocess.Popen(
                [*command, *arguments],
                cwd=workdir,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                shell=False,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=os.name == "posix",
            )
            try:
                while process.poll() is None:
                    require(time.perf_counter() - started < 360, "Scene CLI exceeded its deadline.")
                    require(
                        max(os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size)
                        <= MAX_LOG_BYTES,
                        "Scene CLI exceeded its evidence byte budget.",
                    )
                    time.sleep(0.01)
            finally:
                _stop(process)
            elapsed = time.perf_counter() - started
        require(
            process.returncode == (0 if success else 1),
            "Scene CLI returned an unexpected exit code: " + name,
        )
        require(
            max(stdout_path.stat().st_size, stderr_path.stat().st_size) <= MAX_LOG_BYTES,
            "Scene CLI exceeded its evidence byte budget.",
        )
        report["checks"].append({"check": name, "status": "PASS", "exit_code": process.returncode})
        save()
        return json.loads(stdout_path.read_bytes()) if success else {}, elapsed

    production = output / "owned-production"
    before: dict[str, str] | None = None
    try:
        before = inventory(source)
        report["source_before_sha256"] = digest(canonical(before))
        report["repository_head"] = None
        if (ROOT / ".git").exists():
            revision = subprocess.run(
                ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                shell=False,
            )
            if revision.returncode == 0:
                report["repository_head"] = revision.stdout.strip()
        project = prepare_source(source, production, smoke)
        original = inventory(production)
        scene = project["scenes"][0]
        report["selected_scene"] = {
            "index": 0,
            "id": scene["id"],
            "frames": scene["frames"],
            "duration_seconds": scene["frames"] / project["canvas"]["fps"],
            "canvas": project["canvas"],
        }
        identity, _ = invoke("engine-identity", ["engine-identity"])
        report["engine_identity"] = identity
        report["engine_source_sha256"] = identity["source_sha256"]

        def render_scene(
            name: str,
            cache: Path | None,
            *,
            index: int = 0,
            status: str,
            scene_id: bool = False,
        ) -> dict:
            source_before = inventory(production)
            destination = output / name
            args = ["scene-render", str(production), str(destination)]
            args += (
                ["--scene-id", project["scenes"][index]["id"]]
                if scene_id
                else [
                    "--scene-index",
                    str(index),
                ]
            )
            if cache is not None:
                args += ["--cache-dir", str(cache), "--cache-max-bytes", str(CACHE_BUDGET)]
            _, elapsed = invoke(name, args)
            receipt: dict = json.loads((destination / "artifact/receipt.json").read_bytes())
            video = (destination / "artifact/video.mp4").read_bytes()
            inspect_scene(receipt, video, status)
            require(
                receipt["engine_identity"] == identity,
                "Engine source or toolchain identity changed during scene acceptance.",
            )
            invoke(name + "-verify", ["verify-scene", str(destination)])
            require(inventory(production) == source_before, "Scene iteration changed its source.")
            report["runs"].append(
                {"name": name, "seconds": elapsed, "cache": receipt["cache"], "receipt": receipt}
            )
            save()
            return receipt

        cold_receipts = []
        for index in range(repeat):
            cold_receipts.append(
                render_scene(
                    "cold-" + str(index + 1), output / ("cache-" + str(index + 1)), status="miss"
                )
            )
        cache = output / ("cache-" + str(repeat))
        warm_receipts = [
            render_scene("warm-" + str(index + 1), cache, status="hit", scene_id=True)
            for index in range(repeat)
        ]
        require(
            all(
                scene_identity(r) == scene_identity(cold_receipts[0])
                for r in cold_receipts + warm_receipts
            ),
            "Cold and warm scene artifacts have different semantic or encoded identities.",
        )
        measured_runs = report["runs"][: repeat * 2]
        report["performance"] = timing_summary(
            [run["seconds"] for run in measured_runs[:repeat]],
            [run["seconds"] for run in measured_runs[repeat:]],
            not smoke,
        )
        report["semantic_results"]["cold-warm"] = scene_identity(cold_receipts[0])
        report["media_toolchain"] = cold_receipts[0]["key_material"]["tools"]
        existing = output / "warm-1"
        existing_before = inventory(existing)
        invoke(
            "destination-exists",
            ["scene-render", str(production), str(existing), "--scene-index", "0"],
            success=False,
        )
        require(inventory(existing) == existing_before, "Existing scene destination was modified.")
        scene_b = render_scene("scene-b-cold", cache, index=1, status="miss")
        project["scenes"][0]["background"] = "#132A41"
        (production / "project.json").write_bytes(canonical(project) + b"\n")
        edited_a = render_scene("edited-a", cache, status="miss")
        edited_b = render_scene("unchanged-b", cache, index=1, status="hit")
        require(
            edited_a["cache_key"] != cold_receipts[0]["cache_key"],
            "Scene edit did not change its key.",
        )
        require(
            scene_identity(scene_b) == scene_identity(edited_b), "Unedited scene B was invalidated."
        )
        require(
            scene_b["source_plan_sha256"] != edited_b["source_plan_sha256"],
            "Scene B receipt did not bind the edited source plan.",
        )
        report["semantic_results"]["edited-a"] = scene_identity(edited_a)
        report["semantic_results"]["unchanged-b"] = scene_identity(edited_b)
        no_cache = render_scene("no-cache", None, status="disabled")
        require(
            scene_identity(no_cache) == scene_identity(edited_a),
            "No-cache scene rendering differs.",
        )

        png = next(name for name in inventory(production) if name.endswith(".png"))
        media_path = production / png
        media_bytes = media_path.read_bytes()
        media_path.write_bytes(media_bytes + b"scene-consumer-media-identity")
        changed_media = render_scene("changed-media", cache, status="miss")
        require(
            changed_media["cache_key"] != edited_a["cache_key"],
            "Media mutation did not invalidate cache.",
        )
        media_path.write_bytes(media_bytes)
        render_scene("media-restored", cache, status="hit")

        entry = cache / edited_a["cache_key"]
        video_path = entry / "video.mp4"
        video_path.write_bytes(video_path.read_bytes()[:17])
        corrupt = render_scene("corrupt-artifact", cache, status="miss")
        require(
            corrupt["cache"]["reason"] != "absent", "Corruption was not classified as a cache miss."
        )
        manifest_path = entry / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["revision"] += 1
        manifest_path.write_bytes(canonical(manifest) + b"\n")
        mismatch = render_scene("revision-mismatch", cache, status="miss")
        require(mismatch["cache"]["reason"] != "absent", "Revision mismatch was not classified.")
        report["cache_safety"] = {
            "media_invalidation": changed_media["cache"],
            "corrupt_artifact": corrupt["cache"],
            "revision_mismatch": mismatch["cache"],
            "budget_bytes": CACHE_BUDGET,
            "peak_observed_bytes": max(run["cache"]["bytes"] for run in report["runs"]),
        }
        rejected = output / "budget-rejected"
        before_rejection = inventory(production)
        invoke(
            "budget-rejection",
            [
                "scene-render",
                str(production),
                str(rejected),
                "--scene-index",
                "0",
                "--cache-dir",
                str(output / "tiny-cache"),
                "--cache-max-bytes",
                "1",
            ],
            success=False,
        )
        require(
            not (rejected / "artifact").exists(),
            "Insufficient cache budget published an accepted artifact.",
        )
        require(
            inventory(production) == before_rejection,
            "Rejected scene publication changed source production bytes.",
        )
        report["cache_safety"]["insufficient_budget_rejected"] = True

        # Delete only the consumer-owned cache after verifying its exact expected location.
        require(
            cache.parent == output and cache.name == "cache-" + str(repeat),
            "Cache cleanup escaped evidence.",
        )
        shutil.rmtree(cache)
        require(not cache.exists(), "Owned cache survived deletion.")
        final_before = inventory(production)
        full_receipts = []
        for name in ("full-edited", "full-clean-no-cache"):
            destination = output / name
            invoke(name, ["render", str(production), str(destination)])
            invoke(name + "-verify", ["verify-output", str(destination), "--decode"])
            receipt = json.loads((destination / "result/receipt.json").read_bytes())
            require(
                receipt["engine_identity"] == identity,
                "Engine identity changed before final full-production proof.",
            )
            full_receipts.append(receipt)
        first, second = full_receipts
        semantic_fields = (
            "plan_sha256",
            "composited_rgb_sha256",
            "audio_hash",
            "inputs",
            "validation",
        )
        require(
            all(first[key] == second[key] for key in semantic_fields),
            "Independent full renders have different production semantics.",
        )
        require(
            first["recipe"]["frame_transport"] == second["recipe"]["frame_transport"] == "pipe",
            "Full acceptance did not use the ordinary default pipe render.",
        )
        require(
            inventory(production) == final_before,
            "Full production rendering changed the edited input.",
        )
        report["final_full_render"] = {
            **{key: first[key] for key in semantic_fields},
            "default_transport": "pipe",
            "both_deep_verified": True,
            "semantic_match": True,
            "mp4_byte_match": (output / "full-edited/result/video.mp4").read_bytes()
            == (output / "full-clean-no-cache/result/video.mp4").read_bytes(),
            "video_sha256": [receipt["files"]["video.mp4"]["sha256"] for receipt in full_receipts],
            "cache_deleted_before_full_render": True,
        }
        report["semantic_results"]["full-render"] = {key: first[key] for key in semantic_fields}
        report["owned_source_before_sha256"] = digest(canonical(original))
        report["owned_edited_source_sha256"] = digest(canonical(final_before))
        require(
            inventory(source) == before, "Original repository fixture changed during acceptance."
        )
        report["source_unchanged"] = True
        report["source_after_sha256"] = digest(canonical(inventory(source)))
        require(
            smoke or report["performance"]["gate"] == "PASS",
            "Warm scene median did not improve by at least 50 percent.",
        )
        report["state"] = "passed"
        return 0
    except KeyboardInterrupt:
        report.update(state="interrupted")
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        report.update(state="failed", error_type=type(error).__name__, reason=str(error))
        return 1
    finally:
        if before is not None:
            report["source_unchanged"] = inventory(source) == before
        save()
        print(
            json.dumps(
                {"state": report["state"], "summary": str(output / "summary.json")}, indent=2
            )
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=ROOT / "examples/rules/character")
    parser.add_argument("--console", type=Path)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Installed semantic proof, without a timing promotion claim.",
    )
    args = parser.parse_args()
    if args.console is not None:
        command = [str(args.console.resolve())]
    else:
        entry = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from app.composition.__main__ import main; raise SystemExit(main())"
        )
        command = [sys.executable, "-I", "-c", entry, str(ROOT)]
    output, source = args.output.resolve(), args.source.resolve()
    if (ROOT / "app").is_dir() and (output == ROOT or ROOT in output.parents):
        parser.error("Scene acceptance evidence must be outside the checkout.")
    try:
        return accept(
            output, source, command, repeat=1 if args.smoke else args.repeat, smoke=args.smoke
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
