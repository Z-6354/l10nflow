from types import SimpleNamespace

import httpx
import pytest

from l10n_platform.adapters.transports.base import TRANSPORTS, TransportError


@pytest.mark.parametrize("protocol", list(TRANSPORTS))
@pytest.mark.parametrize("case", ["reported", "invalid", "missing", "non_json", "non_object"])
def test_failed_response_preserves_classification_and_usage(protocol, case):
    input_key, output_key = (
        ("input_tokens", "output_tokens")
        if protocol == "openai_responses"
        else ("prompt_tokens", "completion_tokens")
    )
    payload = {"error": {"message": "Rate limited"}}
    if case in {"reported", "invalid"}:
        payload["usage"] = {
            input_key: 12 if case == "reported" else True,
            output_key: 4,
            f"{input_key}_details": {"cached_tokens": 3},
        }
    response_args = (
        {"text": "Too many requests"}
        if case == "non_json"
        else {"json": [] if case == "non_object" else payload}
    )
    response = httpx.Response(429, headers={"Retry-After": "3"}, **response_args)
    transport = TRANSPORTS[protocol](
        SimpleNamespace(request=lambda *args, **kwargs: response),
        SimpleNamespace(endpoint="https://provider.example/v1"),
        SimpleNamespace(api_model_id="model", capabilities={}),
        timeout=10,
    )

    with pytest.raises(TransportError) as caught:
        transport.translate("fixture-key", "test prompt")

    assert caught.value.kind == "RATE_LIMIT"
    assert caught.value.retry_after == 3
    expected = (
        {"input": 12, "output": 4, "cached": 3, "status": "REAL"}
        if case == "reported"
        else {"status": "UNKNOWN"}
    )
    assert caught.value.usage == expected
