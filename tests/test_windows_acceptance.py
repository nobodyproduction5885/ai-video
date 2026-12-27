"""Real Windows process and reparse-point checks; no elevation or symlink privilege."""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.media_runtime import MediaError, RenderCancelled, run_tool


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows process/reparse APIs")

TREE_SCRIPT = """import json, os, subprocess, sys, time
from pathlib import Path
role = sys.argv[1]
if role == 'root':
    subprocess.Popen(
        [sys.executable, __file__, 'branch', sys.argv[2], str(os.getpid())],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
elif role == 'branch':
    leaf = subprocess.Popen(
        [sys.executable, __file__, 'leaf'],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    ready = Path(sys.argv[2])
    pending = ready.with_suffix('.tmp')
    pending.write_text(json.dumps([int(sys.argv[3]), os.getpid(), leaf.pid]))
    pending.replace(ready)
time.sleep(30)
"""


@pytest.fixture
def process_api():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


@pytest.mark.parametrize("operation", ["validator-timeout", "media-timeout", "media-cancel"])
def test_owned_windows_task_tree_stops(tmp_path, process_api, operation):
    from scripts.validate_local import run_check

    folder = tmp_path / "owned processes with spaces"
    folder.mkdir()
    script = folder / "spawn owned tree.py"
    script.write_text(TREE_SCRIPT, encoding="utf-8")
    ready = folder / "tree ready.json"
    stop = folder / "stop request"
    command = [sys.executable, str(script), "root", str(ready)]
    handles = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        if operation == "validator-timeout":
            task = pool.submit(run_check, "tree-timeout", command, folder, timeout=5)
        else:
            task = pool.submit(run_tool, command, 10 if operation == "media-cancel" else 5, stop)
        try:
            deadline = time.monotonic() + 4
            while not ready.is_file() and not task.done() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.is_file(), "Owned parent, child and grandchild must start before stopping"
            for pid in json.loads(ready.read_text()):
                # Keep handles open before cancellation: PID reuse cannot target another process.
                handle = process_api.OpenProcess(0x100000 | 0x0001, False, pid)
                assert handle, "Cannot observe the owned test process"
                handles.append(handle)
                assert process_api.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT: alive
            assert len(handles) == 3
            if operation == "media-cancel":
                stop.touch()
                with pytest.raises(RenderCancelled):
                    task.result(timeout=15)
            elif operation == "media-timeout":
                with pytest.raises(MediaError, match="time budget"):
                    task.result(timeout=15)
            else:
                result = task.result(timeout=15)
                assert result["status"] == "FAIL" and "time budget" in result["reason"]
            for handle in handles:
                assert process_api.WaitForSingleObject(handle, 1000) == 0, "Owned process survived"
        finally:
            stop.touch()
            # Even a failing regression must clean only the handles captured for its own tree.
            for handle in reversed(handles):
                if process_api.WaitForSingleObject(handle, 0) == 258:
                    process_api.TerminateProcess(handle, 1)
                    process_api.WaitForSingleObject(handle, 5000)
                process_api.CloseHandle(handle)


