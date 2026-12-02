import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="L10NFLOW_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    mcp_api_url: str | None = None
    mcp_login: str | None = None
    mcp_password: SecretStr | None = None
    runner_concurrency: int = Field(default=4, ge=1, le=16)
    runner_project_concurrency: int = Field(default=1, ge=1, le=16)
    discovery_concurrency: int = Field(default=4, ge=1, le=16)
    database_url: str = "sqlite:///state/platform.sqlite"
    bootstrap_token: SecretStr | None = None
    bootstrap_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    session_ttl_seconds: int = Field(default=28800, ge=300, le=86400)
    secure_cookies: bool = True
    web_dist: Path = Path("web/dist")
    master_key_file: Path = Path.home() / ".local/share/l10nflow/keys/master.key"
    workspace_root: Path = Path("state/projects")
    github_proxy_required: bool = True
    github_api_base_url: str = "https://api.github.com"
    github_web_base_url: str = "https://github.com"
    github_incremental_mode: bool = False
    github_app_id: int | None = None
    github_client_id: str | None = None
    github_client_secret: SecretStr | None = None
    nightly_project_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    nightly_tag: str | None = Field(
        default=None,
        max_length=255,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*-nightly[.][A-Za-z0-9._-]+$",
    )
    github_webhook_secret: SecretStr | None = None
    github_private_key_file: Path | None = None
    github_callback_url: str | None = None
    kaggle_executable: str = "kaggle"
    kaggle_owner: str | None = None
    kaggle_token_file: Path | None = None
    kaggle_download_proxy: SecretStr | None = None
    windows_local_build_command: Path | None = None
    android_local_build_command: Path | None = None
    shared_build_repository: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$"
    )
    shared_build_repository_id: int | None = Field(default=None, gt=0)
    shared_build_installation_id: int | None = Field(default=None, gt=0)
    windows_build_repository: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$"
    )
    windows_public_acceptance_repo_id: int | None = Field(default=None, gt=0)
    windows_public_acceptance_project_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f-]{36}$"
    )
    windows_public_acceptance_run_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    windows_build_repository_id: int | None = Field(default=None, gt=0)
    windows_build_installation_id: int | None = Field(default=None, gt=0)

    operation_lease_seconds: int = Field(default=900, ge=120, le=3600)
    git_timeout_seconds: int = Field(default=300, ge=10, le=1800)
    signing_key_file: Path = Path.home() / ".local/share/l10nflow/keys/release-signing.pem"
    signing_key_id: str = "release-1"
    artifact_root: Path = Path("state/artifacts")
    artifact_min_free_bytes: int = Field(default=0, ge=0)
    artifact_cleanup_hours: int = Field(default=24, ge=1, le=720)
    deploy_root: Path = Path("state/deploy")
    web_autodeploy_project_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    public_base_url: str | None = None
    r2_endpoint: str | None = None
    r2_bucket: str | None = None
    r2_access_key_id: str | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_public_base_url: str | None = None
    r2_prefix: str = "l10nflow"
    r2_upload_ticket_secret: SecretStr | None = None
    r2_upload_ticket_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    channel_ttl_seconds: int = Field(default=86400, ge=300, le=2592000)
    release_retention_count: int = Field(default=3, ge=0, le=1000)
    extractor_bridge: Path | None = None
    extractor_revision: str = Field(default="t3code-1.0.0", min_length=1, max_length=64)
    extractor_timeout_seconds: int = Field(default=120, ge=10, le=600)
    extractor_source_paths: str = ""
    run_lease_seconds: int = Field(default=900, ge=120, le=3600)
    public_rate_limit_per_minute: int = Field(default=600, ge=0, le=100000)
    download_rate_limit_per_minute: int = Field(default=240, ge=0, le=100000)
    rate_limit_max_identities: int = Field(default=50000, ge=100, le=1000000)
    trust_proxy_headers: bool = False
    trusted_proxies: str = "127.0.0.1,::1"
    metrics_token: SecretStr | None = None
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_json: bool = False

    # Artifact, archive and transfer limits (bytes unless otherwise specified).
    artifact_max_bytes: int = Field(default=2 * 1024**3, gt=0)
    artifact_chunk_bytes: int = Field(default=1024**2, gt=0)
    download_lease_seconds: int = Field(default=3600, gt=0)
    max_feed_bytes: int = Field(default=64 * 1024, gt=0)
    download_stream_chunk_bytes: int = Field(default=64 * 1024, gt=0)
    download_cache_max_age_seconds: int = Field(default=3600, ge=0)
    deploy_max_files: int = Field(default=10_000, gt=0)
    deploy_max_uncompressed_bytes: int = Field(default=1024**3, gt=0)
    max_patch_bytes: int = Field(default=1024**2, gt=0)
    max_patch_expanded_bytes: int = Field(default=32 * 1024**2, gt=0)
    source_max_files: int = Field(default=200_000, gt=0)
    source_max_bytes: int = Field(default=2 * 1024**3, gt=0)
    source_archive_overhead_bytes: int = Field(default=64 * 1024**2, ge=0)
    apk_directory_limit_bytes: int = Field(default=8 * 1024**2, gt=0)
    apk_entry_limit: int = Field(default=20_000, gt=0)
    kaggle_apk_max_bytes: int = Field(default=512 * 1024**2, gt=0)
    kaggle_receipt_max_bytes: int = Field(default=4096, gt=0)
    kaggle_cli_timeout_seconds: int = Field(default=60, gt=0)
    kaggle_transfer_timeout_seconds: int = Field(default=120, gt=0)
    kaggle_download_chunk_bytes: int = Field(default=5 * 1024**2, gt=0)
    kaggle_download_concurrency: int = Field(default=8, gt=0)
    kaggle_http_timeout_seconds: int = Field(default=20, gt=0)
    kaggle_output_page_size: int = Field(default=20, gt=0)
    kaggle_listing_max_bytes: int = Field(default=2 * 1024**2, gt=0)
    kaggle_chunk_max_retries: int = Field(default=3, gt=0)
    kaggle_output_api_url: str = (
        "https://api.kaggle.com/v1/kernels.KernelsApiService/ListKernelSessionOutput"
    )
    kaggle_allowed_download_host: str = Field(
        default="www.kaggleusercontent.com", pattern=r"^[a-z0-9.-]+$"
    )
    github_artifact_max_bytes: int = Field(default=512 * 1024**2, gt=0)
    github_redirect_max_bytes: int = Field(default=64 * 1024, gt=0)
    pe_max_resource_bytes: int = Field(default=2 * 1024**2, gt=0)
    pe_max_version_bytes: int = Field(default=64 * 1024, gt=0)
    zip_max_central_bytes: int = Field(default=4096, gt=0)
    archive_chunk_bytes: int = Field(default=1024**2, gt=0)

    argon2_time_cost: int = Field(default=3, gt=0)
    argon2_memory_cost: int = Field(default=65_536, ge=8)
    argon2_parallelism: int = Field(default=2, gt=0)
    session_cookie_name: str = Field(
        default="l10nflow_session", pattern=r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$"
    )
    login_client_max_attempts: int = Field(default=10, gt=0)
    login_global_max_attempts: int = Field(default=100, gt=0)
    login_throttle_window_seconds: int = Field(default=300, gt=0)
    rate_limit_window_seconds: int = Field(default=60, gt=0)
    network_probe_cooldown_seconds: int = Field(default=10, ge=0)
    network_probe_download_url: str = (
        "https://raw.githubusercontent.com/github/gitignore/main/README.md"
    )
    network_probe_max_bytes: int = Field(default=1024**2, gt=0)
    github_oauth_state_ttl_seconds: int = Field(default=600, gt=0)
    github_oauth_success_redirect: str = Field(default="/admin?github=connected", min_length=1)

    # Keep the existing endpoint defaults while publishing and enforcing limits from one place.
    api_default_page_limit: int = Field(default=100, gt=0)
    api_max_page_limit: int = Field(default=500, gt=0)
    api_standard_page_default_limit: int = Field(default=50, gt=0)
    api_standard_page_max_limit: int = Field(default=200, gt=0)
    api_compact_page_default_limit: int = Field(default=20, gt=0)
    api_compact_page_max_limit: int = Field(default=100, gt=0)
    public_page_default_limit: int = Field(default=20, gt=0)
    public_page_max_limit: int = Field(default=100, gt=0)
    public_history_page_default_limit: int = Field(default=50, gt=0)
    public_history_page_max_limit: int = Field(default=200, gt=0)

    @field_validator("kaggle_output_api_url", "network_probe_download_url")
    @classmethod
    def validate_download_endpoint(cls, value):
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or "\\" in value
            or any(ord(c) < 32 or c.isspace() for c in value)
        ):
            raise ValueError("download endpoint must be absolute HTTPS without credentials")
        return value

    @model_validator(mode="after")
    def validate_argon2_costs(self):
        if self.argon2_memory_cost < 8 * self.argon2_parallelism:
            raise ValueError("Argon2 memory cost must be at least eight times parallelism")
        return self

    def extractor_source_path_list(self) -> tuple[str, ...]:
        values = []
        for part in self.extractor_source_paths.split(","):
            part = part.strip()
            if not part:
                continue
            if part.startswith("/") or ".." in part.split("/") or "\\" in part or "\x00" in part:
                raise ValueError("extractor source paths must stay inside the workspace")
            values.append(part)
        return tuple(values)

    def trusted_proxy_set(self) -> set[str]:
        values = set()
        for part in self.trusted_proxies.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                values.add(str(ipaddress.ip_address(part)))
            except ValueError:
                continue
        return values

    @field_validator("public_base_url")
    @classmethod
    def validate_public_base_url(cls, value):
        if value is None:
            return None
        value = value.rstrip("/")
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.port not in (None, 443)
            or any(ord(c) < 32 or c.isspace() for c in value)
        ):
            raise ValueError("public base URL must be absolute HTTPS without credentials")
        return value

    @model_validator(mode="after")
    def validate_windows_build_target(self):
        shared = (
            self.shared_build_repository,
            self.shared_build_repository_id,
            self.shared_build_installation_id,
        )
        if any(value is not None for value in shared) and None in shared:
            raise ValueError(
                "Shared build target needs repository, repository ID and installation ID"
            )
        values = (
            self.windows_build_repository,
            self.windows_build_repository_id,
            self.windows_build_installation_id,
        )
        if any(value is not None for value in values) and not all(
            value is not None for value in values
        ):
            raise ValueError(
                "Windows build target needs repository, repository ID and installation ID"
            )
        public_acceptance = (
            self.windows_public_acceptance_repo_id,
            self.windows_public_acceptance_project_id,
            self.windows_public_acceptance_run_id,
        )
        if any(value is not None for value in public_acceptance) and None in public_acceptance:
            raise ValueError(
                "public Windows acceptance requires exact repository, project and run IDs"
            )
        return self

    @model_validator(mode="after")
    def validate_operation_timeouts(self):
        if (self.nightly_project_id is None) != (self.nightly_tag is None):
            raise ValueError("Nightly discovery requires a project ID and pinned tag")
        if self.operation_lease_seconds < self.git_timeout_seconds * 2:
            raise ValueError("operation lease must be at least twice the Git command timeout")
        return self
