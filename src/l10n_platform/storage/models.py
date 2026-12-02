from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class SystemState(Base):
    __tablename__ = "system_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    initialized: Mapped[bool] = mapped_column(Boolean, default=False)


class Admin(Base):
    __tablename__ = "admins"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    login: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(default="admin")
    disabled_at: Mapped[int | None] = mapped_column(default=None)


class SessionRecord(Base):
    __tablename__ = "sessions"
    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id"))
    csrf_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[int] = mapped_column(Integer)
    revoked_at: Mapped[int | None] = mapped_column(default=None)


class LoginThrottle(Base):
    __tablename__ = "login_throttles"
    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int] = mapped_column(default=0)
    window_start: Mapped[int] = mapped_column(Integer)


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    adapter_id: Mapped[str] = mapped_column(String(64))
    upstream_url: Mapped[str] = mapped_column(String(512))
    owner: Mapped[str] = mapped_column(String(100))
    repo_name: Mapped[str] = mapped_column(String(100))
    platforms: Mapped[list] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    source_visibility: Mapped[str] = mapped_column(default="private")
    artifact_visibility: Mapped[str] = mapped_column(default="private")
    page_visibility: Mapped[str] = mapped_column(default="private")
    onboarding: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    build_repository: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Pre-upgrade bindings are retained for existing projects and in-flight runs.
    legacy_build_repositories: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    def build_binding(self, platform, *, legacy=False):
        historical = (self.legacy_build_repositories or {}).get(platform)
        return historical if legacy else self.build_repository or historical

    row_version: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[int] = mapped_column(Integer)


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    state: Mapped[str] = mapped_column(default="PENDING")
    phase: Mapped[str] = mapped_column(default="GITHUB_PREFLIGHT")
    code: Mapped[str] = mapped_column(default="CAPABILITY_MISSING")
    created_at: Mapped[int] = mapped_column(Integer)


