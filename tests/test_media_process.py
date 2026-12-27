"""Windows ownership starts only after attachment and fails closed before execution."""

from __future__ import annotations

import subprocess
import sys

import pytest

import app.media_process as ownership


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows job ownership APIs")


def test_windows_suspended_process_resumes_only_after_job_assignment():
    process = subprocess.Popen(
        [sys.executable, "-c", "print('owned', flush=True)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=ownership.PROCESS_CREATION_FLAGS,
    )
    tree = None
    try:
        assert process.poll() is None
        tree = ownership.OwnedProcessTree(process)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 0
        assert stdout.strip() == b"owned" and stderr == b""
        tree.close()
        tree.close()
    finally:
        if tree is not None:
            tree.close()
        if process.poll() is None:
            process.kill()
        process.wait()


@pytest.mark.parametrize("failure", ["attach", "resume"])
def test_windows_ownership_failure_reaps_suspended_process_without_running_it(
    tmp_path, monkeypatch, failure
):
    marker = tmp_path / "must-not-run"
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)",
            str(marker),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=ownership.PROCESS_CREATION_FLAGS,
    )

    def rejected(*args):
        raise OSError("Synthetic ownership failure")

    if failure == "attach":
        monkeypatch.setattr(ownership, "_WindowsJob", rejected)
    else:
        monkeypatch.setattr(ownership._WindowsJob, "_resume", rejected)
    try:
        with pytest.raises(OSError, match="Synthetic ownership failure"):
            ownership.OwnedProcessTree(process)
        assert process.returncode is not None
        assert not marker.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


@pytest.mark.parametrize("terminate_ok,close_ok", [(True, False), (False, True), (False, False)])
def test_windows_job_cleanup_attempts_termination_and_close_and_reports_errors(
    monkeypatch, terminate_ok, close_ok
):
    import ctypes

    calls = []

    class Kernel:
        def TerminateJobObject(self, handle, code):
            calls.append(("terminate", handle, code))
            return terminate_ok

        def CloseHandle(self, handle):
            calls.append(("close", handle))
            return close_ok

    job = ownership._WindowsJob.__new__(ownership._WindowsJob)
    monkeypatch.setattr(job, "kernel", Kernel(), raising=False)
    job.handle = 42
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)
    with pytest.raises(OSError):
        job.close()
    assert calls == [("terminate", 42, 1), ("close", 42)]
    # A failed close retains ownership so it can be retried. A successful close
    # releases its handle even if the explicit termination attempt failed.
    assert job.handle == (None if close_ok else 42)
