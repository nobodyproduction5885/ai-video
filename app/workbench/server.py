"""Loopback-only host for the TypeScript/React Production Workbench.

The host never mutates the opened source project. Draft JSON is validated/rendered
through an owned temporary copy using the existing composition engine.
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import secrets
import shutil
import stat
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from app.composition.authoring import new_production
from app.composition.bundles import import_production, load_production, pack_production, read_image
from app.composition.compiler import check_compile, compile_authoring
from app.composition.footage_compile import footage_authoring_schema
from app.composition.integration import integration_manifest
from app.composition.packages import CompositionError, canonical, digest
from app.composition.progress import progress_to
from app.composition.render import production_inputs, render_project
from app.composition.rules import Production
from app.media_runtime import runtime_status


MAX_REQUEST_BYTES = 2_000_000
MAX_BINARY_REQUEST_BYTES = 134_217_728
MAX_ASSET_BYTES = 16 * 1024 * 1024
MAX_SESSION_ASSET_BYTES = 32 * 1024 * 1024
MAX_VIDEO_PREVIEW_BYTES = 128 * 1024 * 1024
MAX_SOURCE_BYTES = 134_217_728
MAX_JOBS = 16


def _reparse(path: Path) -> bool:
    return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def validate_file_input(path: Path) -> Path:
    raw = path.absolute()
    current = raw
    while True:
        if current.exists() and (current.is_symlink() or _reparse(current)):
            raise ValueError("Workbench input ancestry cannot contain links or reparse points.")
        if current.parent == current:
            break
        current = current.parent
    resolved = raw.resolve(strict=True)
    if not resolved.is_file() or resolved.is_symlink() or _reparse(resolved):
        raise ValueError("Workbench input must be an ordinary local file.")
    return resolved


def validate_root(root: Path) -> Path:
    raw = root.absolute()
    current = raw
    while True:
        if current.exists() and (current.is_symlink() or _reparse(current)):
            raise ValueError("Workbench root ancestry cannot contain links or reparse points.")
        if current.parent == current:
            break
        current = current.parent
    root = raw.resolve(strict=True)
    if not root.is_dir() or root.is_symlink() or _reparse(root):
        raise ValueError("Workbench root must be an ordinary local directory.")
    found = []
    for name in ("authoring.json", "project.json"):
        candidate = root / name
        if candidate.is_symlink() or (candidate.exists() and _reparse(candidate)):
            raise ValueError("Workbench project JSON cannot be a link or reparse point.")
        if candidate.is_file():
            found.append(name)
    if len(found) != 1:
        raise ValueError("Workbench root must contain exactly one authoring.json or project.json.")
    return root


def clone_regular_tree(source: Path, destination: Path) -> None:
    total = 0
    destination.mkdir()
    for path in sorted(source.rglob("*")):
        info = path.lstat()
        if path.is_symlink() or _reparse(path):
            raise CompositionError("Workbench does not copy symlinks or reparse points.")
        relative = path.relative_to(source)
        target = destination / relative
        if stat.S_ISDIR(info.st_mode):
            target.mkdir()
        elif stat.S_ISREG(info.st_mode):
            total += info.st_size
            if total > MAX_SOURCE_BYTES:
                raise CompositionError("Workbench source exceeds the bounded copy budget.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with path.open("rb") as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer, 1024 * 1024)
        else:
            raise CompositionError("Workbench source contains a special file.")


def read_document(root: Path) -> tuple[str, dict[str, Any]]:
    name = "authoring.json" if (root / "authoring.json").is_file() else "project.json"
    raw = (root / name).read_bytes()
    if len(raw) > MAX_REQUEST_BYTES:
        raise CompositionError("Workbench JSON exceeds the editor document limit.")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise CompositionError("Workbench document must be a JSON object.")
    return ("authoring" if name == "authoring.json" else "production"), value


def _document_mode(document: dict[str, Any]) -> str:
    schema = document.get("schema")
    if isinstance(schema, str) and schema.startswith("ai-video-authoring/"):
        return "authoring"
    if schema in {"ai-video-project/v1", "ai-video-project/v2"}:
        return "production"
    raise CompositionError("Workbench draft has an unsupported schema.")


def _write_draft(folder: Path, mode: str, document: dict[str, Any]) -> None:
    encoded = canonical(document) + b"\n"
    if len(encoded) > MAX_REQUEST_BYTES:
        raise CompositionError("Workbench draft exceeds the editor document limit.")
    name = "authoring.json" if mode == "authoring" else "project.json"
    other = folder / ("project.json" if mode == "authoring" else "authoring.json")
    other.unlink(missing_ok=True)
    (folder / name).write_bytes(encoded)


def _write_session_assets(folder: Path, assets: dict[str, bytes]) -> None:
    for name, data in assets.items():
        target = folder / Path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if target.read_bytes() != data:
                raise CompositionError("Workbench session asset collides with source media.")
            continue
        with target.open("xb") as stream:
            stream.write(data)


def _resolved(
    folder: Path,
    mode: str,
    document: dict[str, Any],
    output: Path,
    assets: dict[str, bytes],
) -> Path:
    source = output / "source"
    clone_regular_tree(folder, source)
    _write_session_assets(source, assets)
    _write_draft(source, mode, document)
    if mode == "authoring":
        compiled = output / "compiled"
        compile_authoring(source, compiled)
        return compiled
    load_production(source)
    return source


class WorkbenchState:
    def __init__(self, root: Path):
        self._owned_temp: tempfile.TemporaryDirectory[str] | None = None
        original = root.absolute()
        if original.is_file():
            original = validate_file_input(original)
            if original.suffix.lower() == ".zip":
                self._owned_temp = tempfile.TemporaryDirectory(prefix="ai-video-workbench-import-")
                imported = Path(self._owned_temp.name) / "production"
                import_production(original, imported)
                self.root = validate_root(imported)
                self.root_name = original.name
                self.output_parent = original.parent
            elif original.name in {"authoring.json", "project.json"}:
                self.root = validate_root(original.parent)
                self.root_name = original.parent.name
                self.output_parent = original.parent.parent
            else:
                raise ValueError("Workbench input file must be a production ZIP or project JSON.")
        else:
            self.root = validate_root(original)
            self.root_name = self.root.name
            self.output_parent = self.root.parent
        self.token = secrets.token_urlsafe(32)
        self.session_assets: dict[str, bytes] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.state_lock = threading.RLock()

    def bootstrap(self) -> dict[str, Any]:
        with self.state_lock:
            mode, document = read_document(self.root)
            root_name = self.root_name
        return {
            "schema": "ai-video-workbench-bootstrap/v1",
            "mode": mode,
            "root_name": root_name,
            "document": document,
            "integration": integration_manifest().model_dump(by_alias=True),
            "authoring_v4_schema": footage_authoring_schema(),
            "production_v2_schema": Production.model_json_schema(by_alias=True),
            "source_mutation": False,
        }

    def register_asset(self, filename: str, data: bytes) -> dict[str, Any]:
        suffix = Path(filename).suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg"}:
            raise CompositionError("Workbench assets must be PNG or JPEG.")
        if not data or len(data) > MAX_ASSET_BYTES:
            raise CompositionError("Workbench asset exceeds the 16 MiB session limit.")
        with read_image(data, filename) as image:
            width, height = image.size
        identity = digest(data)
        name = f"assets/workbench/{identity}.{suffix.lstrip('.')}"
        with self.state_lock:
            total = sum(len(value) for value in self.session_assets.values())
            previous = self.session_assets.get(name)
            if previous is None and total + len(data) > MAX_SESSION_ASSET_BYTES:
                raise CompositionError("Workbench session assets exceed 32 MiB.")
            if previous is not None and previous != data:
                raise CompositionError("Workbench session asset identity collision.")
            self.session_assets[name] = data
        return {
            "path": name,
            "sha256": identity,
            "bytes": len(data),
            "width": width,
            "height": height,
        }

    def open_zip_bytes(self, filename: str, data: bytes) -> dict[str, Any]:
        if not filename.lower().endswith(".zip"):
            raise CompositionError("Workbench portable input must be a .zip file.")
        if not data or len(data) > MAX_BINARY_REQUEST_BYTES:
            raise CompositionError("Workbench ZIP exceeds the portable input limit.")
        candidate = tempfile.TemporaryDirectory(prefix="ai-video-workbench-upload-")
        try:
            archive = Path(candidate.name) / "production.zip"
            archive.write_bytes(data)
            imported = Path(candidate.name) / "production"
            import_production(archive, imported)
            validated = validate_root(imported)
        except BaseException:
            candidate.cleanup()
            raise
        with self.state_lock:
            previous = self._owned_temp
            self._owned_temp = candidate
            self.root = validated
            self.root_name = Path(filename).name
            self.session_assets.clear()
            if previous is not None:
                previous.cleanup()
            return self.bootstrap()

    def new_document(self, title: str = "Untitled Workbench production") -> dict[str, Any]:
        if not title or len(title) > 240:
            raise CompositionError("Workbench title must contain 1 to 240 characters.")
        with tempfile.TemporaryDirectory(prefix="ai-video-workbench-new-") as raw:
            folder = Path(raw) / "project"
            new_production(folder, title=title, width=640, height=360, fps=24, frames=120)
            document = json.loads((folder / "project.json").read_bytes())
            if not isinstance(document, dict):
                raise CompositionError("New Workbench production must be a JSON object.")
            return document

    def check(self, document: dict[str, Any]) -> dict[str, Any]:
        mode = _document_mode(document)
        with tempfile.TemporaryDirectory(prefix="ai-video-workbench-check-") as raw:
            temp = Path(raw)
            source = temp / "source"
            with self.state_lock:
                clone_regular_tree(self.root, source)
                _write_session_assets(source, dict(self.session_assets))
            _write_draft(source, mode, document)
            if mode == "authoring":
                return {"valid": True, "receipt": check_compile(source)}
            snapshot = load_production(source)
            return {
                "valid": True,
                "schema": snapshot.plan.schema_name,
                "scenes": len(snapshot.plan.scenes),
                "assets": len(snapshot.plan.assets),
            }

    def preview(self, document: dict[str, Any], scene: int, frame: int) -> dict[str, Any]:
        mode = _document_mode(document)
        with tempfile.TemporaryDirectory(prefix="ai-video-workbench-preview-") as raw:
            temp = Path(raw)
            with self.state_lock:
                production = _resolved(
                    self.root,
                    mode,
                    document,
                    temp,
                    dict(self.session_assets),
                )
            plan, _, _, compositor, _ = production_inputs(production)
            try:
                if not 0 <= scene < len(plan.scenes) or not 0 <= frame < plan.scenes[scene].frames:
                    raise CompositionError("Preview scene/frame is outside the production.")
                with compositor.frame(scene, frame) as image:
                    path = temp / "preview.png"
                    image.save(path, format="PNG")
            finally:
                compositor.close()
            return {
                "scene": scene,
                "frame": frame,
                "image": "data:image/png;base64,"
                + base64.b64encode(path.read_bytes()).decode("ascii"),
            }

    def export_zip(self, document: dict[str, Any]) -> bytes:
        mode = _document_mode(document)
        with tempfile.TemporaryDirectory(prefix="ai-video-workbench-export-") as raw:
            temp = Path(raw)
            with self.state_lock:
                production = _resolved(
                    self.root,
                    mode,
                    document,
                    temp,
                    dict(self.session_assets),
                )
            archive = temp / "production.zip"
            pack_production(production, archive)
            if not archive.is_file() or archive.stat().st_size > MAX_BINARY_REQUEST_BYTES:
                raise CompositionError(
                    "Workbench production ZIP exceeds the portable output limit."
                )
            return archive.read_bytes()

    def start_render(self, document: dict[str, Any]) -> str:
        with self.lock:
            terminal = [
                key
                for key, value in self.jobs.items()
                if value["state"] in {"completed", "failed", "cancelled"}
            ]
            for key in terminal[: max(0, len(self.jobs) - MAX_JOBS + 1)]:
                self.jobs.pop(key, None)
            if len(self.jobs) >= MAX_JOBS:
                raise CompositionError("Workbench has reached its bounded job limit.")
        job_id = uuid4().hex
        cancel = Path(tempfile.gettempdir()) / f"ai-video-workbench-cancel-{job_id}"
        stem = Path(self.root_name).stem
        output = self.output_parent / f"{stem}-workbench-render-{job_id[:8]}"
        job: dict[str, Any] = {
            "id": job_id,
            "state": "queued",
            "events": [],
            "output_name": output.name,
            "_cancel": cancel,
            "_output": output,
        }
        with self.lock:
            self.jobs[job_id] = job

        def worker() -> None:
            try:
                with self.lock:
                    job["state"] = "running"
                mode = _document_mode(document)
                with tempfile.TemporaryDirectory(prefix="ai-video-workbench-render-") as raw:
                    with self.state_lock:
                        production = _resolved(
                            self.root,
                            mode,
                            document,
                            Path(raw),
                            dict(self.session_assets),
                        )

                    def sink(event: dict) -> None:
                        with self.lock:
                            job["events"].append(event)

                    with progress_to(sink):
                        result = render_project(production, output, cancel_file=cancel)
                with self.lock:
                    job["state"] = "completed"
                    job["result"] = result
            except BaseException as error:
                with self.lock:
                    job["state"] = "cancelled" if cancel.exists() else "failed"
                    job["error"] = f"{type(error).__name__}: {error}"
            finally:
                cancel.unlink(missing_ok=True)

        thread = threading.Thread(
            target=worker,
            daemon=True,
            name=f"ai-video-workbench-{job_id[:8]}",
        )
        job["_thread"] = thread
        thread.start()
        return job_id

    def job(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            return {key: value for key, value in job.items() if not key.startswith("_")}

    def video_bytes(self, job_id: str) -> bytes:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job["state"] != "completed":
                raise CompositionError("Workbench render is not complete.")
            output: Path = job["_output"]
        path = output / "result" / "video.mp4"
        if not path.is_file() or path.stat().st_size > MAX_VIDEO_PREVIEW_BYTES:
            raise CompositionError(
                "Workbench rendered video is missing or too large for browser preview."
            )
        return path.read_bytes()

    def close(self) -> None:
        with self.lock:
            active = list(self.jobs.values())
        for job in active:
            if job["state"] in {"queued", "running"}:
                job["_cancel"].write_text("cancel\n", encoding="utf-8")
        for job in active:
            thread = job.get("_thread")
            if isinstance(thread, threading.Thread):
                thread.join(timeout=10)
        with self.state_lock:
            if self._owned_temp is not None:
                self._owned_temp.cleanup()
                self._owned_temp = None

    def cancel(self, job_id: str) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            cancel = job["_cancel"]
        cancel.write_text("cancel\n", encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "ai-video-workbench/1"

    @property
    def app(self) -> WorkbenchServer:
        return self.server  # type: ignore[return-value]

    def _json(self, status: int, value: object) -> None:
        data = json.dumps(value, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        expected_host = f"127.0.0.1:{self.app.server_address[1]}"
        if self.headers.get("Host", "") != expected_host:
            return False
        origin = self.headers.get("Origin")
        if origin not in {None, f"http://{expected_host}"}:
            return False
        return secrets.compare_digest(
            self.headers.get("X-AI-Video-Workbench-Token", ""),
            self.app.state.token,
        )

    def _raw(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise CompositionError("Invalid request length.") from error
        if not 0 < length <= limit:
            raise CompositionError("Workbench binary request exceeds its bounded limit.")
        data = self.rfile.read(length)
        if len(data) != length:
            raise CompositionError("Workbench request length changed while reading.")
        return data

    def _filename(self) -> str:
        value = unquote(self.headers.get("X-AI-Video-Filename", ""))
        if not value or Path(value).name != value or len(value) > 200:
            raise CompositionError("Workbench upload requires a bounded base filename.")
        return value

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise CompositionError("Invalid request length.") from error
        if not 0 < length <= MAX_REQUEST_BYTES:
            raise CompositionError("Workbench request exceeds its bounded request limit.")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise CompositionError("Workbench request body must be an object.")
        return value

    def _api_error(self, error: BaseException) -> None:
        self._json(HTTPStatus.BAD_REQUEST, {"error": type(error).__name__, "message": str(error)})

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/"):
            if not self._authorized():
                self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
                return
            try:
                if self.path == "/api/bootstrap":
                    self._json(HTTPStatus.OK, self.app.state.bootstrap())
                    return
                if self.path == "/api/media-status":
                    self._json(HTTPStatus.OK, runtime_status())
                    return
                if self.path.startswith("/api/jobs/") and self.path.endswith("/video"):
                    job_id = self.path.removeprefix("/api/jobs/").removesuffix("/video")
                    data = self.app.state.video_bytes(job_id)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path.startswith("/api/jobs/"):
                    self._json(
                        HTTPStatus.OK, self.app.state.job(self.path.removeprefix("/api/jobs/"))
                    )
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            except BaseException as error:
                self._api_error(error)
            return
        self.app.serve_static(self)

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return
        try:
            if self.path == "/api/assets":
                self._json(
                    HTTPStatus.CREATED,
                    self.app.state.register_asset(
                        self._filename(),
                        self._raw(MAX_ASSET_BYTES),
                    ),
                )
                return
            if self.path == "/api/open-zip":
                self._json(
                    HTTPStatus.OK,
                    self.app.state.open_zip_bytes(
                        self._filename(),
                        self._raw(MAX_BINARY_REQUEST_BYTES),
                    ),
                )
                return
            body = self._body()
            if self.path == "/api/new":
                title = body.get("title", "Untitled Workbench production")
                if not isinstance(title, str):
                    raise CompositionError("New-production title must be text.")
                self._json(HTTPStatus.OK, {"document": self.app.state.new_document(title)})
            elif self.path == "/api/export":
                data = self.app.state.export_zip(_document(body))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="production.zip"')
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif self.path == "/api/check":
                self._json(HTTPStatus.OK, self.app.state.check(_document(body)))
            elif self.path == "/api/preview":
                self._json(
                    HTTPStatus.OK,
                    self.app.state.preview(
                        _document(body), int(body.get("scene", 0)), int(body.get("frame", 0))
                    ),
                )
            elif self.path == "/api/render":
                self._json(
                    HTTPStatus.ACCEPTED, {"job": self.app.state.start_render(_document(body))}
                )
            elif self.path.startswith("/api/jobs/") and self.path.endswith("/cancel"):
                job_id = self.path.removeprefix("/api/jobs/").removesuffix("/cancel")
                self.app.state.cancel(job_id)
                self._json(HTTPStatus.OK, {"cancelled": True})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        except BaseException as error:
            self._api_error(error)

    def log_message(self, format: str, *args: object) -> None:
        return


def _document(body: dict[str, Any]) -> dict[str, Any]:
    value = body.get("document")
    if not isinstance(value, dict):
        raise CompositionError("Request requires a document object.")
    return value


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: WorkbenchState, dist: Path):
        resolved = dist.resolve(strict=True)
        if not resolved.is_dir() or resolved.is_symlink() or _reparse(resolved):
            raise ValueError("Workbench dist must be an ordinary directory.")
        if not (resolved / "index.html").is_file():
            raise ValueError("Workbench dist is missing index.html; build workbench first.")
        super().__init__(address, Handler)
        self.state = state
        self.dist = resolved

    def serve_static(self, handler: Handler) -> None:
        raw = handler.path.split("?", 1)[0]
        name = "index.html" if raw in {"", "/"} else raw.lstrip("/")
        candidate = (self.dist / name).resolve()
        if self.dist not in candidate.parents and candidate != self.dist:
            handler.send_error(HTTPStatus.NOT_FOUND)
            return
        if not candidate.is_file():
            candidate = self.dist / "index.html"
        data = candidate.read_bytes()
        handler.send_response(HTTPStatus.OK)
        handler.send_header(
            "Content-Type", mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        )
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local loopback host for ai-video Workbench.")
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--dist", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    state = WorkbenchState(args.root)
    dist = args.dist or Path(__file__).resolve().parents[2] / "workbench" / "dist"
    server = WorkbenchServer(("127.0.0.1", args.port), state, dist)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/#token={state.token}"
    print(json.dumps({"url": url, "root": state.root.name, "loopback_only": True}))
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.close()
    return 0