class ConfigRevision(Base):
    __tablename__ = "config_revisions"
    __table_args__ = (
        CheckConstraint(
            "scope = COALESCE(project_id, 'global')", name="revision_scope_matches_project"
        ),
        UniqueConstraint("scope", "kind", "revision"),
        UniqueConstraint("scope", "kind", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    scope: Mapped[str] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    content_json: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(71))
    created_by: Mapped[str] = mapped_column(ForeignKey("admins.id"))
    created_at: Mapped[int] = mapped_column(Integer)


class ConfigHead(Base):
    __tablename__ = "config_heads"
    __table_args__ = (
        CheckConstraint(
            "scope = COALESCE(project_id, 'global')", name="head_scope_matches_project"
        ),
        ForeignKeyConstraint(
            ["scope", "kind", "revision_id"],
            ["config_revisions.scope", "config_revisions.kind", "config_revisions.id"],
        ),
    )
    scope: Mapped[str] = mapped_column(String(40), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    revision_id: Mapped[str] = mapped_column(String(36))
    row_version: Mapped[int] = mapped_column(Integer)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    actor: Mapped[str] = mapped_column(String(64))
    event: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(128))
    redacted_json: Mapped[dict] = mapped_column(JSON, default=dict)
    time: Mapped[int] = mapped_column(Integer)


class VaultSecret(Base):
    __tablename__ = "vault_secrets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    purpose: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(256))
    revision: Mapped[int] = mapped_column(default=1)
    ciphertext: Mapped[str] = mapped_column(Text)
    revoked_at: Mapped[int | None] = mapped_column(default=None)


class NetworkProfile(Base):
    __tablename__ = "network_profiles"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    head_revision: Mapped[int] = mapped_column(default=1)
    enabled: Mapped[bool] = mapped_column(default=True)
    health: Mapped[str] = mapped_column(default="UNTESTED")
    last_code: Mapped[str | None]
    last_probe_at: Mapped[int | None]


class NetworkProfileRevision(Base):
    __tablename__ = "network_profile_revisions"
    __table_args__ = (UniqueConstraint("profile_id", "revision"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    profile_id: Mapped[str] = mapped_column(ForeignKey("network_profiles.id"))
    revision: Mapped[int] = mapped_column(Integer)
    content_json: Mapped[dict] = mapped_column(JSON)
    secret_id: Mapped[str | None] = mapped_column(ForeignKey("vault_secrets.id"))
    created_at: Mapped[int] = mapped_column(Integer)


class GithubConnection(Base):
    __tablename__ = "github_connections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id"))
    login: Mapped[str] = mapped_column(String(100))
    owner: Mapped[str] = mapped_column(String(100))
    installation_id: Mapped[int] = mapped_column(Integer)
    secret_id: Mapped[str] = mapped_column(ForeignKey("vault_secrets.id"))
    enabled: Mapped[bool] = mapped_column(default=True)
    capability_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    expires_at: Mapped[int | None]


class OAuthState(Base):
    __tablename__ = "oauth_states"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_hash: Mapped[str] = mapped_column(ForeignKey("sessions.id_hash"))
    installation_id: Mapped[int] = mapped_column(Integer)
    browser_hash: Mapped[str] = mapped_column(String(64))
    verifier_secret_id: Mapped[str] = mapped_column(ForeignKey("vault_secrets.id"))
    expires_at: Mapped[int] = mapped_column(Integer)
    consumed_at: Mapped[int | None]


class RepositoryBinding(Base):
    __tablename__ = "repositories"
    __table_args__ = (UniqueConstraint("project_id", "role"), UniqueConstraint("project_id", "id"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    role: Mapped[str] = mapped_column(default="source")
    github_repo_id: Mapped[int] = mapped_column(Integer, unique=True)
    owner: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(512))
    verified_refs: Mapped[dict] = mapped_column(JSON, default=dict)
    source_digest: Mapped[str | None]
    head_ref: Mapped[str | None] = mapped_column(String(128))
    head_sha: Mapped[str | None] = mapped_column(String(40))


class RepositoryJob(Base):
    __tablename__ = "repository_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "operation_id"], ["operations.project_id", "operations.id"]
        ),
        UniqueConstraint("project_id"),
    )
    operation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    connection_id: Mapped[str] = mapped_column(ForeignKey("github_connections.id"))
    network_snapshot: Mapped[dict] = mapped_column(JSON)
    source_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(Integer)
    lease_token: Mapped[int] = mapped_column(default=0)
    lease_expires_at: Mapped[int] = mapped_column(default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    next_retry_at: Mapped[int] = mapped_column(default=0)
    request_cancelled: Mapped[bool] = mapped_column(default=False)


class OutboxRecord(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "operation_id"], ["operations.project_id", "operations.id"]
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    operation_id: Mapped[str] = mapped_column(String(36))
    action_type: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True)
    payload_digest: Mapped[str] = mapped_column(String(71))
    state: Mapped[str] = mapped_column(default="INTENT")
    external_ref: Mapped[str | None]


class LeaseRecord(Base):
    __tablename__ = "leases"
    resource_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner: Mapped[str] = mapped_column(String(36))
    token: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[int] = mapped_column(Integer)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    scope: Mapped[str] = mapped_column(String(200), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_digest: Mapped[str] = mapped_column(String(71))
    response_json: Mapped[dict] = mapped_column(JSON)
    status: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer)


class Provider(Base):
    __tablename__ = "providers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    protocol: Mapped[str] = mapped_column(String(40))
    endpoint: Mapped[str] = mapped_column(String(512))
    network_profile_ref: Mapped[str | None] = mapped_column(String(128))
    timeout_seconds: Mapped[int] = mapped_column(default=180)
    created_at: Mapped[int] = mapped_column(Integer)


