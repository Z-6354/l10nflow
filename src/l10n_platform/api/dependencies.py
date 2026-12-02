from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from l10n_platform.domain.errors import DomainError
from l10n_platform.security.auth import Identity, identify


def database(request: Request) -> Iterator[Session]:
    with request.app.state.sessions() as db:
        try:
            # SQLite single-controller write serialization keeps CAS and idempotency atomic.
            statement = (
                "BEGIN IMMEDIATE" if request.method not in ("GET", "HEAD", "OPTIONS") else "BEGIN"
            )
            db.connection().exec_driver_sql(statement)
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise


DB = Annotated[Session, Depends(database, scope="function")]


def administrator(request: Request, db: DB) -> Identity:
    return identify(
        db,
        request.cookies.get(request.app.state.settings.session_cookie_name),
        request.headers.get("X-CSRF-Token"),
        request.method not in ("GET", "HEAD", "OPTIONS"),
    )


Actor = Annotated[Identity, Depends(administrator, scope="function")]


def expected_revision(if_match: Annotated[str | None, Header()] = None) -> int:
    if if_match is None:
        raise DomainError("PRECONDITION_REQUIRED", 428, "请提供 If-Match 配置版本")
    value = if_match.removeprefix('"').removesuffix('"')
    if not value.isascii() or not value.isdigit() or len(value) > 12:
        raise DomainError("PRECONDITION_FAILED", 412, "If-Match 必须为当前数字版本")
    return int(value)


Expected = Annotated[int, Depends(expected_revision)]
