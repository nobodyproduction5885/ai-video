"""One strict, synchronous data envelope over the accepted local production engine.

Consumers supply resolved absolute paths and own orchestration. The private engine
guards observe the exact validated snapshot before publication, avoiding a second
read of live inputs between a pin check and execution.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, JsonValue, ValidationError, model_validator

from app.media_runtime import MediaError, RenderCancelled

from .compiler import check_compile, compile_authoring
from .delivery import create_delivery, verify_delivery
from .identity import engine_identity
from .packages import (
    CompositionError,
    Hash,
    StrictModel,
    bounded_read,
    canonical,
    digest,
    read_json,
)
from .render import render_project, verify_output


MAX_REQUEST_BYTES = 64 * 1024
MAX_FAILURE_MESSAGE = 240
Operation = Literal[
    "check-compile", "compile", "render", "deliver", "verify-output", "verify-delivery"
]
FailureCode = Literal[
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
]
NEW_OUTPUT = frozenset({"compile", "render", "deliver"})


def _absolute_local(value: str) -> str:
    # Validate spelling; never expand, resolve, search, or change the caller's path.
    if (
        not Path(value).is_absolute()
        or value.startswith(("\\\\", "//"))
        or re.search(r"[\x00-\x1f\x7f$%]", value)
        or any(part in {".", "..", "~"} for part in re.split(r"[/\\]", value))
    ):
        raise ValueError("An already resolved absolute local path is required.")
    if os.name == "nt":
        # Exclude drive-relative names, alternate streams and Windows device aliases.
        if ":" in value[2:]:
            raise ValueError("Device and alternate-stream paths are not supported.")
        for part in Path(value).parts[1:]:
            if part.endswith((".", " ")) or re.fullmatch(
                r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part
            ):
                raise ValueError("Device and ambiguous paths are not supported.")
    return value


AbsolutePath = Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(_absolute_local)]


class EmptyOptions(StrictModel):
    pass


class ExecutionOptions(StrictModel):
    timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    cancel_file: AbsolutePath | None = None


class VerifyOutputOptions(StrictModel):
    decode: bool = False


class VerifyDeliveryOptions(StrictModel):
    decode: bool = False
    require_engine_match: bool = False


_OPTIONS: dict[str, type[StrictModel]] = {
    "check-compile": EmptyOptions,
    "compile": EmptyOptions,
    "render": ExecutionOptions,
    "deliver": ExecutionOptions,
    "verify-output": VerifyOutputOptions,
    "verify-delivery": VerifyDeliveryOptions,
}


class JobRequest(StrictModel):
    schema_name: Literal["ai-video-job-request/v1"] = Field(alias="schema")
    operation: Operation
    source: AbsolutePath
    destination: AbsolutePath | None = None
    expected_input_sha256: Hash | None = None
    options: EmptyOptions | ExecutionOptions | VerifyOutputOptions | VerifyDeliveryOptions

    @model_validator(mode="before")
    @classmethod
    def operation_options(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("operation"), str):
            kind = _OPTIONS.get(value["operation"])
            if kind is not None and "options" in value:
                value = dict(value)
                value["options"] = kind.model_validate(value["options"])
            if value.get("operation") not in NEW_OUTPUT and "destination" in value:
                raise ValueError("Read-only operations prohibit destination.")
        return value

    @model_validator(mode="after")
    def operation_fields(self) -> JobRequest:
        if type(self.options) is not _OPTIONS[self.operation]:
            raise ValueError("Options do not match the selected operation.")
        if self.operation in NEW_OUTPUT and self.destination is None:
            raise ValueError("New-output operations require a destination.")
        return self


class JobFailure(StrictModel):
    code: FailureCode
    message: str = Field(min_length=1, max_length=MAX_FAILURE_MESSAGE)


class JobResult(StrictModel):
    schema_name: Literal["ai-video-job-result/v1"] = Field(
        default="ai-video-job-result/v1", alias="schema"
    )
    request_sha256: Hash | None = None
    operation: Operation | None = None
    status: Literal["succeeded", "failed", "cancelled"]
    engine_source_sha256: Hash | None
    input_sha256: Hash | None = None
    destination: AbsolutePath | None = None
    result: dict[str, JsonValue] | None = None
    result_sha256: Hash | None = None
    failure: JobFailure | None = None

    @model_validator(mode="after")
    def consistent(self) -> JobResult:
        if self.status == "succeeded":
            if (
                self.request_sha256 is None
                or self.operation is None
                or self.engine_source_sha256 is None
                or self.input_sha256 is None
                or self.result is None
                or self.failure is not None
                or self.result_sha256 != digest(canonical(self.result))
                or (self.operation in NEW_OUTPUT) != (self.destination is not None)
            ):
                raise ValueError("Succeeded result requires complete, hashed operation evidence.")
        elif (
            self.result is not None
            or self.result_sha256 is not None
            or self.destination is not None
            or self.failure is None
            or (self.status == "cancelled") != (self.failure.code == "cancelled")
        ):
            raise ValueError("Failed or cancelled results cannot claim accepted output.")
        return self


def job_request_schema() -> dict:
    schema = JobRequest.model_json_schema(by_alias=True)
    conditions = []
    for operation, kind in _OPTIONS.items():
        properties: dict = {"options": {"$ref": f"#/$defs/{kind.__name__}"}}
        then: dict = {"properties": properties}
        if operation in NEW_OUTPUT:
            properties["destination"] = {"type": "string"}
            then["required"] = ["destination"]
        else:
            then["not"] = {"required": ["destination"]}
        conditions.append({"if": {"properties": {"operation": {"const": operation}}}, "then": then})
    schema["allOf"] = conditions
    return schema


def job_result_schema() -> dict:
    schema = JobResult.model_json_schema(by_alias=True)
    schema["required"] += ["request_sha256", "operation"]
    schema["allOf"] = [
        {
            "if": {"properties": {"status": {"const": "succeeded"}}},
            "then": {
                "required": [
                    "request_sha256",
                    "operation",
                    "input_sha256",
                    "result",
                    "result_sha256",
                ],
                "properties": {
                    "request_sha256": {"type": "string"},
                    "operation": {"type": "string"},
                    "engine_source_sha256": {"type": "string"},
                    "input_sha256": {"type": "string"},
                    "result": {"type": "object"},
                    "result_sha256": {"type": "string"},
                    "failure": {"type": "null"},
                },
                "allOf": [
                    {
                        "if": {"properties": {"operation": {"enum": sorted(NEW_OUTPUT)}}},
                        "then": {
                            "required": ["destination"],
                            "properties": {"destination": {"type": "string"}},
                        },
                        "else": {"properties": {"destination": {"type": "null"}}},
                    }
                ],
            },
            "else": {
                "required": ["failure"],
                "properties": {
                    "failure": {"type": "object"},
                    "destination": {"type": "null"},
                    "result": {"type": "null"},
                    "result_sha256": {"type": "null"},
                },
            },
        },
        {
            "if": {"properties": {"status": {"const": "cancelled"}}},
            "then": {"properties": {"failure": {"properties": {"code": {"const": "cancelled"}}}}},
            "else": {
                "properties": {"failure": {"properties": {"code": {"not": {"const": "cancelled"}}}}}
            },
        },
    ]
    return schema


def parse_job_request(data: bytes) -> JobRequest:
    if len(data) > MAX_REQUEST_BYTES:
        raise CompositionError("Job request exceeds its byte limit.")
    return JobRequest.model_validate(read_json(data))


def request_sha256(request: JobRequest) -> str:
    return digest(canonical(request.model_dump(mode="json", by_alias=True, exclude_none=True)))


class _Rejected(CompositionError):
    def __init__(self, code: FailureCode):
        super().__init__(code)
        self.code = code


_MESSAGES: dict[FailureCode, str] = {
    "invalid-request": (
        "The request must be a bounded regular JSON file matching the strict job schema."
    ),
    "input-invalid": "The selected input is missing, unsafe, invalid, or unsupported.",
    "input-mismatch": (
        "The validated input identity does not match the consumer's expected SHA-256."
    ),
    "destination-invalid": "The destination must be a safe, absent local path outside the source.",
    "destination-exists": "The destination already exists; no existing output was overwritten.",
    "media-failure": "The media engine could not complete the requested operation.",
    "verification-failed": "The existing engine could not verify the selected output or delivery.",
    "cancelled": "The operation was cancelled; no accepted output is claimed.",
    "io-failure": "A filesystem operation failed; no accepted output is claimed.",
    "internal-failure": "The operation failed internally; no accepted output is claimed.",
}


def _ancestry(path: Path, code: FailureCode) -> None:
    for parent in (*reversed(path.parents), path):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise _Rejected(code)
        if parent != path and not stat.S_ISDIR(info.st_mode):
            raise _Rejected(code)
        if parent == path and not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise _Rejected(code)


def _destination(request: JobRequest) -> Path:
    assert request.destination is not None
    destination = Path(request.destination)
    _ancestry(destination, "destination-invalid")
    if os.path.lexists(destination):
        raise _Rejected("destination-exists")
    source = Path(request.source)
    source_root = (
        source if source.is_dir() else source.parent if source.suffix.lower() == ".json" else None
    )
    if source_root is not None and destination.is_relative_to(source_root):
        raise _Rejected("destination-invalid")
    return destination


def _failure(
    engine: str | None,
    code: FailureCode,
    request: JobRequest | None = None,
    observed: str | None = None,
) -> JobResult:
    return JobResult(
        request_sha256=request_sha256(request) if request is not None else None,
        operation=request.operation if request is not None else None,
        status="cancelled" if code == "cancelled" else "failed",
        engine_source_sha256=engine,
        input_sha256=observed,
        failure=JobFailure(code=code, message=_MESSAGES[code]),
    )


def execute_job(request: JobRequest) -> JobResult:
    """Call one accepted engine operation; never construct subprocess commands."""
    try:
        engine = engine_identity()["source_sha256"]
    except KeyboardInterrupt:
        return _failure(None, "cancelled")
    except Exception:
        return _failure(None, "internal-failure")
    try:
        request = JobRequest.model_validate(request.model_dump(by_alias=True, exclude_none=True))
    except (ValidationError, ValueError, TypeError, AttributeError):
        return _failure(engine, "invalid-request")
    observed: str | None = None
    publishing = False

    def guard(value: dict) -> None:
        nonlocal observed, publishing
        observed = digest(canonical(value))
        if request.expected_input_sha256 is not None and observed != request.expected_input_sha256:
            raise _Rejected("input-mismatch")
        if request.operation in NEW_OUTPUT:
            _destination(request)
            publishing = True

    try:
        source = Path(request.source)
        _ancestry(source, "input-invalid")
        if request.operation == "verify-output":
            for name in (
                "job.json",
                "result/receipt.json",
                "result/plan.json",
                "result/video.mp4",
                "result/captions.srt",
            ):
                _ancestry(source / name, "verification-failed")
        elif request.operation == "render":
            # Only legacy v1 uses fixed media directories. Portable ZIPs and v2
            # sources retain their existing declared-member loading boundary.
            if source.is_dir() or source.suffix.lower() != ".zip":
                metadata = read_json(
                    bounded_read(source / "project.json" if source.is_dir() else source, 2_000_000)
                )
                if isinstance(metadata, dict) and metadata.get("schema") == "ai-video-project/v1":
                    root = source if source.is_dir() else source.parent
                    if metadata.get("assets"):
                        _ancestry(root / "assets", "input-invalid")
                    if metadata.get("audio") is not None:
                        _ancestry(root / "media", "input-invalid")
        if request.operation in NEW_OUTPUT:
            _destination(request)
        options = request.options
        if isinstance(options, ExecutionOptions) and options.cancel_file is not None:
            _ancestry(Path(options.cancel_file), "invalid-request")
        if request.operation == "check-compile":
            value = check_compile(source)
            guard(value)
        elif request.operation == "compile":
            value = compile_authoring(source, _destination(request), _input_guard=guard)
        elif request.operation in {"render", "deliver"}:
            assert isinstance(options, ExecutionOptions)
            operation = render_project if request.operation == "render" else create_delivery
            value = operation(
                source,
                _destination(request),
                timeout=options.timeout_seconds,
                cancel_file=Path(options.cancel_file) if options.cancel_file is not None else None,
                _input_guard=guard,
            )
        elif request.operation == "verify-output":
            assert isinstance(options, VerifyOutputOptions)
            value = verify_output(source, decode=options.decode)
            guard(value)
        else:
            assert isinstance(options, VerifyDeliveryOptions)
            value = verify_delivery(
                source, decode=options.decode, require_engine_match=options.require_engine_match
            )
            guard(value)
        return JobResult(
            request_sha256=request_sha256(request),
            operation=request.operation,
            status="succeeded",
            engine_source_sha256=engine,
            input_sha256=observed,
            destination=request.destination,
            result=value,
            result_sha256=digest(canonical(value)),
        )
    except (RenderCancelled, KeyboardInterrupt):
        return _failure(engine, "cancelled", request, observed)
    except _Rejected as error:
        return _failure(engine, error.code, request, observed)
    except FileExistsError:
        return _failure(engine, "destination-exists", request, observed)
    except MediaError:
        code: FailureCode = (
            "verification-failed" if request.operation.startswith("verify-") else "media-failure"
        )
        return _failure(engine, code, request, observed)
    except (CompositionError, ValidationError):
        code = "verification-failed" if request.operation.startswith("verify-") else "input-invalid"
        return _failure(engine, code, request, observed)
    except (NotADirectoryError, IsADirectoryError):
        return _failure(
            engine, "destination-invalid" if publishing else "input-invalid", request, observed
        )
    except OSError:
        return _failure(engine, "io-failure", request, observed)
    except Exception:
        return _failure(engine, "internal-failure", request, observed)


def run_job_file(path: Path) -> JobResult:
    try:
        engine = engine_identity()["source_sha256"]
    except KeyboardInterrupt:
        return _failure(None, "cancelled")
    except Exception:
        return _failure(None, "internal-failure")
    try:
        _absolute_local(str(path))
        _ancestry(path, "invalid-request")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REQUEST_BYTES:
            raise _Rejected("invalid-request")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise _Rejected("invalid-request")
            request = parse_job_request(stream.read(MAX_REQUEST_BYTES + 1))
    except KeyboardInterrupt:
        return _failure(engine, "cancelled")
    except (CompositionError, ValidationError, OSError, ValueError):
        return _failure(engine, "invalid-request")
    except Exception:
        return _failure(engine, "internal-failure")
    return execute_job(request)


def job_exit_code(result: JobResult) -> int:
    return {"succeeded": 0, "failed": 1, "cancelled": 130}[result.status]
