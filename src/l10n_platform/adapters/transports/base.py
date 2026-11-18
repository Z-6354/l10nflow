import json
from email.utils import parsedate_to_datetime

from l10n_platform.domain.errors import DomainError
from l10n_platform.translation.prompts import SYSTEM_PROMPT


class TransportError(Exception):
    def __init__(self, kind, message, retry_after=None):
        self.kind = kind
        self.message = message
        self.retry_after = retry_after
        super().__init__(kind)


def classify(status, body):
    text = body.lower()
    if any(word in text for word in ("insufficient balance", "insufficient_quota")):
        return "QUOTA"
    if status == 429:
        return "RATE_LIMIT"
    if status == 402:
        return "QUOTA"
    if status == 401:
        return "AUTH"
    if status == 403:
        return (
            "QUOTA"
            if any(word in text for word in ("quota", "balance", "insufficient"))
            else "AUTH"
        )
    if status >= 500:
        return "SERVER"
    return "REQUEST"


def retry_after(headers):
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        if raw.isdigit():
            return int(raw)
        return max(1, int(parsedate_to_datetime(raw).timestamp() - __import__("time").time()))
    except (TypeError, ValueError, OverflowError):
        return None


def response_json(response):
    try:
        value = response.json()
    except ValueError:
        raise TransportError("INVALID", "供应商响应不是 JSON") from None
    if not isinstance(value, dict):
        raise TransportError("INVALID", "供应商响应结构无效")
    return value


class ChatTransport:
    protocol = "openai_chat"

    def __init__(self, network, provider, model, timeout, max_output=None):
        self.network, self.provider, self.model = network, provider, model
        self.timeout, self.max_output = timeout, max_output

    def endpoint(self):
        return self.provider.endpoint + "/chat/completions"

    def body(self, user):
        body = {
            "model": self.model.api_model_id,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
        }
        if self.max_output:
            body["max_tokens"] = self.max_output
        if self.model.capabilities.get("json_mode") or self.model.capabilities.get(
            "structured_output"
        ):
            body["response_format"] = {"type": "json_object"}
        return body

    def parse(self, response):
        payload = response_json(response)
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise TransportError("INVALID", "供应商未返回文本内容") from None
        try:
            result = json.loads(content)
        except (TypeError, ValueError):
            raise TransportError("INVALID", "模型输出不是约定 JSON") from None
        usage = payload.get("usage") or {}
        return (
            result,
            {
                "input": int(usage.get("prompt_tokens") or 0),
                "output": int(usage.get("completion_tokens") or 0),
                "cached": int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
                "status": "REAL" if usage else "UNKNOWN",
            },
            payload.get("id"),
        )

    def translate(self, secret, user):
        response = self.network.request(
            "POST",
            self.endpoint(),
            headers={"Authorization": f"Bearer {secret}"},
            json=self.body(user),
            purpose="models",
            allowed_hosts={self.provider.endpoint.split("/")[2]},
            maximum_bytes=1048576,
            timeout=self.timeout,
        )
        if response.status_code >= 300:
            raise TransportError(
                classify(response.status_code, response.text),
                "供应商请求失败",
                retry_after(response.headers),
            )
        return self.parse(response)


class ResponsesTransport(ChatTransport):
    protocol = "openai_responses"

    def endpoint(self):
        return self.provider.endpoint + "/responses"

    def body(self, user):
        body = {
            "model": self.model.api_model_id,
            "instructions": SYSTEM_PROMPT,
            "input": user,
            "temperature": 0,
        }
        if self.max_output:
            body["max_output_tokens"] = self.max_output
        if self.model.capabilities.get("structured_output") or self.model.capabilities.get(
            "json_mode"
        ):
            body["text"] = {"format": {"type": "json_object"}}
        return body

    def parse(self, response):
        payload = response_json(response)
        content = payload.get("output_text")
        if not content and isinstance(payload.get("output"), list):
            texts = []
            for item in payload["output"]:
                for part in item.get("content", []) if isinstance(item, dict) else []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        texts.append(part["text"])
            content = "".join(texts)
        if not isinstance(content, str) or not content:
            raise TransportError("INVALID", "供应商未返回文本内容")
        try:
            result = json.loads(content)
        except ValueError:
            raise TransportError("INVALID", "模型输出不是约定 JSON") from None
        usage = payload.get("usage") or {}
        return (
            result,
            {
                "input": int(usage.get("input_tokens") or 0),
                "output": int(usage.get("output_tokens") or 0),
                "cached": int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0),
                "status": "REAL" if usage else "UNKNOWN",
            },
            payload.get("id"),
        )


class DeepSeekTransport(ChatTransport):
    protocol = "deepseek_chat"

    def translate(self, secret, user):
        try:
            return super().translate(secret, user)
        except TransportError as error:
            if error.kind == "REQUEST" and "insufficient balance" in error.message.lower():
                raise TransportError("QUOTA", "账户余额不足") from None
            raise


class CompatibleTransport(ChatTransport):
    protocol = "openai_compatible"

    def body(self, user):
        body = super().body(user)
        if not (
            self.model.capabilities.get("json_mode")
            or self.model.capabilities.get("structured_output")
        ):
            body.pop("response_format", None)
        return body


TRANSPORTS = {
    "openai_chat": ChatTransport,
    "openai_responses": ResponsesTransport,
    "deepseek_chat": DeepSeekTransport,
    "openai_compatible": CompatibleTransport,
}


def build_transport(network, provider, model, timeout, max_output=None):
    try:
        return TRANSPORTS[provider.protocol](network, provider, model, timeout, max_output)
    except KeyError:
        raise DomainError("CAPABILITY_MISSING", 409, "不支持的供应商协议") from None
