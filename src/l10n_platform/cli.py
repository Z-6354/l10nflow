import argparse
import getpass
import json
import os
import secrets
import sqlite3
from pathlib import Path

import uvicorn
from pydantic import SecretStr

from l10n_platform.observability import configure_logging
from l10n_platform.security.secrets import SecretVault
from l10n_platform.settings import Settings
from l10n_platform.storage.db import (
    SCHEMA_VERSION,
    check_schema,
    make_engine,
    migrate,
    session_factory,
)


def non_negative_hours(value):
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def main():
    parser = argparse.ArgumentParser(prog="l10nflow")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="Apply reviewed database migrations")
    commands.add_parser("mcp", help="Run the authenticated MCP stdio server")
    updater = commands.add_parser("updater", help="Check or install a signed channel artifact")
    updater.add_argument("manifest_url")
    updater.add_argument("public_key", type=Path)
    updater.add_argument("target", type=Path)
    updater.add_argument("--sequence", type=int, default=0)
    updater.add_argument("--mode", choices=["linux", "web"], default="linux")
    updater.add_argument("--retain-history", type=non_negative_hours, default=1)
    commands.add_parser("doctor", help="Check schema and local toolchain")
    commands.add_parser(
        "init-secrets", help="Create an independent 0600 master key; never overwrite"
    )
    commands.add_parser(
        "init-signing-key", help="Create the Ed25519 release signing key; never overwrite"
    )
    worker = commands.add_parser("controller", help="Process durable repository operations")
    worker.add_argument("--once", action="store_true")
    translate = commands.add_parser("translate", help="Translate missing catalog units")
    translate.add_argument("--project", required=True)
    translate.add_argument("--pool", required=True)
    translate.add_argument("--write", choices=["web", "windows", "android", "linux"])
    translate.add_argument("--snapshot")
    serve = commands.add_parser("serve", help="Serve API and compiled management UI")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--bootstrap", action="store_true", help="Generate a local setup proof")
    backup = commands.add_parser("backup", help="Create an SQLite online backup")
    backup.add_argument("destination", type=Path)
    restore = commands.add_parser("restore", help="Validate and restore a backup to a new path")
    restore.add_argument("source", type=Path)
    restore.add_argument("destination", type=Path)
    schedule = commands.add_parser("scheduler", help="Run unattended discovery ticks")
    schedule.add_argument("--once", action="store_true")
    run = commands.add_parser("runner", help="Process durable localization runs")
    run.add_argument("--once", action="store_true")
    artifacts = commands.add_parser("artifacts", help="Audit or prune artifact storage")
    artifacts.add_argument("--prune", action="store_true")
    artifacts.add_argument("--apply", action="store_true")
    artifacts.add_argument(
        "--older-than-hours",
        type=non_negative_hours,
        help="0 removes every unreferenced entry; still requires --apply",
    )
    args = parser.parse_args()
    settings = Settings()
    configure_logging(settings)
    if args.command == "updater":
        from l10n_platform.updater import update_linux, update_web

        update = update_web if args.mode == "web" else update_linux
        print(
            json.dumps(
                update(
                    args.manifest_url,
                    args.public_key,
                    {"sequence": args.sequence},
                    args.target,
                    retain_history=args.retain_history,
                ),
                ensure_ascii=False,
            )
        )
        return
    if args.command == "mcp":
        from l10n_platform.mcp_server import run_stdio

        run_stdio(settings)
        return
    if args.command == "init-secrets":
        SecretVault.initialize(settings.master_key_file)
        print(f"Independent master key created: {settings.master_key_file}")
        return
    if args.command == "init-signing-key":
        from l10n_platform.release.service import initialize_signing_key

        initialize_signing_key(settings.signing_key_file)
        print(f"Release signing key created: {settings.signing_key_file}")
        return
    if args.command == "translate":
        from l10n_platform.application.translation_service import TranslationService

        engine = make_engine(settings.database_url)
        try:
            check_schema(engine)
            service = TranslationService(
                session_factory(engine), SecretVault(settings.master_key_file), settings
            )
            result = service.translate(args.project, args.pool, snapshot_id=args.snapshot)
            print(json.dumps(result, ensure_ascii=False))
            if args.write and result["state"] in ("SUCCEEDED", "NO_CHANGE"):
                print(
                    json.dumps(
                        service.write_files(
                            args.project, args.write, snapshot_id=result["snapshot_id"]
                        ),
                        ensure_ascii=False,
                    )
                )
        finally:
            engine.dispose()
        return
    if args.command == "restore":
        from l10n_platform.storage.db import restore_backup

        restore_backup(args.source, args.destination)
        print(f"Backup restored to {args.destination}")
        return
    if args.command == "scheduler":
        from l10n_platform.workers.scheduler_main import scheduler

        scheduler(settings, once=args.once)
        return
    if args.command == "runner":
        from l10n_platform.workers.runner_main import runner

        runner(settings, once=args.once)
        return
    if args.command == "artifacts":
        if args.apply and not args.prune:
            parser.error("--apply requires --prune")
        from l10n_platform.artifacts.maintenance import audit, prune
        from l10n_platform.artifacts.store import ArtifactStore

        engine = make_engine(settings.database_url)
        try:
            check_schema(engine)
            store = ArtifactStore(
                settings.artifact_root, settings.artifact_min_free_bytes, settings=settings
            )
            sessions = session_factory(engine)
            if args.prune:
                outcome = prune(
                    store,
                    sessions,
                    older_than_seconds=(
                        args.older_than_hours * 3600 if args.older_than_hours is not None else None
                    ),
                    retention_count=settings.release_retention_count,
                    apply=args.apply,
                )
            else:
                outcome = audit(store, sessions)
            print(json.dumps(outcome, ensure_ascii=False))
        finally:
            engine.dispose()
        return
    if args.command == "controller":
        from l10n_platform.workers.controller_main import controller

        controller(settings, once=args.once)
        return
    if args.command == "serve":
        if args.bootstrap:
            token = secrets.token_urlsafe(32)
            settings.bootstrap_token = SecretStr(token)
            # Display only in the local operator terminal, never in HTTP logs or URLs.
            print(f"One-time setup proof (valid 15 minutes): {token}")
        from l10n_platform.main import create_app

        # Proxy headers are parsed by the app only when explicitly enabled and the
        # direct peer is in L10NFLOW_TRUSTED_PROXIES; uvicorn must not rewrite client.
        uvicorn.run(
            create_app(settings),
            host=args.host,
            port=args.port,
            access_log=False,
            proxy_headers=False,
        )
        return
    engine = make_engine(settings.database_url)
    try:
        if args.command == "init-db":
            migrate(engine)
            print(f"Database migrated: {SCHEMA_VERSION}")
        elif args.command == "doctor":
            check_schema(engine)
            print(f"Schema: {SCHEMA_VERSION}; SQLite: {sqlite3.sqlite_version}")
            web_status = "built" if (settings.web_dist / "index.html").is_file() else "missing"
            print(f"Web assets: {web_status}")
            print(f"Secure cookies: {settings.secure_cookies}")
            print(f"Operator: {getpass.getuser()}; mode: single controller")
        elif args.command == "backup":
            check_schema(engine)
            args.destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Exclusive creation prevents overwriting any existing backup.
            fd = os.open(args.destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with engine.connect() as source, sqlite3.connect(args.destination) as target:
                source.connection.driver_connection.backup(target)
            print(f"Backup created: {args.destination}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
