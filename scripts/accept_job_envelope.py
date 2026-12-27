"""Synthetic external consumer of ai-video job: standard library and CLI subprocesses only.

This consumer owns every absolute request path. It neither imports the engine nor
uses the Workbench host. Evidence is retained in a new directory; no input or
existing destination is overwritten. --console selects an installed ai-video
entry point and runs it from a detached directory outside the checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


MAX_RESULT_BYTES = 4 * 1024 * 1024
HASH = re.compile(r"[0-9a-f]{64}\Z")


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def inventory(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): digest(path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def authoring() -> dict:
    """Ordinary public authoring JSON, deliberately independent of Python models."""
    return {
        "schema": "ai-video-authoring/v1",
        "title": "External consumer handoff",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {},
        "scene_templates": {
            "card": {
                "frames": 12,
                "background": "#102030",
                "items": [
                    {
                        "type": "layer",
                        "id": "rectangle",
                        "template": {
                            "source": {"type": "rectangle", "fill": "#38B7AC"},
                            "transform": {
                                "x": 0.1,
                                "y": 0.2,
                                "width": 0.6,
                                "height": 0.5,
                            },
                        },
                    }
                ],
            }
        },
        "scenes": [{"id": "opening", "template": "card"}],
    }


def inspect_result(data: bytes, request: dict, exit_code: int, status: str) -> dict:
    """Parse exactly one JSON object, with independently checked receipt hashing."""
    if not data or len(data) > MAX_RESULT_BYTES:
        raise ValueError("Job stdout is missing or exceeds the consumer result budget.")
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("schema") != "ai-video-job-result/v1":
        raise ValueError("Job stdout is not one versioned result object.")
    if (
        result.get("status") != status
        or exit_code
        != {
            "succeeded": 0,
            "failed": 1,
            "cancelled": 130,
        }[status]
    ):
        raise ValueError("Job status or exit code does not match the expected outcome.")
    if result.get("operation") != request["operation"]:
        raise ValueError("Job result lost the requested operation.")
    for key in ("request_sha256", "engine_source_sha256"):
        if not isinstance(result.get(key), str) or HASH.fullmatch(result[key]) is None:
            raise ValueError("Job result lacks its " + key + " identity.")
    # This fixture supplies all non-null defaults explicitly, so it can check
    # canonical request identity without importing the request runtime model.
    if result["request_sha256"] != digest(canonical(request)):
        raise ValueError("Job request identity differs from canonical validated request data.")
    if status == "succeeded":
        if result.get("failure") is not None or not isinstance(result.get("result"), dict):
            raise ValueError("Succeeded job does not preserve its operation data.")
        if not isinstance(result.get("input_sha256"), str) or not HASH.fullmatch(
            result["input_sha256"]
        ):
            raise ValueError("Succeeded job lacks a stable input identity.")
        if result.get("result_sha256") != digest(canonical(result["result"])):
            raise ValueError("Succeeded job receipt does not match its canonical hash.")
        if result.get("destination") != request.get("destination"):
            raise ValueError("Succeeded job destination differs from the explicit request.")
    elif (
        result.get("result") is not None
        or result.get("result_sha256") is not None
        or result.get("destination") is not None
        or not isinstance(result.get("failure"), dict)
    ):
        raise ValueError("Failed/cancelled job claims accepted result data or lacks a failure.")
    return result


def media_ready(command: list[str], cwd: Path, output: Path) -> bool:
    """Ask the public CLI about its actual media mode; do not require ambient PATH tools."""
    result = subprocess.run(
        [*command, "doctor"],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    (output / "media-doctor.json").write_bytes(result.stdout)
    (output / "media-doctor.stderr.log").write_bytes(result.stderr)
    if not 0 < len(result.stdout) <= MAX_RESULT_BYTES:
        raise ValueError("Media doctor output is missing or exceeds its budget.")
    status = json.loads(result.stdout)
    if not isinstance(status, dict) or type(status.get("tools_ready")) is not bool:
        raise ValueError("Media doctor did not return a readiness result.")
    if result.returncode == 1 and status["tools_ready"] is False:
        return False
    if result.returncode != 0 or status["tools_ready"] is not True:
        raise ValueError("Media doctor exit code and readiness disagree.")
    return True


def accept(output: Path, command: list[str], cwd: Path | None = None) -> int:
    output.mkdir(parents=True, exist_ok=False)
    workdir = output / "consumer working directory"
    workdir.mkdir()
    cwd = workdir if cwd is None else cwd
    report: dict = {
        "schema": "ai-video-job-consumer-acceptance/v1",
        "state": "running",
        "scope": {
            "engine_imports": False,
            "standard_library_only": True,
            "public_cli_subprocess": True,
            "consumer_resolved_absolute_paths": True,
            "workbench_http": False,
            "network": False,
        },
        "checks": [],
        "semantic_results": {},
    }

    def save() -> None:
        (output / "summary.json").write_bytes(canonical(report) + b"\n")

    def job(
        name: str,
        operation: str,
        source: Path,
        *,
        destination: Path | None = None,
        options: dict | None = None,
        expected: str | None = None,
        status: str = "succeeded",
        failure: str | None = None,
    ) -> dict:
        request: dict = {
            "schema": "ai-video-job-request/v1",
            "operation": operation,
            "source": str(source),
            "options": {} if options is None else options,
        }
        if destination is not None:
            request["destination"] = str(destination)
        if expected is not None:
            request["expected_input_sha256"] = expected
        request_path = output / (name + ".request.json")
        with request_path.open("xb") as stream:
            stream.write(canonical(request) + b"\n")
        stdout_path, stderr_path = output / (name + ".json"), output / (name + ".stderr.log")
        environment = dict(os.environ)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        # An installed console must not inherit a checkout import path.
        for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"):
            environment.pop(key, None)
        with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
            process = subprocess.run(
                [*command, "job", str(request_path)],
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                shell=False,
                timeout=90,
                check=False,
            )
        if max(stdout_path.stat().st_size, stderr_path.stat().st_size) > MAX_RESULT_BYTES:
            raise ValueError("Job subprocess exceeded the consumer evidence budget.")
        observed = inspect_result(stdout_path.read_bytes(), request, process.returncode, status)
        if failure is not None and observed["failure"].get("code") != failure:
            raise ValueError("Job failed with an unexpected bounded classification.")
        if status != "succeeded" and destination is not None and failure != "destination-exists":
            if destination.exists():
                raise ValueError("Rejected/cancelled job published a destination.")
        report["checks"].append(
            {
                "check": name,
                "status": "PASS",
                "exit_code": process.returncode,
                "job_status": observed["status"],
                "request_sha256": observed["request_sha256"],
                "input_sha256": observed.get("input_sha256"),
                "result_sha256": observed.get("result_sha256"),
                "failure_code": None if failure is None else observed["failure"]["code"],
            }
        )
        report["semantic_results"][name] = {
            "status": observed["status"],
            "input_sha256": observed.get("input_sha256"),
            "result": observed.get("result"),
            "result_sha256": observed.get("result_sha256"),
            "failure_code": failure,
        }
        save()
        return observed

    save()
    try:
        executable = shutil.which(command[0])
        if executable is None:
            report.update(state="blocked", reason="Required local CLI executable is absent.")
            return 2
        command = [executable, *command[1:]]
        if not media_ready(command, cwd, output):
            report.update(state="blocked", reason="CLI media readiness is unavailable.")
            return 2
        source = output / "authoring input with spaces"
        source.mkdir()
        (source / "authoring.json").write_bytes(canonical(authoring()) + b"\n")
        original = inventory(source)
        report["source_before"] = original
        check = job("check-compile", "check-compile", source)
        repeated = job("check-compile-repeat", "check-compile", source)
        if check != repeated:
            raise ValueError("Repeated literal request/input produced different job results.")
        compiled = output / "compiled"
        compilation = job(
            "compile", "compile", source, destination=compiled, expected=check["input_sha256"]
        )
        if compilation["result"] != check["result"]:
            raise ValueError("Check-compile and compile operation data disagree.")
        compiled_before = inventory(compiled)
        render = output / "render"
        rendered = job(
            "render", "render", compiled, destination=render, options={"timeout_seconds": 30.0}
        )
        verified = job("verify-output", "verify-output", render, options={"decode": True})
        if rendered["result"] != verified["result"]:
            raise ValueError("Deep verification does not preserve the render receipt.")
        delivery = output / "delivery"
        delivered = job(
            "deliver",
            "deliver",
            compiled,
            destination=delivery,
            options={"timeout_seconds": 30.0},
        )
        verified_delivery = job(
            "verify-delivery",
            "verify-delivery",
            delivery,
            options={"decode": True, "require_engine_match": True},
        )
        if delivered["result"] != verified_delivery["result"]:
            raise ValueError("Deep delivery verification does not preserve the manifest.")
        for operation, input_path in (
            ("compile", source),
            ("render", compiled),
            ("deliver", compiled),
        ):
            options = {} if operation == "compile" else {"timeout_seconds": 30.0}
            job(
                operation + "-input-mismatch",
                operation,
                input_path,
                destination=output / (operation + "-must-not-exist"),
                expected="0" * 64,
                options=options,
                status="failed",
                failure="input-mismatch",
            )
            existing = output / (operation + "-existing")
            existing.mkdir()
            (existing / "sentinel.bin").write_bytes(b"consumer-owned destination\0unchanged")
            before = inventory(existing)
            job(
                operation + "-destination-exists",
                operation,
                input_path,
                destination=existing,
                options=options,
                status="failed",
                failure="destination-exists",
            )
            if inventory(existing) != before:
                raise ValueError("Job mutated a consumer-owned existing destination.")
        stop = output / "cancel.flag"
        stop.write_bytes(b"consumer-requested cancellation")
        job(
            "render-cancelled",
            "render",
            compiled,
            destination=output / "cancelled-must-not-exist",
            options={"timeout_seconds": 30.0, "cancel_file": str(stop)},
            status="cancelled",
            failure="cancelled",
        )
        if inventory(source) != original or inventory(compiled) != compiled_before:
            raise ValueError("External consumer handoff changed its source inputs.")
        engines = {
            json.loads((output / (check["check"] + ".json")).read_bytes())["engine_source_sha256"]
            for check in report["checks"]
        }
        if len(engines) != 1:
            raise ValueError("Engine identity changed during the external handoff.")
        report.update(
            state="passed",
            engine_source_sha256=engines.pop(),
            source_unchanged=True,
            compiled_input_unchanged=True,
            source_after=inventory(source),
            no_clobber=True,
            expected_input_rejected_before_publication=True,
            cancelled_output_absent=True,
            video_sha256=rendered["result"]["files"]["video.mp4"]["sha256"],
            composited_rgb_sha256=rendered["result"]["composited_rgb_sha256"],
            plan_sha256=rendered["result"]["plan_sha256"],
        )
        return 0
    except Exception as error:
        report.update(state="failed", error_type=type(error).__name__, reason=str(error))
        return 1
    except KeyboardInterrupt:
        report.update(state="interrupted")
        return 130
    finally:
        save()
        print(json.dumps({"state": report["state"], "summary": str(output / "summary.json")}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="New external evidence directory."
    )
    parser.add_argument("--console", type=Path, help="Explicit installed ai-video executable.")
    args = parser.parse_args()
    output = args.output.resolve()
    checkout = Path(__file__).resolve().parents[1]
    if args.console is None:
        if output == checkout or checkout in output.parents:
            parser.error("Evidence must be outside the source checkout.")
        command = [sys.executable, "-m", "app.composition"]
        cwd = checkout
    else:
        if not args.console.is_absolute():
            parser.error("Installed console path must already be absolute.")
        command = [str(args.console)]
        cwd = None
    try:
        return accept(output, command, cwd)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
