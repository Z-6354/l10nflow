from pydantic import BaseModel


class Meta(BaseModel):
    request_id: str
    revision: int | None = None
    next_cursor: str | int | None = None


class Envelope[T](BaseModel):
    data: T
    meta: Meta


class IdentityView(BaseModel):
    id: str
    login: str
    csrf_token: str


class SetupStatus(BaseModel):
    initialized: bool
    bootstrap_available: bool


class RepositoryView(BaseModel):
    github_repo_id: int
    url: str
    source_digest: str | None
    verified_refs: dict[str, str]


class OperationView(BaseModel):
    id: str
    project_id: str
    state: str
    phase: str
    code: str
    created_at: int
    attempts: int = 0
    next_retry_at: int | None = None
    repository: RepositoryView | None = None


class ProjectView(BaseModel):
    id: str
    slug: str
    name: str
    adapter_id: str
    upstream_url: str
    owner: str
    repo_name: str
    platforms: list[str]
    enabled: bool
    row_version: int
    source_visibility: str
    artifact_visibility: str
    page_visibility: str
    created_at: int
    operation: OperationView | None = None


class ProjectAccepted(BaseModel):
    project_id: str
    operation_id: str
    state: str


class ConfigView(BaseModel):
    id: str | None = None
    project_id: str | None = None
    kind: str
    schema_version: int = 1
    revision: int
    content: dict | None
    digest: str | None = None
    created_at: int | None = None


class EffectiveItem(BaseModel):
    content: dict | None
    source: str
    revision: int
    revision_id: str | None
    digest: str | None


class PlatformProgress(BaseModel):
    id: str
    platform: str | None
    state: str
    phase: str


class ProjectOverview(BaseModel):
    project_id: str
    name: str
    runs: list[PlatformProgress]
    known_tokens: int
    unknown_calls: int