class ModelSpec(Base):
    __tablename__ = "model_specs"
    __table_args__ = (
        UniqueConstraint("provider_id", "label"),
        UniqueConstraint("id", "provider_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    provider_id: Mapped[str] = mapped_column(ForeignKey("providers.id"))
    label: Mapped[str] = mapped_column(String(80))
    api_model_id: Mapped[str] = mapped_column(String(200))
    context_tokens: Mapped[int] = mapped_column(Integer)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(Integer)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("provider_id", "label"),
        UniqueConstraint("id", "provider_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    provider_id: Mapped[str] = mapped_column(ForeignKey("providers.id"))
    label: Mapped[str] = mapped_column(String(80))
    quota_group: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(default="ACTIVE")
    created_at: Mapped[int] = mapped_column(Integer)


class Credential(Base):
    __tablename__ = "credentials"
    __table_args__ = (UniqueConstraint("account_id", "priority"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    purpose: Mapped[str] = mapped_column(default="translation")
    vault_secret_id: Mapped[str] = mapped_column(ForeignKey("vault_secrets.id"))
    priority: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(default=True)
    fingerprint: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[int] = mapped_column(Integer)
    revoked_at: Mapped[int | None]


class ResourcePool(Base):
    __tablename__ = "resource_pools"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(String(80))
    head_revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[int] = mapped_column(Integer)


class ResourcePoolRevision(Base):
    __tablename__ = "resource_pool_revisions"
    __table_args__ = (UniqueConstraint("pool_id", "revision"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    pool_id: Mapped[str] = mapped_column(ForeignKey("resource_pools.id"))
    revision: Mapped[int] = mapped_column(Integer)
    routes_json: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer)


class ResourceHealth(Base):
    __tablename__ = "resource_health"
    resource_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(32))
    scope_id: Mapped[str] = mapped_column(String(80))
    state: Mapped[str] = mapped_column(default="HEALTHY")
    cooldown_until: Mapped[int] = mapped_column(default=0)
    reason: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[int] = mapped_column(Integer)


class CatalogSnapshot(Base):
    __tablename__ = "catalog_snapshots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    source_lock_id: Mapped[str | None] = mapped_column(String(128))
    extractor_revision: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(71))
    created_at: Mapped[int] = mapped_column(Integer)


class SourceUnit(Base):
    __tablename__ = "source_units"
    __table_args__ = (
        UniqueConstraint("project_id", "semantic_context", "source_digest"),
        UniqueConstraint("project_id", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    semantic_context: Mapped[str] = mapped_column(String(200))
    source_text: Mapped[str] = mapped_column(Text)
    source_digest: Mapped[str] = mapped_column(String(71))
    format: Mapped[str] = mapped_column(String(32))
    placeholders: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer)


class Occurrence(Base):
    __tablename__ = "occurrences"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "unit_id"], ["source_units.project_id", "source_units.id"]
        ),
        UniqueConstraint("project_id", "snapshot_id", "platform", "path", "runtime_key"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("catalog_snapshots.id"))
    unit_id: Mapped[str] = mapped_column(String(36))
    platform: Mapped[str] = mapped_column(String(32))
    path: Mapped[str] = mapped_column(String(512))
    runtime_key: Mapped[str] = mapped_column(String(256))


class Translation(Base):
    __tablename__ = "translations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "unit_id"], ["source_units.project_id", "source_units.id"]
        ),
        UniqueConstraint("project_id", "unit_id", "locale", "variant_revision"),
        UniqueConstraint("project_id", "unit_id", "locale", "id"),
        UniqueConstraint("project_id", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    unit_id: Mapped[str] = mapped_column(String(36))
    locale: Mapped[str] = mapped_column(String(16))
    variant_revision: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(32))
    locked: Mapped[bool] = mapped_column(default=False)
    validation_revision: Mapped[str] = mapped_column(String(32))
    glossary_revision: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[int] = mapped_column(Integer)


class TranslationProvenance(Base):
    __tablename__ = "translation_provenance"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "translation_id"], ["translations.project_id", "translations.id"]
        ),
    )
    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    translation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_id: Mapped[str | None]
    upstream_source: Mapped[str | None] = mapped_column(String(64))
    glossary_rev: Mapped[str] = mapped_column(String(32))
    model_ref: Mapped[str | None] = mapped_column(String(80))


class TranslationHead(Base):
    __tablename__ = "translation_heads"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "unit_id", "locale", "translation_id"],
            [
                "translations.project_id",
                "translations.unit_id",
                "translations.locale",
                "translations.id",
            ],
        ),
    )
    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    unit_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    locale: Mapped[str] = mapped_column(String(16), primary_key=True)
    translation_id: Mapped[str] = mapped_column(String(36))
    row_version: Mapped[int] = mapped_column(default=1)


