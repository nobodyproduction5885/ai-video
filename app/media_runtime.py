"""Bounded, shell-free FFmpeg/FFprobe execution and honest tool readiness."""

from __future__ import annotations

import json
import math
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from fractions import Fraction
from pathlib import Path

from app.media_process import PROCESS_CREATION_FLAGS, OwnedProcessTree
from app.media_selection import MediaSelectionError, configured_media, media_command


PIPE_QUEUE_FRAMES = 1
MAX_PIPE_FRAME_BYTES = 2_073_600 * 3


class MediaError(RuntimeError):
    """Media operation failed without an accepted output."""


class RenderCancelled(MediaError):
    """An explicit stop request interrupted the job."""


def parse_frame_rate(value: object) -> float:
    """Parse a bounded numeric rate, never an expression."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,9}(?:/\d{1,9}|\.\d{1,9})?", value):
        return 0.0
    try:
        rate = float(Fraction(value))
        return rate if math.isfinite(rate) and 0 < rate <= 1000 else 0.0
    except (ValueError, ZeroDivisionError, OverflowError):
        return 0.0


def check_stop(deadline: float, cancel_file: Path | None = None) -> None:
    if cancel_file is not None and cancel_file.exists():
        raise RenderCancelled("Render cancelled by stop file.")
    if time.monotonic() >= deadline:
        raise MediaError("Media operation exceeded its time budget.")


def _selected_command(arguments: list[str], deadline: float, cancel_file: Path | None) -> list[str]:
    try:
        return media_command(arguments, check=lambda: check_stop(deadline, cancel_file))
    except MediaSelectionError as error:
        raise MediaError(str(error)) from error


def run_tool(arguments: list[str], timeout: float = 60, cancel_file: Path | None = None) -> str:
    """Poll cancellation and bound logs; kill and reap the owned process on every exit."""
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 3600:
        raise MediaError("Invalid media time budget.")
    deadline = time.monotonic() + timeout
    check_stop(deadline, cancel_file)
    arguments = _selected_command(arguments, deadline, cancel_file)
    check_stop(deadline, cancel_file)
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            process = subprocess.Popen(
                arguments, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, shell=False
            )
        except OSError as error:
            raise MediaError(f"Could not start {Path(arguments[0]).name}.") from error
        try:
            while process.poll() is None:
                check_stop(deadline, cancel_file)
                if stdout.tell() + stderr.tell() > 2_000_000:
                    raise MediaError("Media tool exceeded its output budget.")
                time.sleep(0.05)
            if stdout.tell() + stderr.tell() > 2_000_000:
                raise MediaError("Media tool exceeded its output budget.")
            check_stop(deadline, cancel_file)
            stdout.seek(0)
            stderr.seek(0)
            if process.returncode:
                detail = stderr.read(2000).decode("utf-8", errors="replace")
                raise MediaError(f"{Path(arguments[0]).name} failed: {detail}")
            return stdout.read(2_000_000).decode("utf-8", errors="replace")
        finally:
            if sys.platform == "win32" and process.poll() is None:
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
                    pass  # Still reap the owned parent if the Windows utility is unavailable.
            if process.poll() is None:
                process.kill()
            process.wait()


def run_frame_tool(
    arguments: list[str],
    frames: Iterable[bytes],
    *,
    frame_bytes: int,
    timeout: float = 60,
    cancel_file: Path | None = None,
    input_complete: Callable[[], None] | None = None,
) -> None:
    """Feed caller-produced RGB through one queued frame; always join the owned writer.

    At most three RGB payloads are live: producer, queue and writer. Compositor image
    storage, the fixed OS pipe buffer and the encoder's own memory are separate.
    """
    if type(frame_bytes) is not int or not 0 < frame_bytes <= MAX_PIPE_FRAME_BYTES:
        raise MediaError("Invalid raw frame byte budget.")
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise MediaError("Invalid media time budget.")
    deadline = time.monotonic() + timeout
    check_stop(deadline, cancel_file)
    arguments = _selected_command(arguments, deadline, cancel_file)
    check_stop(deadline, cancel_file)
    pending: queue.Queue[bytes | None] = queue.Queue(maxsize=PIPE_QUEUE_FRAMES)
    errors: queue.SimpleQueue[BaseException] = queue.SimpleQueue()
    abort = threading.Event()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=stderr,
                bufsize=0,
                shell=False,
                start_new_session=sys.platform != "win32",
                creationflags=PROCESS_CREATION_FLAGS,
            )
        except OSError as error:
            raise MediaError(f"Could not start {Path(arguments[0]).name}.") from error
        tree = None
        writer = None
        stdin = process.stdin
        assert stdin is not None

        def write_frames() -> None:
            try:
                while not abort.is_set():
                    try:
                        frame = pending.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if frame is None:
                        break
                    view = memoryview(frame)
                    while view and not abort.is_set():
                        written = stdin.write(view)
                        if written is None or written <= 0:
                            raise MediaError("Media tool stopped accepting RGB frames.")
                        view = view[written:]
                    del view, frame
            except BaseException as error:
                errors.put(error)
            finally:
                try:
                    stdin.close()
                except OSError as error:
                    errors.put(error)

        def check_running(*, allow_exit: bool = False) -> None:
            check_stop(deadline, cancel_file)
            if stdout.tell() + stderr.tell() > 2_000_000:
                raise MediaError("Media tool exceeded its output budget.")
            if not errors.empty():
                raise MediaError("Media tool RGB pipe failed.") from errors.get_nowait()
            code = process.poll()
            if code is not None and (code != 0 or not allow_exit):
                raise MediaError("Media tool exited before RGB encoding completed.")

        def enqueue(frame: bytes | None) -> None:
            while True:
                check_running(allow_exit=frame is None)
                try:
                    pending.put(frame, timeout=0.05)
                    return
                except queue.Full:
                    continue

        try:
            tree = OwnedProcessTree(process)
            writer = threading.Thread(target=write_frames, name="ai-video-frame-writer")
            writer.start()
            iterator = iter(frames)
            while True:
                # The encoder may finish from its duration limit after consuming
                # the final frame, before the producer reports StopIteration.
                check_running(allow_exit=True)
                try:
                    frame = next(iterator)
                except StopIteration:
                    break
                if type(frame) is not bytes or len(frame) != frame_bytes:
                    raise MediaError("RGB frame does not match its declared byte size.")
                enqueue(frame)
                del frame
            enqueue(None)
            while writer.is_alive():
                check_running(allow_exit=True)
                writer.join(timeout=0.05)
            check_running(allow_exit=True)
            if input_complete is not None:
                input_complete()
            while process.poll() is None:
                check_running(allow_exit=True)
                time.sleep(0.05)
            check_running(allow_exit=True)
        finally:
            abort.set()
            try:
                if tree is not None:
                    tree.close()
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if writer is not None and writer.ident is not None:
                    writer.join()
                stdin.close()


def probe_media(
    path: Path, *, count_frames: bool = False, timeout: float = 30, cancel_file: Path | None = None
) -> dict:
    arguments = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
    ]
    if count_frames:
        arguments.append("-count_frames")
    arguments.append(str(path.resolve()))
    try:
        value = json.loads(run_tool(arguments, timeout, cancel_file))
        if not isinstance(value, dict) or not isinstance(value.get("streams"), list):
            raise MediaError("FFprobe returned invalid metadata.")
        return value
    except ValueError as error:
        raise MediaError("FFprobe returned invalid JSON.") from error


def runtime_status(*, deadline: float | None = None, cancel_file: Path | None = None) -> dict:
    """Check configured tool provenance and actual executable/codec readiness.

    Explicit selection never falls back to PATH. Returned metadata excludes local
    configuration and executable locations; a SHA pin is not a signing assertion.
    """
    versions: dict[str, str] = {}
    errors: list[str] = []
    encoders: dict[str, bool] = {}
    media_selection = None

    def check() -> None:
        check_stop(deadline if deadline is not None else float("inf"), cancel_file)

    def probe_timeout() -> float:
        check()
        return 5 if deadline is None else min(5, deadline - time.monotonic())

    try:
        selected = configured_media(check=check)
    except MediaSelectionError as error:
        return {
            "tools_ready": False,
            "versions": versions,
            "encoders": encoders,
            "render_verified": False,
            "errors": [str(error)],
            "media_selection": {"mode": "invalid"},
        }
    if selected is not None:
        media_selection = {
            "mode": "pinned-local",
            "sha256": {name: selected[name][1] for name in ("ffmpeg", "ffprobe")},
        }
    for name in ("ffmpeg", "ffprobe"):
        try:
            versions[name] = run_tool(
                [name, "-version"], probe_timeout(), cancel_file
            ).splitlines()[0]
        except RenderCancelled:
            raise
        except (MediaError, IndexError):
            errors.append(f"{name} unavailable")
        check()
    if selected is not None and len(versions) == 2:
        tokens = []
        for name in ("ffmpeg", "ffprobe"):
            match = re.match(rf"^{name} version (\S+)", versions[name])
            if match is None:
                errors.append(f"{name} version line is incompatible")
            else:
                tokens.append(match.group(1))
        if len(tokens) == 2 and tokens[0] != tokens[1]:
            errors.append("FFmpeg and FFprobe version identifiers do not match")
    if "ffmpeg" in versions:
        try:
            listing = run_tool(
                ["ffmpeg", "-hide_banner", "-encoders"], probe_timeout(), cancel_file
            )
            encoders = {
                name: bool(re.search(r"^\s*\S+\s+" + name + r"\s", listing, re.M))
                for name in ("libx264", "aac", "mov_text")
            }
            errors.extend(
                f"{name} encoder unavailable" for name, ready in encoders.items() if not ready
            )
        except RenderCancelled:
            raise
        except MediaError:
            errors.append("encoder discovery failed")
        check()
    result = {
        "tools_ready": not errors,
        "versions": versions,
        "encoders": encoders,
        "render_verified": False,
        "errors": errors,
    }
    if media_selection is not None:
        result["media_selection"] = media_selection
    return result
