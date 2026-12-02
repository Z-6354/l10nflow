"""Submit one private Kaggle notebook per build and collect that run's files."""

import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from l10n_platform.adapters.android_build import render_android_build
from l10n_platform.adapters.kaggle_transfer import apk_url, download_apk
from l10n_platform.adapters.sources.git_https import command_runner
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings

NOTEBOOK = re.compile(r"[a-zA-Z0-9_-]+/l10nflow-android-[0-9a-f]{32}")


def write_notebook(directory, notebook, spec, *, settings: Settings | None = None):
    if not NOTEBOOK.fullmatch(notebook):
        raise DomainError("CONFIG_INVALID", 409, "Kaggle Notebook 标识无效")
    metadata = {
        "id": notebook,
        "title": notebook.split("/", 1)[1],
        "code_file": "build.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": False,
        "enable_internet": True,
        "dataset_sources": [],
        "competition_sources": [],
        "kernel_sources": [],
    }
    (directory / "kernel-metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    # Encode as a JSON string literal so catalog contents never become executable Python.
    serialized = ascii(json.dumps(spec, ensure_ascii=True))
    build_script = render_android_build((settings or Settings()).toolchains)
    program = build_script + f"\nbuild(json.loads({serialized}), Path('/kaggle/working'))\n"
    (directory / "build.py").write_text(program, encoding="utf-8")


class KaggleRunner:
    def __init__(
        self,
        executable,
        token_file,
        owner,
        *,
        settings: Settings | None = None,
        download_proxy=None,
        runner=command_runner,
    ):
        self.settings = settings or Settings()
        self.download_proxy = download_proxy
        self.executable, self.token_file, self.owner, self.runner = (
            executable,
            token_file,
            owner,
            runner,
        )

    def notebook(self, run_id):
        compact_id = run_id.replace("-", "")
        name = f"{self.owner}/l10nflow-android-{compact_id}"
        if not self.owner or not NOTEBOOK.fullmatch(name):
            raise DomainError("CONFIG_BLOCKED", 409, "请配置 Kaggle 用户名")
        return name

    def _token(self, owner):
        if owner != self.owner:
            raise DomainError("SOURCE_CONFLICT", 409, "Kaggle 构建账号已变更")
        try:
            token = Path(self.token_file).read_text(encoding="utf-8").strip()
        except (OSError, TypeError):
            token = ""
        if not self.executable or not token:
            raise DomainError("CONFIG_BLOCKED", 409, "请配置 Kaggle CLI 和 Token 文件")
        return token

    def _run(self, *args, owner, guard, timeout=None, before_request=lambda: None, file_limit=None):
        token = self._token(owner)
        guard()
        with TemporaryDirectory(prefix="l10nflow-kaggle-config-") as config:
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "KAGGLE_CONFIG_DIR": config,
                "KAGGLE_API_TOKEN": token,
                "LANG": "C.UTF-8",
            }
            argv = [self.executable, "kernels", *args]
            if file_limit is not None:
                argv = ["/usr/bin/prlimit", f"--fsize={file_limit}:{file_limit}", "--", *argv]
            before_request()
            try:
                return self.runner(
                    argv,
                    env=env,
                    timeout=timeout
                    if timeout is not None
                    else self.settings.kaggle_cli_timeout_seconds,
                    guard=guard,
                )
            except DomainError as error:
                if error.code not in {"NETWORK_UNAVAILABLE", "GIT_OPERATION_FAILED"}:
                    raise
                raise DomainError(
                    "KAGGLE_UNAVAILABLE", 503, "Kaggle 请求失败，等待核对任务", retryable=True
                ) from None

    def submit(self, notebook, spec, *, guard, authorize_send):
        with TemporaryDirectory(prefix="l10nflow-kaggle-build-") as directory:
            write_notebook(Path(directory), notebook, spec, settings=self.settings)
            self._run(
                "push",
                "-p",
                directory,
                owner=notebook.split("/", 1)[0],
                guard=guard,
                timeout=self.settings.kaggle_transfer_timeout_seconds,
                before_request=authorize_send,
            )

    def status(self, notebook, *, guard):
        output = self._run("status", f"{notebook}/1", owner=notebook.split("/", 1)[0], guard=guard)
        match = re.search(r'has status "(?:KernelWorkerStatus\.)?([a-z_]+)"', output, re.I)
        if not match:
            raise DomainError("KAGGLE_UNAVAILABLE", 503, "无法识别 Kaggle 构建状态", retryable=True)
        status = match[1].lower()
        if status == "complete":
            return "READY"
        if status in {"error", "cancelled", "canceled", "cancel_acknowledged"}:
            return "FAILED"
        return "RUNNING" if status == "running" else "WAITING"

    def download(self, notebook, output, *, guard):
        if not NOTEBOOK.fullmatch(notebook):
            raise DomainError("CONFIG_INVALID", 409, "Kaggle Notebook 标识无效")
        # The CLI writes its auxiliary log even with a file filter. Discard it
        # without raising the hard limit for either output file.
        log_sink = output / (notebook.split("/", 1)[1] + ".log")
        log_sink.symlink_to("/dev/null")
        owner, slug = notebook.split("/", 1)
        try:
            self._run(
                "output",
                f"{notebook}/1",
                "-p",
                str(output),
                "--file-pattern",
                r"^receipt\.json$",
                owner=owner,
                guard=guard,
                timeout=self.settings.kaggle_transfer_timeout_seconds,
                file_limit=self.settings.kaggle_receipt_max_bytes,
            )
        finally:
            log_sink.unlink(missing_ok=True)

        try:
            receipt = output / "receipt.json"
            if (
                not receipt.is_file()
                or receipt.is_symlink()
                or receipt.stat().st_size > self.settings.kaggle_receipt_max_bytes
            ):
                raise ValueError
            size = json.loads(receipt.read_bytes())["size"]
            if type(size) is not int or not 0 < size <= self.settings.kaggle_apk_max_bytes:
                raise ValueError
        except (ValueError, TypeError, KeyError, OSError):
            raise DomainError("ARTIFACT_MISMATCH", 409, "Kaggle 制品回执无效") from None
        url = apk_url(owner, slug, self._token(owner), guard, settings=self.settings)
        download_apk(
            url,
            output / "app-release.apk",
            size,
            guard,
            proxy=self.download_proxy,
            settings=self.settings,
        )
