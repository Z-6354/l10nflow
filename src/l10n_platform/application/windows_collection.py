"""Collect the artifact for one explicitly authorized Windows build."""

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.github.windows_artifact import verify_installer_archive
from l10n_platform.adapters.github.windows_pe import verify_windows_installer
from l10n_platform.domain.errors import DomainError


class WindowsCollection:
    def __init__(self, builds, workspace, *, verify_binary=None):
        self.builds, self.workspace = builds, workspace
        self.verify_binary = verify_binary or partial(
            verify_windows_installer, settings=builds.settings
        )

    def collect(
        self,
        actions,
        *,
        job_id,
        ref,
        candidate_sha,
        version,
        guard,
        authorize,
        begin_collection=None,
    ):
        """Reconcile once. A scheduler can retry WAITING without holding a worker or writer lock."""
        guard()
        receipt = actions.reconcile(ref, candidate_sha)
        guard()
        if receipt["state"] != "READY":
            return receipt
        if receipt.get("candidate_sha") != candidate_sha:
            raise DomainError("SOURCE_CONFLICT", 409, "构建回执不属于本轮候选提交")
        if begin_collection is not None:
            begin_collection()
        self.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix="windows-collection-", dir=self.workspace) as directory:
            archive = Path(directory, "artifact.zip")
            installer = Path(directory, "installer.exe")
            actions.download(receipt, archive, guard=guard)
            identity = verify_installer_archive(
                archive, installer, receipt, version, guard=guard, settings=self.builds.settings
            )
            if self.verify_binary(installer, version, guard=guard) is not True:
                raise DomainError("BUILD_INVALID", 409, "Windows 安装包未通过二进制验证")
            guard()
            with installer.open("rb") as stream:
                return self.builds.ingest_windows_installer(
                    job_id, stream, identity, receipt, authorize=authorize
                )
