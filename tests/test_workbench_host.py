"""Workbench host stays local, bounded and source-preserving."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from app.composition.authoring import new_production
from app.composition.bundles import pack_production
from app.composition.packages import CompositionError
from app.workbench import server as workbench_host
from app.workbench.server import WorkbenchServer, WorkbenchState, validate_root


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    new_production(root, frames=12, fps=12, width=160, height=90)
    data = json.loads((root / "project.json").read_bytes())
    data["scenes"][0]["layers"] = [
        {
            "id": "box",
            "source": {"type": "rectangle", "fill": "#44BB88"},
            "transform": {"width": 0.4, "height": 0.4},
        }
    ]
    (root / "project.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def _files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def running_workbench(tmp_path):
    root = _project(tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>workbench</html>", encoding="utf-8")
    state = WorkbenchState(root)
    server = WorkbenchServer(("127.0.0.1", 0), state, dist)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, server
    finally:
        server.shutdown()
        server.server_close()
        state.close()
        thread.join(timeout=5)


def test_media_readiness_is_authenticated_and_does_not_expose_local_paths(
    running_workbench, monkeypatch
):
    state, server = running_workbench
    report = {
        "tools_ready": True,
        "versions": {"ffmpeg": "ffmpeg version 9.0", "ffprobe": "ffprobe version 9.0"},
        "encoders": {"libx264": True, "aac": True, "mov_text": True},
        "render_verified": False,
        "errors": [],
        "media_selection": {"mode": "pinned-local", "sha256": {"ffmpeg": "a" * 64}},
    }
    monkeypatch.setattr(workbench_host, "runtime_status", lambda: report)
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        connection.request("GET", "/api/media-status")
        denied = connection.getresponse()
        assert denied.status == 403
        denied.read()
        connection.request(
            "GET",
            "/api/media-status",
            headers={"X-AI-Video-Workbench-Token": state.token},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Cache-Control") == "no-store"
        assert json.loads(response.read()) == report
    finally:
        connection.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows configured-media contract")
@pytest.mark.parametrize("config_kind", ["missing", "invalid-json"])
def test_invalid_media_readiness_preserves_source_without_launch(
    running_workbench, monkeypatch, tmp_path, config_kind
):
    from app import media_runtime

    state, server = running_workbench
    before = _files(state.root)
    config = tmp_path / "private-media-config.json"
    if config_kind == "invalid-json":
        config.write_text("{", encoding="utf-8")
    monkeypatch.setenv("AI_VIDEO_MEDIA_CONFIG", str(config))

    def must_not_launch(*args, **kwargs):
        pytest.fail("Invalid media selection must not launch or fall back to PATH.")

    monkeypatch.setattr(media_runtime.subprocess, "Popen", must_not_launch)
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        connection.request(
            "GET",
            "/api/media-status",
            headers={"X-AI-Video-Workbench-Token": state.token},
        )
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert response.getheader("Cache-Control") == "no-store"
        report = json.loads(body)
        assert report["tools_ready"] is False
        assert report["media_selection"] == {"mode": "invalid"}
        assert report["errors"]
        assert str(config).encode() not in body
        assert config.name.encode() not in body
        assert _files(state.root) == before
    finally:
        connection.close()


@pytest.mark.parametrize("route", ["assets", "open-zip"])
def test_binary_http_upload_finishes_at_content_length(running_workbench, tmp_path, route):
    state, server = running_workbench
    before = _files(state.root)
    if route == "assets":
        stream = io.BytesIO()
        Image.new("RGB", (8, 8), (10, 20, 30)).save(stream, format="PNG")
        payload, filename, status = stream.getvalue(), "photo.png", 201
    else:
        archive = tmp_path / "production.zip"
        pack_production(state.root, archive)
        payload, filename, status = archive.read_bytes(), "production.zip", 200
    original = state.root
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        connection.request(
            "POST",
            f"/api/{route}",
            payload,
            {
                "X-AI-Video-Workbench-Token": state.token,
                "X-AI-Video-Filename": filename,
                "Origin": f"http://127.0.0.1:{server.server_port}",
            },
        )
        # Keep the request socket open: the server must not wait for an extra byte or EOF.
        response = connection.getresponse()
        assert response.status == status
        assert response.getheader("Access-Control-Allow-Origin") is None
        result = json.loads(response.read())
        if route == "assets":
            assert result["sha256"] == hashlib.sha256(payload).hexdigest()
            assert state.session_assets[result["path"]] == payload
        else:
            assert result["mode"] == "production"
            assert result["document"]["schema"] == "ai-video-project/v2"
        assert _files(original) == before
    finally:
        connection.close()


@pytest.mark.parametrize("route,limit", [("assets", 16 * 1024 * 1024), ("open-zip", 134_217_728)])
@pytest.mark.parametrize("declared", ["oversize", "short"])
def test_binary_http_upload_rejects_bad_lengths(running_workbench, route, limit, declared):
    state, server = running_workbench
    before = _files(state.root)
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    try:
        connection.putrequest("POST", f"/api/{route}")
        connection.putheader("X-AI-Video-Workbench-Token", state.token)
        connection.putheader(
            "X-AI-Video-Filename", "photo.png" if route == "assets" else "input.zip"
        )
        connection.putheader("Content-Length", str(limit + 1 if declared == "oversize" else 5))
        connection.endheaders()
        if declared == "short":
            connection.send(b"x")
            assert connection.sock is not None
            connection.sock.shutdown(socket.SHUT_WR)
        response = connection.getresponse()
        assert response.status == 400
        message = json.loads(response.read())["message"]
        assert ("limit" if declared == "oversize" else "length changed") in message
        assert state.session_assets == {}
        assert _files(state.root) == before
    finally:
        connection.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
@pytest.mark.parametrize("input_kind", ["root", "project-json"])
def test_windows_workbench_rejects_junction_ancestry(tmp_path, input_kind):
    import _winapi

    root = _project(tmp_path)
    before = _files(root)
    junction = tmp_path / "linked project"
    _winapi.CreateJunction(str(root), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        source = junction if input_kind == "root" else junction / "project.json"
        with pytest.raises(ValueError, match="link|reparse"):
            WorkbenchState(source)
        assert _files(root) == before
        assert not list(tmp_path.glob("*-workbench-render-*"))
    finally:
        junction.rmdir()  # Remove only this owned junction entry, never the project target.
    assert _files(root) == before


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
def test_windows_workbench_rejects_source_media_junction_before_engine(tmp_path, monkeypatch):
    import _winapi

    root = _project(tmp_path)
    target = tmp_path / "outside media"
    target.mkdir()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(target / "photo.png")
    (target / "untouched.txt").write_bytes(b"preserved target")
    document = json.loads((root / "project.json").read_bytes())
    document["assets"] = {"photo": {"type": "image", "path": "media/photo.png"}}
    (root / "project.json").write_text(json.dumps(document), encoding="utf-8")
    source_before, target_before = _files(root), _files(target)
    junction = root / "media"

    def unexpected_engine(*args, **kwargs):
        pytest.fail("Engine operation ran before rejecting a source media junction.")

    for name in ("load_production", "production_inputs", "pack_production", "render_project"):
        monkeypatch.setattr(workbench_host, name, unexpected_engine)
    state = WorkbenchState(root)
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.lstat().st_file_attributes & 0x400
        for operation in (state.check, state.export_zip):
            with pytest.raises(CompositionError, match="symlinks|reparse"):
                operation(document)
        with pytest.raises(CompositionError, match="symlinks|reparse"):
            state.preview(document, 0, 0)
        job_id = state.start_render(document)
        state.jobs[job_id]["_thread"].join(timeout=5)
        job = state.job(job_id)
        assert job["state"] == "failed"
        assert "reparse" in job["error"]
        assert not (root.parent / job["output_name"]).exists()
        assert _files(target) == target_before
    finally:
        state.close()
        junction.rmdir()  # Remove only the owned junction entry, never its media target.
    assert _files(root) == source_before
    assert _files(target) == target_before


def test_bootstrap_check_preview_and_new_draft_do_not_mutate_source(tmp_path):
    root = _project(tmp_path)
    before = _files(root)
    state = WorkbenchState(root)
    try:
        boot = state.bootstrap()
        assert boot["mode"] == "production" and boot["source_mutation"] is False
        assert state.check(boot["document"])["valid"] is True
        preview = state.preview(boot["document"], 0, 0)
        assert preview["image"].startswith("data:image/png;base64,")
        created = state.new_document("Created by Workbench")
        assert created["schema"] == "ai-video-project/v2"
        assert created["title"] == "Created by Workbench"
        assert state.check(created)["valid"] is True
    finally:
        state.close()
    assert before == _files(root)


def test_workbench_opens_zip_without_mutating_archive(tmp_path):
    root = _project(tmp_path)
    archive = tmp_path / "production.zip"
    pack_production(root, archive)
    before = hashlib.sha256(archive.read_bytes()).hexdigest()
    state = WorkbenchState(archive)
    try:
        boot = state.bootstrap()
        assert boot["mode"] == "production"
        assert state.preview(boot["document"], 0, 0)["image"].startswith("data:image/png;base64,")
    finally:
        state.close()
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == before


def test_session_asset_and_uploaded_zip_stay_outside_source(tmp_path):
    root = _project(tmp_path)
    before = _files(root)
    image_bytes = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(image_bytes, format="PNG")

    state = WorkbenchState(root)
    try:
        asset = state.register_asset("photo.png", image_bytes.getvalue())
        draft = state.bootstrap()["document"]
        draft["assets"] = {
            "photo": {"type": "image", "path": asset["path"], "sha256": asset["sha256"]}
        }
        draft["scenes"][0]["layers"] = [
            {
                "id": "photo",
                "source": {"type": "asset", "asset": "photo", "fit": "contain"},
                "transform": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
            }
        ]
        assert state.check(draft)["valid"] is True
        assert state.preview(draft, 0, 0)["image"].startswith("data:image/png;base64,")
        exported = tmp_path / "exported.zip"
        exported.write_bytes(state.export_zip(draft))
        reopened = WorkbenchState(exported)
        try:
            assert reopened.bootstrap()["mode"] == "production"
        finally:
            reopened.close()

        archive = tmp_path / "production.zip"
        pack_production(root, archive)
        opened = state.open_zip_bytes("upload.zip", archive.read_bytes())
        assert opened["mode"] == "production"
        assert opened["root_name"] == "upload.zip"
        assert state.session_assets == {}
    finally:
        state.close()

    assert before == _files(root)


def test_validate_root_rejects_linked_root(tmp_path):
    root = _project(tmp_path)
    link = tmp_path / "linked"
    try:
        link.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(ValueError, match="link|reparse"):
        validate_root(link)


def test_validate_root_rejects_linked_project_json(tmp_path):
    root = _project(tmp_path)
    target = tmp_path / "outside-project.json"
    target.write_bytes((root / "project.json").read_bytes())
    (root / "project.json").unlink()
    try:
        (root / "project.json").symlink_to(target)
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(ValueError, match="link|reparse"):
        validate_root(root)


def test_loopback_api_requires_launch_token(tmp_path):
    root = _project(tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>workbench</html>", encoding="utf-8")
    state = WorkbenchState(root)
    server = WorkbenchServer(("127.0.0.1", 0), state, dist)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/bootstrap"
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(url, timeout=5)
        assert denied.value.code == 403
        hostile = urllib.request.Request(
            url,
            headers={
                "X-AI-Video-Workbench-Token": state.token,
                "Origin": "http://evil.invalid",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as blocked_origin:
            urllib.request.urlopen(hostile, timeout=5)
        assert blocked_origin.value.code == 403

        request = urllib.request.Request(
            url,
            headers={"X-AI-Video-Workbench-Token": state.token},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            value = json.loads(response.read())
            assert "Access-Control-Allow-Origin" not in response.headers
        assert value["schema"] == "ai-video-workbench-bootstrap/v1"
    finally:
        server.shutdown()
        server.server_close()
        state.close()
        thread.join(timeout=5)
