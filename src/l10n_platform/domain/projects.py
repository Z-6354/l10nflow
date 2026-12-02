from typing import Literal

from pydantic import Field, SecretStr, field_validator

from l10n_platform.domain.config import Contract
from l10n_platform.policies import Locale


class LoginInput(Contract):
    login: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: SecretStr = Field(min_length=1, max_length=256)


class SetupInput(LoginInput):
    password: SecretStr = Field(min_length=12, max_length=256)
    bootstrap_token: SecretStr = Field(min_length=24, max_length=256)


class ProjectInput(Contract):
    name: str = Field(min_length=1, max_length=120)
    slug: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    adapter_id: Literal["t3code", "generic"] = "t3code"
    upstream_url: str = Field(
        pattern=r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=512
    )
    owner: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")
    repo_name: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$"
    )
    platforms: list[Literal["web", "windows", "android", "linux"]] = Field(
        default_factory=lambda: ["web"], min_length=1, max_length=4
    )

    @field_validator("platforms")
    @classmethod
    def unique_platforms(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("duplicate platform")
        return value

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value):
        if not value.strip():
            raise ValueError("name must not be blank")
        return value.strip()

    @field_validator("repo_name")
    @classmethod
    def valid_repo_name(cls, value):
        if value in (".", ".."):
            raise ValueError("invalid repository name")
        return value


class ProjectPatch(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    enabled: bool | None = None
    page_visibility: Literal["private", "public"] | None = None


class OnboardInput(Contract):
    repository: str = Field(min_length=3, max_length=250)
    locale: Locale | None = None
    public: bool = False


class RepositoryInspection(Contract):
    repository: str
    default_branch: str
    latest_tag: str | None
    github_release_id: int | None = None
    source_sha: str
    adapter_id: Literal["t3code", "generic"]
    catalogs: list[str]
    platforms: list[str]
