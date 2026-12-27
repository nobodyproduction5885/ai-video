"""Raw RGB transport preserves engine semantics and bounds its owned process lifetime."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from app import media_runtime
from app.composition import render as renderer
from app.composition.authoring import new_production
from app.composition.delivery import create_delivery, verify_delivery
from app.composition.demo import create_demo
from app.composition.packages import CompositionError, canonical, digest
from app.composition.render import Compositor, render_project, verify_output
from app.media_runtime import MediaError, RenderCancelled, runtime_status
from app.workbench.server import WorkbenchState


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def media_tools():
    status = runtime_status()
    if not status["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail(str(status))
        pytest.skip("FFmpeg/FFprobe required for real-media acceptance")
    return status


@pytest.fixture
def project(tmp_path):
    source = tmp_path / "source"
    create_demo(source, seconds_per_scene=1)
    return source


def inventory(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def cli(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "app.composition", *map(str, arguments)],
        cwd=ROOT,
        capture_output=True,
        timeout=45,
    )


@pytest.fixture
def owned_processes(monkeypatch):
    """Observe only this test's Python fake encoder; never target unrelated processes."""
    original = media_runtime.subprocess.Popen
    processes = []

    def start(arguments, *args, **kwargs):
        process = original(arguments, *args, **kwargs)
        if arguments[:2] == [sys.executable, "-c"]:
            assert kwargs.get("shell") is False
            processes.append(process)
        return process

    monkeypatch.setattr(media_runtime.subprocess, "Popen", start)
    yield processes
    assert all(process.poll() is not None for process in processes)
    assert not any(
        thread.name == "ai-video-frame-writer" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_transports_preserve_semantics_decode_and_source(project, tmp_path, media_tools):
    before = inventory(project)
    receipts = {}
    for transport in ("png", "pipe"):
        output = tmp_path / transport
        receipts[transport] = render_project(project, output, frame_transport=transport)
        receipt = receipts[transport]
        assert receipt["recipe"]["frame_transport"] == transport
        assert receipt["validation"]["full_decode"] == "passed"
        assert receipt["validation"]["video_frames"] == 36
        assert receipt["validation"]["audio"] is True
        assert receipt["validation"]["captions"] is True
        assert verify_output(output, decode=True) == receipt
        assert not (output / ".working").exists()
    for key in ("plan_sha256", "composited_rgb_sha256", "audio_hash", "validation"):
        assert receipts["pipe"][key] == receipts["png"][key]
    for filename in ("plan.json", "captions.srt"):
        assert receipts["pipe"]["files"][filename] == receipts["png"]["files"][filename]
    # Encoded MP4 equality is measured separately, not promised across toolchains.
    assert inventory(project) == before


@pytest.mark.parametrize("transport,expected_frames", [("pipe", 0), ("png", 36)])
def test_only_png_mode_creates_intermediate_pngs(
    project, tmp_path, media_tools, monkeypatch, transport, expected_frames
):
    saves = []
    frame_directories = []
    original_save, original_mkdir = Image.Image.save, Path.mkdir

    def save(image, target, *args, **kwargs):
        if isinstance(target, Path) and target.parent.name == "frames":
            saves.append(target.name)
        return original_save(image, target, *args, **kwargs)

    def mkdir(path, *args, **kwargs):
        if path.name == "frames":
            frame_directories.append(path)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    render_project(project, tmp_path / "render", frame_transport=transport)
    assert len(saves) == expected_frames
    assert len(frame_directories) == int(transport == "png")


def test_png_disk_budget_is_retained_without_limiting_pipe(
    project, tmp_path, media_tools, monkeypatch
):
    monkeypatch.setattr(renderer, "MAX_FRAME_BYTES", 1)
    with pytest.raises(MediaError, match="storage budget"):
        render_project(project, tmp_path / "png", frame_transport="png")
    assert not (tmp_path / "png/result").exists()
    assert not (tmp_path / "png/.working").exists()
    assert (
        render_project(project, tmp_path / "pipe", frame_transport="pipe")["validation"][
            "full_decode"
        ]
        == "passed"
    )


@pytest.mark.parametrize("transport", ["pipe", "png"])
def test_transport_never_clobbers_existing_destination(project, tmp_path, media_tools, transport):
    output = tmp_path / "existing"
    output.mkdir()
    (output / "sentinel").write_bytes(b"preserved")
    before = inventory(output)
    with pytest.raises(FileExistsError):
        render_project(project, output, frame_transport=transport)
    assert inventory(output) == before


@pytest.mark.parametrize("transport", ["pipe", "png"])
def test_transport_precancel_never_creates_destination(project, tmp_path, transport):
    stop = tmp_path / "STOP"
    stop.touch()
    output = tmp_path / "cancelled"
    with pytest.raises(RenderCancelled):
        render_project(project, output, frame_transport=transport, cancel_file=stop)
    assert not output.exists()


@pytest.mark.parametrize("transport", ["pipe", "png"])
def test_transport_cancel_during_composition_never_publishes(
    project, tmp_path, media_tools, monkeypatch, transport
):
    before = inventory(project)
    stop = tmp_path / "STOP"
    original = Compositor.frame

    def cancel(self, *args):
        image = original(self, *args)
        stop.touch()
        return image

    monkeypatch.setattr(Compositor, "frame", cancel)
    output = tmp_path / "cancelled"
    with pytest.raises(RenderCancelled):
        render_project(project, output, frame_transport=transport, cancel_file=stop)
    assert json.loads((output / "job.json").read_bytes())["state"] == "cancelled"
    assert not (output / "result").exists()
    assert not (output / ".working").exists()
    assert inventory(project) == before
    assert not any(thread.name == "ai-video-frame-writer" for thread in threading.enumerate())


def test_compositor_failure_reaps_live_encoder_without_publication(
    project, tmp_path, media_tools, monkeypatch
):
    before = inventory(project)
    original_start = media_runtime.subprocess.Popen
    original_frame, original_close = Compositor.frame, Compositor.close
    encoders = []
    closed = []
    frame_count = 0

    def start(arguments, *args, **kwargs):
        process = original_start(arguments, *args, **kwargs)
        if "rawvideo" in arguments:
            encoders.append(process)
        return process

    def frame(self, *args):
        nonlocal frame_count
        frame_count += 1
        if frame_count == 2:
            assert len(encoders) == 1 and encoders[0].poll() is None
            raise CompositionError("Synthetic compositor failure while encoder is alive")
        return original_frame(self, *args)

    def close(self):
        closed.append(self)
        return original_close(self)

    monkeypatch.setattr(media_runtime.subprocess, "Popen", start)
    monkeypatch.setattr(Compositor, "frame", frame)
    monkeypatch.setattr(Compositor, "close", close)
    output = tmp_path / "failed"
    with pytest.raises(CompositionError, match="compositor failure"):
        render_project(project, output, frame_transport="pipe")
    assert len(closed) == 1
    assert json.loads((output / "job.json").read_bytes())["state"] == "failed"
    assert not (output / "result").exists()
    assert not (output / ".working").exists()
    assert encoders[0].poll() is not None
    assert not any(thread.name == "ai-video-frame-writer" for thread in threading.enumerate())
    assert inventory(project) == before


@pytest.mark.parametrize("transport", ["invalid", "PIPE", "", None, True])
def test_invalid_transport_rejected_before_output(project, tmp_path, transport):
    output = tmp_path / "invalid"
    with pytest.raises(CompositionError, match="transport"):
        render_project(project, output, frame_transport=transport)
    assert not output.exists()


def test_frame_writer_preserves_bytes_and_producer_context(tmp_path, owned_processes):
    output = tmp_path / "stdin.bin"
    caller = threading.get_ident()
    frames = [b"\x00\x01\x02" * 64, b"\xff\x80\x40" * 64]

    def produce():
        for frame in frames:
            assert threading.get_ident() == caller
            yield frame

    script = "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
    media_runtime.run_frame_tool(
        [sys.executable, "-c", script, str(output)], produce(), frame_bytes=192, timeout=5
    )
    assert output.read_bytes() == b"".join(frames)
    assert len(owned_processes) == 1


def test_encoder_may_exit_after_final_frame_before_producer_exhaustion(tmp_path, owned_processes):
    output = tmp_path / "stdin.bin"
    script = "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read(3))"

    def produce():
        yield b"rgb"
        # A bounded encoder can finish after the exact final frame, before the
        # caller advances its producer to StopIteration and signals pipe EOF.
        assert owned_processes[0].wait(timeout=5) == 0

    media_runtime.run_frame_tool(
        [sys.executable, "-c", script, str(output)], produce(), frame_bytes=3, timeout=10
    )
    assert output.read_bytes() == b"rgb"


def test_frame_writer_precancel_starts_no_child(tmp_path, owned_processes):
    stop = tmp_path / "STOP"
    stop.touch()
    with pytest.raises(RenderCancelled):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", "raise SystemExit(0)"],
            [b"rgb"],
            frame_bytes=3,
            cancel_file=stop,
        )
    assert not owned_processes


