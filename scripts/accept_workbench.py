"""Real local Workbench acceptance: edit draft, preview, render, ZIP reopen, no source mutation."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.composition.packages import canonical  # noqa: E402
from app.composition.render import verify_output  # noqa: E402
from app.workbench.server import WorkbenchServer, WorkbenchState  # noqa: E402


def tree_fingerprint(root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        name = path.relative_to(root).as_posix().encode()
        data = path.read_bytes()
        hasher.update(len(name).to_bytes(4, "big"))
        hasher.update(name)
        hasher.update(hashlib.sha256(data).digest())
    return hasher.hexdigest()


def wait_job(state: WorkbenchState, job_id: str, timeout: float = 180) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = state.job(job_id)
        if job["state"] not in {"queued", "running"}:
            return job
        time.sleep(0.05)
    state.cancel(job_id)
    raise TimeoutError("Workbench acceptance render exceeded its time budget.")


def authenticated_playback(state: WorkbenchState, job_id: str, output: Path) -> bytes:
    static = output / "http-fixture"
    static.mkdir()
    (static / "index.html").write_text("Workbench HTTP acceptance", encoding="utf-8")
    server = WorkbenchServer(("127.0.0.1", 0), state, static)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/jobs/{job_id}/video"
    try:
        try:
            urllib.request.urlopen(url, timeout=10).close()
        except urllib.error.HTTPError as error:
            if error.code != 403:
                raise AssertionError("Unauthenticated playback was not forbidden.") from error
        else:
            raise AssertionError("Playback accepted a request without the launch token.")
        request = urllib.request.Request(url, headers={"X-AI-Video-Workbench-Token": state.token})
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.headers.get_content_type() != "video/mp4":
                raise AssertionError("Authenticated playback did not return MP4.")
            if response.headers.get("Access-Control-Allow-Origin") is not None:
                raise AssertionError("Playback unexpectedly enabled CORS.")
            data = response.read()
            if not isinstance(data, bytes):
                raise AssertionError("Authenticated playback did not return binary bytes.")
            return data
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=False)

    source = output / "source"
    shutil.copytree(ROOT / "examples/authoring/brand-cards", source)
    before = tree_fingerprint(source)

    state = WorkbenchState(source)
    try:
        boot = state.bootstrap()
        if boot["mode"] != "authoring" or boot["source_mutation"] is not False:
            raise AssertionError("Workbench bootstrap overstated source ownership.")
        draft = json.loads(json.dumps(boot["document"]))
        draft["variables"]["project_title"]["value"] = "Workbench acceptance"
        checked = state.check(draft)
        if checked.get("valid") is not True:
            raise AssertionError("Workbench draft validation did not pass.")
        preview = state.preview(draft, 0, 0)
        if not preview["image"].startswith("data:image/png;base64,"):
            raise AssertionError("Workbench preview is not an in-memory PNG.")
        archive = output / "draft-production.zip"
        archive.write_bytes(state.export_zip(draft))

        job = wait_job(state, state.start_render(draft))
        if job["state"] != "completed":
            raise AssertionError("Workbench render did not complete: " + json.dumps(job))
        if not job["events"] or job["events"][-1]["stage"] != "complete":
            raise AssertionError("Workbench did not preserve engine progress completion.")
        render = output / job["output_name"]
        verified = verify_output(render, decode=True)
        if verified != job["result"]:
            raise AssertionError("Workbench render receipt changed under deep verification.")
        playback = authenticated_playback(state, job["id"], output)
        if playback != (render / "result" / "video.mp4").read_bytes():
            raise AssertionError("Authenticated playback differs from the verified video bytes.")
        if hashlib.sha256(playback).hexdigest() != verified["files"]["video.mp4"]["sha256"]:
            raise AssertionError("Workbench playback bytes differ from the verified rendered MP4.")
    finally:
        state.close()

    after = tree_fingerprint(source)
    if after != before:
        raise AssertionError("Workbench mutated the opened source project.")

    archive_before = hashlib.sha256(archive.read_bytes()).hexdigest()
    zipped = WorkbenchState(archive)
    try:
        zip_boot = zipped.bootstrap()
        if zip_boot["mode"] != "production":
            raise AssertionError("Production ZIP did not reopen as resolved v2.")
        if zip_boot["document"]["title"] != "Workbench acceptance":
            raise AssertionError("Portable ZIP did not retain the edited Workbench draft.")
        zip_preview = zipped.preview(zip_boot["document"], 0, 0)
        if not zip_preview["image"].startswith("data:image/png;base64,"):
            raise AssertionError("Production ZIP preview failed.")
    finally:
        zipped.close()
    if hashlib.sha256(archive.read_bytes()).hexdigest() != archive_before:
        raise AssertionError("Workbench mutated the opened production ZIP.")

    record = {
        "schema": "ai-video-workbench-acceptance/v1",
        "source_mutated": False,
        "source_sha256": before,
        "draft_title": "Workbench acceptance",
        "validation": checked,
        "preview": {"scene": preview["scene"], "frame": preview["frame"]},
        "render_output": render.name,
        "render_validation": verified["validation"],
        "video_sha256": verified["files"]["video.mp4"]["sha256"],
        "audio_hash": verified["audio_hash"],
        "composited_rgb_sha256": verified["composited_rgb_sha256"],
        "plan_sha256": verified["plan_sha256"],
        "progress_events": len(job["events"]),
        "playback_video_match": True,
        "authenticated_http_playback": True,
        "unauthenticated_playback_forbidden": True,
        "playback_cors_enabled": False,
        "zip_reopen": True,
        "zip_retained_edited_draft": True,
        "zip_source_mutated": False,
    }
    (output / "acceptance.json").write_bytes(canonical(record) + b"\n")
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
