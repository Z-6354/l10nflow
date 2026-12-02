from typing import Literal

from pydantic import BaseModel, Field

from l10n_platform.domain.config import Contract
from l10n_platform.policies import Architecture, Platform


class TemplatePreviewInput(Contract):
    project_id: str = Field(min_length=1, max_length=36)
    release_version: str = Field(default="预览版本", max_length=32)
    source_version: str = Field(default="待锁定", max_length=128)


class TemplatePreviewView(Contract):
    text: str
    digest: str
    path: str
    template: dict


class ReleaseView(Contract):
    id: str
    version: str
    state: str
    platform: str = "legacy"
    source_sha: str | None
    created_at: int
    website_download_only: bool = False


class ReleasePublishInput(Contract):
    platform: Literal["windows", "linux", "web", "android", "legacy"] | None = None
    artifact_ids: list[str] = Field(min_length=1, max_length=100)
    source_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    source_tag: str | None = Field(default=None, max_length=64)


class ArtifactView(Contract):
    id: str
    project_id: str
    release_id: str | None
    kind: str
    stage: str
    visibility: str
    sha256: str
    size: int
    candidate_sha: str | None
    created_at: int


class ArtifactPromoteInput(Contract):
    visibility: Literal["private", "public"] = "public"


class ChannelView(Contract):
    platform: str
    arch: str
    channel: str
    sequence: int
    version: str | None
    updated_at: int


class ChannelPublishInput(Contract):
    release_id: str | None = Field(default=None, min_length=1, max_length=36)
    release_version: str = Field(min_length=1, max_length=32)
    artifact_ids: list[str] = Field(min_length=1, max_length=100)
    compatibility: dict = Field(default_factory=dict)
    expected_sequence: int = Field(ge=0)


class BuildInput(Contract):
    release_id: str | None = Field(default=None, min_length=1, max_length=36)
    release_version: str = Field(min_length=1, max_length=32)
    platform: Platform
    arch: Architecture
    candidate_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    toolchain_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    kind: str = Field(default="web_bundle", max_length=40)


class BuildView(Contract):
    id: str
    project_id: str
    release_id: str | None
    platform: str
    arch: str
    state: str
    attempts: int
    result: dict | None


class DeploymentInput(Contract):
    release_version: str = Field(min_length=1, max_length=32)
    artifact_id: str = Field(min_length=1, max_length=36)
    entry: str = Field(default="index.html", max_length=256)


class DeploymentView(Contract):
    id: str
    project_id: str
    release_id: str
    artifact_id: str
    state: str
    previous_ref: str | None
    current_ref: str | None
    receipt_digest: str
    created_at: int


class UsageStatView(Contract):
    model_id: str | None
    usage_status: str
    calls: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int


class UsageDimensionView(UsageStatView):
    project_id: str | None
    run_id: str | None
    platform: str | None
    total_tokens: int


class ReuseStatView(Contract):
    project_id: str
    run_id: str
    platform: str | None
    reuse_units: int
    estimated_saved_input_tokens: int
    estimated_saved_output_tokens: int


class DurationStatView(Contract):
    samples: int
    average_seconds: float | None


class KaggleStatView(Contract):
    dispatch: DurationStatView
    observed_queue: DurationStatView
    remote: DurationStatView
    collection: DurationStatView
    total: DurationStatView


class DownloadStatView(Contract):
    artifact_id: str
    outcome: str
    requests: int
    bytes: int


class PlatformReleaseInput(Contract):
    release_version: str = Field(min_length=1, max_length=32)
    platform: Platform
    arch: Architecture
    channel: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$")
    artifact_id: str = Field(min_length=1, max_length=36)
    compatibility: dict = Field(default_factory=dict)
    expected_sequence: int = Field(ge=0)


CHANNEL_SCHEMA_VERSION = 1
CHANNEL_SIGNATURE_ALGORITHM = "Ed25519"


class ManifestRelease(BaseModel):
    version: str = Field(min_length=1, max_length=32)
    upstream_commit: str | None = None
    build_id: str | None = None
    source_digest: str | None = None


class ManifestArtifact(BaseModel):
    kind: str
    url: str = Field(json_schema_extra={"format": "uri"})
    size: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    id: str | None = None
    content_type: str | None = None
    name: str | None = None


class SignedChannel(BaseModel):
    project_id: str
    platform: Platform
    arch: Architecture
    channel: str
    sequence: int = Field(ge=1)
    issued_at: int | None = Field(default=None, ge=1)
    expires_at: int = Field(ge=1)
    release: ManifestRelease
    artifacts: list[ManifestArtifact] = Field(min_length=1)
    compatibility: dict = Field(default_factory=dict)


class ManifestSignature(BaseModel):
    key_id: str
    alg: Literal[CHANNEL_SIGNATURE_ALGORITHM]
    sig: str


class ChannelManifestEnvelope(BaseModel):
    schema_version: Literal[CHANNEL_SCHEMA_VERSION]
    signed: SignedChannel
    signatures: list[ManifestSignature] = Field(min_length=1)