@pytest.mark.parametrize("cancel", [False, True])
def test_stalled_frame_feed_is_bounded_and_stoppable(tmp_path, owned_processes, cancel):
    stop = tmp_path / "STOP"
    generated = 0

    def produce():
        nonlocal generated
        for _ in range(1000):
            generated += 1
            yield bytes([generated % 256]) * (1024 * 1024)

    timer = threading.Timer(0.3, stop.touch) if cancel else None
    if timer is not None:
        timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(RenderCancelled if cancel else MediaError, match="cancelled|budget"):
            media_runtime.run_frame_tool(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                produce(),
                frame_bytes=1024 * 1024,
                timeout=5 if cancel else 0.3,
                cancel_file=stop if cancel else None,
            )
    finally:
        if timer is not None:
            timer.join()
    assert time.monotonic() - started < 5
    assert 1 <= generated <= 3  # writer + one queued frame + caller's pending frame
    assert media_runtime.PIPE_QUEUE_FRAMES == 1
    assert media_runtime.MAX_PIPE_FRAME_BYTES == 6_220_800
    assert len(owned_processes) == 1


def test_frame_writer_timeout_after_feed_reaps_encoder(owned_processes):
    script = "import sys,time; sys.stdin.buffer.read(); time.sleep(30)"
    with pytest.raises(MediaError, match="budget"):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", script], [b"rgb"], frame_bytes=3, timeout=0.3
        )
    assert len(owned_processes) == 1


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_frame_writer_retains_log_budget(owned_processes, stream):
    script = (
        f"import sys; sys.{stream}.write('x' * 2000010); sys.{stream}.flush(); "
        "sys.stdin.buffer.read()"
    )
    with pytest.raises(MediaError, match="output budget"):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", script],
            (b"x" * (1024 * 1024) for _ in range(100)),
            frame_bytes=1024 * 1024,
            timeout=5,
        )


