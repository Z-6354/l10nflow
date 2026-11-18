import json
import logging

from l10n_platform.observability import JsonFormatter


def test_json_formatter_emits_structured_fields():
    record = logging.LogRecord(
        "l10nflow.request",
        logging.INFO,
        __file__,
        1,
        "request method=%s path=%s",
        ("GET", "/api/public/v1/projects/x"),
        None,
    )
    payload = json.loads(JsonFormatter().format(record))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "l10nflow.request"
    assert payload["message"] == "request method=GET path=/api/public/v1/projects/x"
    assert payload["ts"].endswith("+00:00")
