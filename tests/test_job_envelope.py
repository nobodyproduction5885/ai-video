"""Strict public local-job requests, correlation, safety and direct-engine delegation."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from app.composition import jobs
from app.composition.compiler import check_compile, compile_authoring
from app.composition.identity import engine_identity
from app.composition.packages import CompositionError, canonical, digest
from app.media_runtime import MediaError, RenderCancelled


ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = (
    "check-compile",
    "compile",
    "render",
    "deliver",
    "verify-output",
    "verify-delivery",
)
NEW_OUTPUT = {"compile", "render", "deliver"}


def authoring_document():
    return {
        "schema": "ai-video-authoring/v1",
        "title": "Job envelope fixture",
        "canvas": {"width": 160, "height": 90, "fps": 12},
        "assets": {},
        "scene_templates": {"plain": {"frames": 2, "background": "#304050", "items": []}},
        "scenes": [{"id": "opening", "template": "plain"}],
    }


@pytest.fixture
def authoring(tmp_path):
    source = tmp_path / "authoring source"
    source.mkdir()
    (source / "authoring.json").write_bytes(canonical(authoring_document()))
    return source


@pytest.fixture
def production(authoring, tmp_path):
    destination = tmp_path / "resolved production"
    compile_authoring(authoring, destination)
    return destination


def request_data(source, operation="check-compile", destination=None, **options):
    value = {
        "schema": "ai-video-job-request/v1",
        "operation": operation,
        "source": str(source),
        "options": options,
    }
    if destination is not None:
        value["destination"] = str(destination)
    return value


def request(source, operation="check-compile", destination=None, **options):
    return jobs.JobRequest.model_validate(request_data(source, operation, destination, **options))


def assert_rejected(result, code):
    assert result.status == "failed"
    assert result.failure.code == code
    assert result.result is None
    assert result.result_sha256 is None
    assert result.destination is None
    assert jobs.job_exit_code(result) == 1
    assert len(result.failure.message) <= 1024
    assert "Traceback" not in result.failure.message


def cli(*arguments, cwd=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "app.composition", *map(str, arguments)],
        cwd=cwd,
        capture_output=True,
        timeout=45,
        check=False,
    )


@pytest.mark.parametrize("operation", OPERATIONS)
def test_request_accepts_only_operation_specific_shape(tmp_path, operation):
    destination = tmp_path / "new output" if operation in NEW_OUTPUT else None
    value = request_data(tmp_path / "source", operation, destination)
    parsed = jobs.JobRequest.model_validate(value)
    assert parsed.operation == operation
    assert parsed.source == str(tmp_path / "source")


@pytest.mark.parametrize("field", ["schema", "operation", "source"])
def test_request_requires_core_fields(tmp_path, field):
    value = request_data(tmp_path / "source")
    del value[field]
    with pytest.raises(ValidationError):
        jobs.JobRequest.model_validate(value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema", "ai-video-job-request/v2"),
        ("operation", "preview"),
        ("operation", "shell"),
        ("operation", "workbench"),
        ("source", 12),
        ("source", None),
        ("request_id", "trusted-caller-id"),
        ("command", ["python", "-c", "raise SystemExit(0)"]),
        ("shell", "echo unsafe"),
        ("organizationSelected", True),
        ("provider", "network-service"),
        ("options", []),
        ("options", None),
        ("expected_input_sha256", "a" * 63),
        ("expected_input_sha256", "z" * 64),
        ("expected_input_sha256", 0),
    ],
)
def test_request_rejects_unknown_unsupported_or_coerced_fields(tmp_path, field, value):
    document = request_data(tmp_path / "source")
    document[field] = value
    with pytest.raises(ValidationError):
        jobs.JobRequest.model_validate(document)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_unknown_options_fail_closed(tmp_path, operation):
    destination = tmp_path / "output" if operation in NEW_OUTPUT else None
    with pytest.raises(ValidationError):
        request(tmp_path / "source", operation, destination, arbitrary_command="ignored?")


@pytest.mark.parametrize("operation", OPERATIONS)
def test_destinations_are_required_only_for_new_output(tmp_path, operation):
    destination = None if operation in NEW_OUTPUT else tmp_path / "unexpected output"
    with pytest.raises(ValidationError):
        request(tmp_path / "source", operation, destination)


@pytest.mark.parametrize(
    "operation,options",
    [
        ("check-compile", {"decode": False}),
        ("compile", {"timeout_seconds": 30}),
        ("render", {"decode": True}),
        ("render", {"require_engine_match": False}),
        ("deliver", {"decode": True}),
        ("verify-output", {"timeout_seconds": 20}),
        ("verify-output", {"require_engine_match": True}),
        ("verify-delivery", {"cancel_file": "cancel"}),
        ("verify-output", {"decode": 1}),
        ("verify-output", {"decode": "false"}),
        ("verify-delivery", {"require_engine_match": 0}),
        ("verify-delivery", {"require_engine_match": "true"}),
    ],
)
def test_options_cannot_cross_operation_or_coerce_types(tmp_path, operation, options):
    destination = tmp_path / "output" if operation in NEW_OUTPUT else None
    with pytest.raises(ValidationError):
        request(tmp_path / "source", operation, destination, **options)


@pytest.mark.parametrize("operation", ["render", "deliver"])
@pytest.mark.parametrize("timeout", [0, -1, 3601, True, "30", float("inf"), float("nan")])
def test_render_timeout_is_strict_finite_and_bounded(tmp_path, operation, timeout):
    with pytest.raises(ValidationError):
        request(tmp_path / "source", operation, tmp_path / "out", timeout_seconds=timeout)


@pytest.mark.parametrize("field", ["source", "destination", "cancel_file"])
@pytest.mark.parametrize(
    "unsafe",
    ["relative/path.json", "../project.json", "~/project.json", "%TEMP%/project.json", "$HOME/x"],
)
def test_all_request_paths_must_be_absolute_and_consumer_resolved(tmp_path, field, unsafe):
    document = request_data(tmp_path / "source", "render", tmp_path / "out")
    if field == "cancel_file":
        document["options"][field] = unsafe
    else:
        document[field] = unsafe
    with pytest.raises(ValidationError):
        jobs.JobRequest.model_validate(document)


@pytest.mark.parametrize("marker", ["%TEMP%", "$HOME", "${HOME}"])
def test_environment_tokens_are_not_expanded_inside_absolute_paths(tmp_path, marker):
    with pytest.raises(ValidationError):
        request(tmp_path / marker / "source.json")


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema":"ai-video-job-request/v1","schema":"ai-video-job-request/v1"}',
        b'{"operation":"render","operation":"compile"}',
        b'{"options":{"decode":true,"decode":false}}',
        b'{"options":{"timeout_seconds":NaN}}',
        b'{"options":{"timeout_seconds":Infinity}}',
        b'{"options":{"timeout_seconds":1e999}}',
        b"[]",
        b"null",
        b'{"source":"\\ud800"}',
        b"not JSON",
        b"\xff",
    ],
)
def test_job_file_invalid_json_is_one_rejected_result(tmp_path, raw):
    path = tmp_path / "request.json"
    path.write_bytes(raw)
    result = jobs.run_job_file(path)
    assert_rejected(result, "invalid-request")
    assert result.request_sha256 is None
    assert result.operation is None


def test_job_file_duplicate_valid_source_is_rejected(authoring, tmp_path):
    serialized = canonical(request_data(authoring)).decode()
    duplicate = serialized[:-1] + ',"source":' + json.dumps(str(authoring)) + "}"
    path = tmp_path / "request.json"
    path.write_text(duplicate, encoding="utf-8")
    assert_rejected(jobs.run_job_file(path), "invalid-request")


@pytest.mark.parametrize("kind", ["directory", "missing", "oversized", "relative"])
def test_job_file_is_bounded_regular_and_absolute(tmp_path, kind):
    path = tmp_path / "request.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "oversized":
        path.write_bytes(b" " * 2_000_001)
    elif kind == "relative":
        path = Path("request.json")
    assert_rejected(jobs.run_job_file(path), "invalid-request")


def test_request_file_changed_between_stat_and_open_is_rejected(authoring, tmp_path, monkeypatch):
    first = tmp_path / "request.json"
    replacement = tmp_path / "replacement.json"
    first.write_bytes(canonical(request_data(authoring)))
    replacement.write_bytes(first.read_bytes())
    real_open = jobs.os.open

    def redirected(path, flags, *args, **kwargs):
        return real_open(replacement if Path(path) == first else path, flags, *args, **kwargs)

    monkeypatch.setattr(jobs.os, "open", redirected)
    assert_rejected(jobs.run_job_file(first), "invalid-request")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
@pytest.mark.parametrize("location", ["request", "source", "destination"])
def test_windows_junction_ancestry_never_reaches_execution(
    authoring, tmp_path, monkeypatch, location
):
    import _winapi

    target = tmp_path / "junction target"
    target.mkdir()
    sentinel = target / "keep.bin"
    sentinel.write_bytes(b"preserved junction target")
    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(target), str(junction))

    def forbidden(*args, **kwargs):
        pytest.fail("Engine execution reached a junction-controlled path")

    monkeypatch.setattr(jobs, "check_compile", forbidden)
    monkeypatch.setattr(jobs, "compile_authoring", forbidden)
    try:
        if location == "request":
            (target / "request.json").write_bytes(canonical(request_data(authoring)))
            result = jobs.run_job_file(junction / "request.json")
            code = "invalid-request"
        elif location == "source":
            result = jobs.execute_job(request(junction / "authoring.json"))
            code = "input-invalid"
        else:
            result = jobs.execute_job(request(authoring, "compile", junction / "output"))
            code = "destination-invalid"
        assert_rejected(result, code)
        assert sentinel.read_bytes() == b"preserved junction target"
        assert not (target / "output").exists()
    finally:
        junction.rmdir()  # Remove only the owned junction entry, never its target.


def test_canonical_request_and_succeeded_receipt_hashes(authoring):
    parsed = request(authoring)
    first = jobs.execute_job(parsed)
    second = jobs.execute_job(parsed)
    assert first.status == second.status == "succeeded"
    assert jobs.job_exit_code(first) == 0
    assert first.failure is None
    assert first.destination is None
    assert first.result == check_compile(authoring)
    assert first.result_sha256 == digest(canonical(first.result))
    wire = parsed.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert jobs.JobRequest.model_validate(wire) == parsed
    assert first.request_sha256 == digest(canonical(wire))
    assert first.request_sha256 == second.request_sha256
    assert first.input_sha256 == second.input_sha256
    assert first.result_sha256 == second.result_sha256
    assert first.engine_source_sha256 == engine_identity()["source_sha256"]
    assert jobs.JobResult.model_validate_json(first.model_dump_json(by_alias=True)) == first


def test_json_spacing_and_key_order_do_not_change_request_identity(authoring, tmp_path):
    document = request_data(authoring)
    path = tmp_path / "request.json"
    path.write_bytes(canonical(document))
    first = jobs.run_job_file(path)
    path.write_text(json.dumps(dict(reversed(list(document.items()))), indent=4), encoding="utf-8")
    second = jobs.run_job_file(path)
    assert first.status == second.status == "succeeded"
    assert first.request_sha256 == second.request_sha256
    assert first.input_sha256 == second.input_sha256


def test_changed_input_same_path_retains_request_hash_but_changes_input_hash(authoring):
    parsed = request(authoring)
    first = jobs.execute_job(parsed)
    document = authoring_document()
    document["title"] = "Changed source at the same path"
    (authoring / "authoring.json").write_bytes(canonical(document))
    second = jobs.execute_job(parsed)
    assert first.status == second.status == "succeeded"
    assert first.request_sha256 == second.request_sha256
    assert first.input_sha256 != second.input_sha256
    assert first.result_sha256 != second.result_sha256


def test_equivalent_formatted_input_retains_semantic_identity(authoring):
    first = jobs.execute_job(request(authoring))
    source = authoring / "authoring.json"
    source.write_text(json.dumps(json.loads(source.read_bytes()), indent=3), encoding="utf-8")
    second = jobs.execute_job(request(authoring))
    assert first.status == second.status == "succeeded"
    assert first.input_sha256 == second.input_sha256


def test_changed_referenced_media_changes_input_identity(authoring):
    document = authoring_document()
    document["assets"] = {"picture": {"type": "image", "path": "image.png"}}
    document["scene_templates"]["plain"]["items"] = [
        {
            "type": "layer",
            "id": "picture",
            "template": {"source": {"type": "asset", "asset": "picture"}},
        }
    ]
    (authoring / "authoring.json").write_bytes(canonical(document))
    with Image.new("RGB", (8, 8), "red") as image:
        image.save(authoring / "image.png")
    first = jobs.execute_job(request(authoring))
    with Image.new("RGB", (8, 8), "blue") as image:
        image.save(authoring / "image.png")
    second = jobs.execute_job(request(authoring))
    assert first.status == second.status == "succeeded"
    assert first.request_sha256 == second.request_sha256
    assert first.input_sha256 != second.input_sha256


def test_changed_destination_changes_request_not_semantic_input(authoring, tmp_path):
    first = jobs.execute_job(request(authoring, "compile", tmp_path / "one"))
    second = jobs.execute_job(request(authoring, "compile", tmp_path / "two"))
    assert first.status == second.status == "succeeded"
    assert first.request_sha256 != second.request_sha256
    assert first.input_sha256 == second.input_sha256
    assert first.result == second.result == check_compile(authoring)
    assert first.result_sha256 == second.result_sha256


def test_matching_input_pin_allows_compile_and_preserves_source(authoring, tmp_path):
    before = (authoring / "authoring.json").read_bytes()
    checked = jobs.execute_job(request(authoring))
    document = request_data(authoring, "compile", tmp_path / "compiled")
    document["expected_input_sha256"] = checked.input_sha256
    result = jobs.execute_job(jobs.JobRequest.model_validate(document))
    assert result.status == "succeeded"
    assert result.input_sha256 == checked.input_sha256
    assert result.result == checked.result
    assert result.destination == str(tmp_path / "compiled")
    assert (tmp_path / "compiled" / "project.json").is_file()
    assert (authoring / "authoring.json").read_bytes() == before


def test_compile_pin_observes_actual_engine_input_not_an_earlier_preflight(
    authoring, tmp_path, monkeypatch
):
    checked = jobs.execute_job(request(authoring))
    document = request_data(authoring, "compile", tmp_path / "not published")
    document["expected_input_sha256"] = checked.input_sha256
    real = jobs.compile_authoring

    def changed_before_execution(source, destination, **kwargs):
        value = authoring_document()
        value["title"] = "Changed after consumer observation"
        (authoring / "authoring.json").write_bytes(canonical(value))
        return real(source, destination, **kwargs)

    monkeypatch.setattr(jobs, "compile_authoring", changed_before_execution)
    result = jobs.execute_job(jobs.JobRequest.model_validate(document))
    assert_rejected(result, "input-mismatch")
    assert result.input_sha256 != checked.input_sha256
    assert not (tmp_path / "not published").exists()


def test_compiler_publishes_the_same_frozen_input_that_was_pinned(authoring, tmp_path, monkeypatch):
    from app.composition import compiler

    checked = jobs.execute_job(request(authoring))
    document = request_data(authoring, "compile", tmp_path / "compiled frozen")
    document["expected_input_sha256"] = checked.input_sha256
    real = compiler.publish_production

    def changed_after_validation(snapshot, destination):
        value = authoring_document()
        value["title"] = "Changed immediately before publication"
        (authoring / "authoring.json").write_bytes(canonical(value))
        return real(snapshot, destination)

    monkeypatch.setattr(compiler, "publish_production", changed_after_validation)
    result = jobs.execute_job(jobs.JobRequest.model_validate(document))
    assert result.status == "succeeded"
    assert result.input_sha256 == checked.input_sha256
    assert result.result == checked.result
    output = json.loads((tmp_path / "compiled frozen" / "project.json").read_bytes())
    assert output["title"] == "Job envelope fixture"
    assert check_compile(authoring) != checked.result


@pytest.mark.parametrize("operation", ["compile", "render", "deliver"])
def test_expected_input_mismatch_is_before_any_destination_publication(
    authoring, production, tmp_path, monkeypatch, operation
):
    source = authoring if operation == "compile" else production
    destination = tmp_path / "unpublished"
    document = request_data(source, operation, destination)
    document["expected_input_sha256"] = "0" * 64
    real_mkdir = Path.mkdir
    attempts = []

    def watched_mkdir(path, *args, **kwargs):
        if path == destination or destination in path.parents:
            attempts.append(path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", watched_mkdir)
    result = jobs.execute_job(jobs.JobRequest.model_validate(document))
    assert_rejected(result, "input-mismatch")
    assert result.input_sha256 is not None
    assert attempts == []
    assert not destination.exists()


@pytest.mark.parametrize("operation", ["compile", "render", "deliver"])
@pytest.mark.parametrize("kind", ["file", "directory"])
def test_existing_destination_is_untouched(authoring, production, tmp_path, operation, kind):
    source = authoring if operation == "compile" else production
    destination = tmp_path / "owned"
    if kind == "directory":
        destination.mkdir()
        sentinel = destination / "keep.bin"
    else:
        sentinel = destination
    sentinel.write_bytes(b"existing user bytes\x00")
    result = jobs.execute_job(request(source, operation, destination))
    assert_rejected(result, "destination-exists")
    assert sentinel.read_bytes() == b"existing user bytes\x00"
    if kind == "directory":
        assert list(destination.iterdir()) == [sentinel]


@pytest.mark.parametrize("operation", ["compile", "render", "deliver"])
def test_non_directory_destination_parent_fails_before_publication(
    authoring, production, tmp_path, operation
):
    parent = tmp_path / "a file"
    parent.write_bytes(b"must survive")
    source = authoring if operation == "compile" else production
    result = jobs.execute_job(request(source, operation, parent / "new"))
    assert_rejected(result, "destination-invalid")
    assert parent.read_bytes() == b"must survive"


@pytest.mark.parametrize("operation", ["compile", "render", "deliver"])
def test_destination_cannot_be_nested_under_source(authoring, production, operation):
    source = authoring if operation == "compile" else production
    destination = source / "new output"
    result = jobs.execute_job(request(source, operation, destination))
    assert_rejected(result, "destination-invalid")
    assert not destination.exists()


@pytest.mark.parametrize("operation", ["render", "deliver"])
def test_existing_cancellation_signal_never_accepts_output(production, tmp_path, operation):
    signal = tmp_path / "cancel.signal"
    signal.write_text("cancel", encoding="utf-8")
    destination = tmp_path / "cancelled"
    result = jobs.execute_job(request(production, operation, destination, cancel_file=str(signal)))
    assert result.status == "cancelled"
    assert result.failure.code == "cancelled"
    assert jobs.job_exit_code(result) == 130
    assert result.result is None
    assert result.result_sha256 is None
    assert result.destination is None
    assert not destination.exists()


@pytest.mark.parametrize("error", [RenderCancelled("cancelled"), KeyboardInterrupt()])
def test_interrupts_become_cancelled_results(authoring, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(jobs, "check_compile", fail)
    result = jobs.execute_job(request(authoring))
    assert result.status == "cancelled"
    assert result.failure.code == "cancelled"
    assert jobs.job_exit_code(result) == 130
    assert result.result is result.result_sha256 is result.destination is None


@pytest.mark.parametrize(
    "error,code",
    [
        (CompositionError("Invalid authoring"), "input-invalid"),
        (MediaError("Cannot decode media"), "media-failure"),
        (PermissionError("Read denied"), "io-failure"),
        (RuntimeError("private exception details\nTraceback " + "x" * 5000), "internal-failure"),
    ],
)
def test_engine_errors_have_bounded_public_classification(authoring, monkeypatch, error, code):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(jobs, "check_compile", fail)
    result = jobs.execute_job(request(authoring))
    assert_rejected(result, code)
    assert "private exception details" not in result.failure.message


@pytest.mark.parametrize("operation", ["verify-output", "verify-delivery"])
def test_verification_rejection_is_not_reported_as_input_acceptance(tmp_path, operation):
    source = tmp_path / "corrupt output"
    source.mkdir()
    (source / "manifest.json").write_text("{}", encoding="utf-8")
    result = jobs.execute_job(request(source, operation, decode=False))
    assert_rejected(result, "verification-failed")


def test_dispatch_calls_engine_without_spawning_a_cli(authoring, monkeypatch):
    real = jobs.check_compile
    observed = []

    def delegated(source):
        observed.append(source)
        return real(source)

    def forbidden(*args, **kwargs):
        raise AssertionError("The job envelope must not launch a CLI or shell")

    monkeypatch.setattr(jobs, "check_compile", delegated)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    result = jobs.execute_job(request(authoring))
    assert result.status == "succeeded"
    assert observed
    assert result.result == real(authoring)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_direct_engine_dispatch_preserves_options_receipt_and_canonical_result(
    production, tmp_path, monkeypatch, operation
):
    source = production
    destination = tmp_path / "new output" if operation in NEW_OUTPUT else None
    calls = []
    receipt = {"schema": "existing-engine-receipt/v1", "frames": 2, "verified": True}
    semantic = {"plan_sha256": "a" * 64, "inputs": {"image.png": {"sha256": "b" * 64}}}
    options = {}
    if operation in {"render", "deliver"}:
        options = {"timeout_seconds": 37.5, "cancel_file": str(tmp_path / "cancel")}
    elif operation == "verify-output":
        options = {"decode": True}
    elif operation == "verify-delivery":
        options = {"decode": True, "require_engine_match": True}

    def engine(*args, **kwargs):
        guard = kwargs.pop("_input_guard", None)
        calls.append((args, kwargs))
        if operation in NEW_OUTPUT:
            assert guard is not None
            guard(semantic)
        else:
            assert guard is None
        return receipt

    mapping = {
        "check-compile": "check_compile",
        "compile": "compile_authoring",
        "render": "render_project",
        "deliver": "create_delivery",
        "verify-output": "verify_output",
        "verify-delivery": "verify_delivery",
    }
    monkeypatch.setattr(jobs, mapping[operation], engine)
    result = jobs.execute_job(request(source, operation, destination, **options))
    assert result.status == "succeeded"
    assert result.result == receipt
    assert result.result_sha256 == digest(canonical(receipt))
    assert result.input_sha256 == digest(
        canonical(semantic if operation in NEW_OUTPUT else receipt)
    )
    expected_args = (source, destination) if operation in NEW_OUTPUT else (source,)
    expected_options = (
        {"timeout": 37.5, "cancel_file": tmp_path / "cancel"}
        if operation in {"render", "deliver"}
        else options
    )
    assert calls == [(expected_args, expected_options)]


@pytest.mark.parametrize(
    "operation", ["compile", "render", "deliver", "verify-output", "verify-delivery"]
)
@pytest.mark.parametrize("error_type", [CompositionError, MediaError, OSError, RuntimeError])
def test_all_engine_mappings_classify_failures_without_accepted_receipts(
    authoring, production, tmp_path, monkeypatch, operation, error_type
):
    mapping = {
        "compile": "compile_authoring",
        "render": "render_project",
        "deliver": "create_delivery",
        "verify-output": "verify_output",
        "verify-delivery": "verify_delivery",
    }

    def fail(*args, **kwargs):
        raise error_type("internal details should remain private")

    monkeypatch.setattr(jobs, mapping[operation], fail)
    destination = tmp_path / "new" if operation in NEW_OUTPUT else None
    source = production if operation == "render" else authoring
    result = jobs.execute_job(request(source, operation, destination))
    code = {
        CompositionError: "input-invalid",
        MediaError: "media-failure",
        OSError: "io-failure",
        RuntimeError: "internal-failure",
    }[error_type]
    if operation.startswith("verify-") and error_type in {CompositionError, MediaError}:
        code = "verification-failed"
    assert_rejected(result, code)
    assert "internal details" not in result.failure.message
    assert not (tmp_path / "new").exists()


def test_directory_input_does_not_discover_or_select_an_unrequested_file(tmp_path):
    source = tmp_path / "ambiguous input"
    source.mkdir()
    (source / "latest.json").write_bytes(canonical(authoring_document()))
    (source / "candidate.json").write_bytes(canonical(authoring_document()))
    result = jobs.execute_job(request(source))
    assert_rejected(result, "input-invalid")
    assert sorted(path.name for path in source.iterdir()) == ["candidate.json", "latest.json"]


def test_request_parser_enforces_exact_byte_limit(authoring):
    wire = canonical(request_data(authoring))
    at_limit = wire + b" " * (jobs.MAX_REQUEST_BYTES - len(wire))
    assert jobs.parse_job_request(at_limit).operation == "check-compile"
    with pytest.raises(CompositionError):
        jobs.parse_job_request(at_limit + b" ")


def test_in_memory_unvalidated_request_cannot_smuggle_an_operation(authoring):
    unvalidated = jobs.JobRequest.model_construct(
        schema_name="ai-video-job-request/v1",
        operation="shell",
        source=str(authoring),
        destination=None,
        expected_input_sha256=None,
        options=request(authoring).options,
    )
    assert_rejected(jobs.execute_job(unvalidated), "invalid-request")


@pytest.mark.parametrize("operation", ["verify-output", "verify-delivery"])
def test_read_only_verification_supports_pin_mismatch_without_an_accepted_result(
    tmp_path, monkeypatch, operation
):
    receipt = {"schema": "existing-receipt/v1", "accepted": True}
    monkeypatch.setattr(jobs, operation.replace("-", "_"), lambda *args, **kwargs: receipt)
    document = request_data(tmp_path / "output", operation)
    document["expected_input_sha256"] = "0" * 64
    result = jobs.execute_job(jobs.JobRequest.model_validate(document))
    assert_rejected(result, "input-mismatch")
    assert result.input_sha256 == digest(canonical(receipt))


@pytest.mark.parametrize("status,code", [("failed", "cancelled"), ("cancelled", "io-failure")])
def test_result_failure_code_must_agree_with_terminal_status(status, code):
    with pytest.raises(ValidationError):
        jobs.JobResult.model_validate(
            {
                "schema": "ai-video-job-result/v1",
                "status": status,
                "engine_source_sha256": "a" * 64,
                "failure": {"code": code, "message": "bounded diagnostic"},
            }
        )


@pytest.mark.parametrize("message", ["", "x" * 241])
def test_result_diagnostics_are_bounded_at_the_model_boundary(message):
    with pytest.raises(ValidationError):
        jobs.JobResult.model_validate(
            {
                "schema": "ai-video-job-result/v1",
                "status": "failed",
                "engine_source_sha256": "a" * 64,
                "failure": {"code": "io-failure", "message": message},
            }
        )


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(extra="unsupported"),
        lambda value: value.update(status="complete"),
        lambda value: value.update(engine_source_sha256="not a hash"),
        lambda value: value.update(result_sha256="f" * 64),
        lambda value: value.update(failure={"code": "invented", "message": "unsupported"}),
        lambda value: value["result"].update(unbounded=float("nan")),
        lambda value: value.update(status="failed"),
        lambda value: value.update(status="cancelled"),
    ],
)
def test_result_model_rejects_nonfinite_unknown_or_inconsistent_acceptance(authoring, change):
    succeeded = jobs.execute_job(request(authoring))
    value = copy.deepcopy(succeeded.model_dump(mode="json", by_alias=True))
    change(value)
    with pytest.raises(ValidationError):
        jobs.JobResult.model_validate(value)


@pytest.mark.parametrize("kind", ["job-request", "job-result"])
def test_cli_job_schemas_are_runtime_models(kind):
    completed = cli("schema", "--kind", kind)
    assert completed.returncode == 0, completed.stderr
    expected = jobs.job_request_schema() if kind == "job-request" else jobs.job_result_schema()
    assert json.loads(completed.stdout) == expected
    assert expected["additionalProperties"] is False


def test_request_schema_advertises_operation_specific_options_and_destination_rules():
    schema = jobs.job_request_schema()
    assert set(schema["properties"]["operation"]["enum"]) == set(OPERATIONS)
    assert {"schema", "operation", "source", "options"} <= set(schema["required"])
    rules = {
        rule["if"]["properties"]["operation"]["const"]: rule["then"] for rule in schema["allOf"]
    }
    assert len(rules) == len(schema["allOf"]) == len(OPERATIONS)
    assert set(rules) == set(OPERATIONS)
    for operation, rule in rules.items():
        options_ref = rule["properties"]["options"]["$ref"]
        assert options_ref.startswith("#/$defs/")
        definition = schema["$defs"][options_ref.removeprefix("#/$defs/")]
        assert definition["additionalProperties"] is False
        expected_options = (
            {"timeout_seconds", "cancel_file"}
            if operation in {"render", "deliver"}
            else {"decode", "require_engine_match"}
            if operation == "verify-delivery"
            else {"decode"}
            if operation == "verify-output"
            else set()
        )
        assert set(definition["properties"]) == expected_options
        if operation in NEW_OUTPUT:
            assert "destination" in rule["required"]
            assert rule["properties"]["destination"]["type"] == "string"
        else:
            assert rule["not"] == {"required": ["destination"]}


def test_request_schema_advertises_execution_limits_and_strict_boolean_options():
    definitions = jobs.job_request_schema()["$defs"]
    timeout = definitions["ExecutionOptions"]["properties"]["timeout_seconds"]
    assert timeout["type"] == "number"
    assert timeout["exclusiveMinimum"] == 0
    assert timeout["maximum"] == 3600
    assert timeout["default"] == 300
    for kind in ("VerifyOutputOptions", "VerifyDeliveryOptions"):
        for option in definitions[kind]["properties"].values():
            assert option["type"] == "boolean"
            assert option["default"] is False


def test_result_schema_forbids_accepted_output_for_failure_or_cancellation():
    schema = jobs.job_result_schema()
    assert {"status", "request_sha256", "operation", "engine_source_sha256"} <= set(
        schema["required"]
    )
    rules = {rule["if"]["properties"]["status"]["const"]: rule for rule in schema["allOf"]}
    terminal = rules["succeeded"]
    success = terminal["then"]
    assert {"request_sha256", "operation", "input_sha256", "result", "result_sha256"} <= set(
        success["required"]
    )
    for name in (
        "request_sha256",
        "operation",
        "engine_source_sha256",
        "input_sha256",
        "result_sha256",
    ):
        assert success["properties"][name]["type"] == "string"
    assert success["properties"]["result"]["type"] == "object"
    assert success["properties"]["failure"]["type"] == "null"
    assert "failure" in terminal["else"]["required"]
    assert terminal["else"]["properties"]["failure"]["type"] == "object"
    for name in ("destination", "result", "result_sha256"):
        assert terminal["else"]["properties"][name]["type"] == "null"
    published = success["allOf"][0]
    assert set(published["if"]["properties"]["operation"]["enum"]) == NEW_OUTPUT
    assert "destination" in published["then"]["required"]
    assert published["then"]["properties"]["destination"]["type"] == "string"
    assert published["else"]["properties"]["destination"]["type"] == "null"
    cancelled = rules["cancelled"]
    assert cancelled["then"]["properties"]["failure"]["properties"]["code"] == {
        "const": "cancelled"
    }
    assert cancelled["else"]["properties"]["failure"]["properties"]["code"] == {
        "not": {"const": "cancelled"}
    }


def test_result_schema_advertises_bounded_failure_vocabulary_and_messages():
    failure = jobs.job_result_schema()["$defs"]["JobFailure"]
    assert failure["additionalProperties"] is False
    assert set(failure["required"]) == {"code", "message"}
    assert set(failure["properties"]["code"]["enum"]) == {
        "invalid-request",
        "input-invalid",
        "input-mismatch",
        "destination-invalid",
        "destination-exists",
        "media-failure",
        "verification-failed",
        "cancelled",
        "io-failure",
        "internal-failure",
    }
    assert failure["properties"]["message"]["minLength"] == 1
    assert failure["properties"]["message"]["maxLength"] == 240


@pytest.mark.parametrize(
    "case,exit_code,status",
    [("success", 0, "succeeded"), ("bad", 1, "failed"), ("cancel", 130, "cancelled")],
)
def test_cli_emits_exactly_one_result_for_all_terminal_states(
    authoring, production, tmp_path, case, exit_code, status
):
    path = tmp_path / "request.json"
    document = request_data(authoring)
    if case == "bad":
        document["unsupported"] = True
    elif case == "cancel":
        signal = tmp_path / "cancel"
        signal.write_text("stop", encoding="utf-8")
        document = request_data(production, "render", tmp_path / "render", cancel_file=str(signal))
    path.write_bytes(canonical(document))
    completed = cli("job", path)
    assert completed.returncode == exit_code, completed.stderr
    parsed = jobs.JobResult.model_validate_json(completed.stdout)
    assert parsed.status == status
    assert parsed.schema_name == "ai-video-job-result/v1"
    # json.loads rejects extra JSON objects or diagnostics after the one result.
    assert json.loads(completed.stdout)["status"] == status
    assert b"Traceback" not in completed.stdout
    if status != "succeeded":
        assert parsed.result is parsed.result_sha256 is parsed.destination is None


def test_direct_check_compile_cli_keeps_its_original_receipt(authoring):
    completed = cli("check-compile", authoring)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == check_compile(authoring)
    assert json.loads(completed.stdout)["schema"] == "ai-video-compile-receipt/v1"


def test_direct_compile_cli_keeps_receipt_and_exclusive_destination(authoring, tmp_path):
    destination = tmp_path / "direct compiled"
    completed = cli("compile", authoring, destination)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == check_compile(authoring)
    before = (destination / "project.json").read_bytes()
    repeated = cli("compile", authoring, destination)
    assert repeated.returncode == 1
    assert repeated.stdout == b""
    assert (destination / "project.json").read_bytes() == before
