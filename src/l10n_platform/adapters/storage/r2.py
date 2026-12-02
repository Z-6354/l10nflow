"""Small AWS SigV4-compatible Cloudflare R2 client."""

import hashlib
import hmac
import time
from contextlib import contextmanager
from urllib.parse import quote, urlencode

import httpx

from l10n_platform.domain.errors import DomainError


class R2Client:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.endpoint = (settings.r2_endpoint or "").rstrip("/")
        self.bucket = settings.r2_bucket
        self.access_key = settings.r2_access_key_id
        self.secret = (
            settings.r2_secret_access_key.get_secret_value()
            if settings.r2_secret_access_key
            else None
        )
        self.public_base = (settings.r2_public_base_url or "").rstrip("/")
        self.prefix = settings.r2_prefix.strip("/")
        self.http = client or httpx.Client(
            timeout=settings.r2_timeout_seconds, follow_redirects=False
        )

    @property
    def enabled(self):
        return bool(
            self.endpoint and self.bucket and self.access_key and self.secret and self.public_base
        )

    def public_url(self, key):
        return f"{self.public_base}/{quote(key, safe='/._-')}"

    def _signed(self, method, key, *, body=b"", expires=None, content_type=None):
        now = time.gmtime()
        stamp, date = time.strftime("%Y%m%dT%H%M%SZ", now), time.strftime("%Y%m%d", now)
        region, service = self.settings.r2_region, "s3"
        host = self.endpoint.split("//", 1)[1]
        path = f"/{self.bucket}/{quote(key, safe='/._-')}"
        payload = hashlib.sha256(body).hexdigest()
        headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": stamp}
        if content_type:
            headers["content-type"] = content_type
        signed = ";".join(sorted(headers))
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
        canonical = f"{method}\n{path}\n\n{canonical_headers}\n{signed}\n{payload}"
        scope = f"{date}/{region}/{service}/aws4_request"
        credential = f"{self.access_key}/{scope}"
        hashed = hashlib.sha256(canonical.encode()).hexdigest()
        string = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashed}"

        def sign(k, msg):
            return hmac.new(k, msg.encode(), hashlib.sha256).digest()

        kdate = sign(("AWS4" + self.secret).encode(), date)
        kservice = sign(sign(kdate, region), service)
        signature = hmac.new(
            sign(kservice, "aws4_request"), string.encode(), hashlib.sha256
        ).hexdigest()
        headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={credential}, SignedHeaders={signed}, "
            f"Signature={signature}"
        )
        return self.endpoint + path, headers

    def put_object(
        self,
        key,
        data,
        *,
        content_type="application/octet-stream",
        cache_control=None,
    ):
        if isinstance(data, bytes):
            body = data
        else:
            with open(data, "rb") as handle:
                body = handle.read()
        url, headers = self._signed("PUT", key, body=body, content_type=content_type)
        headers["cache-control"] = (
            self.settings.r2_cache_control if cache_control is None else cache_control
        )
        response = self.http.put(url, content=body, headers=headers)
        response.raise_for_status()

    def head_object(self, key):
        url, headers = self._signed("HEAD", key)
        response = self.http.head(url, headers=headers)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return {
            "content_length": int(response.headers.get("content-length", "0")),
            "etag": response.headers.get("etag"),
        }

    @contextmanager
    def object_chunks(self, key, chunk_size):
        url, headers = self._signed("GET", key)
        try:
            with self.http.stream("GET", url, headers=headers) as response:
                if response.status_code == 404:
                    raise DomainError("ARTIFACT_MISMATCH", 409, "R2 制品缺失")
                response.raise_for_status()
                yield response.iter_raw(chunk_size)
        except httpx.HTTPError:
            raise DomainError(
                "STORAGE_UNAVAILABLE", 503, "R2 制品读取失败", retryable=True
            ) from None

    def presign_put(self, key, *, expires_in=None, content_type="application/octet-stream"):
        now = time.gmtime()
        stamp, date = time.strftime("%Y%m%dT%H%M%SZ", now), time.strftime("%Y%m%d", now)
        region, service = self.settings.r2_region, "s3"
        host = self.endpoint.split("//", 1)[1]
        path = f"/{self.bucket}/{quote(key, safe='/._-')}"
        scope = f"{date}/{region}/{service}/aws4_request"
        params = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key}/{scope}",
            "X-Amz-Date": stamp,
            "X-Amz-Expires": str(
                self.settings.r2_presign_ttl_seconds if expires_in is None else expires_in
            ),
            "X-Amz-SignedHeaders": "content-type;host",
        }
        query = urlencode(sorted(params.items()))
        canonical = (
            f"PUT\n{path}\n{query}\ncontent-type:{content_type}\n"
            f"host:{host}\n\ncontent-type;host\nUNSIGNED-PAYLOAD"
        )
        hashed = hashlib.sha256(canonical.encode()).hexdigest()
        string = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashed}"

        def sign(k, msg):
            return hmac.new(k, msg.encode(), hashlib.sha256).digest()

        kdate = sign(("AWS4" + self.secret).encode(), date)
        kservice = sign(sign(kdate, region), service)
        signing_key = sign(kservice, "aws4_request")
        params["X-Amz-Signature"] = hmac.new(
            signing_key, string.encode(), hashlib.sha256
        ).hexdigest()
        return f"{self.endpoint}{path}?{urlencode(sorted(params.items()))}", {
            "content-type": content_type
        }
