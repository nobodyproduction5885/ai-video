"""Local runner regressions and opt-in machine interfaces; no hosted services."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_runner_checks_final_log_size(tmp_path, monkeypatch):
    from scripts import validate_local as runner

    class FinishedWriter:
        def __init__(self, command, **kwargs):
            kwargs["stdout"].truncate(64 * 1024 * 1024 + 1)
            self.returncode = 0
            self.pid = 1

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", FinishedWriter)
    # Avoid sending any signal from the fake child used for this file-size regression.
    if hasattr(runner, "_stop_owned_process"):
        monkeypatch.setattr(runner, "_stop_owned_process", lambda process: None)
    result = runner.run_check("log-overflow", [sys.executable, "-c", "pass"], tmp_path)
    assert result["status"] == "FAIL"
    assert "log budget" in result["reason"]


@pytest.mark.parametrize("value", [True, 0, -1, float("nan"), float("inf"), 3601])
def test_runner_rejects_invalid_timeout(tmp_path, value):
    from scripts.validate_local import run_check

    with pytest.raises(ValueError):
        run_check("bad-budget", [sys.executable, "-c", "pass"], tmp_path, timeout=value)
    assert not list(tmp_path.iterdir())


def test_runner_rejects_log_path_escape(tmp_path):
    from scripts.validate_local import run_check

    output = tmp_path / "output"
    output.mkdir()
    with pytest.raises(ValueError):
        run_check("../escape", [sys.executable, "-c", "print(1)"], output)
    assert not (tmp_path / "escape.log").exists()


def test_runner_nested_missing_module_is_blocked(tmp_path):
    from scripts.validate_local import run_check

    result = run_check(
        "missing", [sys.executable, "-c", "pass"], tmp_path, module="ai_video_absent_parent.child"
    )
    assert result["status"] == "BLOCKED"
    assert not list(tmp_path.iterdir())


def test_runner_records_fingerprint_failure(tmp_path, monkeypatch):
    from scripts import validate_local as runner

    output = tmp_path / "evidence"
    monkeypatch.setattr(
        sys, "argv", ["validate_local", "--output", str(output), "--phase", "policy"]
    )

    def fail(_):
        raise OSError("synthetic unreadable source")

    monkeypatch.setattr(runner, "source_state", fail)
    assert runner.main() == 1
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["state"] == "failed"
    assert any(c["check"] == "source-before" and c["status"] == "FAIL" for c in summary["checks"])


def test_runner_source_rejects_directory_symlinks(tmp_path):
    from scripts.validate_local import source_state

    source = tmp_path / "repo"
    source.mkdir()
    other = tmp_path / "outside"
    other.mkdir()
    try:
        (source / "linked").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(ValueError, match="link"):
        source_state(source)


def test_runner_source_rejects_broken_links(tmp_path):
    from scripts.validate_local import source_state

    try:
        (tmp_path / "broken").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(ValueError, match="link"):
        source_state(tmp_path)


def test_runner_policy_rejects_broken_workflow_links(tmp_path):
    from scripts.validate_local import policy_errors

    directory = tmp_path / ".github/workflows"
    directory.mkdir(parents=True)
    try:
        (directory / "ci.yml").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    assert policy_errors(tmp_path)


def test_runner_reports_failed_check_not_missing_executable(tmp_path, monkeypatch):
    from scripts import validate_local as runner

    def no_permissions(*args, **kwargs):
        raise PermissionError("Cannot create validation log")

    monkeypatch.setattr(
        sys, "argv", ["validate_local", "--output", str(tmp_path / "result"), "--phase", "tests"]
    )
    monkeypatch.setattr(runner, "run_check", no_permissions)
    assert runner.main() == 1
    summary = json.loads((tmp_path / "result/summary.json").read_bytes())
    assert any(c["check"] == "tests" and c["status"] == "FAIL" for c in summary["checks"])


def test_runner_original_nonzero_exit_and_missing_tool(tmp_path):
    from scripts.validate_local import run_check

    failed = run_check(
        "exit-code", [sys.executable, "-c", 'print("expected"); raise SystemExit(7)'], tmp_path
    )
    assert failed["status"] == "FAIL" and failed["exit_code"] == 7
    assert "expected" in (tmp_path / "exit-code.log").read_text()
    blocked = run_check(
        "absent", [sys.executable, "-c", "pass"], tmp_path, module="ai_video_no_such_module"
    )
    assert blocked["status"] == "BLOCKED"


def test_workbench_missing_executable_is_reported(tmp_path, monkeypatch):
    from scripts import check_workbench_toolchain as toolchain
    from scripts.validate_local import run_check

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SystemExit, match="executable unavailable: ai_video_absent_tool"):
        toolchain._version(["ai_video_absent_tool", "--version"])
    result = run_check("missing-executable", ["ai_video_absent_tool", "--version"], tmp_path)
    assert result["status"] == "BLOCKED"
    assert "exit_code" not in result
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command shim resolution")
def test_workbench_resolves_windows_command_shim(tmp_path, monkeypatch):
    from scripts import check_workbench_toolchain as toolchain
    from scripts.validate_local import run_check

    tools = tmp_path / "tools with spaces"
    tools.mkdir()
    shim = tools / "ai-video-tool.cmd"
    shim.write_text('@echo off\nif "%~1"=="--version" echo 10.24.0\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ.get("PATH", ""))
    assert toolchain._version(["ai-video-tool", "--version"]) == "10.24.0"
    result = run_check("command-shim", ["ai-video-tool", "--version"], tmp_path)
    assert result["status"] == "PASS"
    assert result["exit_code"] == 0
    assert (tmp_path / "command-shim.log").read_text().strip() == "10.24.0"


def test_workbench_generated_files_are_not_source(tmp_path):
    from scripts.validate_local import source_state

    workbench = tmp_path / "workbench"
    workbench.mkdir()
    lock = workbench / "pnpm-lock.yaml"
    lock.write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    source = workbench / "app.tsx"
    source.write_text("export const title = 'source';\n", encoding="utf-8")
    before = source_state(tmp_path)
    for generated in ("node_modules", ".vite", "dist"):
        directory = workbench / generated
        directory.mkdir()
        (directory / "generated.js").write_text("generated", encoding="utf-8")
    assert source_state(tmp_path) == before
    lock.write_text("lockfileVersion: '9.0'\n# changed\n", encoding="utf-8")
    changed_lock = source_state(tmp_path)
    assert changed_lock["source_sha256"] != before["source_sha256"]
    source.write_text("export const title = 'changed';\n", encoding="utf-8")
    assert source_state(tmp_path)["source_sha256"] != changed_lock["source_sha256"]


def test_runner_original_timeout(tmp_path):
    from scripts.validate_local import run_check

    result = run_check(
        "timeout", [sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, timeout=0.1
    )
    assert result["status"] == "FAIL" and "time budget" in result["reason"]


def test_runner_counts_real_junit_cases(tmp_path):
    from scripts.validate_local import test_counts

    path = tmp_path / "tests.xml"
    path.write_text(
        "<testsuites><testsuite><testcase/><testcase><skipped/></testcase>"
        "<testcase><failure/></testcase><testcase><error/></testcase></testsuite></testsuites>"
    )
    assert test_counts(path) == {
        "collected": 4,
        "passed": 1,
        "skipped": 1,
        "failures": 1,
        "errors": 1,
    }


def test_runner_all_skips_are_not_acceptance(tmp_path, monkeypatch):
    from scripts import validate_local as runner

    output = tmp_path / "out"
    monkeypatch.setattr(
        sys, "argv", ["validate_local", "--output", str(output), "--phase", "tests"]
    )

    def skipped(*args, **kwargs):
        (output / "tests.xml").write_text(
            "<testsuites><testsuite><testcase><skipped/></testcase></testsuite></testsuites>"
        )
        return {"check": "tests", "status": "PASS", "exit_code": 0}

    monkeypatch.setattr(runner, "run_check", skipped)
    assert runner.main() == 1
    report = json.loads((output / "summary.json").read_bytes())
    assert report["state"] == "blocked"
    assert report["skipped_tests"] == 1


def test_runner_does_not_accept_success_without_test_results(tmp_path, monkeypatch):
    from scripts import validate_local as runner

    output = tmp_path / "out"
    monkeypatch.setattr(
        sys, "argv", ["validate_local", "--output", str(output), "--phase", "tests"]
    )
    monkeypatch.setattr(
        runner, "run_check", lambda *a, **k: {"check": "tests", "status": "PASS", "exit_code": 0}
    )
    assert runner.main() == 1
    assert json.loads((output / "summary.json").read_bytes())["state"] == "failed"


def test_runner_installed_phase_keeps_old_phases_and_static_gates(tmp_path):
    from scripts.validate_local import PHASES, commands

    assert {
        "policy",
        "contracts",
        "tests",
        "lint",
        "format",
        "types",
        "workbench",
        "productions",
        "job-envelope",
        "scene-iteration",
        "installed",
    } == set(PHASES)
    assert [name for name, _, _ in commands("productions", tmp_path, [])] == [
        "production-character",
        "production-presentation",
        "production-diagram",
        "production-authoring-brand-cards",
        "production-authoring-metric-grid",
        "production-authoring-photo-story",
        "production-audio-mix",
        "production-footage",
    ]
    assert "accept_installed.py" in " ".join(commands("installed", tmp_path, [])[0][1])
    job_commands = commands("job-envelope", tmp_path, [])
    assert [name for name, _, _ in job_commands] == ["job-envelope-external-consumer"]
    assert "accept_job_envelope.py" in " ".join(job_commands[0][1])
    scene_commands = commands("scene-iteration", tmp_path, [])
    assert [name for name, _, _ in scene_commands] == ["scene-iteration"]
    assert "accept_scene_iteration.py" in " ".join(scene_commands[0][1])
    assert [name for name, _, _ in commands("workbench", tmp_path, [])] == [
        "workbench-node",
        "workbench-pnpm",
        "workbench-toolchain",
        "workbench-test",
        "workbench-build",
    ]
    for phase in ("lint", "format", "types"):
        assert commands(phase, tmp_path, [])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process group lifecycle assertion")
def test_runner_exited_parent_does_not_leak_children(tmp_path):
    from scripts.validate_local import run_check

    code = (
        'import subprocess,sys; p=subprocess.Popen([sys.executable,"-c",'
        '"import time;time.sleep(60)"]); print(p.pid,flush=True)'
    )
    result = run_check("descendants", [sys.executable, "-c", code], tmp_path, timeout=5)
    assert result["status"] == "FAIL" and "descendant" in result["reason"]
    pid = int((tmp_path / "descendants.log").read_text().strip())
    import time

    status = Path(f"/proc/{pid}/status")
    deadline = time.monotonic() + 1
    while status.exists() and time.monotonic() < deadline:
        try:
            if "State:\tZ" in status.read_text():
                break
        except FileNotFoundError:
            break
        time.sleep(0.01)
    if status.exists():
        assert "State:\tZ" in status.read_text()


def _production(tmp_path):
    from app.composition.authoring import new_production

    root = tmp_path / "project"
    new_production(root, frames=24, fps=12, width=160, height=90)
    path = root / "project.json"
    data = json.loads(path.read_bytes())
    data["scenes"][0]["layers"] = [
        {
            "id": "box",
            "source": {"type": "rectangle", "fill": "#44BB88"},
            "transform": {"width": 0.25, "height": 0.5},
            "keyframes": [{"frame": 0, "x": 0.0}, {"frame": 23, "x": 0.5}],
        }
    ]
    path.write_text(json.dumps(data))
    return root


@pytest.fixture
def media():
    from app.media_runtime import runtime_status

    if not runtime_status()["tools_ready"]:
        if os.environ.get("AI_VIDEO_REQUIRE_MEDIA") == "1":
            pytest.fail("Required FFmpeg/FFprobe tools unavailable")
        pytest.skip("Real media tools are required")


def test_capabilities_match_active_schema():
    from app.composition import __version__
    from app.composition.capabilities import capabilities
    from app.composition.rules import Production

    result = capabilities()
    schema = Production.model_json_schema(by_alias=True)
    assert result["engine_version"] == __version__
    assert result["v2"]["layer_sources"] == sorted(
        schema["$defs"]["RuleLayer"]["properties"]["source"]["discriminator"]["mapping"]
    )
    assert result["v2"]["fit"] == ["contain", "cover", "stretch"]
    assert result["v2"]["limits"]["max_scenes"] == schema["properties"]["scenes"]["maxItems"]
    assert result["progress"]["stream"] == "stderr"
    assert result == json.loads(json.dumps(result))


def test_progress_contexts_are_nested_and_isolated():
    from app.composition.progress import emit_progress, progress_to

    outer, inner = [], []
    with progress_to(outer.append):
        emit_progress("render", "validating")
        with progress_to(inner.append):
            emit_progress("delivery", "validating")
        emit_progress("render", "complete")
    emit_progress("render", "failed")
    assert [e["sequence"] for e in outer] == [1, 2]
    assert [e["sequence"] for e in inner] == [1]


def test_progress_failing_observer_does_not_abort(tmp_path, media):
    from app.composition.progress import progress_to
    from app.composition.render import render_project, verify_output

    source = _production(tmp_path)

    def broken(_):
        raise OSError("closed monitoring pipe")

    with progress_to(broken):
        result = render_project(source, tmp_path / "output")
    assert verify_output(tmp_path / "output", decode=True) == result


def test_progress_jsonl_and_unchanged_video(tmp_path, media):
    from app.composition.progress import jsonl_sink, progress_to
    from app.composition.render import render_project

    source = _production(tmp_path)
    ordinary = render_project(source, tmp_path / "ordinary")
    stream = io.StringIO()
    with progress_to(jsonl_sink(stream)):
        observed = render_project(source, tmp_path / "observed")
    assert ordinary["files"]["video.mp4"] == observed["files"]["video.mp4"]
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    frames = [e["completed_frames"] for e in events if e["stage"] == "compositing"]
    assert frames == [0, 12, 24]
    assert events[-1]["stage"] == "complete"
    assert str(tmp_path) not in stream.getvalue()


def test_cli_progress_does_not_mix_final_stdout(tmp_path, media):
    source = _production(tmp_path)
    root = Path(__file__).resolve().parents[1]
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.composition",
            "deliver",
            str(source),
            str(tmp_path / "delivery"),
            "--progress",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["state"] == "complete"
    events = [json.loads(line) for line in process.stderr.splitlines()]
    assert events[-1]["operation"] == "delivery" and events[-1]["stage"] == "complete"
    assert any(e["operation"] == "render" and e["stage"] == "encoding" for e in events)
    assert all(e["schema"] == "ai-video-progress/v1" for e in events)


def test_cli_progress_failure_is_not_completion(tmp_path):
    root = Path(__file__).resolve().parents[1]
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.composition",
            "render",
            str(tmp_path / "missing"),
            str(tmp_path / "output"),
            "--progress",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert process.returncode == 1 and process.stdout == ""
    events = [json.loads(line) for line in process.stderr.splitlines()]
    assert events[-1]["stage"] == "failed" and events[-1]["operation"] == "command"
    assert not any(e["stage"] == "complete" for e in events)
    assert not (tmp_path / "output").exists()


def test_cli_progress_cancellation_is_not_completion(tmp_path):
    root = Path(__file__).resolve().parents[1]
    stop = tmp_path / "STOP"
    stop.touch()
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.composition",
            "render",
            str(tmp_path / "missing"),
            str(tmp_path / "output"),
            "--progress",
            "--cancel-file",
            str(stop),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert process.returncode == 130 and process.stdout == ""
    events = [json.loads(line) for line in process.stderr.splitlines()]
    assert events[-1]["stage"] == "cancelled"
    assert not (tmp_path / "output").exists()


def test_progress_not_emitted_by_default(tmp_path, media):
    source = _production(tmp_path)
    root = Path(__file__).resolve().parents[1]
    process = subprocess.run(
        [sys.executable, "-m", "app.composition", "render", str(source), str(tmp_path / "output")],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0 and process.stderr == ""
    assert json.loads(process.stdout)["state"] == "validated"


def test_new_runtime_modules_are_fingerprinted():
    from app.composition.identity import ENGINE_FILES, engine_identity

    assert {"composition/progress.py", "composition/capabilities.py"} <= set(ENGINE_FILES)
    identity = engine_identity()
    assert identity["files"]["composition/progress.py"]
    assert identity["files"]["composition/capabilities.py"]


@pytest.mark.parametrize("shape", ["rectangle", "ellipse", "line", "arrow"])
def test_raw_shape_defaults_normalize_idempotently(tmp_path, shape):
    from app.composition.bundles import validate_files

    source = _production(tmp_path)
    raw = json.loads((source / "project.json").read_bytes())
    raw["scenes"][0]["layers"][0]["source"] = {"type": shape}
    first = validate_files({"project.json": json.dumps(raw).encode()})
    second = validate_files(first.files())
    assert first.plan.encoded() == second.plan.encoded()
    assert type(first.plan.scenes[0].layers[0].source.radius) is float


def test_omitted_audio_gain_normalizes_idempotently(tmp_path):
    import wave

    from app.composition.bundles import validate_files

    raw = json.loads((_production(tmp_path) / "project.json").read_bytes())
    raw["audio"] = {"path": "cue.wav"}
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)
    first = validate_files({"project.json": json.dumps(raw).encode(), "cue.wav": stream.getvalue()})
    assert first.plan.encoded() == validate_files(first.files()).plan.encoded()


def test_automation_contract_snapshots_and_shipped_variations():
    from scripts.check_automation_contract import main

    main()


@pytest.mark.parametrize(
    "drift", ["capabilities-v1.json", "footage-v1.schema.json", "authoring-v4.schema.json"]
)
def test_automation_contract_drift_fails_without_rewriting(tmp_path, monkeypatch, drift):
    from scripts import check_automation_contract as checker

    from app.composition.audio_compile import audio_authoring_schema
    from app.composition.audio_types import AudioTimeline
    from app.composition.capabilities import capabilities
    from app.composition.compiler import AuthoringProject
    from app.composition.footage_compile import footage_authoring_schema
    from app.composition.footage_types import FootageClip
    from app.composition.packages import canonical
    from app.composition.rules import Production
    from app.composition.variants import ProductionVariation

    folder = tmp_path / "contracts"
    folder.mkdir()
    files = {
        "project-v2.schema.json": Production.model_json_schema(by_alias=True),
        "variation-v1.schema.json": ProductionVariation.model_json_schema(by_alias=True),
        "authoring-v1.schema.json": AuthoringProject.model_json_schema(by_alias=True),
        "audio-timeline-v1.schema.json": AudioTimeline.model_json_schema(by_alias=True),
        "authoring-v3.schema.json": audio_authoring_schema(),
        "footage-v1.schema.json": FootageClip.model_json_schema(by_alias=True),
        "authoring-v4.schema.json": footage_authoring_schema(),
        "capabilities-v1.json": capabilities(),
    }
    for name, value in files.items():
        (folder / name).write_bytes(canonical(value) + b"\n")
    (folder / drift).write_bytes(b"{}\n")
    monkeypatch.setattr(checker, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="contract drift"):
        checker.main()
    assert (folder / drift).read_bytes() == b"{}\n"
