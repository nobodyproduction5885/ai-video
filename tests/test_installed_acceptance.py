"""Offline packaging guardrails; the full installed replay is its own local phase."""

from __future__ import annotations

import ast
import json
import zipfile
from pathlib import Path

import pytest
from scripts import accept_installed as installed


def minimal_source(root):
    (root / "app").mkdir(parents=True)
    (root / "app/__init__.py").write_text("")
    (root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="0.0.0"\n')
    (root / "README.md").write_text("sample")
    return root


def test_package_copy_preserves_source_and_prunes_cache(tmp_path):
    root = minimal_source(tmp_path / "repo")
    (root / "app/__pycache__").mkdir()
    (root / "app/__pycache__/ignored.pyc").write_bytes(b"cache")
    files = installed.packaging_files(root)
    assert set(files) == {"app/__init__.py", "pyproject.toml", "README.md"}
    assert (root / "app/__pycache__/ignored.pyc").read_bytes() == b"cache"


@pytest.mark.parametrize("name", [".env", "private.log", "font.ttf", "font.otf", "font.woff"])
def test_package_copy_refuses_private_or_font_files(tmp_path, name):
    root = minimal_source(tmp_path / "repo")
    (root / "app" / name).write_text("not redistributable")
    with pytest.raises(ValueError):
        installed.packaging_files(root)


def test_package_copy_refuses_symlinks(tmp_path):
    root = minimal_source(tmp_path / "repo")
    try:
        (root / "app/linked.py").symlink_to(root / "app/__init__.py")
    except OSError:
        pytest.skip("OS symlink privilege unavailable")
    with pytest.raises(ValueError):
        installed.packaging_files(root)


def test_source_manifest_identifies_bytes_not_paths(tmp_path):
    assert installed.source_manifest({"app/a.py": b"a"}) != installed.source_manifest(
        {"app/a.py": b"b"}
    )
    assert str(tmp_path) not in json.dumps(installed.source_manifest({"app/a.py": b"a"}))


@pytest.mark.parametrize(
    "case", ["missing", "changed", "extra", "entrypoint", "missing-workbench", "wrong-workbench"]
)
def test_wheel_audit_rejects_wrong_contents(tmp_path, case):
    source = {"app/__init__.py": b'version="x"\n'}
    contents = dict(source)
    contents["example.dist-info/entry_points.txt"] = (
        b"[console_scripts]\nai-video = app.composition.__main__:main\n"
        b"ai-video-workbench = app.workbench.server:main\n"
    )
    if case == "missing":
        contents.pop("app/__init__.py")
    elif case == "changed":
        contents["app/__init__.py"] += b"# tampered"
    elif case == "extra":
        contents["app/extra.py"] = b"extra"
    elif case == "missing-workbench":
        contents["example.dist-info/entry_points.txt"] = (
            b"[console_scripts]\nai-video = app.composition.__main__:main\n"
        )
    elif case == "wrong-workbench":
        contents["example.dist-info/entry_points.txt"] = contents[
            "example.dist-info/entry_points.txt"
        ].replace(b"app.workbench.server:main", b"app.workbench.wrong:main")
    else:
        contents["example.dist-info/entry_points.txt"] = b"wrong"
    wheel = tmp_path / "bad.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    with pytest.raises(ValueError):
        installed.audit_wheel(wheel, source)


def test_wheel_audit_accepts_exact_code(tmp_path):
    source = {"app/__init__.py": b'version="x"\n'}
    path = tmp_path / "valid.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        for name, data in source.items():
            wheel.writestr(name, data)
        wheel.writestr(
            "sample.dist-info/entry_points.txt",
            "[console_scripts]\nai-video = app.composition.__main__:main\n"
            "ai-video-workbench = app.workbench.server:main\n",
        )
    result = installed.audit_wheel(path, source)
    assert result["python_modules"] == 1 and result["sha256"] == installed.digest(path.read_bytes())


def test_installed_prerequisite_failure_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(installed.importlib.util, "find_spec", lambda _: None)
    assert installed.accept(tmp_path / "out", tmp_path / "missing.zip") == 2
    report = json.loads((tmp_path / "out/summary.json").read_bytes())
    assert report["state"] == "blocked"
    assert report["scope"]["fresh_dependency_restore"] is False
    assert not (tmp_path / "out/venv").exists()


def test_installed_typography_prerequisite_failure_is_blocked(tmp_path, monkeypatch):
    original_probe = installed.importlib.util.find_spec
    monkeypatch.setattr(
        installed.importlib.util,
        "find_spec",
        lambda name: None if name == "fontTools" else original_probe(name),
    )
    assert installed.accept(tmp_path / "out", tmp_path / "missing.zip") == 2
    report = json.loads((tmp_path / "out/summary.json").read_bytes())
    assert report["state"] == "blocked" and "fontTools" in report["reason"]
    assert not (tmp_path / "out/source").exists()


def test_installed_refuses_existing_or_checkout_output(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "owned").write_text("preserved")
    with pytest.raises(FileExistsError):
        installed.accept(existing, tmp_path / "missing")
    assert (existing / "owned").read_text() == "preserved"
    with pytest.raises(ValueError):
        installed.accept(installed.ROOT / "unsafe-output", tmp_path / "missing")


def test_package_source_limits_fail_closed(tmp_path, monkeypatch):
    root = minimal_source(tmp_path / "repo")
    monkeypatch.setattr(installed, "MAX_SOURCE_BYTES", 1)
    with pytest.raises(ValueError):
        installed.packaging_files(root)


def test_external_job_consumer_is_standard_library_only():
    path = installed.ROOT / "scripts/accept_job_envelope.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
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
        "os",
        "re",
        "shutil",
        "subprocess",
        "sys",
        "pathlib",
    }
    assert not imports.intersection({"app", "scripts", "pydantic"})


