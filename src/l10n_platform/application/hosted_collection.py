"""Collect a single verified output from a locked Web or Linux Actions run."""

from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.deploy.web_atomic import extract_archive
from l10n_platform.adapters.github.trusted_hosted_workflow import output_name
from l10n_platform.adapters.github.windows_artifact import verify_single_file_archive
from l10n_platform.application.preview_build import validate_apk
from l10n_platform.domain.errors import DomainError


class HostedCollection:
    def __init__(self, builds, workspace, platform):
        self.builds, self.workspace, self.platform = builds, workspace, platform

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
        guard()
        receipt = actions.reconcile(ref, candidate_sha)
        guard()
        if receipt["state"] != "READY":
            return receipt
        if receipt.get("candidate_sha") != candidate_sha:
            raise DomainError("SOURCE_CONFLICT", 409, "构建回执与锁定候选不匹配")
        if begin_collection is not None:
            begin_collection()
        self.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix="hosted-collection-", dir=self.workspace) as directory:
            root = Path(directory)
            archive, output = root / "actions.zip", root / "output"
            actions.download(receipt, archive, guard=guard)
            identity = verify_single_file_archive(
                archive,
                output,
                receipt,
                output_name(self.platform, version),
                guard=guard,
                settings=self.builds.settings,
            )
            if self.platform == "web":
                extracted = root / "web"
                extracted.mkdir()
                with output.open("rb") as source:
                    extract_archive(source, extracted, settings=self.builds.settings)
                entry = extracted / "index.html"
                if not entry.is_file() or entry.stat().st_size == 0:
                    raise DomainError("BUILD_INVALID", 409, "Web 构建缺少入口")
            elif self.platform == "android":
                validate_apk(output, output.stat().st_size, settings=self.builds.settings)
            else:
                with output.open("rb") as source:
                    header = source.read(20)
                if (
                    not header.startswith(b"\x7fELF\x02\x01\x01")
                    or header[8:11] != b"AI\x02"
                    or header[18:20] != b"\x3e\x00"
                ):
                    raise DomainError("BUILD_INVALID", 409, "Linux 制品不是 x64 AppImage")
            guard()
            with output.open("rb") as source:
                return self.builds.ingest_actions_output(
                    job_id, source, identity, receipt, platform=self.platform, authorize=authorize
                )
