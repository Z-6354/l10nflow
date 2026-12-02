from pydantic import Field

from l10n_platform.domain.config import Contract
from l10n_platform.policies import Locale


class RunInput(Contract):
    pool_id: str = Field(min_length=1, max_length=36)
    locale: Locale | None = None


class RunStepView(Contract):
    name: str
    position: int
    state: str
    attempts: int
    error_code: str | None
    result: dict | None
    started_at: int | None
    finished_at: int | None


class RunView(Contract):
    id: str
    project_id: str
    kind: str
    scheduled_platform: str | None = None
    state: str
    phase: str
    error_code: str | None
    result: dict | None
    attempts: int
    created_at: int
    updated_at: int
    diagnostic: dict | None = None
    steps: list[RunStepView] = Field(default_factory=list)
