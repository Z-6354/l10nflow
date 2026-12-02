import json
from email.utils import parsedate_to_datetime

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.translation.prompts import load_prompt


class TransportError(Exception):
    def __init__(self, kind, message, retry_after=None, *, usage=None):
        self.kind = kind
        self.message = message
        self.retry_after = retry_after
        self.usage = usage if usage is not None else {}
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


def reported_usage(payload, input_key, output_key):
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {"status": "UNKNOWN"}
    input_count, output_count = usage.get(input_key), usage.get(output_key)
    if any(type(n) is not int or not 0 <= n <= 2**31 - 1 for n in (input_count, output_count)):
        return {"status": "UNKNOWN"}
    details = usage.get(f"{input_key}_details")
    cached = (
        details.get("cached_tokens")
        if isinstance(details, dict)
        else usage.get("prompt_cache_hit_tokens")
    )
    return {
        "input": input_count,
        "output": output_count,
        "status": "REAL",
        "cached": cached if type(cached) is int and 0 <= cached <= input_count else 0,
    }


def invalid_output(payload, input_key, output_key):
    return TransportError(
        "INVALID", "模型输出不是约定 JSON", usage=reported_usage(payload, input_key, output_key)
    )


class ChatTransport:
    protocol = "openai_chat"
    usage_keys = ("prompt_tokens", "completion_tokens")

    def __init__(
        self,
        network,
        provider,
        model,
        timeout,
        max_output=None,
        *,
        settings=None,
        system_prompt=None,
    ):
        self.network, self.provider, self.model = network, provider, model
        self.timeout, self.max_output = timeout, max_output
        self.settings = settings if settings is not None else Settings()
        self.system_prompt = (
            system_prompt
            if system_prompt is not None
            else load_prompt(directory=self.settings.translation_prompts_dir).system
        )

    def endpoint(self):
        return self.provider.endpoint + "/chat/completions"

    def body(self, user):
        body = {
            "model": self.model.api_model_id,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user},
            ],
            "temperature": self.settings.llm_temperature,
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
            result = json.loads(content)
        except (KeyError, IndexError, TypeError, ValueError):
            raise invalid_output(payload, *self.usage_keys) from None
        return (
            result,
            reported_usage(payload, *self.usage_keys),
            payload.get("id"),
        )

    def translate(self, secret, user, *, quota=None):
        options = {
            "headers": {"Authorization": f"Bearer {secret}"},
            "json": self.body(user),
            "allowed_hosts": {self.provider.endpoint.split("/")[2]},
            "maximum_bytes": self.settings.model_max_response_bytes,
            "timeout": self.timeout,
        }
        if quota is None:
            response = self.network.request("POST", self.endpoint(), purpose="models", **options)
        else:
            deadline, lease_lost = quota
            response = self.network.request_model(
                self.endpoint(), deadline=deadline, lease_lost=lease_lost, **options
            )
        if not response.is_success:
            try:
                payload = response_json(response)
            except TransportError:
                payload = {}
            raise TransportError(
                classify(response.status_code, response.text),
                "供应商请求失败",
                retry_after(response.headers),
                usage=reported_usage(payload, *self.usage_keys),
            )
        return self.parse(response)


class ResponsesTransport(ChatTransport):
    protocol = "openai_responses"
    usage_keys = ("input_tokens", "output_tokens")

    def endpoint(self):
        return self.provider.endpoint + "/responses"

    def body(self, user):
        body = {
            "model": self.model.api_model_id,
            "instructions": self.system_prompt,
            "input": user,
            "temperature": self.settings.llm_temperature,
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
                for part in (
                    item["content"]
                    if isinstance(item, dict) and isinstance(item.get("content"), list)
                    else []
                ):
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        texts.append(part["text"])
            content = "".join(texts)
        try:
            result = json.loads(content)
        except (TypeError, ValueError):
            raise invalid_output(payload, *self.usage_keys) from None
        return result, reported_usage(payload, *self.usage_keys), payload.get("id")


class DeepSeekTransport(ChatTransport):
    protocol = "deepseek_chat"

    def translate(self, secret, user, *, quota=None):
        try:
            return super().translate(secret, user, quota=quota)
        except TransportError as error:
            if error.kind == "REQUEST" and "insufficient balance" in error.message.lower():
                raise TransportError(
                    "QUOTA", "账户余额不足", error.retry_after, usage=error.usage
                ) from None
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


def build_transport(
    network, provider, model, timeout, max_output=None, *, settings=None, system_prompt=None
):
    try:
        return TRANSPORTS[provider.protocol](
            network,
            provider,
            model,
            timeout,
            max_output,
            settings=settings,
            system_prompt=system_prompt,
        )
    except KeyError:
        raise DomainError("CAPABILITY_MISSING", 409, "不支持的供应商协议") from None
