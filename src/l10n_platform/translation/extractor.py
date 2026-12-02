import json
import subprocess
from pathlib import Path
from uuid import uuid4

from l10n_platform.domain.catalog import ExtractedUnit, ExtractorRequest, ExtractorResult
from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import T3
from l10n_platform.settings import Settings
from l10n_platform.translation.catalog_builder import safe_path

MAX_OUTPUT = 32 * 1024 * 1024


def node_runner(command, *, input_text, timeout, cwd):
    try:
        result = subprocess.run(
            command,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            check=False,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "NODE_OPTIONS": "--no-warnings",
                "L10NFLOW_EXTRACTOR_CATALOGS": json.dumps(
                    T3.model_dump(include={"contexts", "platform_catalogs"})
                ),
            },
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DomainError("CAPABILITY_MISSING", 409, "提取桥接未能执行") from None
    if result.returncode == 4:
        raise DomainError("SOURCE_CATALOG_UNAVAILABLE", 409, "锁定的上游版本缺少可用语言目录")
    if result.returncode:
        raise DomainError("SOURCE_INVALID", 409, "提取桥接失败，需检查适配器版本")
    if len(result.stdout) > MAX_OUTPUT:
        raise DomainError("SOURCE_LIMIT_EXCEEDED", 409, "提取结果超过大小限制")
    return result.stdout


class MissingExtractor:
    """Real extraction needs the pinned T3/GT bridge; block until it is configured."""

    def extract(self, source_root, source_digest_value, platforms, adapter_revision=None):
        raise DomainError("CAPABILITY_MISSING", 409, "提取桥接尚未配置")


class ExtractorBridge:
    """stdin/stdout extractor.v1 bridge; the pinned Node toolchain runs in the source workspace."""

    def __init__(self, bridge: Path, *, runner=node_runner, timeout=120):
        self.bridge, self.runner, self.timeout = bridge, runner, timeout

    def extract(
        self,
        source_root: Path,
        source_digest_value: str,
        platforms,
        adapter_revision=None,
    ) -> list[ExtractedUnit]:
        root = source_root.resolve()
        if not root.is_dir() or self.bridge.is_symlink():
            raise DomainError("CAPABILITY_MISSING", 409, "源码工作区或提取桥接不可用")
        request = ExtractorRequest(
            request_id=str(uuid4()),
            source_root=str(root),
            source_digest=source_digest_value,
            platforms=list(platforms),
            adapter_revision=adapter_revision
            or Settings.model_fields["extractor_revision"].default,
        )
        stdout = self.runner(
            ["node", str(self.bridge)],
            input_text=request.model_dump_json(),
            timeout=self.timeout,
            cwd=root,
        )
        try:
            result = ExtractorResult.model_validate_json(stdout)
        except ValueError:
            raise DomainError("SOURCE_INVALID", 409, "提取桥接输出不符合 extractor.v1") from None
        for unit in result.units:
            if unit.source.strip() == "":
                raise DomainError("SOURCE_INVALID", 409, "提取结果包含空文本")
            for occurrence in unit.occurrences:
                safe_path(occurrence.path)
                if not occurrence.runtime_key.strip():
                    raise DomainError("SOURCE_INVALID", 409, "提取结果包含空运行时 key")
        covered = {occurrence.platform for unit in result.units for occurrence in unit.occurrences}
        missing = sorted(set(platforms) - covered)
        if missing:
            raise DomainError(
                "SOURCE_INVALID",
                409,
                f"提取结果缺少请求平台: {', '.join(missing)}",
            )
        return result.units
