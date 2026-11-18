import json


def build_android_feed(
    *,
    version_name: str,
    version_code: int,
    url: str,
    sha256: str,
    size: int,
    channel: str,
    release_date: int,
) -> str:
    payload = {
        "schema_version": 1,
        "platform": "android",
        "version_name": version_name,
        "version_code": version_code,
        "channel": channel,
        "url": url,
        "size": size,
        "sha256": sha256,
        "release_date": release_date,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