@pytest.mark.parametrize("exit_code", [0, 7])
def test_encoder_early_exit_during_feed_is_failure(owned_processes, exit_code):
    with pytest.raises(MediaError):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", f"raise SystemExit({exit_code})"],
            (b"x" * (1024 * 1024) for _ in range(100)),
            frame_bytes=1024 * 1024,
            timeout=5,
        )
    assert len(owned_processes) == 1


def test_producer_error_reaps_live_encoder_and_writer(owned_processes):
    class ProducerError(Exception):
        pass

    def produce():
        yield b"x" * (1024 * 1024)
        assert owned_processes[0].poll() is None
        raise ProducerError("synthetic compositor failure")

    with pytest.raises(ProducerError, match="compositor"):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            produce(),
            frame_bytes=1024 * 1024,
            timeout=5,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owned Job Object descendants")
@pytest.mark.parametrize("parent_exits", [False, True])
def test_windows_encoder_tree_reaped_with_inherited_stdin(tmp_path, owned_processes, parent_exits):
    import ctypes
    from ctypes import wintypes

    child_pid = tmp_path / "child.pid"
    script = (
        "import pathlib,subprocess,sys,time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        + ("raise SystemExit(7)\n" if parent_exits else "time.sleep(30)\n")
    )
    with pytest.raises(MediaError):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", script, str(child_pid)],
            (b"x" * (1024 * 1024) for _ in range(100)),
            frame_bytes=1024 * 1024,
            timeout=1,
        )
    assert child_pid.is_file(), "Fake encoder must create its inherited-pipe descendant."
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100001, False, int(child_pid.read_text()))
    if handle:
        try:
            status = kernel.WaitForSingleObject(handle, 1000)
            if status != 0:
                # Test cleanup can target only this owned, recorded descendant.
                kernel.TerminateProcess(handle, 1)
                kernel.WaitForSingleObject(handle, 5000)
            assert status == 0, "Owned descendant survived encoder cleanup."
        finally:
            kernel.CloseHandle(handle)


