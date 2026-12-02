"""Reconcile a Windows build by its immutable candidate SHA, not by the latest run."""

import re
from datetime import UTC, datetime
from urllib.parse import urlencode

from l10n_platform.adapters.github.repository import repository_name
from l10n_platform.adapters.sources.git_https import SHA
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

ARTIFACT_NAME = "l10nflow-windows-x64"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
BRANCH = re.compile(r"l10nflow/candidate/[0-9a-f-]{36}")


class GithubWindowsActions:
    def __init__(
        self,
        client,
        owner,
        name,
        repo_id,
        workflow_id,
        token,
        *,
        dispatch=None,
        settings: Settings | None = None,
        artifact_name=ARTIFACT_NAME,
        settings: Settings | None = None,
    ):
        self.settings = settings or Settings()
        self.client, self.token = client, token
        self.settings = settings if settings is not None else Settings()
        self.artifact_name = artifact_name
        self.repo_id, self.workflow_id, self.dispatch = repo_id, workflow_id, dispatch
        repo = f"{owner}/{name}"
        if repository_name(f"https://github.com/{repo}") != repo.casefold() or any(
            type(value) is not int or value <= 0 for value in (repo_id, workflow_id)
        ):
            raise DomainError("CONFIG_INVALID", 409, "Windows Actions 仓库或工作流标识无效")
        self.base = f"/repos/{repo}/actions"

    def _read(self, path, field):
        response = self.client.json("GET", self.base + path, self.token)
        rows = response.get(field) if isinstance(response, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "Actions 列表格式无效")
        total = response.get("total_count")
        if type(total) is not int or total != len(rows):
            raise DomainError("BUILD_INVALID", 409, "Actions 返回不完整的构建或制品列表")
        return rows

    def _dispatch_runs(self, query):
        rows = []
        expected = None
        page_size = self.settings.github_per_page
        max_pages = self.settings.github_actions_max_pages
        for page in range(1, max_pages + 1):
            data = self.client.json(
                "GET",
                self.base
                + f"/workflows/{self.workflow_id}/runs?{urlencode({**query, 'page': page})}",
                self.token,
            )
            chunk = data.get("workflow_runs") if isinstance(data, dict) else None
            total = data.get("total_count") if isinstance(data, dict) else None
            if (
                not isinstance(chunk, list)
                or type(total) is not int
                or not 0 <= total <= page_size * max_pages
                or (expected is not None and total != expected)
                or len(chunk) != min(page_size, total - len(rows))
                or any(not isinstance(run, dict) or type(run.get("id")) is not int for run in chunk)
            ):
                raise DomainError(
                    "GITHUB_UNAVAILABLE", 503, "Actions 运行列表尚未稳定", retryable=True
                )
            expected = total
            rows.extend(chunk)
            if len(rows) == total:
                if len({row["id"] for row in rows}) != total:
                    raise DomainError(
                        "GITHUB_UNAVAILABLE", 503, "Actions 分页尚未稳定", retryable=True
                    )
                return rows
        raise DomainError("BUILD_INVALID", 409, "Actions 运行列表超过处理范围")

    def reconcile(self, ref, candidate_sha):
        branch = ref.removeprefix("refs/heads/")
        if ref == branch or not BRANCH.fullmatch(branch) or not SHA.fullmatch(candidate_sha):
            raise DomainError("SOURCE_INVALID", 409, "Windows 构建来源锁无效")
        expected_sha, expected_branch, event = candidate_sha, branch, "push"
        if self.dispatch is not None:
            expected_sha, expected_branch = self.dispatch["workflow_sha"], self.dispatch["ref"]
            event = "workflow_dispatch"
        params = {
            "event": event,
            "head_sha": expected_sha,
            "per_page": self.settings.github_per_page,
        }
        if self.dispatch is None:
            query = urlencode({**params, "branch": expected_branch})
            runs = self._read(f"/workflows/{self.workflow_id}/runs?{query}", "workflow_runs")
        else:
            # GitHub's head_branch may be null for tag-backed workflow_dispatch events.
            since = datetime.fromtimestamp(
                self.dispatch["send_started_at"]
                - self.settings.github_actions_dispatch_clock_skew_seconds,
                UTC,
            )
            params["created"] = ">=" + since.strftime("%Y-%m-%dT%H:%M:%SZ")
            runs = self._dispatch_runs(params)
            title = f"l10nflow:{candidate_sha}:{self.dispatch['version']}"
            if dispatch_id := self.dispatch.get("dispatch_id"):
                title += f":{dispatch_id}"
            runs = [run for run in runs if run.get("display_title") == title]
        if not runs:
            return {"state": "WAITING"}
        if len(runs) != 1:
            raise DomainError("BUILD_INVALID", 409, "候选提交对应多个 Windows 构建，拒绝自动选择")
        run = runs[0]
        run_id = run.get("id")
        if (
            type(run_id) is not int
            or run_id <= 0
            or run.get("workflow_id") != self.workflow_id
            or run.get("head_sha") != expected_sha
            or run.get("head_branch")
            not in ((expected_branch,) if self.dispatch is None else (expected_branch, None))
            or run.get("event") != event
            or not self._same_repository(run.get("repository"))
            or not self._same_repository(run.get("head_repository"))
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "Actions 构建回执与候选提交不一致")
        if run.get("status") != "completed":
            return {"state": "WAITING", "actions_run_id": run_id}
        if run.get("conclusion") != "success":
            result = {"state": "FAILED", "actions_run_id": run_id}
            if self.dispatch is not None:
                result["conclusion"] = run.get("conclusion")
            return result
        artifacts = self._read(
            f"/runs/{run_id}/artifacts?per_page={self.settings.github_per_page}", "artifacts"
        )
        if not artifacts:
            return {"state": "WAITING", "actions_run_id": run_id}
        if len(artifacts) != 1:
            raise DomainError("BUILD_INVALID", 409, "Windows 构建必须生成唯一的安装包制品")
        artifact = artifacts[0]
        artifact_id, size, digest = (artifact.get(k) for k in ("id", "size_in_bytes", "digest"))
        if (
            artifact.get("name") != self.artifact_name
            or artifact.get("expired") is not False
            or type(artifact_id) is not int
            or artifact_id <= 0
            or type(size) is not int
            or not 0 < size <= self.settings.github_artifact_max_bytes
            or not isinstance(digest, str)
            or not DIGEST.fullmatch(digest)
        ):
            raise DomainError("BUILD_INVALID", 409, "Actions 安装包制品元数据无效")
        return {
            "state": "READY",
            "actions_run_id": run_id,
            "artifact_id": artifact_id,
            "archive_size": size,
            "archive_digest": digest,
            "candidate_sha": candidate_sha,
            **({"workflow_sha": expected_sha} if self.dispatch is not None else {}),
            **(
                {"dispatch_id": self.dispatch["dispatch_id"]}
                if self.dispatch and self.dispatch.get("dispatch_id")
                else {}
            ),
        }

    def download(self, receipt, destination, *, guard=lambda: None):
        artifact_id = receipt["artifact_id"]
        if type(artifact_id) is not int or artifact_id <= 0:
            raise DomainError("BUILD_INVALID", 409, "Actions 制品编号无效")
        guard()
        response = self.client.request(
            "GET",
            f"{self.base}/artifacts/{artifact_id}/zip",
            self.token,
            maximum_bytes=self.settings.github_redirect_max_bytes,
        )
        if response.status_code != 302:
            self.client.check(response, settings=self.settings)
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "Actions 未返回制品下载地址")
        locations = response.headers.get_list("location")
        if len(locations) != 1 or not locations[0]:
            raise DomainError("GITHUB_RESPONSE_INVALID", 502, "Actions 下载地址无效")
        self.client.network.download_actions_blob(
            locations[0],
            destination,
            size=receipt["archive_size"],
            maximum_bytes=self.settings.github_artifact_max_bytes,
            guard=guard,
        )

    def _same_repository(self, value):
        return isinstance(value, dict) and value.get("id") == self.repo_id
