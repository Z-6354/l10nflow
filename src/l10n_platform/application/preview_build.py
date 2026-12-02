"""Lease-fenced staging for cloud Android and operator-configured local runners."""

import json
import os
import re
import struct
import time
import zipfile
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.github.windows_pe import verify_windows_installer
from l10n_platform.adapters.sources.git_https import command_runner
from l10n_platform.domain.config import digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Artifact, Project
from l10n_platform.storage.transactions import write_transaction

MOBILE_CATALOG = "apps/mobile/src/i18n/translations/en.json"

ZIP_END = struct.Struct("<4s4H2IH")


def validate_apk(path, size, *, settings):
    # Cap the directory before constructing ZipFile. Preview APKs use single-disk ZIP.
    if size < ZIP_END.size:
        raise ValueError
    with path.open("rb") as stream:
        window = min(size, ZIP_END.size + 65535)
        stream.seek(size - window)
        tail = stream.read(window)
        offset = tail.rfind(b"PK\x05\x06")
        if offset < 0 or offset + ZIP_END.size > len(tail):
            raise ValueError
        _, disk, start_disk, disk_rows, rows, length, start, comment = ZIP_END.unpack_from(
            tail, offset
        )
        absolute_offset = size - window + offset
        if (
            disk
            or start_disk
            or disk_rows != rows
            or not 0 < rows <= settings.apk_entry_limit
            or not 0 < length <= settings.apk_directory_limit_bytes
            or start + length != absolute_offset
            or offset + ZIP_END.size + comment != len(tail)
        ):
            raise ValueError
        if absolute_offset >= 20:
            stream.seek(absolute_offset - 20)
            if stream.read(4) == b"PK\x06\x07":
                raise ValueError
        with zipfile.ZipFile(stream) as apk:
            names = apk.namelist()
            if len(names) != rows or any(
                names.count(name) != 1 for name in ("AndroidManifest.xml", "classes.dex")
            ):
                raise ValueError


