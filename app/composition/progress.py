"""Opt-in, context-local progress. Receipts and exit codes remain authoritative."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TextIO


ProgressSink = Callable[[dict], None]


@dataclass
class _Reporter:
    sink: ProgressSink
    sequence: int = 0


_REPORTER: ContextVar[_Reporter | None] = ContextVar("ai_video_progress", default=None)


def set_progress_sink(sink: ProgressSink | None) -> Token:
    """Register only for this context; callers must reset the returned token."""
    return _REPORTER.set(_Reporter(sink) if sink is not None else None)


def reset_progress_sink(token: Token) -> None:
    _REPORTER.reset(token)


@contextmanager
def progress_to(sink: ProgressSink):
    token = set_progress_sink(sink)
    try:
        yield
    finally:
        reset_progress_sink(token)


def jsonl_sink(stream: TextIO) -> ProgressSink:
    def write(event: dict) -> None:
        stream.write(json.dumps(event, sort_keys=True, allow_nan=False) + "\n")
        stream.flush()

    return write


def emit_progress(
    operation: str,
    stage: str,
    *,
    completed_frames: int | None = None,
    total_frames: int | None = None,
    error_type: str | None = None,
) -> None:
    """Notify without letting a broken observer invalidate already accepted output.

    Events intentionally omit paths, source text and artificial whole-job percentages.
    Delivery and its nested render have distinct operation names. Cancellation and
    unexpected process death still require inspecting persistent completion markers.
    """
    reporter = _REPORTER.get()
    if reporter is None:
        return
    reporter.sequence += 1
    event = {
        "schema": "ai-video-progress/v1",
        "sequence": reporter.sequence,
        "operation": operation,
        "stage": stage,
    }
    if completed_frames is not None:
        event["completed_frames"] = completed_frames
    if total_frames is not None:
        event["total_frames"] = total_frames
    if error_type is not None:
        event["error_type"] = error_type
    try:
        reporter.sink(event)
    except Exception:
        # Observability is best effort. A callback or closed pipe is not a video defect.
        _REPORTER.set(None)
