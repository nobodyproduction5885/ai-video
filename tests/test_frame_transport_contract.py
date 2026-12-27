"""Direct CLI transport selection and truthful bounded runtime capability evidence."""

from __future__ import annotations

import inspect
import json
import sys

import pytest
from pydantic import ValidationError

from app.composition import __main__ as cli
from app.composition.capabilities import capabilities
from app.composition.jobs import JobRequest
from app.composition.render import DEFAULT_FRAME_TRANSPORT, MAX_FRAME_BYTES, render_project
from app.media_runtime import MAX_PIPE_FRAME_BYTES, PIPE_QUEUE_FRAMES


@pytest.mark.parametrize("selection", [None, "png", "pipe"])
def test_direct_cli_selects_transport_without_changing_other_render_options(
    tmp_path, monkeypatch, capsys, selection
):
    source, output, stop = (tmp_path / name for name in ("source", "output", "stop"))
    arguments = [
        "ai-video",
        "render",
        str(source),
        str(output),
        "--timeout",
        "19.5",
        "--cancel-file",
        str(stop),
    ]
    if selection is not None:
        arguments += ["--frame-transport", selection]
    calls = []

    def capture(*args, **kwargs):
        calls.append((args, kwargs))
        return {"schema": "ai-video-receipt/v1", "state": "validated"}

    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(cli, "render_project", capture)
    assert cli.main() == 0
    assert calls == [
        (
            (source, output),
            {
                "timeout": 19.5,
                "cancel_file": stop,
                "frame_transport": selection or DEFAULT_FRAME_TRANSPORT,
            },
        )
    ]
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["state"] == "validated"


@pytest.mark.parametrize("selection", ["auto", "PIPE", "png,pipe", ""])
def test_direct_cli_rejects_unknown_transport_before_engine_execution(
    tmp_path, monkeypatch, capsys, selection
):
    output = tmp_path / "must-not-publish"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ai-video",
            "render",
            str(tmp_path / "missing"),
            str(output),
            "--frame-transport",
            selection,
        ],
    )

    def unexpected(*args, **kwargs):
        pytest.fail("An invalid transport reached the engine")

    monkeypatch.setattr(cli, "render_project", unexpected)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert capsys.readouterr().out == ""
    assert not output.exists()


def test_capabilities_report_selected_default_and_separate_transport_budgets():
    assert DEFAULT_FRAME_TRANSPORT == "pipe"
    value = capabilities()
    transport = value["render"]["frame_transport"]
    assert (
        transport["default"]
        == inspect.signature(render_project).parameters["frame_transport"].default
        == DEFAULT_FRAME_TRANSPORT
    )
    assert transport["choices"] == ["png", "pipe"]
    assert transport["option"] == "--frame-transport"
    assert transport["png"]["intermediate_png_frames"] is True
    assert transport["png"]["max_intermediate_frame_bytes"] == MAX_FRAME_BYTES
    assert value["v2"]["limits"]["max_intermediate_frame_bytes"] == MAX_FRAME_BYTES
    pipe = transport["pipe"]
    assert pipe["intermediate_png_frames"] is False
    assert pipe["queue_frames"] == PIPE_QUEUE_FRAMES == 1
    assert pipe["max_frame_bytes"] == MAX_PIPE_FRAME_BYTES == 6_220_800
    assert pipe["max_pending_rgb_frames"] == 3
    assert pipe["max_pending_rgb_bytes"] == 18_662_400
    assert "overlaps" in pipe["progress"]["compositing"]
    assert "drain/finalization" in pipe["progress"]["encoding"]


@pytest.mark.parametrize("selection", ["pipe", "png"])
def test_job_contract_does_not_gain_a_transport_option(tmp_path, selection):
    with pytest.raises(ValidationError):
        JobRequest.model_validate(
            {
                "schema": "ai-video-job-request/v1",
                "operation": "render",
                "source": str(tmp_path / "source"),
                "destination": str(tmp_path / "destination"),
                "options": {"frame_transport": selection},
            }
        )


def test_transport_capabilities_preserve_organization_boundaries():
    value = capabilities()
    for name in (
        "organization_authority",
        "registry_mutation",
        "network_discovery",
        "shared_database_required",
        "daemon",
        "arbitrary_commands",
        "workbench_http_required",
    ):
        assert value["job_envelope"][name] is False
    assert value["workbench"]["public_job_envelope"] is False
    assert value["workbench"]["cloud_required"] is False
