"""Windows package automation, external data and relocation; browser evidence stays separate.

Every production command runs a full-path package launcher or the bundled Python.
The controlling Python is build/acceptance tooling, never an application dependency.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.build_windows_package import PROBE, isolated_environment  # noqa: E402
from scripts.validate_local import _stop_owned_process, source_state  # noqa: E402

from app.windows_package import (  # noqa: E402
    MANIFEST,
    canonical,
    digest,
    extract_zip,
    file_hash,
    plain_path,
    read_json,
    tree_files,
    verify_package,
)


def fingerprint(root: Path) -> str:
    return digest(canonical({name: file_hash(path) for name, path in tree_files(root).items()}))


def compare_semantics(first: dict, second: dict) -> dict:
    matches = {
        key: first[key] == second[key]
        for key in ("plan_sha256", "composited_rgb_sha256", "audio_hash")
    }
    if not all(matches.values()):
        raise ValueError("Same-toolchain plan/RGB/audio replay differs.")
    return {
        **matches,
        "mp4_bytes_equal": first["files"]["video.mp4"] == second["files"]["video.mp4"],
    }


def extract_candidate(archive: Path, parent: Path, *, external_media: bool = False) -> Path:
    extract_zip(archive, parent)
    children = list(parent.iterdir())
    if len(children) != 1 or not children[0].is_dir():
        raise ValueError("Package archive must have one versioned root.")
    root = children[0]
    from app import windows_external_package as external

    verified = (external.verify_package if external_media else verify_package)(root)
    expected_name = (
        external.package_name(verified["version"])
        if external_media
        else "ai-video-" + verified["version"] + "-windows-x64"
    )
    if root.name != expected_name:
        raise ValueError("Package root name differs from its version.")
    return root


class Runner:
    def __init__(self, output: Path, root: Path, report: dict):
        self.output, self.root, self.report = output, root, report
        self.cwd = output / "external working directory"
        self.cwd.mkdir()
        temporary = output / "external temporary data"
        temporary.mkdir()
        self.env = isolated_environment(temporary, root / "media")

    def save(self):
        (self.output / "summary.json").write_bytes(canonical(self.report))

    def invoke(self, name: str, command, *, expected: int = 0, timeout: int = 1200) -> bytes:
        started = time.perf_counter()
        log = self.output / (name + ".stdout")
        errors = self.output / (name + ".stderr")
        with log.open("xb") as stdout, errors.open("xb") as stderr:
            process = subprocess.Popen(
                [str(x) for x in command],
                cwd=self.cwd,
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            reason = None
            try:
                while process.poll() is None:
                    if time.perf_counter() - started > timeout:
                        reason = "Acceptance process exceeded its deadline."
                        break
                    if (
                        max(os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size)
                        > 32 * 1024**2
                    ):
                        reason = "Acceptance log budget exceeded."
                        break
                    time.sleep(0.05)
            finally:
                _stop_owned_process(process)
        passed = reason is None and process.returncode == expected
        self.report["checks"].append(
            {
                "check": name,
                "status": "PASS" if passed else "FAIL",
                "exit_code": process.returncode,
                "seconds": round(time.perf_counter() - started, 3),
            }
        )
        self.save()
        if not passed:
            raise ValueError(reason or "Package acceptance command failed: " + name)
        return log.read_bytes()

    def cli(self, name, *arguments, root=None, **options):
        return self.invoke(name, [(root or self.root) / "ai-video.cmd", *arguments], **options)

    def python(self, name, *arguments, **options):
        return self.invoke(
            name, [self.root / "runtime/python.exe", "-I", "-B", *arguments], **options
        )


def packaged_workbench(runner: Runner, source: Path) -> dict:
    """Drive actual packaged launcher + built static assets over authenticated loopback.

    HTTP exercises engine-backed authoring and verifies playback bytes. It is not
    evidence of Edge interaction, video decoding in a browser, focus or native UI.
    """
    before = fingerprint(source)
    startup = runner.output / "workbench-startup.private.log"
    errors = runner.output / "workbench-host.stderr"
    started = time.perf_counter()
    with startup.open("xb") as stdout, errors.open("xb") as stderr:
        process = subprocess.Popen(
            [str(runner.root / "ai-video-workbench.cmd"), "--root", str(source), "--no-browser"],
            cwd=runner.cwd,
            env=runner.env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        try:
            deadline = time.monotonic() + 30
            while (
                not startup.stat().st_size
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            bootline = read_json(startup.read_bytes())
            url = urllib.parse.urlsplit(bootline["url"])
            if url.hostname != "127.0.0.1" or not bootline["loopback_only"]:
                raise ValueError("Packaged Workbench did not bootstrap on loopback.")
            origin = f"http://127.0.0.1:{url.port}"
            token = urllib.parse.parse_qs(url.fragment)["token"][0]
            startup_seconds = round(time.perf_counter() - started, 3)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def request(path, body=None, *, raw=None, authenticated=True, headers=None):
                request_headers = {"Origin": origin}
                if authenticated:
                    request_headers["X-AI-Video-Workbench-Token"] = token
                if headers:
                    request_headers.update(headers)
                if body is not None:
                    raw = canonical(body)
                    request_headers["Content-Type"] = "application/json"
                req = urllib.request.Request(origin + path, data=raw, headers=request_headers)
                with opener.open(req, timeout=120) as response:
                    if response.headers.get("Access-Control-Allow-Origin") is not None:
                        raise ValueError("Packaged host enabled CORS.")
                    return response.read()

            for path, headers in (
                ("/api/bootstrap", {}),
                ("/api/bootstrap", {"Origin": "https://invalid.example"}),
                ("/api/bootstrap", {"Host": "invalid.example"}),
            ):
                try:
                    request(path, authenticated=bool(headers), headers=headers)
                except urllib.error.HTTPError as error:
                    if error.code != 403:
                        raise
                else:
                    raise ValueError("Packaged Workbench lost token/Host/origin rejection.")
            served = request("/")
            if served != (runner.root / "workbench/dist/index.html").read_bytes():
                raise ValueError("Packaged host served a different client index.")
            asset_paths = re.findall(r'(?:src|href)="(/assets/[^"?#]+)', served.decode())
            if not asset_paths:
                raise ValueError("Built Workbench index has no client asset references.")
            for path in asset_paths:
                if (
                    request(path)
                    != (runner.root / "workbench/dist" / path.lstrip("/")).read_bytes()
                ):
                    raise ValueError("Packaged host served different built asset bytes.")
            if not read_json(request("/api/media-status"))["tools_ready"]:
                raise ValueError("Packaged Workbench did not report verified media readiness.")
            boot = read_json(request("/api/bootstrap"))
            draft = boot["document"]
            draft["variables"]["project_title"]["value"] = "Packaged Workbench acceptance"
            if read_json(request("/api/check", {"document": draft}))["valid"] is not True:
                raise ValueError("Packaged draft validation failed.")
            preview = read_json(
                request("/api/preview", {"document": draft, "scene": 0, "frame": 0})
            )
            if not preview["image"].startswith("data:image/png;base64,"):
                raise ValueError("Packaged preview did not return a PNG.")
            exported = request("/api/export", {"document": draft})
            (runner.output / "workbench-export.zip").write_bytes(exported)

            def wait_job(identifier, expected):
                end = time.monotonic() + 300
                while time.monotonic() < end:
                    job = read_json(request("/api/jobs/" + identifier))
                    if job["state"] not in {"queued", "running"}:
                        if job["state"] != expected:
                            raise ValueError("Packaged Workbench unexpected terminal job state.")
                        return job
                    time.sleep(0.05)
                request("/api/jobs/" + identifier + "/cancel", {})
                raise ValueError("Packaged Workbench job deadline expired.")

            identifier = read_json(request("/api/render", {"document": draft}))["job"]
            job = wait_job(identifier, "completed")
            rendered = source.parent / job["output_name"]
            runner.cli("workbench-deep-verify", "verify-output", rendered, "--decode")
            playback = request("/api/jobs/" + identifier + "/video")
            receipt = read_json((rendered / "result/receipt.json").read_bytes())
            if (
                digest(playback) != receipt["files"]["video.mp4"]["sha256"]
                or not job["events"]
                or job["events"][-1]["stage"] != "complete"
            ):
                raise ValueError("Packaged playback/progress differs from verified output.")
            # A longer valid draft makes cancellation observable without weakening assertions.
            draft["variables"]["scene_frames"]["value"] = 1728
            identifier = read_json(request("/api/render", {"document": draft}))["job"]
            request("/api/jobs/" + identifier + "/cancel", {})
            cancelled = wait_job(identifier, "cancelled")
            if (source.parent / cancelled["output_name"] / "result/receipt.json").exists():
                raise ValueError("Cancelled Workbench render published an accepted receipt.")
            reopened = read_json(
                request(
                    "/api/open-zip",
                    raw=exported,
                    headers={
                        "X-AI-Video-Filename": "production.zip",
                        "Content-Type": "application/zip",
                    },
                )
            )
            if reopened["document"]["title"] != "Packaged Workbench acceptance":
                raise ValueError("Portable export lost the edited draft.")
            request("/api/preview", {"document": reopened["document"], "scene": 0, "frame": 0})
            if fingerprint(source) != before:
                raise ValueError("Packaged Workbench mutated external source.")
            return {
                "status": "PASS",
                "evidence": "automated authenticated HTTP",
                "bootstrap_seconds": startup_seconds,
                "built_assets_served": len(asset_paths),
                "source_preserved": True,
                "draft_validate_preview": True,
                "render_progress_events": len(job["events"]),
                "verified_playback_bytes": True,
                "export_reopen": True,
                "cancel": True,
                "token_origin_host_no_cors": True,
                "browser_native": "NOT RUN",
            }
        finally:
            _stop_owned_process(process)


def long_form(runner: Runner, harness: Path) -> dict:
    folder = runner.output / "long form external data"
    folder.mkdir()
    source, compiled = folder / "authoring", folder / "compiled"
    fixture_media = (
        []
        if runner.env.get("AI_VIDEO_REQUIRE_PINNED_MEDIA") == "1"
        else ["--ffmpeg", runner.root / "media/ffmpeg.exe"]
    )
    fixture = read_json(
        runner.python(
            "long-form-fixture",
            harness / "windows_package_fixture.py",
            source,
            *fixture_media,
        )
    )
    before = fingerprint(source)
    check = read_json(runner.cli("long-form-check", "check-compile", source))
    compile_receipt = read_json(runner.cli("long-form-compile", "compile", source, compiled))
    if check != compile_receipt:
        raise ValueError("Long-form check/compile disagree.")
    archive, rendered, delivery, reopened = (
        folder / n for n in ("production.zip", "render", "delivery", "reopened")
    )
    runner.cli("long-form-pack", "pack", compiled, archive)
    started = time.perf_counter()
    runner.cli("long-form-render", "render", compiled, rendered, "--timeout", "3600", timeout=3600)
    render_seconds = round(time.perf_counter() - started, 3)
    runner.cli("long-form-deep-verify", "verify-output", rendered, "--decode")
    runner.cli("long-form-deliver", "deliver", archive, delivery, "--timeout", "3600", timeout=3600)
    runner.cli(
        "long-form-verify-delivery",
        "verify-delivery",
        delivery,
        "--decode",
        "--require-engine-match",
    )
    runner.cli("long-form-reopen", "import-production", delivery / "production.zip", reopened)
    replay = folder / "replay"
    runner.cli("long-form-replay", "render", reopened, replay, "--timeout", "3600", timeout=3600)
    runner.cli("long-form-verify-replay", "verify-output", replay, "--decode")
    receipt = read_json((rendered / "result/receipt.json").read_bytes())
    if receipt["recipe"]["frame_transport"] != "pipe":
        raise ValueError("Long-form render did not use the ordinary default pipe.")
    plan = read_json((rendered / "result/plan.json").read_bytes())
    frames = sum(scene["frames"] for scene in plan["scenes"])
    if (
        frames != 864
        or plan["canvas"]["width"] != 1920
        or plan["canvas"]["height"] != 1080
        or plan["canvas"]["fps"] != 12
    ):
        raise ValueError("Long-form output plan does not match the representative 1080p profile.")
    comparisons = {}
    for name, path in (("delivery", delivery / "render"), ("replay", replay)):
        comparisons[name] = compare_semantics(
            receipt, read_json((path / "result/receipt.json").read_bytes())
        )
    if fingerprint(source) != before:
        raise ValueError("Long-form acceptance mutated its source.")
    return {
        "status": "PASS",
        "fixture": fixture,
        "render_seconds": render_seconds,
        "source_preserved": True,
        "default_frame_transport": "pipe",
        "comparisons": comparisons,
        "video_sha256": receipt["files"]["video.mp4"]["sha256"],
        "limitations": [
            "Synthetic diagnostic production; no artistic or physical-audio acceptance."
        ],
    }


def accept(
    archive: Path,
    output: Path,
    *,
    skip_long_form: bool = False,
    external_media_config: Path | None = None,
) -> int:
    external_media = external_media_config is not None
    archive = plain_path(archive, missing=True)
    output = plain_path(output, missing=True)
    if (
        output == ROOT
        or ROOT in output.parents
        or output.exists()
        or archive == output
        or output in archive.parents
    ):
        raise ValueError(
            "Acceptance requires a new external output directory separate from its input."
        )
    output.mkdir(parents=True)
    report: dict = {
        "schema": "ai-video-windows-package-acceptance/v2"
        if external_media
        else "ai-video-windows-package-acceptance/v1",
        "state": "running",
        "scope": {"automated": True, "browser_native": False, "long_form": not skip_long_form},
        "machine": {
            "system": platform.system(),
            "windows": platform.win32_ver(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
        },
        "checks": [],
        "source_before": source_state(ROOT),
    }
    runner = None
    try:
        if sys.platform != "win32" or not archive.is_file():
            report.update(
                state="blocked", reason="Windows x64 and a locally built package ZIP are required."
            )
            return 2
        if external_media and (
            sys.getwindowsversion().build < 22000
            or external_media_config is None
            or not external_media_config.is_file()
        ):
            report.update(
                state="blocked",
                reason="Windows 11 and a supplied local configuration are required.",
            )
            return 2
        root = extract_candidate(
            archive, output / "Package A with spaces", external_media=external_media
        )
        manifest = read_json((root / MANIFEST).read_bytes())
        package_before = fingerprint(root)
        runner = Runner(output, root, report)
        if external_media:
            runner.env = isolated_environment(output / "external temporary data")
            runner.env["AI_VIDEO_REQUIRE_PINNED_MEDIA"] = "1"
        report["package"] = {
            "filename": archive.name,
            "sha256": file_hash(archive),
            "size": archive.stat().st_size,
        }
        report["verification"] = read_json(
            runner.invoke("verify-package", [root / "verify-package.cmd"])
        )
        probe = read_json(runner.python("bundled-origins", "-c", PROBE))
        if (
            probe["python"] != manifest["components"]["python"]["version"]
            or probe["engine"]["source_sha256"] != manifest["engine"]["source_sha256"]
            or digest(canonical(probe["integration"])) != manifest["integration_sha256"]
        ):
            raise ValueError("Package manifest differs from the executed runtime identity.")
        report["runtime"] = probe
        if external_media:
            from scripts.accept_windows_external_package import exercise_external_selection

            assert external_media_config is not None
            report["external_media"] = exercise_external_selection(runner, external_media_config)
        for name in () if external_media else ("ffmpeg", "ffprobe"):
            line = (
                runner.invoke(name + "-version", [root / "media" / (name + ".exe"), "-version"])
                .decode()
                .splitlines()[0]
            )
            if line != manifest["components"][name]["version_line"]:
                raise ValueError("Executed media version differs from manifest.")
        for name in ("doctor", "capabilities", "engine-identity", "integration"):
            runner.cli(name, name)
        runner.cli("integration-export", "integration-export", output / "exported-integration.json")
        if file_hash(output / "exported-integration.json") != manifest["integration_sha256"]:
            raise ValueError("Packaged integration export differs from manifest.")
        tampered = output / "tampered package with spaces"
        shutil.copytree(root, tampered)
        target = tampered / "workbench/dist/index.html"
        target.write_bytes(target.read_bytes() + b"tampered")
        runner.invoke("tamper-rejected", [tampered / "verify-package.cmd"], expected=1)
        data = output / "external user data"
        data.mkdir()
        source = data / "presentation"
        shutil.copytree(ROOT / "examples/rules/presentation", source)
        source_before = fingerprint(source)
        production, rendered, png, delivery = (
            data / n for n in ("production.zip", "render", "png", "delivery")
        )
        runner.cli("pack", "pack", source, production)
        runner.cli("render", "render", source, rendered)
        runner.cli("deep-verify", "verify-output", rendered, "--decode")
        runner.cli("png-render", "render", source, png, "--frame-transport", "png")
        runner.cli("png-deep-verify", "verify-output", png, "--decode")
        receipt = read_json((rendered / "result/receipt.json").read_bytes())
        if receipt["recipe"]["frame_transport"] != "pipe":
            raise ValueError("Default package render did not use pipe transport.")
        report["pipe_png"] = compare_semantics(
            receipt, read_json((png / "result/receipt.json").read_bytes())
        )
        runner.cli("deliver", "deliver", production, delivery)
        runner.cli(
            "verify-delivery", "verify-delivery", delivery, "--decode", "--require-engine-match"
        )
        accepted_output = fingerprint(delivery)
        runner.cli("delivery-no-clobber", "deliver", production, delivery, expected=1)
        if fingerprint(delivery) != accepted_output or fingerprint(source) != source_before:
            raise ValueError("No-clobber/source preservation failed.")
        for name in ("brand-cards", "metric-grid", "photo-story"):
            author = data / name
            shutil.copytree(ROOT / "examples/authoring" / name, author)
            before = fingerprint(author)
            checked = read_json(runner.cli(name + "-check", "check-compile", author))
            compiled = read_json(
                runner.cli(name + "-compile", "compile", author, data / (name + "-compiled"))
            )
            if checked != compiled or fingerprint(author) != before:
                raise ValueError("Packaged authoring compile/source preservation failed.")
        harness = output / "external harness/scripts"
        harness.mkdir(parents=True)
        for name in (
            "accept_job_envelope.py",
            "accept_scene_iteration.py",
            "windows_package_fixture.py",
            "style_fixture.py",
            "audio_fixture.py",
            *(
                ("accept_footage_example.py", "prepare_footage_example.py")
                if external_media
                else ()
            ),
        ):
            shutil.copyfile(ROOT / "scripts" / name, harness / name)
        # Prepare diagnostic font/WAV fixtures with the bundled dependencies too.
        typography = data / "typography"
        shutil.copytree(ROOT / "examples/styling/title", typography)
        (typography / "fonts").mkdir()
        runner.python(
            "owned-font",
            "-c",
            "import runpy,sys; from pathlib import Path; "
            "Path(sys.argv[2]).write_bytes(runpy.run_path(sys.argv[1])['synthetic_font']())",
            harness / "style_fixture.py",
            typography / "fonts/supplied.ttf",
        )
        document = read_json((typography / "authoring.json").read_bytes())
        document["fonts"]["body"].update(
            sha256=file_hash(typography / "fonts/supplied.ttf"), rights_acknowledged=True
        )
        (typography / "authoring.json").write_bytes(canonical(document))
        audio = data / "audio-timeline"
        audio.mkdir()
        shutil.copyfile(ROOT / "examples/audio/mix/authoring.json", audio / "authoring.json")
        runner.python(
            "owned-audio",
            "-c",
            "import runpy,sys; from pathlib import Path; "
            "root=Path(sys.argv[2]); "
            "[((root/n).parent.mkdir(parents=True,exist_ok=True),(root/n).write_bytes(b)) "
            "for n,b in runpy.run_path(sys.argv[1])['audio_sources']().items()]",
            harness / "audio_fixture.py",
            audio,
        )
        for name, author in (("typography", typography), ("audio-timeline", audio)):
            before = fingerprint(author)
            check = read_json(runner.cli(name + "-check", "check-compile", author))
            target = data / (name + "-compiled")
            if read_json(runner.cli(name + "-compile", "compile", author, target)) != check:
                raise ValueError("Packaged profile check/compile receipts differ.")
            if fingerprint(author) != before:
                raise ValueError("Packaged profile compilation mutated supplied inputs.")
            runner.cli(name + "-render", "render", target, data / (name + "-render"))
            runner.cli(name + "-verify", "verify-output", data / (name + "-render"), "--decode")
        runner.python(
            "job-consumer",
            harness / "accept_job_envelope.py",
            "--output",
            output / "job-consumer",
            "--console",
            root / "ai-video.cmd",
        )
        scene_source = data / "character"
        shutil.copytree(ROOT / "examples/rules/character", scene_source)
        runner.python(
            "scene-iteration",
            harness / "accept_scene_iteration.py",
            "--source",
            scene_source,
            "--output",
            output / "scene-iteration",
            "--console",
            root / "ai-video.cmd",
            timeout=3600,
        )
        for name in ("job-consumer", "scene-iteration"):
            detail = read_json((output / name / "summary.json").read_bytes())
            report[name] = {"state": detail["state"], "checks": len(detail["checks"])}
        if external_media:
            runner.python(
                "footage",
                harness / "accept_footage_example.py",
                output / "footage",
                timeout=600,
            )
            report["footage"] = read_json((output / "footage/acceptance.json").read_bytes())
            # Actual native scene receipts must bind both selected executable pins.
            scene_receipt = read_json(
                (output / "scene-iteration/cold-1/artifact/receipt.json").read_bytes()
            )
            material = scene_receipt["key_material"]
            pins = report["external_media"]["pins"]
            for name in ("ffmpeg", "ffprobe"):
                if "sha256:" + pins[name] not in material["tools"][name]:
                    raise ValueError("Packaged scene cache omitted the external tool pin.")
            report["scene_media_binding"] = {"status": "PASS", "pins": pins}
        report["workbench"] = packaged_workbench(runner, data / "brand-cards")
        if not skip_long_form:
            report["long_form"] = long_form(runner, harness)
        # Relocation is the SAME unsigned development build in a new versioned path.
        # It is not a claim of compatibility with a future version.
        external_before = fingerprint(data)
        second = extract_candidate(
            archive,
            output / "Package B different location with spaces",
            external_media=external_media,
        )
        runner.cli("relocation-inspect", "inspect", source, root=second)
        runner.cli(
            "relocation-delivery",
            "verify-delivery",
            delivery,
            "--decode",
            "--require-engine-match",
            root=second,
        )
        runner.cli(
            "relocation-render", "render", production, output / "relocation replay", root=second
        )
        runner.cli(
            "relocation-verify",
            "verify-output",
            output / "relocation replay",
            "--decode",
            root=second,
        )
        replay = read_json((output / "relocation replay/result/receipt.json").read_bytes())
        report["relocation"] = {
            "status": "PASS",
            "same_version_copy": True,
            "semantics": compare_semantics(receipt, replay),
        }
        if fingerprint(data) != external_before or fingerprint(root) != package_before:
            raise ValueError("Relocation mutated package A or external user data.")
        if fingerprint(second) != package_before:
            raise ValueError("Using package B mutated application files.")
        if external_media:
            assert external_media_config is not None
            if file_hash(external_media_config) != report["external_media"]["configuration_sha256"]:
                raise ValueError("Acceptance changed the caller's configuration.")
            supplied = read_json(external_media_config.read_bytes())
            for name in ("ffmpeg", "ffprobe"):
                if (
                    file_hash(Path(supplied[name]["path"]))
                    != report["external_media"]["pins"][name]
                ):
                    raise ValueError("Acceptance changed caller-supplied media tools.")
        if file_hash(archive) != report["package"]["sha256"]:
            raise ValueError("Acceptance changed the input package ZIP.")
        report["source_after"] = source_state(ROOT)
        if report["source_after"] != report["source_before"]:
            raise ValueError("Package acceptance changed repository source.")
        report.update(
            state="automated-passed",
            qualification="BLOCKED",
            browser_native={
                "status": "NOT RUN",
                "required": "Owner Edge authoring/playback/download/reopen/cancel journey.",
            },
            limitations=[
                "HTTP evidence is not browser/native acceptance.",
                "PATH/Python isolation is not an OS network firewall or security audit.",
                "Same-version relocation does not prove an unseen future upgrade.",
            ],
        )
        return 0
    except BaseException as error:
        report.update(
            state="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
            reason=str(error),
            error_type=type(error).__name__,
        )
        return 130 if isinstance(error, KeyboardInterrupt) else 1
    finally:
        report["counts"] = {
            status: sum(c["status"] == status for c in report["checks"])
            for status in ("PASS", "FAIL", "BLOCKED")
        }
        (output / "summary.json").write_bytes(canonical(report))
        print(
            json.dumps(
                {
                    "state": report["state"],
                    "counts": report["counts"],
                    "summary": str(output / "summary.json"),
                },
                indent=2,
            )
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--skip-long-form", action="store_true", help="Explicit partial development run."
    )
    args = parser.parse_args()
    return accept(args.package, args.output, skip_long_form=args.skip_long_form)


if __name__ == "__main__":
    raise SystemExit(main())
