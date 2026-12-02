import re
from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy import and_, or_

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


def page_limit(default_field: str, max_field: str):
    # Expose built-in defaults in the contract while enforcing each app's settings at runtime.
    default = Settings.model_fields[default_field].default
    maximum = Settings.model_fields[max_field].default

    def get_limit(
        request: Request,
        limit: int = Query(default=default, ge=1, json_schema_extra={"maximum": maximum}),
    ) -> int:
        settings = request.app.state.settings
        maximum = getattr(settings, max_field)
        if max_field.startswith("api_"):
            maximum = min(maximum, settings.api_max_page_limit)
        if "limit" not in request.query_params:
            return min(getattr(settings, default_field), maximum)
        if limit > maximum:
            raise DomainError("CONFIG_INVALID", 422, "分页大小超过上限")
        return limit

    return Depends(get_limit)


ApiPageLimit = Annotated[int, page_limit("api_default_page_limit", "api_max_page_limit")]
StandardPageLimit = Annotated[
    int, page_limit("api_standard_page_default_limit", "api_standard_page_max_limit")
]
OverviewPageLimit = Annotated[
    int, page_limit("api_standard_page_default_limit", "api_compact_page_max_limit")
]
StatsPageLimit = Annotated[int, page_limit("api_default_page_limit", "api_standard_page_max_limit")]
CompactPageLimit = Annotated[
    int, page_limit("api_compact_page_default_limit", "api_compact_page_max_limit")
]
PublicPageLimit = Annotated[int, page_limit("public_page_default_limit", "public_page_max_limit")]
PublicHistoryPageLimit = Annotated[
    int, page_limit("public_history_page_default_limit", "public_history_page_max_limit")
]

MAX_CURSOR_INT = 2**63 - 1
IDENTITY = re.compile(r"^[0-9a-f-]{36}$")


def parse_release_cursor(cursor):
    if not cursor:
        return None
    created, separator, identity = cursor.partition(":")
    if (
        separator != ":"
        or not created
        or not created.isascii()
        or not created.isdigit()
        or len(created) > 19
        or not IDENTITY.fullmatch(identity)
    ):
        raise DomainError("CONFIG_INVALID", 422, "分页游标无效")
    value = int(created)
    if value > MAX_CURSOR_INT:
        raise DomainError("CONFIG_INVALID", 422, "分页游标无效")
    return value, identity


def apply_release_cursor(query, model, cursor):
    parsed = parse_release_cursor(cursor)
    if parsed is None:
        return query
    created, identity = parsed
    return query.where(
        or_(
            model.created_at < created,
            and_(model.created_at == created, model.id < identity),
        )
    )


def release_page(rows, limit):
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = f"{last.created_at}:{last.id}"
    return page, next_cursor
