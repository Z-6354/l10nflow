import json

from l10n_platform.adapters.updates.common import sha256_hex


def build_android_feed(
    *, version_name: str, version_code: int, url: str, data: bytes, channel: str, release_date: int
) -> str:
    payload = {
        "schema_version": 1,
        "platform": "android",
        "version_name": version_name,
        "version_code": version_code,
        "channel": channel,
        "url": url,
        "size": len(data),
        "sha256": sha256_hex(data),
        "release_date": release_date,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
