import hashlib
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from l10n_platform.domain.errors import DomainError
from l10n_platform.policies import LOCALE_PATTERN, LOCALIZATION, RELEASE


def emit_json_catalog(root: Path, platform: str, locale: str, pairs) -> dict:
    """Deterministic JSON resource writer used until the platform adapter is connected."""
    if platform not in RELEASE.platforms:
        raise DomainError("CAPABILITY_MISSING", 409, "未支持的平台")
    if len(locale) > 63 or not re.fullmatch(LOCALE_PATTERN, locale):
        raise DomainError("SOURCE_INVALID", 409, "目标语言无效")
    entries = {}
    for runtime_key, text in pairs:
        if not runtime_key or any(ord(c) < 32 for c in runtime_key):
            raise DomainError("SOURCE_INVALID", 409, "运行时 key 无效")
        if runtime_key in entries and entries[runtime_key] != text:
            raise DomainError("SOURCE_CONFLICT", 409, "同一运行时 key 对应不同译文，已阻断写回")
        entries[runtime_key] = text
    if not entries:
        raise DomainError("SOURCE_INVALID", 409, "没有可写回的译文")
    relative = Path(LOCALIZATION.writeback_directory) / f"{locale}.json"
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise DomainError("SOURCE_CONFLICT", 409, "写回路径越界")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(entries, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if json.loads(temporary.read_text(encoding="utf-8")) != entries:
            raise DomainError("SOURCE_CONFLICT", 409, "写回重读校验失败")
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    digest = "sha256:" + hashlib.sha256(payload.encode()).hexdigest()
    return {
        "path": str(relative),
        "platform": platform,
        "entries": len(entries),
        "digest": digest,
        "bytes": len(payload.encode()),
    }
