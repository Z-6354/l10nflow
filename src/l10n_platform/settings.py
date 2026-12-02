import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from l10n_platform.toolchains import Toolchains, toolchain_settings_source


def _runtime_yaml(settings_cls):
    override = os.getenv("L10NFLOW_RUNTIME_CONFIG")
    if override is not None:
        path = Path(override).expanduser()
    else:
        module = Path(__file__).resolve()
        packaged = module.with_name("_runtime.yaml")
        path = packaged if packaged.is_file() else module.parents[2] / "config/runtime.yaml"

    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if override is None:
            return {}
        raise ValueError(f"Runtime configuration file not found: {path}") from None
    except (OSError, UnicodeError):
        raise ValueError(f"Cannot read runtime configuration: {path}") from None

    try:
        values = yaml.safe_load(contents)
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in runtime configuration: {path}") from None
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise ValueError(f"Runtime configuration must be a mapping: {path}")
    unknown = values.keys() - settings_cls.model_fields.keys()
    if unknown:
        raise ValueError(
            f"Unknown runtime configuration keys in {path}: {sorted(map(str, unknown))}"
        )
    return values


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="L10NFLOW_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
        hide_input_in_errors=True,
    )

    toolchains: Toolchains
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
    github_uploads_base_url: str = "https://uploads.github.com"
    github_api_version: str = Field(default="2022-11-28", pattern=r"^\d{4}-\d{2}-\d{2}$")
    github_allowed_hosts: tuple[str, ...] = (
        "api.github.com",
        "github.com",
        "raw.githubusercontent.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "uploads.github.com",
    )
    github_actions_artifact_host_pattern: str = (
        r"productionresultssa[0-9]{1,3}\.blob\.core\.windows\.net"
    )
    github_tree_max_response_bytes: int = Field(default=16 * 1024**2, gt=0)
    github_tree_max_directory_requests: int = Field(default=100, gt=0)
    github_per_page: int = Field(default=100, ge=1, le=100)
    github_max_pages: int = Field(default=1000, gt=0)
    github_actions_max_pages: int = Field(default=10, gt=0)
    github_actions_dispatch_clock_skew_seconds: int = Field(default=60, ge=0)
    github_rate_limit_default_retry_seconds: int = Field(default=60, gt=0)
    github_rate_limit_max_retry_seconds: int = Field(default=2592000, gt=0)
    github_jwt_skew_seconds: int = Field(default=30, ge=0)
    github_jwt_ttl_seconds: int = Field(default=540, gt=0, le=600)
    github_ref_verify_attempts: int = Field(default=3, gt=0)
    github_ref_verify_backoff_seconds: float = Field(default=0.25, ge=0, allow_inf_nan=False)
    github_release_upload_chunk_bytes: int = Field(default=1024**2, gt=0)
    github_release_upload_timeout_seconds: int = Field(default=600, gt=0)
    github_oauth_state_ttl_seconds: int = Field(default=600, gt=0)
    github_token_refresh_leeway_seconds: int = Field(default=60, ge=0)
    github_refresh_lease_seconds: int = Field(default=300, gt=0)
    github_token_default_ttl_seconds: int = Field(default=28800, gt=0)
    github_refresh_retry_after_seconds: int = Field(default=5, gt=0)
    workflow_ref_prefix: str = Field(
        default="l10nflow-workflow-", pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$", max_length=100
    )
    network_max_response_bytes: int = Field(default=2 * 1024**2, gt=0)
    http_user_agent: str = Field(default="L10nFlow/0.1", pattern=r"^[!-~][ -~]*$")
    network_connect_timeout_seconds: float = Field(default=10, gt=0, allow_inf_nan=False)
    model_lease_poll_interval_seconds: float = Field(default=0.1, gt=0, allow_inf_nan=False)
    network_close_grace_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    download_chunk_bytes: int = Field(default=1024**2, gt=0)
    direct_egress_timeout_seconds: int = Field(default=20, gt=0)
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
    legacy_workflow_blobs: dict[str, list[str]] = Field(default_factory=dict)

    controller_poll_interval_seconds: float = Field(default=3, gt=0, allow_inf_nan=False)
    runner_maintenance_interval_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    worker_poll_interval_seconds: float = Field(default=3, gt=0, allow_inf_nan=False)
    controller_batch_size: int = Field(default=10, gt=0)
    operation_retry_max_seconds: int = Field(default=120, gt=0)
    operation_retry_max_exponent: int = Field(default=6, ge=0, le=30)
    operation_config_blocked_retry_seconds: int = Field(default=60, gt=0)
    hosted_build_deadline_seconds: int = Field(default=7200, gt=0)
    preview_build_poll_seconds: int = Field(default=90, gt=0)
    hosted_build_poll_seconds: int = Field(default=60, gt=0)
    release_approval_poll_seconds: int = Field(default=60, gt=0)
    run_defer_min_seconds: int = Field(default=30, gt=0)
    run_defer_default_seconds: int = Field(default=300, gt=0)
    run_config_blocked_retry_seconds: int = Field(default=300, gt=0)
    run_network_retry_min_seconds: int = Field(default=60, gt=0)
    run_heartbeat_join_timeout_seconds: float = Field(default=2, gt=0, allow_inf_nan=False)
    local_build_timeout_seconds: int = Field(default=3600, gt=0)
    preview_build_deadline_seconds: int = Field(default=7200, gt=0)
    git_probe_timeout_seconds: int = Field(default=30, gt=0)
    workspace_incomplete_ttl_seconds: int = Field(default=3600, gt=0)
    git_index_batch_size: int = Field(default=100, gt=0)
    git_guard_poll_seconds: float = Field(default=2, gt=0, allow_inf_nan=False)
    git_max_stdout_bytes: int = Field(default=16 * 1024**2, gt=0)
    git_fetch_blob_batch_size: int = Field(default=200, gt=0)
    git_commit_author_name: str = Field(default="L10nFlow", min_length=1)
    git_commit_author_email: str = Field(default="l10nflow@example.invalid", min_length=1)
    github_git_commit_author_email: str = Field(
        default="l10nflow@users.noreply.github.com", min_length=1
    )
    git_max_refspecs: int = Field(default=20000, gt=0)
    git_push_batch_size: int = Field(default=100, gt=0)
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
    r2_timeout_seconds: int = Field(default=60, gt=0)
    r2_region: str = Field(default="auto", pattern=r"^[a-z0-9-]+$")
    r2_cache_control: str = "public, max-age=31536000, immutable"
    r2_presign_ttl_seconds: int = Field(default=1800, gt=0, le=604800)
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

    model_quota_group_concurrency: int = Field(default=8, ge=1)
    model_project_concurrency: int = Field(default=8, ge=0)
    model_quota_isolation_seconds: int = Field(default=1800, ge=0)
    model_auth_isolation_seconds: int = Field(default=86400, ge=0)
    model_rate_limit_cooldown_seconds: int = Field(default=60, ge=0)
    model_error_cooldown_seconds: int = Field(default=30, ge=0)
    model_lease_grace_seconds: int = Field(default=60, ge=1)
    model_lease_heartbeat_divisor: int = Field(default=3, ge=2)
    model_lease_retry_delay_seconds: float = Field(default=1, gt=0, allow_inf_nan=False)
    model_saturated_retry_after_seconds: int = Field(default=30, ge=1)
    model_slot_wait_timeout_seconds: float = Field(default=180, gt=0, allow_inf_nan=False)
    model_slot_poll_interval_seconds: float = Field(default=0.25, gt=0, allow_inf_nan=False)
    translation_prompts_dir: Path | None = None
    translation_context_input_ratio: float = Field(default=0.6, gt=0, le=1)
    token_estimator_chars_per_token: int = Field(default=3, ge=1)
    token_estimator_item_input_overhead: int = Field(default=16, ge=0)
    token_estimator_item_output_overhead: int = Field(default=8, ge=0)
    llm_temperature: float = Field(default=0, ge=0, le=2)
    model_max_response_bytes: int = Field(default=1048576, ge=1)
    discovery_webhook_cooldown_seconds: int = Field(default=60, ge=0)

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
    max_patch_files: int = Field(default=43, gt=0)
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

    @field_validator("git_commit_author_name", "git_commit_author_email")
    @classmethod
    def validate_git_identity(cls, value):
        if not value.strip() or re.search(r"[<>\x00-\x1f\x7f]", value):
            raise ValueError("Git identity must be nonblank and contain no delimiters or controls")
        return value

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

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
            lambda: _runtime_yaml(settings_cls),
            toolchain_settings_source,
        )

    @field_validator("master_key_file", "signing_key_file", mode="before")
    @classmethod
    def expand_key_home(cls, value):
        return Path(value).expanduser() if isinstance(value, (str, Path)) else value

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

    @field_validator("github_api_base_url", "github_uploads_base_url", "github_web_base_url")
    @classmethod
    def validate_github_base_url(cls, value):
        value = cls.validate_public_base_url(value)
        parsed = urlsplit(value)
        if (
            "?" in value
            or "#" in value
            or not re.fullmatch(r"(?:/[A-Za-z0-9_.~-]+)*", parsed.path)
            or any(segment in (".", "..") for segment in parsed.path.split("/"))
        ):
            raise ValueError("GitHub base URL must use a fixed HTTPS path")
        return value

    @field_validator("github_actions_artifact_host_pattern")
    @classmethod
    def validate_artifact_host_pattern(cls, value):
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError("invalid Actions artifact host pattern") from exc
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
