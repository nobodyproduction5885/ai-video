"""Scene iteration is indexed product evidence without new consumer authority."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts.generate_integration_contracts import snapshots

from app.composition import scenes
from app.composition.identity import ENGINE_FILES, engine_identity
from app.composition.integration import CONTRACT_IDS, integration_manifest, runtime_contracts
from app.composition.jobs import job_request_schema, job_result_schema
from app.composition.packages import canonical, digest
from app.composition.rules import RuleScene
from app.composition.scene_cache import cache_schema


ROOT = Path(__file__).resolve().parents[1]
SCENE_CONTRACTS = (
    ("scene-artifact-v1.schema.json", "ai-video-scene-artifact/v1", scenes.scene_artifact_schema),
    ("scene-cache-v1.schema.json", "ai-video-scene-cache/v1", cache_schema),
)


@pytest.mark.parametrize("filename,identifier,schema", SCENE_CONTRACTS)
def test_scene_contract_is_indexed_canonical_runtime_evidence(filename, identifier, schema):
    value = schema()
    data = canonical(value)
    assert runtime_contracts()[filename] == value
    assert CONTRACT_IDS[filename] == identifier
    manifest = integration_manifest()
    indexed = {record.filename: record for record in manifest.contracts}
    assert set(indexed) == {"integration-v1.schema.json", *runtime_contracts()}
    assert indexed[filename].id == identifier
    assert indexed[filename].sha256 == digest(data)
    assert indexed[filename].bytes == len(data)
    assert snapshots()[filename] == data + b"\n"
    assert (ROOT / "contracts" / filename).read_bytes() == data + b"\n"


@pytest.mark.parametrize(
    "kind,schema", [("scene-artifact", scenes.scene_artifact_schema), ("scene-cache", cache_schema)]
)
def test_scene_schema_cli_matches_runtime(kind, schema):
    result = subprocess.run(
        [sys.executable, "-m", "app.composition", "schema", "--kind", kind],
        cwd=ROOT,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert json.loads(result.stdout) == schema()
    assert result.stderr == b""


@pytest.mark.parametrize(
    "filename,schema,accepted_sha256",
    [
        (
            "job-request-v1.schema.json",
            job_request_schema,
            "9368f0b9a66d02b9087371a945f491e6b16a9435a042644f3d350810488deea3",
        ),
        (
            "job-result-v1.schema.json",
            job_result_schema,
            "6cb4642ee6eff76dd63bf485e29e360b3c1559b061076b42a6ec790b0ab89a47",
        ),
    ],
)
def test_public_job_contract_remains_byte_identical(filename, schema, accepted_sha256):
    recorded = (ROOT / "contracts" / filename).read_bytes()
    assert digest(recorded) == accepted_sha256
    assert canonical(schema()) + b"\n" == recorded
    assert b"scene-render" not in recorded and b"cache_dir" not in recorded


def test_scene_capability_has_no_org_network_or_job_envelope_authority():
    manifest = integration_manifest()
    capability = manifest.capabilities["scene_iteration"]
    for name in (
        "organization_authority",
        "registry_mutation",
        "network_discovery",
        "shared_database_required",
        "implicit_cache",
        "public_job_envelope",
        "final_production_assembly",
    ):
        assert capability[name] is False
    for name in ("organization_authority", "registry_mutation", "network_discovery"):
        assert getattr(manifest.organization_boundary, name) is False
    for name in ("network_required", "shared_database_required", "topology_required"):
        assert getattr(manifest.portability, name) is False
    assert manifest.organization_boundary.consumer_adapter_owner == "consumer"
    commands = {operation.command: operation for operation in manifest.operations}
    assert commands["scene-render"].mutation == "new-output"
    assert commands["verify-scene"].mutation == "read-only"
    assert manifest.capabilities["workbench"]["public_job_envelope"] is False


def test_scene_modules_are_both_bound_into_installed_engine_identity():
    identity = engine_identity()
    for relative in ("composition/scenes.py", "composition/scene_cache.py"):
        assert relative in ENGINE_FILES
        assert identity["files"][relative] == digest((ROOT / "app" / relative).read_bytes())
    assert identity["source_sha256"] == digest(canonical(identity["files"]))


@pytest.fixture
def receipt():
    identity = engine_identity()
    selected = {"index": 0, "id": "sample", "frames": 12, "start_frame": 0}
    binding = scenes.SceneBinding.model_validate(
        {
            "schema": "ai-video-scene-key/v1",
            "revision": 1,
            "engine_identity": identity,
            "tools": {"ffmpeg": "fixture", "ffprobe": "fixture"},
            "production_schema": "ai-video-project/v2",
            "canvas": {"width": 160, "height": 90, "fps": 12},
            "selected_scene": selected,
            "scene": RuleScene(id="sample", frames=12, layers=[]).model_dump(),
            "assets": {},
            "inputs": {},
            "audio_hash": None,
            "recipe": scenes.SCENE_RECIPE,
        }
    ).model_dump(by_alias=True)
    content = {
        "key_material": binding,
        "cache_key": digest(canonical(binding)),
        "scene_semantic_sha256": scenes._semantic(binding),
        "composited_rgb_sha256": "1" * 64,
        "audio_hash": None,
        "video": {"sha256": "2" * 64, "size": 1024},
        "validation": {
            "video_frames": 12,
            "width": 160,
            "height": 90,
            "fps": 12,
            "duration_seconds": 1.0,
            "audio": False,
            "captions": False,
            "full_decode": "passed",
        },
    }
    content["artifact_sha256"] = scenes._content_hash(content)
    value = {
        **content,
        "schema": "ai-video-scene-artifact/v1",
        "state": "verified",
        "purpose": "iteration-review",
        "source_plan_sha256": "3" * 64,
        "selected_scene": selected,
        "engine_identity": identity,
        "inputs": {},
        "cache": {"status": "disabled", "reason": "not-configured", "bytes": 0, "max_bytes": None},
    }
    return scenes.SceneReceipt.model_validate(value).model_dump(by_alias=True)


@pytest.mark.parametrize(
    "location",
    ["", "cache", "key_material", "key_material.recipe", "selected_scene", "video", "validation"],
)
def test_scene_receipt_rejects_unknown_authority_fields(receipt, location):
    value = copy.deepcopy(receipt)
    target = value
    for part in filter(None, location.split(".")):
        target = target[part]
    target["organization_authority"] = True
    with pytest.raises(ValidationError) as rejected:
        scenes.SceneReceipt.model_validate(value)
    assert any(error["type"] == "extra_forbidden" for error in rejected.value.errors())


@pytest.mark.parametrize("field,value", [("purpose", "production-delivery"), ("state", "complete")])
def test_scene_receipt_cannot_claim_production_delivery(receipt, field, value):
    receipt[field] = value
    with pytest.raises(ValidationError):
        scenes.SceneReceipt.model_validate(receipt)