class PreviewBuild:
    def __init__(self, sessions, settings, store, kaggle, *, runner=None):
        self.sessions, self.settings, self.store, self.kaggle = sessions, settings, store, kaggle
        self.runner = runner or partial(command_runner, settings=settings)

    def tick(self, platform, run_id, *, fence, frozen_digest):
        with write_transaction(self.sessions) as db:
            run = fence(db)
            project = db.get(Project, run.project_id)
            if not project.enabled:
                raise DomainError("CONFIG_BLOCKED", 409, "项目未启用")
            spec = run.spec
            execution = spec.get("build_execution", "cloud")
            catalogs = spec.get("frozen_catalogs") or {}
            if digest(catalogs) != frozen_digest:
                raise DomainError("SOURCE_CONFLICT", 409, "构建译文摘要不一致")
            catalog = catalogs.get(MOBILE_CATALOG) if platform == "android" else catalogs
            if not catalog:
                raise DomainError("BUILD_INVALID", 409, "缺少目标平台译文")
            key = f"{platform}_preview_build"
            previous = spec.get(key) or {}
            if identity := previous.get("artifact_id"):
                artifact = db.get(Artifact, identity)
                if (
                    artifact is None
                    or artifact.project_id != project.id
                    or artifact.candidate_sha != spec["source_head"]
                    or artifact.visibility != "private"
                ):
                    raise DomainError("ARTIFACT_MISMATCH", 409, "构建制品回执不一致")
                return {"state": "VERIFIED", **previous}
            if execution == "cloud":
                if (
                    platform != "android"
                    or repository_name(project.upstream_url) != "pingdotgg/t3code"
                ):
                    raise DomainError(
                        "CONFIG_BLOCKED", 409, "Kaggle Android 预览仅支持已知的公开 T3 Code 上游"
                    )
                notebook = self.kaggle.notebook(run_id)
                if previous and previous.get("notebook") != notebook:
                    raise DomainError("SOURCE_CONFLICT", 409, "Kaggle 构建目标已变更")
                self._check_deadline(previous)
            else:
                notebook = None
            payload = {
                "run_id": run_id,
                "upstream": project.upstream_url,
                "source_sha": spec["source_head"],
                "catalog": catalog,
                "catalog_digest": digest(catalog),
                "platform": platform,
            }

        def authorize(db):
            current = fence(db)
            if not db.get(Project, current.project_id).enabled:
                raise DomainError("CONFIG_BLOCKED", 409, "项目未启用")
            if (current.spec.get(key) or {}) != previous:
                raise DomainError("SOURCE_CONFLICT", 409, "预览构建检查点已变更")
            if notebook:
                self._check_deadline(previous)
            return current

        def guard():
            with self.sessions() as db:
                authorize(db)

        def authorize_send():
            nonlocal previous
            checkpoint = {"notebook": notebook, "started_at": int(time.time())}
            with write_transaction(self.sessions) as db:
                current = fence(db)
                if not db.get(Project, current.project_id).enabled or current.spec.get(key):
                    raise DomainError("SOURCE_CONFLICT", 409, "Kaggle 构建状态已变更")
                current.spec = {
                    **current.spec,
                    key: checkpoint,
                }
            previous = checkpoint

        def stamp(field):
            nonlocal previous
            if field in previous:
                return
            with write_transaction(self.sessions) as db:
                current = authorize(db)
                checkpoint = {**previous, field: int(time.time())}
                current.spec = {**current.spec, key: checkpoint}
            previous = checkpoint

        if notebook and not previous:
            self.kaggle.submit(notebook, payload, guard=guard, authorize_send=authorize_send)
            stamp("submit_ack_at")
            return {"state": "WAITING", "notebook": notebook}
        if notebook:
            if "ready_observed_at" not in previous:
                state = self.kaggle.status(notebook, guard=guard)
                if state == "RUNNING":
                    stamp("running_observed_at")
                    state = "WAITING"
                if state != "READY":
                    return {"state": state, "notebook": notebook}
                stamp("ready_observed_at")
            stamp("collection_started_at")

        with TemporaryDirectory(prefix="l10nflow-preview-") as directory:
            output = Path(directory)
            if notebook:
                self.kaggle.download(notebook, output, guard=guard)
            else:
                command = getattr(self.settings, f"{platform}_local_build_command")
                if not command or not command.is_absolute() or not os.access(command, os.X_OK):
                    raise DomainError("CONFIG_BLOCKED", 409, "请配置目标平台的本地构建命令")
                request = output / "request.json"
                request.write_text(json.dumps(payload), encoding="utf-8")
                self.runner(
                    [str(command), str(request), str(output)],
                    cwd=output,
                    env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"},
                    timeout=self.settings.local_build_timeout_seconds,
                    guard=guard,
                )
            return self._import(output, platform, payload, notebook, key, authorize, previous)

    def _check_deadline(self, checkpoint):
        if checkpoint and checkpoint[
            "started_at"
        ] + self.settings.preview_build_deadline_seconds <= int(time.time()):
            raise DomainError("BUILD_INVALID", 409, "Kaggle 构建等待超时")

    def _import(self, output, platform, payload, notebook, key, authorize, checkpoint):
        manifest = output / "receipt.json"
        artifact = output / ("app-release.apk" if platform == "android" else "installer.exe")
        try:
            if (
                not manifest.is_file()
                or manifest.is_symlink()
                or manifest.stat().st_size > self.settings.kaggle_receipt_max_bytes
            ):
                raise ValueError
            receipt = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict) or any(
                receipt.get(k) != payload[k] for k in ("run_id", "source_sha", "catalog_digest")
            ):
                raise ValueError
            size, sha = receipt["size"], receipt["sha256"]
            if (
                type(size) is not int
                or not 0 < size <= self.settings.kaggle_apk_max_bytes
                or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", sha)
            ):
                raise ValueError
            if not artifact.is_file() or artifact.is_symlink() or artifact.stat().st_size != size:
                raise ValueError
            if platform == "android":
                validate_apk(artifact, size, settings=self.settings)
            else:
                verify_windows_installer(
                    artifact, receipt["version"], guard=lambda: None, settings=self.settings
                )
        except (ValueError, TypeError, KeyError, OSError, zipfile.BadZipFile):
            raise DomainError("ARTIFACT_MISMATCH", 409, "构建制品或回执无效") from None

        with (
            artifact.open("rb") as stream,
            self.store.prepare_stream(stream, (size, sha)) as prepared,
            write_transaction(self.sessions) as db,
        ):
            run = authorize(db)
            record = self.store.install_prepared(
                db,
                prepared,
                run.project_id,
                "installer",
                visibility="private",
                stage="unsigned",
                candidate_sha=payload["source_sha"],
            )
            result = {
                "artifact_id": record.id,
                "sha256": sha,
                "size": size,
                "filename": artifact.name,
                "provider": "kaggle" if notebook else "local",
            }
            if notebook:
                finished = int(time.time())
                timing = {k: v for k, v in checkpoint.items() if k != "notebook"}
                timing["verified_at"] = finished
                remote = receipt.get("remote_seconds")
                if (
                    type(remote) is int
                    and 0 <= remote <= self.settings.preview_build_deadline_seconds
                ):
                    timing["remote_seconds"] = remote
                result["timing"] = timing
            run.spec = {**run.spec, key: result}
        return {"state": "VERIFIED", **result}
