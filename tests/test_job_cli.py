"""Public job CLI JSON transport and unchanged direct-command behavior."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.composition.jobs import job_request_schema, job_result_schema
from app.composition.packages import canonical, digest


ROOT = Path(__file__).resolve().parents[1]


def cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "app.composition", *map(str, arguments)],
        cwd=ROOT,
        capture_output=True,
        timeout=30,
    )


def request_file(tmp_path, operation, source, **fields):
    request = {
        "schema": "ai-video-job-request/v1",
        "operation": operation,
        "source": str(source),
        "options": {},
        **fields,
    }
    path = tmp_path / "job request.json"
    path.write_bytes(canonical(request))
    return path


def result_object(process, status, exit_code):
    assert process.returncode == exit_code, process.stderr.decode(errors="replace")
    value = json.loads(process.stdout)
    assert value["schema"] == "ai-video-job-result/v1"
    assert value["status"] == status
    assert process.stdout == canonical(value) + b"\n"
    assert process.stderr == b""
    if status != "succeeded":
        assert "result" not in value
        assert "result_sha256" not in value
    return value


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("job-request", job_request_schema), ("job-result", job_result_schema)],
)
def test_cli_job_schemas_match_runtime(kind, expected):
    process = cli("schema", "--kind", kind)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == expected()
    assert process.stderr == b""


def test_job_check_compile_preserves_direct_receipt_and_repeats(tmp_path):
    source = ROOT / "examples/authoring/brand-cards"
    path = request_file(tmp_path, "check-compile", source)
    first = result_object(cli("job", path), "succeeded", 0)
    second = result_object(cli("job", path), "succeeded", 0)
    direct = cli("check-compile", source)
    assert direct.returncode == 0, direct.stderr
    assert direct.stderr == b""
    assert first == second
    assert first["result"] == json.loads(direct.stdout)
    assert first["result_sha256"] == digest(canonical(first["result"]))
    assert "status" not in json.loads(direct.stdout)
    assert "failure" not in first


@pytest.mark.parametrize("content", [b"{}", b'{"operation":"render","operation":"compile"}'])
def test_job_rejected_request_still_emits_one_result(tmp_path, content):
    path = tmp_path / "invalid.json"
    path.write_bytes(content)
    value = result_object(cli("job", path), "failed", 1)
    assert value["failure"]["code"] == "invalid-request"
    assert value["operation"] is None
    assert value["request_sha256"] is None


def test_job_missing_request_file_still_emits_one_result(tmp_path):
    value = result_object(cli("job", tmp_path / "missing.json"), "failed", 1)
    assert value["failure"]["code"] == "invalid-request"
    assert value["operation"] is None
    assert value["request_sha256"] is None


def test_job_relative_request_path_is_not_resolved():
    value = result_object(cli("job", "request.json"), "failed", 1)
    assert value["failure"]["code"] == "invalid-request"


def test_job_cancelled_render_has_machine_result_and_no_output(tmp_path):
    stop = tmp_path / "STOP"
    stop.touch()
    destination = tmp_path / "render"
    path = request_file(
        tmp_path,
        "render",
        ROOT / "examples/rules/presentation",
        destination=str(destination),
        options={"cancel_file": str(stop)},
    )
    value = result_object(cli("job", path), "cancelled", 130)
    assert value["failure"]["code"] == "cancelled"
    assert not destination.exists()


def test_direct_failed_and_cancelled_cli_stdout_stays_empty(tmp_path):
    destination = tmp_path / "output"
    failed = cli("render", tmp_path / "missing", destination)
    assert failed.returncode == 1
    assert failed.stdout == b""
    assert b"Error:" in failed.stderr
    stop = tmp_path / "STOP"
    stop.touch()
    cancelled = cli("render", tmp_path / "missing", destination, "--cancel-file", stop)
    assert cancelled.returncode == 130
    assert cancelled.stdout == b""
    assert b"Cancelled" in cancelled.stderr
    assert not destination.exists()


@pytest.mark.parametrize(
    ("error", "status", "exit_code", "code"),
    [
        ("OSError", "failed", 1, "internal-failure"),
        ("KeyboardInterrupt", "cancelled", 130, "cancelled"),
    ],
)
def test_engine_identity_failure_still_emits_one_honest_result(
    tmp_path, error, status, exit_code, code
):
    script = (
        "from app.composition import jobs\n"
        "def unavailable():\n"
        f"    raise {error}('private identity failure')\n"
        "jobs.engine_identity = unavailable\n"
        "from app.composition.__main__ import main\n"
        "raise SystemExit(main())\n"
    )
    process = subprocess.run(
        [sys.executable, "-c", script, "job", str(tmp_path / "request.json")],
        cwd=ROOT,
        capture_output=True,
        timeout=30,
    )
    value = result_object(process, status, exit_code)
    assert value["failure"]["code"] == code
    assert value["engine_source_sha256"] is None
    assert value["request_sha256"] is None
    assert value["operation"] is None
    assert b"private identity failure" not in process.stdout