class TranslationJob(Base):
    __tablename__ = "translation_jobs"
    __table_args__ = (UniqueConstraint("project_id", "request_hash"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"))
    unit_set_digest: Mapped[str] = mapped_column(String(71))
    request_hash: Mapped[str] = mapped_column(String(71))
    state: Mapped[str] = mapped_column(default="CREATED")
    retry_epoch: Mapped[int] = mapped_column(default=0)
    locale: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)


class CallAttempt(Base):
    __tablename__ = "call_attempts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    job_id: Mapped[str] = mapped_column(ForeignKey("translation_jobs.id"))
    provider_id: Mapped[str | None] = mapped_column(String(36))
    model_id: Mapped[str | None] = mapped_column(String(36))
    account_id: Mapped[str | None] = mapped_column(String(36))
    credential_id: Mapped[str | None] = mapped_column(String(36))
    state: Mapped[str] = mapped_column(String(32))
    error_class: Mapped[str | None] = mapped_column(String(64))
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    external_request_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[int] = mapped_column(Integer)


class UsageEvent(Base):
    __tablename__ = "usage_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    request_id: Mapped[str] = mapped_column(String(64))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    job_id: Mapped[str | None] = mapped_column(String(36))
    model_id: Mapped[str | None] = mapped_column(String(36))
    key_id: Mapped[str | None] = mapped_column(String(36))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cached_tokens: Mapped[int] = mapped_column(default=0)
    usage_status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[int] = mapped_column(Integer)


class GlossaryRevision(Base):
    __tablename__ = "glossary_revisions"
    __table_args__ = (UniqueConstraint("scope", "revision"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"))
    scope: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column(Integer)
    digest: Mapped[str] = mapped_column(String(71))
    entries: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer)


class TemplateVersion(Base):
    __tablename__ = "template_versions"
    __table_args__ = (UniqueConstraint("template_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    template_id: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(32))
    schema_rev: Mapped[int] = mapped_column(default=1)
    body_digest: Mapped[str] = mapped_column(String(71))
    body_text: Mapped[str] = mapped_column(Text)
    immutable: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[int] = mapped_column(Integer)


class Release(Base):
    __tablename__ = "releases"
    __table_args__ = (
        UniqueConstraint("project_id", "platform", "version"),
        UniqueConstraint("project_id", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    platform: Mapped[str] = mapped_column(String(16), default="legacy")
    version: Mapped[str] = mapped_column(String(32))
    source_sha: Mapped[str | None] = mapped_column(String(64))
    source_tag: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(default="RESERVED")
    release_lock: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer)
    published_at: Mapped[int | None] = mapped_column(Integer)


class R2UploadTicket(Base):
    __tablename__ = "r2_upload_tickets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"))
    candidate_sha: Mapped[str] = mapped_column(String(40))
    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    expires_at: Mapped[int] = mapped_column(Integer)
    used_at: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer)


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    release_id: Mapped[str | None] = mapped_column(ForeignKey("releases.id"))
    kind: Mapped[str] = mapped_column(String(40))
    stage: Mapped[str] = mapped_column(default="final")
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    storage_ref: Mapped[str] = mapped_column(String(256))
    storage_backend: Mapped[str] = mapped_column(String(16), default="local")
    storage_key: Mapped[str | None] = mapped_column(String(512))
    visibility: Mapped[str] = mapped_column(default="private")
    candidate_sha: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[int] = mapped_column(Integer)


class ChannelHead(Base):
    __tablename__ = "channel_heads"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), primary_key=True)
    arch: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel: Mapped[str] = mapped_column(String(32), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer)
    manifest_digest: Mapped[str] = mapped_column(String(71))
    manifest_json: Mapped[dict] = mapped_column(JSON)
    row_version: Mapped[int] = mapped_column(default=1)
    updated_at: Mapped[int] = mapped_column(Integer)


class ChannelManifest(Base):
    __tablename__ = "channel_manifests"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "platform",
            "arch",
            "channel",
            "sequence",
            name="uq_channel_manifests_sequence",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    platform: Mapped[str] = mapped_column(String(32))
    arch: Mapped[str] = mapped_column(String(32))
    channel: Mapped[str] = mapped_column(String(32))
    sequence: Mapped[int] = mapped_column(Integer)
    manifest_digest: Mapped[str] = mapped_column(String(71))
    manifest_json: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(Integer)


