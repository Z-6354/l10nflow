import httpx

from l10n_platform.domain.errors import DomainError
from l10n_platform.network.resolver import resolve_egresses, validate_destination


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
