import os
import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker


def make_engine(url: str):
    parsed = make_url(url)
    if parsed.drivername != "sqlite" or not parsed.database or parsed.database == ":memory:":
        raise ValueError("M0 requires a local file-backed SQLite database")
    Path(parsed.database).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 10})

    @event.listens_for(engine, "connect")
    def configure_sqlite(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")

    return engine


def migrate(engine):
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    engine.dispose()


def session_factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


SCHEMA_VERSION = "0026_shared_build_repository"


def check_schema(engine):
    with engine.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
        if revision != SCHEMA_VERSION:
            raise RuntimeError("Database schema mismatch; run l10nflow init-db")


def restore_backup(source: Path, destination: Path):
    """Validate a backup and restore it to a new, non-overwriting destination."""
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        raise RuntimeError("Backup file not found")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(
            destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
    except FileExistsError:
        raise RuntimeError("Destination already exists; refusing to overwrite") from None
    os.close(descriptor)
    try:
        source_uri = source.absolute().as_uri()
        with sqlite3.connect(f"{source_uri}?mode=ro", uri=True) as check:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
            row = check.execute("SELECT version_num FROM alembic_version").fetchone()
            if not row or row[0] != SCHEMA_VERSION:
                raise RuntimeError("Backup schema version does not match this release")
            with sqlite3.connect(destination) as target:
                check.backup(target)
    except sqlite3.DatabaseError:
        destination.unlink(missing_ok=True)
        raise RuntimeError("Backup is not a valid database") from None
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    destination.chmod(0o600)
    return destination
