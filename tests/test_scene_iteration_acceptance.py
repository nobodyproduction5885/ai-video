"""The scene qualification consumer must measure truthfully and stay outside the engine."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from scripts import accept_installed as installed, accept_scene_iteration as acceptance


def test_scene_consumer_uses_only_standard_library_and_public_cli():
    tree = ast.parse(Path(acceptance.__file__).read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports <= {
        "__future__",
        "argparse",
        "hashlib",
        "json",
        "math",
        "os",
        "platform",
        "shutil",
        "stat",
        "subprocess",
        "sys",
        "time",
        "pathlib",
        "statistics",
    }
    assert not imports.intersection({"app", "scripts", "PIL", "pydantic"})


@pytest.mark.parametrize(
    ("cold", "warm", "gate"),
    [
        ([4.0, 10.0, 6.0], [2.0, 3.0, 2.5], "PASS"),
        ([4.0] * 3, [2.0] * 3, "PASS"),
        ([4.0] * 3, [2.01] * 3, "FAIL"),
    ],
)
def test_scene_gate_uses_medians_without_rounding_the_threshold(cold, warm, gate):
    report = acceptance.timing_summary(cold, warm, True)
    assert report["gate"] == gate
    assert report["cold_seconds"] == cold
    assert report["warm_seconds"] == warm
    assert (
        report["warm_improvement_percent"]
        == (1 - report["warm_median_seconds"] / report["cold_median_seconds"]) * 100
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0, -1])
def test_scene_gate_rejects_invalid_wall_times(bad):
    with pytest.raises(ValueError, match="finite and positive"):
        acceptance.timing_summary([bad], [1.0], True)


def test_installed_smoke_never_claims_measured_promotion():
    report = acceptance.timing_summary([10.0], [0.1], False)
    assert report["gate"] == "not-run"
    assert report["scope"] == "installed semantic smoke"


@pytest.mark.parametrize("defect", [None, "video", "artifact", "cache-key", "budget", "purpose"])
def test_scene_consumer_checks_public_hashes_and_budget(defect):
    video = b"bounded video bytes"
    binding = {"schema": "ai-video-scene-key/v1", "revision": 1}
    content = {
        "key_material": binding,
        "cache_key": acceptance.digest(acceptance.canonical(binding)),
        "scene_semantic_sha256": "a" * 64,
        "composited_rgb_sha256": "b" * 64,
        "audio_hash": None,
        "video": {"sha256": acceptance.digest(video), "size": len(video)},
        "validation": {"full_decode": "passed"},
    }
    receipt = {
        **content,
        "artifact_sha256": acceptance.digest(acceptance.canonical(content)),
        "schema": "ai-video-scene-artifact/v1",
        "state": "verified",
        "purpose": "iteration-review",
        "cache": {"status": "hit", "reason": "hit", "bytes": 1000, "max_bytes": 2000},
    }
    if defect == "video":
        video += b"changed"
    elif defect == "artifact":
        receipt["artifact_sha256"] = "0" * 64
    elif defect == "cache-key":
        receipt["cache_key"] = "0" * 64
    elif defect == "budget":
        receipt["cache"]["bytes"] = 2001
    elif defect == "purpose":
        receipt["purpose"] = "production-delivery"
    if defect:
        with pytest.raises(ValueError):
            acceptance.inspect_scene(receipt, video, "hit")
    else:
        acceptance.inspect_scene(receipt, video, "hit")


def test_consumer_refuses_existing_evidence_without_touching_it(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "existing"
    output.mkdir()
    sentinel = output / "keep"
    sentinel.write_bytes(b"untouched")
    with pytest.raises(FileExistsError):
        acceptance.accept(output, source, ["not-run"], smoke=True)
    assert sentinel.read_bytes() == b"untouched"


def test_consumer_regular_copy_is_exact_and_bounded(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "project.json").write_bytes(b'{"ordinary":"json"}')
    before = acceptance.inventory(source)
    acceptance.copy_source(source, tmp_path / "copy")
    assert acceptance.inventory(tmp_path / "copy") == before
    monkeypatch.setattr(acceptance, "MAX_BYTES", 2)
    with pytest.raises(ValueError, match="copy budget"):
        acceptance.copy_source(source, tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()


def test_measured_consumer_refuses_nonrepresentative_fixture(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "project.json").write_text(json.dumps(acceptance.smoke_project()))
    with pytest.raises(ValueError, match="720p character"):
        acceptance.prepare_source(source, tmp_path / "copy", smoke=False)


@pytest.mark.parametrize(
    "difference", [None, "semantic_results", "engine_source_sha256", "state", "source_unchanged"]
)
def test_installed_scene_consumer_requires_source_agreement(tmp_path, monkeypatch, difference):
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/accept_scene_iteration.py").write_text("# standard library consumer\n")
    fixture = root / "examples/rules/character"
    fixture.mkdir(parents=True)
    (fixture / "project.json").write_bytes(b"{}")
    monkeypatch.setattr(installed, "ROOT", root)
    output = tmp_path / "evidence"
    detached = output / "detached"
    detached.mkdir(parents=True)
    baseline = {
        "state": "passed",
        "checks": [{"status": "PASS"}],
        "semantic_results": {"cold-warm": {"artifact_sha256": "a" * 64}},
        "engine_source_sha256": "b" * 64,
        "source_unchanged": True,
    }
    commands = []

    def checked(name, command, cwd):
        commands.append(command)
        assert cwd == detached
        destination = Path(command[command.index("--output") + 1])
        destination.mkdir()
        report = dict(baseline)
        if name == "installed-scene-iteration" and difference:
            report[difference] = "different"
        (destination / "summary.json").write_text(json.dumps(report))
        return output / (name + ".log")

    console = output / "venv/ai-video.exe"
    python = output / "venv/python.exe"
    if difference:
        with pytest.raises(ValueError, match="exact semantics"):
            installed.accept_scene_iteration(checked, console, python, detached, output)
    else:
        report = installed.accept_scene_iteration(checked, console, python, detached, output)
        assert report["same_semantic_inputs_and_results"] is True
        assert report["consumer_engine_imports"] is False
        assert commands[1][:3] == [python, "-I", detached / "external-scene-consumer.py"]
        assert commands[1][-2:] == ["--console", console]
        assert "--smoke" in commands[0] and "--smoke" in commands[1]