@pytest.mark.parametrize("defect", ["hash", "status", "exit", "extra-json", "failed-result"])
def test_external_job_consumer_rejects_invalid_results(defect):
    from scripts.accept_job_envelope import canonical, digest, inspect_result

    request = {"operation": "check-compile"}
    receipt = {"plan_sha256": "a" * 64, "audio_mix": None}
    result = {
        "schema": "ai-video-job-result/v1",
        "operation": "check-compile",
        "request_sha256": digest(canonical(request)),
        "engine_source_sha256": "c" * 64,
        "input_sha256": "d" * 64,
        "status": "succeeded",
        "result": receipt,
        "result_sha256": digest(canonical(receipt)),
    }
    assert inspect_result(canonical(result), request, 0, "succeeded") == result
    status, code = "succeeded", 0
    if defect == "hash":
        result["result_sha256"] = "0" * 64
    elif defect == "status":
        result["status"] = "failed"
    elif defect == "exit":
        code = 1
    elif defect == "failed-result":
        status, code = "failed", 1
        result.update(status="failed", failure={"code": "input-invalid", "message": "Rejected"})
    data = canonical(result) + (b"\n{}" if defect == "extra-json" else b"")
    with pytest.raises(ValueError):
        inspect_result(data, request, code, status)


@pytest.mark.parametrize("difference", [None, "semantic_results", "engine_source_sha256", "state"])
def test_installed_job_consumer_requires_source_agreement(tmp_path, monkeypatch, difference):
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/accept_job_envelope.py").write_text("# standard library consumer\n")
    monkeypatch.setattr(installed, "ROOT", root)
    output = tmp_path / "evidence"
    detached = output / "detached"
    detached.mkdir(parents=True)
    baseline = {
        "state": "passed",
        "checks": [{"status": "PASS"}],
        "semantic_results": {"compile": {"result_sha256": "a" * 64}},
        "engine_source_sha256": "b" * 64,
        "video_sha256": "c" * 64,
        "composited_rgb_sha256": "d" * 64,
        "plan_sha256": "e" * 64,
    }
    commands = []

    def checked(name, command, cwd):
        commands.append(command)
        assert cwd == detached
        destination = Path(command[command.index("--output") + 1])
        destination.mkdir()
        report = dict(baseline)
        if name == "installed-job-envelope" and difference:
            report[difference] = "different"
        (destination / "summary.json").write_text(json.dumps(report))
        return output / (name + ".log")

    console = output / "venv/ai-video.exe"
    python = output / "venv/python.exe"
    if difference:
        with pytest.raises(ValueError):
            installed.accept_job_envelope(checked, console, python, detached, output)
    else:
        report = installed.accept_job_envelope(checked, console, python, detached, output)
        assert report["same_semantic_inputs_and_results"] is True
        assert report["consumer_engine_imports"] is False
        assert commands[1][:3] == [python, "-I", detached / "external-job-consumer.py"]
        assert commands[1][-2:] == ["--console", console]


@pytest.mark.parametrize(
    ("ready", "code", "expected"),
    [(True, 0, True), (False, 1, False), (True, 1, None), ("yes", 0, None)],
)
def test_consumer_readiness_uses_public_cli_without_path_media(
    tmp_path, monkeypatch, ready, code, expected
):
    import sys

    from scripts.accept_job_envelope import media_ready

    script = tmp_path / "local console.py"
    script.write_text(
        "import json,sys\n"
        "assert sys.argv[1:] == ['doctor']\n"
        + "print("
        + repr(json.dumps({"tools_ready": ready}))
        + ")\n"
        + "raise SystemExit("
        + str(code)
        + ")\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", "")
    command = [sys.executable, str(script)]
    if expected is None:
        with pytest.raises(ValueError, match="readiness"):
            media_ready(command, tmp_path, tmp_path)
    else:
        assert media_ready(command, tmp_path, tmp_path) is expected
    assert (tmp_path / "media-doctor.json").is_file()
