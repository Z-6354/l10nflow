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
                        timeout=httpx.Timeout(egress.timeout, connect=10),
                    ) as client,
                    client.stream(
                        method, url, headers=request_headers, json=json, data=data
                    ) as response,
                ):
                    chunks, size = [], 0
                    for part in response.iter_bytes():
                        size += len(part)
                        if size > maximum_bytes:
                            raise DomainError("RESPONSE_TOO_LARGE", 502, "上游响应超过大小限制")
                        chunks.append(part)
                    return httpx.Response(
                        response.status_code,
                        headers=response.headers,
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
