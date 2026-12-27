"""Source exclusion and ordinary Windows junction coverage for the public envelope."""

from __future__ import annotations

import io
import shutil
import sys
import wave
from pathlib import Path

import pytest

from app.composition import jobs
from app.composition.bundles import pack_production
from app.composition.packages import canonical, digest


ROOT = Path(__file__).resolve().parents[1]


def request(operation, source, destination=None, **fields):
    value = {
        "schema": "ai-video-job-request/v1",
        "operation": operation,
        "source": str(source),
        "options": {},
        **fields,
    }
    if destination is not None:
        value["destination"] = str(destination)
    return jobs.JobRequest.model_validate(value)


@pytest.mark.parametrize("operation", ["compile", "render", "deliver"])
def test_explicit_json_input_cannot_publish_inside_its_source_project(tmp_path, operation):
    fixture = "authoring/brand-cards" if operation == "compile" else "rules/presentation"
    source = tmp_path / "source"
    shutil.copytree(ROOT / "examples" / fixture, source)
    before = {
        path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()
    }
    name = "authoring.json" if operation == "compile" else "project.json"
    destination = source / "nested output"
    result = jobs.execute_job(request(operation, source / name, destination))
    assert result.status == "failed"
    assert result.failure.code == "destination-invalid"
    assert result.result is result.result_sha256 is result.destination is None
    assert not destination.exists()
    assert before == {
        path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
def test_verify_output_rejects_nested_result_junction_before_engine(tmp_path, monkeypatch):
    import _winapi

    source = tmp_path / "render"
    source.mkdir()
    (source / "job.json").write_bytes(canonical({"state": "complete"}))
    target = tmp_path / "outside result"
    target.mkdir()
    sentinel = target / "preserve.bin"
    sentinel.write_bytes(b"private result target unchanged")
    junction = source / "result"
    _winapi.CreateJunction(str(target), str(junction))

    def forbidden(*args, **kwargs):
        pytest.fail("The engine must not inspect a junction-controlled result directory.")

    monkeypatch.setattr(jobs, "verify_output", forbidden)
    try:
        result = jobs.execute_job(request("verify-output", source))
        assert result.status == "failed"
        assert result.failure.code == "verification-failed"
        assert result.input_sha256 is result.result is result.result_sha256 is None
        assert sentinel.read_bytes() == b"private result target unchanged"
        assert list(target.iterdir()) == [sentinel]
    finally:
        junction.rmdir()  # Remove only the owned junction entry, never its target.


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
def test_legacy_render_rejects_source_audio_junction_without_publishing(tmp_path):
    import _winapi

    source = tmp_path / "legacy project"
    source.mkdir()
    target = tmp_path / "outside media"
    target.mkdir()
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\0" * 160)
    audio = data.getvalue()
    sha256 = digest(audio)
    media = target / (sha256 + ".wav")
    media.write_bytes(audio)
    plan = canonical(
        {
            "schema": "ai-video-project/v1",
            "title": "Legacy source junction",
            "width": 160,
            "height": 90,
            "fps": 12,
            "assets": {},
            "audio": {"hash": sha256},
            "scenes": [{"frames": 12, "color": "#123456"}],
        }
    )
    (source / "project.json").write_bytes(plan)
    destination = tmp_path / "unpublished"
    junction = source / "media"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        result = jobs.execute_job(
            request("render", source, destination, expected_input_sha256="0" * 64)
        )
        assert result.status == "failed"
        assert result.failure.code == "input-invalid"
        assert result.input_sha256 is None
        assert not destination.exists()
        assert (source / "project.json").read_bytes() == plan
        assert media.read_bytes() == audio
    finally:
        junction.rmdir()  # Remove only the owned junction entry, never its target.


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ordinary directory junction API")
def test_self_contained_zip_does_not_inspect_adjacent_unselected_media(tmp_path):
    import _winapi

    source = tmp_path / "production.zip"
    pack_production(ROOT / "examples/rules/presentation", source)
    original = source.read_bytes()
    target = tmp_path / "outside adjacent media"
    target.mkdir()
    sentinel = target / "preserve.bin"
    sentinel.write_bytes(b"unselected adjacent media")
    junction = tmp_path / "media"
    _winapi.CreateJunction(str(target), str(junction))
    destination = tmp_path / "unpublished"
    try:
        result = jobs.execute_job(
            request("render", source, destination, expected_input_sha256="0" * 64)
        )
        assert result.status == "failed"
        assert result.failure.code == "input-mismatch"
        assert result.input_sha256 is not None
        assert not destination.exists()
        assert source.read_bytes() == original
        assert sentinel.read_bytes() == b"unselected adjacent media"
    finally:
        junction.rmdir()  # Remove only the owned junction entry, never its target.