@pytest.mark.parametrize("frame_bytes", [0, -1, True, 6_220_801])
def test_invalid_frame_budget_fails_before_start(frame_bytes, owned_processes):
    with pytest.raises(MediaError):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", "raise SystemExit(0)"], [], frame_bytes=frame_bytes
        )
    assert not owned_processes


@pytest.mark.parametrize("frame", [b"", b"too large", bytearray(b"rgb")])
def test_invalid_frame_payload_reaps_child(frame, owned_processes):
    with pytest.raises(MediaError):
        media_runtime.run_frame_tool(
            [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
            [frame],
            frame_bytes=3,
            timeout=5,
        )


@pytest.mark.parametrize("transport", ["pipe", "png"])
def test_direct_cli_transport_and_progress(project, tmp_path, media_tools, transport):
    output = tmp_path / "cli"
    process = cli("render", project, output, "--frame-transport", transport, "--progress")
    assert process.returncode == 0, process.stderr
    receipt = json.loads(process.stdout)
    assert receipt["recipe"]["frame_transport"] == transport
    assert receipt["validation"]["full_decode"] == "passed"
    text = process.stdout.decode("utf-8")
    decoded, end = json.JSONDecoder().raw_decode(text)
    assert decoded == receipt and not text[end:].strip()
    events = [json.loads(line) for line in process.stderr.splitlines()]
    stages = [event["stage"] for event in events]
    assert stages[0] == "validating" and stages[-1] == "complete"
    assert stages.index("compositing") < stages.index("encoding") < stages.index("verifying")
    frames = [event["completed_frames"] for event in events if event["stage"] == "compositing"]
    assert frames == sorted(frames) and frames[0] == 0 and frames[-1] == 36


def test_job_envelope_uses_default_transport_without_new_option(project, tmp_path, media_tools):
    output = tmp_path / "job-render"
    path = tmp_path / "request.json"
    request = {
        "schema": "ai-video-job-request/v1",
        "operation": "render",
        "source": str(project),
        "destination": str(output),
        "options": {},
    }
    path.write_bytes(canonical(request))
    process = cli("job", path)
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["status"] == "succeeded"
    assert result["result_sha256"] == digest(canonical(result["result"]))
    assert result["result"]["recipe"]["frame_transport"] == renderer.DEFAULT_FRAME_TRANSPORT
    assert verify_output(output, decode=True)["validation"]["full_decode"] == "passed"
    request["options"] = {"frame_transport": "pipe"}
    path.write_bytes(canonical(request))
    rejected = cli("job", path)
    assert rejected.returncode == 1
    assert json.loads(rejected.stdout)["failure"]["code"] == "invalid-request"


def test_delivery_uses_default_transport(tmp_path, media_tools):
    source = tmp_path / "production"
    new_production(source, frames=12, fps=12, width=160, height=90)
    before = inventory(source)
    output = tmp_path / "delivery"
    create_delivery(source, output)
    assert verify_delivery(output, decode=True)["state"] == "complete"
    receipt = json.loads((output / "render/result/receipt.json").read_bytes())
    assert receipt["recipe"]["frame_transport"] == renderer.DEFAULT_FRAME_TRANSPORT
    assert receipt["validation"]["full_decode"] == "passed"
    assert inventory(source) == before


def test_workbench_render_uses_default_transport_and_playback(tmp_path, media_tools):
    source = tmp_path / "production"
    new_production(source, frames=12, fps=12, width=160, height=90)
    before = inventory(source)
    state = WorkbenchState(source)
    try:
        job_id = state.start_render(json.loads((source / "project.json").read_bytes()))
        state.jobs[job_id]["_thread"].join(timeout=30)
        job = state.job(job_id)
        assert job["state"] == "completed", job
        output = source.parent / job["output_name"]
        receipt = verify_output(output, decode=True)
        assert receipt["recipe"]["frame_transport"] == renderer.DEFAULT_FRAME_TRANSPORT
        assert state.video_bytes(job_id) == (output / "result/video.mp4").read_bytes()
        assert any(event["stage"] == "compositing" for event in job["events"])
    finally:
        state.close()
    assert inventory(source) == before
