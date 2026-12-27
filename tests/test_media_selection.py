"""Opt-in media selection must never weaken default or packaged tool resolution."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

from app import media_runtime, media_selection


WINDOWS = sys.platform == "win32"


def _synthetic_x64_pe(marker: bytes) -> bytes:
    """Structural fixture only: it is NOT an executable or approved FFmpeg binary."""
    data = bytearray(512)
    data[:2] = b"MZ"
    data[60:64] = (128).to_bytes(4, "little")
    data[128:134] = b"PE\0\0\x64\x86"
    data[200 : 200 + len(marker)] = marker
    return bytes(data)


@pytest.fixture
def pinned_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if not WINDOWS:
        pytest.skip("Pinned media tools require a Windows x64 host")
    media = tmp_path / "approved pair with spaces"
    media.mkdir()
    files = {}
    for name in media_selection.MEDIA_NAMES:
        path = media / (name + ".exe")
        data = _synthetic_x64_pe(name.encode())
        path.write_bytes(data)
        files[name] = {
            "path": str(path),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    config = tmp_path / "approved-media.json"
    record = {"schema": media_selection.CONFIG_SCHEMA, **files}
    config.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setenv(media_selection.CONFIG_ENV, str(config))
    return config, record


def test_default_media_calls_unchanged(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(media_selection.CONFIG_ENV, raising=False)
    monkeypatch.delenv(media_selection.REQUIRED_ENV, raising=False)
    assert media_selection.configured_media() is None
    assert media_selection.media_command(["ffmpeg", "-version"]) == ["ffmpeg", "-version"]
    assert media_selection.media_command(["ffprobe", "-version"]) == ["ffprobe", "-version"]
    assert media_selection.media_command([sys.executable, "-V"]) == [sys.executable, "-V"]
    assert media_selection.media_pins() is None


def test_external_media_package_requires_configuration_without_path_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv(media_selection.CONFIG_ENV, raising=False)
    monkeypatch.setenv(media_selection.REQUIRED_ENV, "1")
    with pytest.raises(media_selection.MediaSelectionError, match="AI_VIDEO_MEDIA_CONFIG"):
        media_selection.configured_media()
    with pytest.raises(media_selection.MediaSelectionError, match="AI_VIDEO_MEDIA_CONFIG"):
        media_selection.media_command(["ffmpeg", "-version"])
    with pytest.raises(media_selection.MediaSelectionError, match="AI_VIDEO_MEDIA_CONFIG"):
        media_selection.media_pins()
    assert media_selection.media_command(["python", "-V"]) == ["python", "-V"]


def test_selected_pair_absolute_paths_and_hashes(pinned_pair):
    _, record = pinned_pair
    selected = media_selection.configured_media()
    assert selected is not None
    assert {key: sha for key, (_, sha) in selected.items()} == {
        name: record[name]["sha256"] for name in media_selection.MEDIA_NAMES
    }
    assert media_selection.media_command(["ffmpeg", "-nostdin"]) == [
        record["ffmpeg"]["path"],
        "-nostdin",
    ]
    assert media_selection.media_command(["ffprobe", "-version"]) == [
        record["ffprobe"]["path"],
        "-version",
    ]
    assert media_selection.media_command(["FFMPEG.EXE", "-version"]) == [
        record["ffmpeg"]["path"],
        "-version",
    ]
    with pytest.raises(media_selection.MediaSelectionError, match="path overrides"):
        media_selection.media_command([record["ffmpeg"]["path"], "-version"])
    assert media_selection.media_command(["python", "-V"]) == ["python", "-V"]


@pytest.mark.parametrize("missing", ["schema", "ffmpeg", "ffprobe"])
def test_partial_configuration_fails_closed(pinned_pair, missing):
    config, record = pinned_pair
    del record[missing]
    config.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(media_selection.MediaSelectionError, match="exact tool pair"):
        media_selection.configured_media()


@pytest.mark.parametrize("problem", ["tamper", "bad-pe", "wrong-name", "other-directory"])
def test_unsafe_executables_fail_closed(pinned_pair, tmp_path, problem):
    config, record = pinned_pair
    path = Path(record["ffmpeg"]["path"])
    if problem == "tamper":
        path.write_bytes(_synthetic_x64_pe(b"modified"))
        message = "SHA-256"
    elif problem == "bad-pe":
        path.write_bytes(b"not a portable executable")
        record["ffmpeg"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        message = "x64"
    elif problem == "wrong-name":
        renamed = path.with_name("unapproved.exe")
        path.rename(renamed)
        record["ffmpeg"]["path"] = str(renamed)
        message = "name"
    else:
        separate = tmp_path / "unrelated" / "ffmpeg.exe"
        separate.parent.mkdir()
        separate.write_bytes(path.read_bytes())
        record["ffmpeg"]["path"] = str(separate)
        message = "one local tool directory"
    config.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(media_selection.MediaSelectionError, match=message):
        media_selection.configured_media()


def test_malformed_and_duplicate_configuration_fail_closed(pinned_pair):
    config, _ = pinned_pair
    config.write_text('{"schema":1,"schema":2}', encoding="utf-8")
    with pytest.raises(media_selection.MediaSelectionError, match="duplicate"):
        media_selection.configured_media()
    config.write_text("{bad json", encoding="utf-8")
    with pytest.raises(media_selection.MediaSelectionError, match="invalid JSON"):
        media_selection.configured_media()


def test_missing_hash_pin_blocks_every_media_process(pinned_pair, monkeypatch):
    config, record = pinned_pair
    record["ffmpeg"]["sha256"] = "0" * 64
    config.write_text(json.dumps(record), encoding="utf-8")

    def must_not_launch(*args, **kwargs):
        pytest.fail("Media subprocess must not start with a rejected tool pin.")

    monkeypatch.setattr(media_runtime.subprocess, "Popen", must_not_launch)
    with pytest.raises(media_runtime.MediaError, match="SHA-256"):
        media_runtime.run_tool(["ffmpeg", "-version"])
    with pytest.raises(media_runtime.MediaError, match="SHA-256"):
        media_runtime.run_frame_tool(["ffmpeg", "-nostdin"], [b"abc"], frame_bytes=3)
    status = media_runtime.runtime_status()
    assert status["tools_ready"] is False
    assert status["media_selection"]["mode"] == "invalid"
    assert "SHA-256" in status["errors"][0]
    assert str(Path(record["ffprobe"]["path"]).parent) not in str(status)


def test_config_ancestry_symlink_rejected(pinned_pair, tmp_path):
    config, record = pinned_pair
    link = tmp_path / "symlink"
    try:
        link.symlink_to(Path(record["ffmpeg"]["path"]).parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation not authorized on this Windows test host")
    record["ffmpeg"]["path"] = str(link / "ffmpeg.exe")
    config.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(media_selection.MediaSelectionError, match="links or reparse"):
        media_selection.configured_media()


def test_doctor_reports_selected_pair_and_refuses_mismatched_versions(pinned_pair, monkeypatch):
    _, record = pinned_pair

    def fake_tool(args, timeout=60, cancel_file=None):
        if args[1:] == ["-version"]:
            version = "9.0" if args[0] == "ffmpeg" else "8.0"
            return f"{args[0]} version {version}\n"
        return " V..... libx264\n A..... aac\n S..... mov_text\n"

    monkeypatch.setattr(media_runtime, "run_tool", fake_tool)
    report = media_runtime.runtime_status()
    assert report["tools_ready"] is False
    assert "version identifiers do not match" in ";".join(report["errors"])
    assert report["media_selection"]["sha256"]["ffmpeg"] == record["ffmpeg"]["sha256"]
    assert record["ffmpeg"]["path"] not in str(report)


def test_scene_cache_key_includes_selected_sha256(pinned_pair, monkeypatch):
    from app.composition import scenes

    monkeypatch.setattr(
        scenes,
        "run_tool",
        lambda args, *rest: f"{args[0]} version 9.0\n",
    )
    tool_versions = scenes._scene_tool_versions(float("inf"), None)
    assert "sha256:" + pinned_pair[1]["ffmpeg"]["sha256"] in tool_versions["ffmpeg"]
    assert "sha256:" + pinned_pair[1]["ffprobe"]["sha256"] in tool_versions["ffprobe"]


def test_doctor_reports_success_for_matching_pinned_pair(pinned_pair, monkeypatch):
    def fake_tool(args, timeout=60, cancel_file=None):
        if args[1:] == ["-version"]:
            return f"{args[0]} version 9.0\n"
        return " V..... libx264\n A..... aac\n S..... mov_text\n"

    monkeypatch.setattr(media_runtime, "run_tool", fake_tool)
    result = media_runtime.runtime_status()
    assert result["tools_ready"] is True
    assert all(result["encoders"].values())
    assert result["media_selection"]["mode"] == "pinned-local"
    assert result["render_verified"] is False


def test_scene_rejects_mismatched_selected_versions(pinned_pair, monkeypatch):
    from app.composition import scenes

    monkeypatch.setattr(
        scenes,
        "run_tool",
        lambda args, *rest: f"{args[0]} version " + ("9.0\n" if args[0] == "ffmpeg" else "8.0\n"),
    )
    with pytest.raises(media_runtime.MediaError, match="versions do not match"):
        scenes._scene_tool_versions(float("inf"), None)


def test_engine_identity_includes_media_selection_module():
    from app.composition.identity import ENGINE_FILES

    assert "media_selection.py" in ENGINE_FILES


@pytest.mark.skipif(not WINDOWS, reason="Windows path normalization is required")
@pytest.mark.parametrize(
    "raw",
    [
        "\\\\server\\share\\ffmpeg.exe",
        "//server/share/ffmpeg.exe",
        "\\/server/share/ffmpeg.exe",
        "/\\server/share/ffmpeg.exe",
        "\\\\?\\C:\\Tools\\ffmpeg.exe",
        "C:ffmpeg.exe",
        "\\Tools\\ffmpeg.exe",
        "C:\\Tools\\ffmpeg.exe:stream",
    ],
)
def test_nonlocal_and_nonabsolute_paths_fail_before_filesystem_access(raw, monkeypatch):
    def must_not_inspect(*args, **kwargs):
        pytest.fail("Rejected media paths must not access the filesystem.")

    monkeypatch.setattr(Path, "lstat", must_not_inspect)
    monkeypatch.setattr(Path, "resolve", must_not_inspect)
    monkeypatch.setattr(Path, "open", must_not_inspect)
    with pytest.raises(media_selection.MediaSelectionError, match="local absolute drive"):
        media_selection._ordinary_absolute_file(raw, "Media executable")


@pytest.mark.parametrize("operation", ["run-tool", "frame-tool", "readiness", "scene-pins"])
@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_hashing_obeys_operation_stop_without_launch(
    pinned_pair, monkeypatch, tmp_path, operation, stop
):
    from app.composition import scenes

    config, record = pinned_pair
    selected_path = Path(record["ffmpeg"]["path"])
    data = _synthetic_x64_pe(b"bounded hash") + b"\0" * (2 * 1024 * 1024)
    selected_path.write_bytes(data)
    record["ffmpeg"]["sha256"] = hashlib.sha256(data).hexdigest()
    config.write_text(json.dumps(record), encoding="utf-8")
    cancel_file = tmp_path / "stop-request"
    clock = [0.0]
    hash_reads = []
    original_open = Path.open

    class InterruptedRead(io.BytesIO):
        def read(self, size=-1):
            block = super().read(size)
            if size == 1024 * 1024:
                hash_reads.append(len(block))
                if stop == "cancel":
                    cancel_file.touch()
                else:
                    clock[0] = 2.0
            return block

    def open_selected(path, *args, **kwargs):
        if path == selected_path:
            return InterruptedRead(data)
        return original_open(path, *args, **kwargs)

    def must_not_launch(*args, **kwargs):
        pytest.fail("A stopped hash inspection must not launch a media process.")

    monkeypatch.setattr(Path, "open", open_selected)
    monkeypatch.setattr(media_runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(media_runtime.subprocess, "Popen", must_not_launch)
    expected = media_runtime.RenderCancelled if stop == "cancel" else media_runtime.MediaError
    message = "cancelled" if stop == "cancel" else "time budget"
    with pytest.raises(expected, match=message):
        if operation == "run-tool":
            media_runtime.run_tool(["ffmpeg", "-version"], 1, cancel_file)
        elif operation == "frame-tool":
            media_runtime.run_frame_tool(
                ["ffmpeg", "-nostdin"],
                [b"abc"],
                frame_bytes=3,
                timeout=1,
                cancel_file=cancel_file,
            )
        elif operation == "readiness":
            media_runtime.runtime_status(deadline=1, cancel_file=cancel_file)
        else:
            monkeypatch.setattr(scenes, "run_tool", lambda args, *rest: f"{args[0]} version 9.0")
            scenes._scene_tool_versions(1, cancel_file)
    assert hash_reads == [1024 * 1024]


@pytest.mark.parametrize("name", media_selection.MEDIA_NAMES)
@pytest.mark.parametrize("suffix", ["", "  ", "\t"])
def test_scene_rejects_missing_selected_version_token(pinned_pair, monkeypatch, name, suffix):
    from app.composition import scenes

    monkeypatch.setattr(
        scenes,
        "run_tool",
        lambda args, *rest: f"{args[0]} version " + (suffix if args[0] == name else "9.0") + "\n",
    )
    with pytest.raises(media_runtime.MediaError, match="version line is invalid"):
        scenes._scene_tool_versions(float("inf"), None)


def test_readiness_propagates_probe_cancellation(pinned_pair, monkeypatch, tmp_path):
    cancel_file = tmp_path / "cancel-probe"
    observed = []

    def cancelled_probe(args, timeout, cancel):
        observed.append((args[0], timeout, cancel))
        raise media_runtime.RenderCancelled("Render cancelled by stop file.")

    monkeypatch.setattr(media_runtime, "run_tool", cancelled_probe)
    with pytest.raises(media_runtime.RenderCancelled, match="cancelled"):
        media_runtime.runtime_status(cancel_file=cancel_file)
    assert observed == [("ffmpeg", 5, cancel_file)]


def test_pair_hashing_is_bounded_parallel_and_revalidates_every_call(pinned_pair, monkeypatch):
    import threading

    original = media_selection._sha256
    rendezvous = threading.Barrier(2)
    observed = []

    def hash_pair(path, name, check=None):
        rendezvous.wait(timeout=5)
        result = original(path, name, check)
        observed.append(name)
        return result

    monkeypatch.setattr(media_selection, "_sha256", hash_pair)
    assert media_selection.configured_media() is not None
    assert sorted(observed) == ["ffmpeg", "ffprobe"]
    record = pinned_pair[1]
    with Path(record["ffprobe"]["path"]).open("ab") as stream:
        stream.write(b"changed-after-first-use")
    with pytest.raises(media_selection.MediaSelectionError, match="SHA-256"):
        media_selection.configured_media()
    assert len(observed) == 4
