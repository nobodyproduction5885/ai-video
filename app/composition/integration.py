"""Deterministic product-owned integration export for external Nobodyworld consumers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from .audio_compile import audio_authoring_schema
from .audio_types import AudioTimeline
from .capabilities import capabilities
from .compiler import AuthoringProject
from .footage_compile import footage_authoring_schema
from .footage_types import FootageClip
from .identity import engine_identity
from .jobs import job_request_schema, job_result_schema
from .packages import AssetManifest, Hash, StrictModel, canonical, digest
from .project import Project
from .rules import Production
from .scene_cache import cache_schema
from .scenes import scene_artifact_schema
from .style_compile import styling_schema
from .style_types import STYLE_ADAPTER, LayoutBox
from .variants import ProductionVariation


GitRevision = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


def _product_roles() -> list[Literal["video-production", "post-production"]]:
    return ["video-production", "post-production"]


class ProductIdentity(StrictModel):
    id: Literal["ai-video"] = "ai-video"
    name: Literal["ai-video"] = "ai-video"
    roles: list[Literal["video-production", "post-production"]] = Field(
        default_factory=_product_roles
    )
    authority: Literal["product-owned capability evidence; not organization policy"] = (
        "product-owned capability evidence; not organization policy"
    )


class EngineSourceIdentity(StrictModel):
    version: str
    source_sha256: Hash
    files: dict[str, Hash]
    environment: dict[str, str]


class ContractIdentity(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    filename: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,119}$")
    kind: Literal["schema", "snapshot"]
    sha256: Hash
    bytes: int = Field(ge=1)
    source: Literal["runtime-derived"] = "runtime-derived"


class OperationIdentity(StrictModel):
    command: str = Field(pattern=r"^[a-z][a-z0-9-]{0,79}$")
    purpose: str = Field(min_length=1, max_length=160)
    mutation: Literal["read-only", "new-output", "read-only-or-new-output"]


class InterfaceSurface(StrictModel):
    inputs: list[str]
    outputs: list[str]


class DependencyProfile(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,79}$")
    required_for: list[str]
    dependencies: list[str]
    network_required: Literal[False] = False


class PortabilityBoundary(StrictModel):
    compiled_playback_requires_authoring_sources: Literal[False] = False
    network_required: Literal[False] = False
    model_provider_required: Literal[False] = False
    topology_required: Literal[False] = False
    org_standards_required: Literal[False] = False
    build_packages_required: Literal[False] = False
    powershell_toolkit_required: Literal[False] = False
    shared_database_required: Literal[False] = False
    runtime_mp4_decoder_required: Literal[False] = False
    source_only_inputs: list[str]


class AcceptedEvidence(StrictModel):
    label: Literal["windows-media-baseline-0.10.0"] = "windows-media-baseline-0.10.0"
    issue: Literal[10] = 10
    implementation_revision: GitRevision
    evidence_path: Literal["evidence/FOOTAGE_BASELINE.md"] = "evidence/FOOTAGE_BASELINE.md"
    scope: list[str]
    limitation: str


class OrganizationBoundary(StrictModel):
    organization_authority: Literal[False] = False
    registry_mutation: Literal[False] = False
    network_discovery: Literal[False] = False
    consumer_adapter_owner: Literal["consumer"] = "consumer"
    standards_status: Literal[
        "product evidence only; shared vocabulary requires normal org acceptance"
    ] = "product evidence only; shared vocabulary requires normal org acceptance"


class IntegrationManifest(StrictModel):
    schema_name: Literal["ai-video-integration/v1"] = Field(
        default="ai-video-integration/v1", alias="schema"
    )
    product: ProductIdentity
    engine: EngineSourceIdentity
    integration_schema_sha256: Hash
    capabilities: dict
    contracts: list[ContractIdentity]
    operations: list[OperationIdentity]
    interfaces: InterfaceSurface
    dependencies: list[DependencyProfile]
    portability: PortabilityBoundary
    accepted_evidence: AcceptedEvidence | None
    organization_boundary: OrganizationBoundary


CONTRACT_IDS = {
    "asset-package-v1.schema.json": "asset-package/v1",
    "project-v1.schema.json": "ai-video-project/v1",
    "project-v2.schema.json": "ai-video-project/v2",
    "variation-v1.schema.json": "ai-video-variation/v1",
    "authoring-v1.schema.json": "ai-video-authoring/v1",
    "authoring-v2.schema.json": "ai-video-authoring/v2",
    "style-source-v1.schema.json": "ai-video-style-source/v1",
    "style-layout-v1.schema.json": "ai-video-style-layout/v1",
    "audio-timeline-v1.schema.json": "ai-video-audio-timeline/v1",
    "authoring-v3.schema.json": "ai-video-authoring/v3",
    "footage-v1.schema.json": "ai-video-footage/v1",
    "authoring-v4.schema.json": "ai-video-authoring/v4",
    "capabilities-v1.json": "ai-video-capabilities/v1",
    "job-request-v1.schema.json": "ai-video-job-request/v1",
    "job-result-v1.schema.json": "ai-video-job-result/v1",
    "scene-artifact-v1.schema.json": "ai-video-scene-artifact/v1",
    "scene-cache-v1.schema.json": "ai-video-scene-cache/v1",
}


PUBLIC_OPERATIONS: tuple[
    tuple[str, str, Literal["read-only", "new-output", "read-only-or-new-output"]], ...
] = (
    ("capabilities", "report implemented production vocabulary and limits", "read-only"),
    ("engine-identity", "report installed engine source and dependency identity", "read-only"),
    ("integration", "emit the canonical product integration manifest", "read-only"),
    ("integration-export", "write the canonical integration manifest to a new file", "new-output"),
    (
        "job",
        "execute one strict local request for an approved read-only or new-output operation",
        "read-only-or-new-output",
    ),
    (
        "ai-video-workbench",
        "launch the local authoring/review Workbench; source project remains unchanged",
        "new-output",
    ),
    ("inspect", "inspect a resolved production without rendering", "read-only"),
    ("check-compile", "compile and validate authoring without publishing output", "read-only"),
    ("compile", "compile higher-level authoring into a new resolved-v2 project", "new-output"),
    ("check-variation", "validate a pinned production variation without publishing", "read-only"),
    ("variant", "apply a pinned variation into a new resolved-v2 project", "new-output"),
    ("preview", "render one selected frame to a new PNG", "new-output"),
    ("review", "render representative review frames into a new directory", "new-output"),
    ("render", "render a resolved production into a new verified result directory", "new-output"),
    (
        "scene-render",
        "render an explicit scene for review with an optional caller-owned bounded cache",
        "new-output",
    ),
    ("verify-scene", "verify identities and fully decode a scene iteration artifact", "read-only"),
    ("verify-output", "verify a render receipt and optionally fully decode output", "read-only"),
    ("pack", "pack a resolved production into a new portable ZIP", "new-output"),
    (
        "import-production",
        "materialize portable production inputs into a new workspace",
        "new-output",
    ),
    ("deliver", "freeze, render, review and verify a new delivery", "new-output"),
    ("verify-delivery", "verify a delivery and optionally require engine identity", "read-only"),
)


def runtime_contracts() -> dict[str, object]:
    """Return every product contract represented in the integration index."""
    return {
        "asset-package-v1.schema.json": AssetManifest.model_json_schema(by_alias=True),
        "project-v1.schema.json": Project.model_json_schema(by_alias=True),
        "project-v2.schema.json": Production.model_json_schema(by_alias=True),
        "variation-v1.schema.json": ProductionVariation.model_json_schema(by_alias=True),
        "authoring-v1.schema.json": AuthoringProject.model_json_schema(by_alias=True),
        "authoring-v2.schema.json": styling_schema(),
        "style-source-v1.schema.json": STYLE_ADAPTER.json_schema(),
        "style-layout-v1.schema.json": LayoutBox.model_json_schema(),
        "audio-timeline-v1.schema.json": AudioTimeline.model_json_schema(by_alias=True),
        "authoring-v3.schema.json": audio_authoring_schema(),
        "footage-v1.schema.json": FootageClip.model_json_schema(by_alias=True),
        "authoring-v4.schema.json": footage_authoring_schema(),
        "capabilities-v1.json": capabilities(),
        "job-request-v1.schema.json": job_request_schema(),
        "job-result-v1.schema.json": job_result_schema(),
        "scene-artifact-v1.schema.json": scene_artifact_schema(),
        "scene-cache-v1.schema.json": cache_schema(),
    }


def integration_schema() -> dict:
    return IntegrationManifest.model_json_schema(by_alias=True)


def _contract_index() -> list[ContractIdentity]:
    records = []
    schema_bytes = canonical(integration_schema())
    records.append(
        ContractIdentity(
            id="ai-video-integration/v1",
            filename="integration-v1.schema.json",
            kind="schema",
            sha256=digest(schema_bytes),
            bytes=len(schema_bytes),
        )
    )
    for filename, value in sorted(runtime_contracts().items()):
        data = canonical(value)
        records.append(
            ContractIdentity(
                id=CONTRACT_IDS[filename],
                filename=filename,
                kind="snapshot" if filename == "capabilities-v1.json" else "schema",
                sha256=digest(data),
                bytes=len(data),
            )
        )
    return records


def integration_manifest() -> IntegrationManifest:
    identity = engine_identity()
    engine = EngineSourceIdentity(
        version=identity["version"],
        source_sha256=identity["source_sha256"],
        files=identity["files"],
        environment=identity["environment"],
    )
    schema_bytes = canonical(integration_schema())
    return IntegrationManifest(
        product=ProductIdentity(),
        engine=engine,
        integration_schema_sha256=digest(schema_bytes),
        capabilities=capabilities(),
        contracts=_contract_index(),
        operations=[
            OperationIdentity(command=command, purpose=purpose, mutation=mutation)
            for command, purpose, mutation in PUBLIC_OPERATIONS
        ],
        interfaces=InterfaceSurface(
            inputs=[
                "ai-video-project/v1",
                "ai-video-project/v2",
                "ai-video-authoring/v1",
                "ai-video-authoring/v2",
                "ai-video-authoring/v3",
                "ai-video-authoring/v4",
                "ai-video-variation/v1",
                "asset-package/v1",
                "ai-video-job-request/v1",
                "PNG/JPEG images",
                "16-bit PCM WAV audio",
                "TTF/OTF fonts as source-only authoring inputs",
                "bounded CFR H.264/yuv420p MP4 with optional AAC as source-only footage",
            ],
            outputs=[
                "ai-video-project/v2",
                "portable production ZIP",
                "ai-video-delivery/v1",
                "MP4/H.264 with optional AAC and mov_text captions",
                "JSON compile/render/delivery receipts",
                "ai-video-job-result/v1",
                "ai-video-scene-artifact/v1 (iteration/review only; not delivery)",
            ],
        ),
        dependencies=[
            DependencyProfile(
                id="core-python",
                required_for=["validation", "resolved playback", "authoring without custom fonts"],
                dependencies=["Python >=3.10", "Pillow", "Pydantic"],
            ),
            DependencyProfile(
                id="typography",
                required_for=["compile authoring/v2+ projects that use supplied TTF/OTF fonts"],
                dependencies=["FontTools"],
            ),
            DependencyProfile(
                id="media-tools",
                required_for=["rendering", "deep media verification", "footage compilation"],
                dependencies=["FFmpeg", "FFprobe"],
            ),
            DependencyProfile(
                id="workbench-build",
                required_for=["building the TypeScript/React Workbench client from source"],
                dependencies=["Node 24", "pnpm"],
            ),
        ],
        portability=PortabilityBoundary(
            source_only_inputs=[
                "supplied TTF/OTF fonts",
                "authoring/v3 source WAV tracks",
                "authoring/v4 source MP4 footage",
                "authoring/v4 intermediate extracted footage audio",
            ]
        ),
        accepted_evidence=None,
        organization_boundary=OrganizationBoundary(),
    )


def integration_bytes() -> bytes:
    return canonical(integration_manifest().model_dump(by_alias=True))


def export_integration(destination: Path) -> dict:
    """Publish one canonical manifest without overwriting an existing path."""
    data = integration_bytes() + b"\n"
    if not destination.parent.is_dir():
        raise OSError("Integration export parent directory does not exist.")
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return {
        "schema": "ai-video-integration-export/v1",
        "path": destination.name,
        "sha256": digest(data),
        "bytes": len(data),
        "overwrote": False,
    }
