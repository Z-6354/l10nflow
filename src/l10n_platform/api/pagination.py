import re

from sqlalchemy import and_, or_

from l10n_platform.domain.errors import DomainError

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