class DownloadEvent(Base):
    __tablename__ = "download_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"))
    source: Mapped[str] = mapped_column(String(32), default="platform")
    request_range: Mapped[str | None] = mapped_column(String(64))
    bytes: Mapped[int] = mapped_column(default=0)
    outcome: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[int] = mapped_column(Integer)


class BuildJob(Base):
    __tablename__ = "build_jobs"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    release_id: Mapped[str | None] = mapped_column(ForeignKey("releases.id"))
    platform: Mapped[str] = mapped_column(String(32))
    arch: Mapped[str] = mapped_column(String(32))
    candidate_sha: Mapped[str] = mapped_column(String(64))
    toolchain_digest: Mapped[str] = mapped_column(String(71))
    kind: Mapped[str] = mapped_column(String(40), default="web_bundle")
    state: Mapped[str] = mapped_column(default="PENDING")
    attempts: Mapped[int] = mapped_column(default=0)
    result_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)


class Deployment(Base):
    __tablename__ = "deployments"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    release_id: Mapped[str] = mapped_column(ForeignKey("releases.id"))
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"))
    target_ref: Mapped[str] = mapped_column(String(256))
    previous_ref: Mapped[str | None] = mapped_column(String(256))
    current_ref: Mapped[str | None] = mapped_column(String(256))
    state: Mapped[str] = mapped_column(String(32))
    receipt: Mapped[dict] = mapped_column(JSON, default=dict)
    receipt_digest: Mapped[str] = mapped_column(String(71))
    created_at: Mapped[int] = mapped_column(Integer)


class VersionCounter(Base):
    __tablename__ = "version_counters"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    counter: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)


class ProjectSchedule(Base):
    __tablename__ = "project_schedules"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    last_discovery_at: Mapped[int] = mapped_column(default=0)
    next_discovery_at: Mapped[int] = mapped_column(default=0)
    state: Mapped[str] = mapped_column(default="IDLE")
    reason: Mapped[str | None]
    lease_token: Mapped[int] = mapped_column(default=0)
    wake_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class UpstreamRelease(Base):
    __tablename__ = "upstream_releases"
    __table_args__ = (
        Index("ix_upstream_releases_project_repository_tag", "project_id", "repository", "tag"),
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    github_release_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repository: Mapped[str] = mapped_column(String(201))
    tag: Mapped[str] = mapped_column(String(255))
    commit_sha: Mapped[str] = mapped_column(String(40))
    discovered_at: Mapped[int] = mapped_column(Integer)
    localization_run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"))


class UpstreamPlatformRun(Base):
    __tablename__ = "upstream_platform_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "github_release_id"],
            ["upstream_releases.project_id", "upstream_releases.github_release_id"],
        ),
        ForeignKeyConstraint(["project_id", "run_id"], ["runs.project_id", "runs.id"]),
    )
    project_id: Mapped[str] = mapped_column(primary_key=True)
    github_release_id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36))


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (UniqueConstraint("project_id", "id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    kind: Mapped[str] = mapped_column(String(32), default="LOCALIZE")
    state: Mapped[str] = mapped_column(default="PENDING")
    phase: Mapped[str] = mapped_column(String(32), default="QUEUED")
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    error_code: Mapped[str | None]
    attempts: Mapped[int] = mapped_column(default=0)
    lease_token: Mapped[int] = mapped_column(default=0)
    lease_expires_at: Mapped[int] = mapped_column(default=0)
    next_retry_at: Mapped[int] = mapped_column(default=0)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)


class RunStep(Base):
    __tablename__ = "run_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "name"),
        UniqueConstraint("run_id", "position"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    name: Mapped[str] = mapped_column(String(32))
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(default="PENDING")
    attempts: Mapped[int] = mapped_column(default=0)
    result: Mapped[dict | None] = mapped_column(JSON)
    error_code: Mapped[str | None]
    started_at: Mapped[int | None] = mapped_column(default=None)
    finished_at: Mapped[int | None] = mapped_column(default=None)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
