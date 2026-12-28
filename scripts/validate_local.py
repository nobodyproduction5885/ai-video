"""Repository-owned local validation. Never starts Actions or downloads dependencies.

The explicit installed phase builds and installs only the local application wheel
inside its owned evidence directory, reusing already-installed third-party packages.

The summary distinguishes failures, missing tools, selected scope and interruptions.
Logs and artifacts stay in a new directory outside the source checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PHASES = (
    "policy",
    "contracts",
    "tests",
    "lint",
    "format",
    "types",
    "workbench",
    "productions",
    "job-envelope",
    "scene-iteration",
    "installed",
)
MAX_LOG_BYTES = 64 * 1024 * 1024
EXCLUDE = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    ".vite",
    "build",
    "dist",
    "logs",
    ".video-studio",
}


def policy_errors(root: Path) -> list[str]:
    errors = []
    workflows = root / ".github/workflows"
    approved = workflows / "public-source.yml"
    if workflows.is_symlink() or (workflows.exists() and not workflows.is_dir()):
        errors.append("Expected an ordinary workflow directory.")
    elif workflows.is_dir() and any(workflows.iterdir()):
        if list(workflows.iterdir()) != [approved] or approved.is_symlink() or not approved.is_file():
            errors.append("Only the reviewed public source workflow is allowed.")
        else:
            data = approved.read_bytes().replace(b"\r\n", b"\n")
            if hashlib.sha256(data).hexdigest() != "1612409946ee1d71c6238c42b5bf11406446a47c75949ad8bbadde532c4b6b1f":
                errors.append("Review the public workflow before updating its SHA-256 digest.")
    for name in (".github/dependabot.yml", ".github/dependabot.yaml"):
        path = root / name
        if path.exists() or path.is_symlink():
            errors.append("Hosted dependency automation is outside this source check.")
    return errors


def source_state(root: Path) -> dict:
    """Fingerprint source bytes; prune caches and reject links before following them."""
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Source root must be a regular directory, not a link.")
    paths = []
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if (
                path.name in EXCLUDE
                or path.name.endswith(".egg-info")
                or path.name.startswith(".coverage")
                or path.suffix == ".pyc"
            ):
                continue
            info = path.lstat()
            if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Source validation does not follow links or reparse points.")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                paths.append(path)
            else:
                raise ValueError("Source validation does not read special files.")
    hasher = hashlib.sha256()
    for path in sorted(paths):
        name = path.relative_to(root).as_posix().encode()
        content_hash = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                content_hash.update(block)
        hasher.update(len(name).to_bytes(4, "big") + name + content_hash.digest())
    revision = None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            revision = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"revision": revision, "source_sha256": hasher.hexdigest(), "source_files": len(paths)}


def save_summary(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _stop_owned_process(process: subprocess.Popen) -> bool:
    """Reap the child; on POSIX also stop its private group after the parent exits.

    Return whether a successful parent left children alive. This is not a Windows
    Job Object implementation; target-platform lifecycle acceptance stays explicit.
    """
    leaked = False
    if sys.platform != "win32":
        leaked = process.poll() is not None
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            leaked = False
    elif process.poll() is None:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
    if process.poll() is None:
        process.kill()
    process.wait()
    return leaked


def run_check(
    name: str,
    command: list[str],
    output: Path,
    *,
    timeout: float = 900,
    module: str | None = None,
    cwd: Path | None = None,
    isolated: bool = False,
) -> dict:
    """One owned process, bounded logs and truthful missing-tool versus failure status."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", name):
        raise ValueError("Check name must be a safe log-file identifier.")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise ValueError("Check timeout must be positive and no more than 3600 seconds.")
    if not command or any(
        not isinstance(part, str) or not part or "\0" in part for part in command
    ):
        raise ValueError("A check requires a nonempty argument list.")
    record: dict = {
        "check": name,
        "command": [
            part.replace(str(ROOT), "<repository>").replace(str(output), "<validation-output>")
            for part in command
        ],
    }
    try:
        available = module is None or importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        available = False
    if not available:
        return {
            **record,
            "status": "BLOCKED",
            "reason": f"Required local module is absent: {module}",
        }
    executable = shutil.which(command[0])
    if executable is None:
        return {
            **record,
            "status": "BLOCKED",
            "reason": "Local executable unavailable.",
        }
    environment = dict(os.environ)
    environment["AI_VIDEO_REQUIRE_MEDIA"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = str(ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
    environment["COVERAGE_FILE"] = str(output / ".coverage")
    if isolated:
        for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"):
            environment.pop(key, None)
        environment.update(
            PIP_NO_INDEX="1",
            PIP_CONFIG_FILE=os.devnull,
            PIP_DISABLE_PIP_VERSION_CHECK="1",
            PIP_NO_CACHE_DIR="1",
        )
    start = time.monotonic()
    cwd = ROOT if cwd is None else cwd
    if name == "tests":
        cwd = output / "test-workspace"
        cwd.mkdir(exist_ok=False)
    with (output / f"{name}.log").open("xb") as log:
        try:
            process = subprocess.Popen(
                [executable, *command[1:]],
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                shell=False,
                start_new_session=os.name == "posix",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
        except FileNotFoundError:
            return {
                **record,
                "status": "BLOCKED",
                "reason": "Local executable or working directory unavailable.",
            }
        result = {**record, "status": "FAIL"}
        try:
            while process.poll() is None:
                if time.monotonic() - start > timeout:
                    result["reason"] = "Local check exceeded its time budget."
                    break
                if os.fstat(log.fileno()).st_size > MAX_LOG_BYTES:
                    result["reason"] = "Local check exceeded its log budget."
                    break
                time.sleep(0.05)
            else:
                result.update(
                    status="PASS" if process.returncode == 0 else "FAIL",
                    exit_code=process.returncode,
                )
                if os.fstat(log.fileno()).st_size > MAX_LOG_BYTES:
                    result.update(status="FAIL", reason="Local check exceeded its log budget.")
                elif time.monotonic() - start > timeout:
                    result.update(status="FAIL", reason="Local check exceeded its time budget.")
        finally:
            leaked = _stop_owned_process(process)
        if os.fstat(log.fileno()).st_size > MAX_LOG_BYTES:
            result.update(status="FAIL", reason="Local check exceeded its log budget.")
        if leaked and result["status"] == "PASS":
            result.update(status="FAIL", reason="Local check left descendant processes running.")
        result["seconds"] = round(time.monotonic() - start, 3)
        return result


def test_counts(path: Path) -> dict:
    """Parse the actual pytest report rather than infer test counts from an exit code."""
    if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Missing or oversized pytest XML report.")
    root = ET.fromstring(path.read_bytes())
    cases = list(root.iter("testcase"))
    skipped = sum(c.find("skipped") is not None for c in cases)
    failures = sum(c.find("failure") is not None for c in cases)
    errors = sum(c.find("error") is not None for c in cases)
    return {
        "collected": len(cases),
        "passed": len(cases) - skipped - failures - errors,
        "skipped": skipped,
        "failures": failures,
        "errors": errors,
    }


def commands(phase: str, output: Path, tests: list[str]) -> list[tuple[str, list[str], str | None]]:
    python = sys.executable
    if phase == "contracts":
        return [
            ("contracts-v1", [python, "scripts/check_composition.py"], None),
            ("contracts-v2", [python, "scripts/check_rule_contract.py"], None),
            ("contracts-automation", [python, "scripts/check_automation_contract.py"], None),
            ("contracts-integration", [python, "scripts/check_integration_contract.py"], None),
        ]
    if phase == "installed":
        return [
            (
                "installed",
                [python, "scripts/accept_installed.py", "--output", str(output / "installed")],
                "setuptools",
            )
        ]
    if phase == "job-envelope":
        return [
            (
                "job-envelope-external-consumer",
                [
                    python,
                    "scripts/accept_job_envelope.py",
                    "--output",
                    str(output / "job-envelope"),
                ],
                None,
            )
        ]
    if phase == "scene-iteration":
        return [
            (
                "scene-iteration",
                [
                    python,
                    "scripts/accept_scene_iteration.py",
                    "--output",
                    str(output / "scene-iteration"),
                ],
                None,
            )
        ]
    if phase == "tests":
        return [
            (
                "tests",
                [
                    python,
                    "-m",
                    "pytest",
                    *[str(ROOT / name) for name in tests],
                    "--rootdir",
                    str(ROOT),
                    "-p",
                    "no:cacheprovider",
                    "--junitxml=" + str(output / "tests.xml"),
                    "-q",
                ],
                "pytest",
            )
        ]
    if phase == "lint":
        return [("lint", [python, "-m", "ruff", "check", "."], "ruff")]
    if phase == "format":
        return [("format", [python, "-m", "ruff", "format", "--check", "."], "ruff")]
    if phase == "workbench":
        return [
            ("workbench-node", ["node", "--version"], None),
            ("workbench-pnpm", ["pnpm", "--version"], None),
            ("workbench-toolchain", [python, "scripts/check_workbench_toolchain.py"], None),
            ("workbench-test", ["pnpm", "--dir", "workbench", "test"], None),
            ("workbench-build", ["pnpm", "--dir", "workbench", "build"], None),
        ]
    if phase == "types":
        return [
            (
                "types",
                [
                    python,
                    "-m",
                    "mypy",
                    ".",
                    "--ignore-missing-imports",
                    "--cache-dir",
                    str(output / "mypy-cache"),
                ],
                "mypy",
            )
        ]
    if phase == "productions":
        resolved: list[tuple[str, list[str], str | None]] = [
            (
                f"production-{name}",
                [python, "scripts/accept_rule_examples.py", name, str(output / name)],
                "cv2",
            )
            for name in ("character", "presentation", "diagram")
        ]
        authored: list[tuple[str, list[str], str | None]] = [
            (
                f"production-authoring-{name}",
                [
                    python,
                    "scripts/accept_authoring_examples.py",
                    name,
                    str(output / ("authoring-" + name)),
                ],
                None,
            )
            for name in ("brand-cards", "metric-grid", "photo-story")
        ]
        audio = [
            (
                "production-audio-mix",
                [python, "scripts/accept_audio_example.py", str(output / "audio-mix")],
                None,
            )
        ]
        footage = [
            (
                "production-footage",
                [python, "scripts/accept_footage_example.py", str(output / "footage")],
                None,
            )
        ]
        return resolved + authored + audio + footage
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="New evidence directory outside this checkout."
    )
    parser.add_argument(
        "--phase", action="append", choices=PHASES, help="Repeat to select phases; default: all."
    )
    parser.add_argument(
        "--test-file",
        action="append",
        help="Selected tests/*.py; default: entire tests collection.",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error("Evidence must be outside the source checkout.")
    phases = list(dict.fromkeys(args.phase or PHASES))
    tests = args.test_file or ["tests"]
    for name in args.test_file or []:
        path = (ROOT / name).resolve()
        if not path.is_file() or ROOT / "tests" not in path.parents or path.suffix != ".py":
            parser.error("Selected tests must be existing Python files inside tests/.")
    output.mkdir(parents=True, exist_ok=False)
    summary: dict = {
        "schema": "ai-video-local-validation/v1",
        "state": "running",
        "scope": {
            "phases": phases,
            "tests": tests,
            "complete": set(phases) == set(PHASES) and tests == ["tests"],
        },
        "environment": {"system": platform.system(), "python": platform.python_version()},
        "source_before": None,
        "checks": [],
    }
    save_summary(output / "summary.json", summary)
    try:
        try:
            summary["source_before"] = source_state(ROOT)
        except (OSError, ValueError) as error:
            summary["checks"].append(
                {
                    "check": "source-before",
                    "status": "FAIL",
                    "reason": "Source fingerprint could not be established.",
                    "error_type": type(error).__name__,
                }
            )
            summary["state"] = "failed"
            return 1
        save_summary(output / "summary.json", summary)
        for phase in phases:
            if phase == "policy":
                errors = policy_errors(ROOT)
                summary["checks"].append(
                    {"check": "policy", "status": "FAIL" if errors else "PASS", "errors": errors}
                )
                save_summary(output / "summary.json", summary)
                continue
            for name, command, module in commands(phase, output, tests):
                try:
                    record = run_check(name, command, output, module=module)
                except (OSError, ValueError) as error:
                    record = {
                        "check": name,
                        "status": "FAIL",
                        "reason": "Local check could not execute safely.",
                        "error_type": type(error).__name__,
                    }
                if name == "tests" and record.get("status") != "BLOCKED":
                    try:
                        counts = test_counts(output / "tests.xml")
                        record["counts"] = counts
                        if record["status"] == "PASS" and not counts["passed"]:
                            record.update(
                                status="BLOCKED", reason="No passing tests were executed."
                            )
                        elif counts["errors"] or counts["failures"]:
                            record["status"] = "FAIL"
                    except (OSError, ValueError, ET.ParseError):
                        record.update(
                            status="FAIL", reason="Missing or invalid pytest result report."
                        )
                if name == "installed" and record.get("exit_code") == 2:
                    detail_path = output / "installed/summary.json"
                    try:
                        if detail_path.stat().st_size > 2_000_000:
                            raise ValueError("Oversized installed report")
                        detail = json.loads(detail_path.read_text(encoding="utf-8"))
                        if detail.get("state") == "blocked":
                            record.update(
                                status="BLOCKED",
                                reason="Installed acceptance prerequisites unavailable.",
                            )
                    except (OSError, ValueError):
                        pass
                summary["checks"].append(record)
                save_summary(output / "summary.json", summary)
        summary["source_after"] = source_state(ROOT)
        if summary["source_after"]["source_sha256"] != summary["source_before"]["source_sha256"]:
            summary["checks"].append(
                {
                    "check": "source-unchanged",
                    "status": "FAIL",
                    "reason": "Validation mutated source; review before accepting.",
                }
            )
        else:
            summary["checks"].append({"check": "source-unchanged", "status": "PASS"})
        statuses = {check["status"] for check in summary["checks"]}
        summary["state"] = (
            "failed" if "FAIL" in statuses else "blocked" if "BLOCKED" in statuses else "passed"
        )
        summary["acceptance"] = "complete" if summary["scope"]["complete"] else "partial"
        summary["skipped_tests"] = sum(
            c.get("counts", {}).get("skipped", 0) for c in summary["checks"]
        )
        return 0 if summary["state"] == "passed" else 1
    except BaseException as error:
        summary["state"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        summary["error_type"] = type(error).__name__
        return 130 if isinstance(error, KeyboardInterrupt) else 1
    finally:
        save_summary(output / "summary.json", summary)
        print(
            json.dumps(
                {
                    "state": summary["state"],
                    "scope": summary["scope"],
                    "summary": str(output / "summary.json"),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    raise SystemExit(main())
