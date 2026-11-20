import httpx

from l10n_platform.domain.errors import DomainError
from l10n_platform.network.resolver import (
    actions_artifact_url,
    resolve_egresses,
    validate_destination,
)


class NetworkClient:
    """Approved egress only. Never follows redirects with credentials or reads proxy env vars."""

    def __init__(self, sessions, vault, snapshot, *, client_factory=httpx.Client):
        self.sessions = sessions
        self.vault = vault
        self.snapshot = snapshot
        self.client_factory = client_factory

    def egresses(self):
        with self.sessions() as db:
            return resolve_egresses(db, self.vault, self.snapshot)

    def request(
        self,
        method,
        url,
        *,
        token=None,
        json=None,
        data=None,
        headers=None,
        maximum_bytes=2097152,
        timeout=None,
        purpose="github",
        allowed_hosts=None,
    ):
        validate_destination(url, purpose, allowed_hosts)
        accept = "application/vnd.github+json" if purpose == "github" else "application/json"
        request_headers = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": "L10nFlow/0.1",
        }
        if headers:
            request_headers.update(headers)
        if token:
            if not url.startswith("https://api.github.com/"):
                raise DomainError("DESTINATION_DENIED", 422, "凭据不能发送到其他来源")
            request_headers["Authorization"] = f"Bearer {token}"
        for egress in self.egresses():
            try:
                with (
                    self.client_factory(
                        proxy=egress.proxy,
                        trust_env=False,
                        follow_redirects=False,
                        verify=True,
                        timeout=httpx.Timeout(timeout or egress.timeout, connect=10),
                    ) as client,
                    client.stream(
                        method, url, headers=request_headers, json=json, data=data
                    ) as response,
                ):
                    encoding = (response.headers.get("content-encoding") or "").strip().lower()
                    # HTTPX silently skips unknown codings. Accept only a single supported coding.
                    if encoding not in ("", "identity", "gzip", "deflate"):
                        raise DomainError("UPSTREAM_ENCODING", 502, "上游响应使用了不支持的编码")
                    ranged = (
                        any(name.lower() == "range" for name in request_headers)
                        or response.status_code == 206
                    )
                    if encoding not in ("", "identity") and ranged:
                        raise DomainError(
                            "UPSTREAM_ENCODING", 502, "上游对 Range 请求返回了压缩内容"
                        )
                    chunks, size = [], 0
                    # iter_bytes() is a no-op decoder for identity/absent
                    # encodings and decodes gzip/deflate when the upstream
                    # ignored our preference; the headers are adjusted below.
                    try:
                        for part in response.iter_bytes():
                            size += len(part)
                            if size > maximum_bytes:
                                raise DomainError("RESPONSE_TOO_LARGE", 502, "上游响应超过大小限制")
                            chunks.append(part)
                    except httpx.DecodingError:
                        raise DomainError(
                            "UPSTREAM_ENCODING", 502, "上游响应压缩格式无效"
                        ) from None
                    headers_out = response.headers
                    if encoding not in ("", "identity"):
                        # iter_bytes() already decoded the body; keep the result
                        # consistent by dropping the consumed encoding headers.
                        headers_out = httpx.Headers(
                            [
                                (name, value)
                                for name, value in response.headers.multi_items()
                                if name.lower()
                                not in ("content-encoding", "content-length", "transfer-encoding")
                            ]
                        )
                    return httpx.Response(
                        response.status_code,
                        headers=headers_out,
                        content=b"".join(chunks),
                        request=response.request,
                    )
            except (httpx.TransportError, OSError):
                # A write may already have happened. Let the saga reconcile before retrying.
                if method not in ("GET", "HEAD"):
                    break
        raise DomainError(
            "NETWORK_UNAVAILABLE", 503, "批准的网络出口连接失败", retryable=True
        ) from None

    def download_actions_blob(self, url, destination, *, size, maximum_bytes, guard):
        """Stream a signed Actions blob without sending any GitHub credential."""
        target = actions_artifact_url(url)
        if type(size) is not int or not 0 < size <= maximum_bytes:
            raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档声明大小无效")
        for egress in self.egresses():
            created = completed = False
            try:
                guard()
                with (
                    self.client_factory(
                        proxy=egress.proxy,
                        trust_env=False,
                        follow_redirects=False,
                        verify=True,
                        timeout=httpx.Timeout(egress.timeout, connect=10),
                    ) as client,
                    client.stream(
                        "GET", target, headers={"Accept-Encoding": "identity"}
                    ) as response,
                ):
                    if response.status_code in (408, 429) or response.status_code >= 500:
                        continue
                    if response.status_code in (401, 403, 404, 410):
                        # Retry from the authenticated API to refresh the short-lived signed URL.
                        break
                    if (
                        response.status_code != 200
                        or response.headers.get("content-encoding", "identity").strip().lower()
                        != "identity"
                    ):
                        raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档响应无效")
                    length = response.headers.get("content-length")
                    if length is not None and length != str(size):
                        raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档响应大小不一致")
                    written = 0
                    with destination.open("xb") as output:
                        created = True
                        for chunk in response.iter_raw(1024 * 1024):
                            guard()
                            written += len(chunk)
                            if written > size:
                                raise DomainError(
                                    "ARTIFACT_MISMATCH", 409, "Actions 归档超过声明大小"
                                )
                            output.write(chunk)
                        if written != size:
                            raise DomainError("ARTIFACT_MISMATCH", 409, "Actions 归档大小不一致")
                    guard()
                    completed = True
                    return
            except httpx.TransportError:
                continue  # The next approved egress starts a fresh file.
            finally:
                if created and not completed:
                    destination.unlink(missing_ok=True)
        raise DomainError("NETWORK_UNAVAILABLE", 503, "Actions 制品暂不可下载", retryable=True)
