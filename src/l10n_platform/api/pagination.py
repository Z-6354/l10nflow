import json
import re
from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy import and_, or_, select, tuple_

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


def apply_release_cursor(query, model, cursor, *, order_column=None):
    parsed = parse_release_cursor(cursor)
    if parsed is None:
        return query
    stamp, identity = parsed
    order_at = order_column if order_column is not None else model.created_at
    return query.where(
        or_(
            order_at < stamp,
            and_(order_at == stamp, model.id < identity),
        )
    )


def release_page(rows, limit, *, stamp_fn=None):
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        stamp = stamp_fn(last) if stamp_fn is not None else last.created_at
        next_cursor = f"{stamp}:{last.id}"
    return page, next_cursor


ResourceCursor = Annotated[str | None, Query(max_length=1024)]
RESOURCE_CURSOR_PREFIX = "r1:"


def resource_page(db, model, columns, limit, cursor, *, descending=False):
    """Page by the existing sort columns, ending with a unique key or key combination."""
    query = select(model)
    if cursor is not None:
        try:
            if not cursor.startswith(RESOURCE_CURSOR_PREFIX):
                raise ValueError
            values = json.loads(cursor[len(RESOURCE_CURSOR_PREFIX) :])
            if not isinstance(values, list) or len(values) != len(columns):
                raise ValueError
            for column, value in zip(columns, values, strict=True):
                if type(value) is not column.type.python_type:
                    raise ValueError
                if isinstance(value, str):
                    value.encode("utf-8")
                elif not -MAX_CURSOR_INT - 1 <= value <= MAX_CURSOR_INT:
                    raise ValueError
        except (ValueError, RecursionError):
            raise DomainError("CONFIG_INVALID", 422, "分页游标无效") from None
        key, anchor = tuple_(*columns), tuple_(*values)
        query = query.where(key < anchor if descending else key > anchor)
    ordering = [column.desc() if descending else column.asc() for column in columns]
    rows = list(db.scalars(query.order_by(*ordering).limit(limit + 1)))
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = RESOURCE_CURSOR_PREFIX + json.dumps(
            [getattr(page[-1], column.key) for column in columns],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return page, next_cursor