@pytest.mark.parametrize("consumer", ["fingerprint", "packaging", "production"])
def test_windows_junction_is_rejected_without_following(tmp_path, consumer):
    import _winapi

    from PIL import Image
    from scripts.accept_installed import packaging_files
    from scripts.validate_local import source_state

    from app.composition.authoring import new_production
    from app.composition.bundles import load_production

    root = tmp_path / "source with spaces"
    new_production(root)
    parent = root
    if consumer == "packaging":
        parent = root / "app"
        parent.mkdir()
        (root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="0.0.0"\n')
        (root / "README.md").write_text("sample")
    target = tmp_path / "outside target"
    target.mkdir()
    sentinel = target / "untouched.txt"
    sentinel.write_bytes(b"preserved")
    if consumer == "production":
        Image.new("RGB", (1, 1)).save(target / "frame.png")
        path = root / "project.json"
        plan = json.loads(path.read_bytes())
        plan["assets"]["external"] = {"type": "image", "path": "linked directory/frame.png"}
        path.write_text(json.dumps(plan), encoding="utf-8")
    junction = parent / "linked directory"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        readers = {
            "fingerprint": source_state,
            "packaging": packaging_files,
            "production": load_production,
        }
        with pytest.raises(ValueError, match="links|reparse|junction"):
            readers[consumer](root)
        assert sentinel.read_bytes() == b"preserved"
    finally:
        junction.rmdir()  # Remove only the junction entry; never recurse into its target.
    assert sentinel.read_bytes() == b"preserved"


@pytest.mark.parametrize("location", ["root", "font-directory"])
def test_windows_font_junction_is_rejected_before_publication(tmp_path, location):
    import _winapi

    from scripts.prepare_styling_example import prepare_example
    from scripts.style_fixture import synthetic_font

    from app.composition.compiler import compile_authoring
    from app.composition.packages import CompositionError
    from app.composition.style_compile import read_local_font

    root = tmp_path / "styled source with spaces"
    data = synthetic_font()
    prepare_example("lower-third", root, data, ".ttf", acknowledge_rights=True)
    original = (root / "authoring.json").read_bytes()
    if location == "root":
        target = root
        junction = tmp_path / "linked source root"
        compile_root = junction
        font_path = target / "fonts/supplied.ttf"
    else:
        target = tmp_path / "outside fonts"
        (root / "fonts").rename(target)
        junction = root / "fonts"
        compile_root = root
        font_path = target / "supplied.ttf"
    sentinel = target / "untouched.txt"
    sentinel.write_bytes(b"preserved")
    output = tmp_path / "must not publish"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        with pytest.raises(CompositionError, match="symlinks|reparse"):
            read_local_font(compile_root, "fonts/supplied.ttf")
        with pytest.raises(CompositionError):
            compile_authoring(compile_root, output)
        assert not output.exists()
        assert font_path.read_bytes() == data
        assert (root / "authoring.json").read_bytes() == original
        assert sentinel.read_bytes() == b"preserved"
    finally:
        junction.rmdir()  # Remove only the owned junction, never its font target.
    assert font_path.read_bytes() == data
    assert sentinel.read_bytes() == b"preserved"


@pytest.mark.parametrize("location", ["root", "footage-directory"])
def test_windows_footage_junction_is_rejected_before_publication(tmp_path, location, monkeypatch):
    import _winapi

    from scripts.prepare_footage_example import _authoring

    import app.composition.footage_compile as footage
    from app.composition.compiler import compile_authoring
    from app.composition.packages import CompositionError, canonical, digest

    root = tmp_path / "footage source with spaces"
    (root / "footage").mkdir(parents=True)
    data = b"untouched supplied footage"
    (root / "footage/source.mp4").write_bytes(data)
    authoring = canonical(_authoring(digest(data), "0" * 64))
    (root / "authoring.json").write_bytes(authoring)
    if location == "root":
        target = root
        junction = tmp_path / "linked footage root"
        compile_root = junction
        media_path = target / "footage/source.mp4"
    else:
        target = tmp_path / "outside footage"
        (root / "footage").rename(target)
        junction = root / "footage"
        compile_root = root
        media_path = target / "source.mp4"
    sentinel = target / "untouched.txt"
    sentinel.write_bytes(b"preserved")
    output = tmp_path / "must not publish"

    def unexpected_probe(*args):
        pytest.fail("Footage probe ran before rejecting a junction.")

    monkeypatch.setattr(footage, "_probe_clip", unexpected_probe)
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        with pytest.raises(CompositionError, match="ordinary|symlinks|reparse"):
            footage._source_path(compile_root, "footage/source.mp4")
        with pytest.raises(CompositionError):
            compile_authoring(compile_root, output)
        assert not output.exists()
        assert media_path.read_bytes() == data
        assert (root / "authoring.json").read_bytes() == authoring
        assert sentinel.read_bytes() == b"preserved"
    finally:
        junction.rmdir()  # Remove only the owned junction entry, never its target.
    assert media_path.read_bytes() == data
    assert (root / "authoring.json").read_bytes() == authoring
    assert sentinel.read_bytes() == b"preserved"
