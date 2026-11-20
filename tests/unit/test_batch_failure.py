import errno
from types import SimpleNamespace

import pytest

from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.failure import UnexpectedBatches, safe_failure
from l10n_platform.translation.executor import Executor, JobContext


@pytest.mark.parametrize("workers", [1, 3])
def test_unexpected_batch_failure_preserves_redacted_context(monkeypatch, workers):
    executor = Executor(None, None)
    context = JobContext(
        "project", "zh-CN", "pool", 1, "glossary", [], 1, 8192, 8192, 1, workers, "job"
    )
    units = [
        SimpleNamespace(
            id=identity,
            source_text="Hello",
            semantic_context="",
            source_digest=identity,
            format="plain",
            placeholders=[],
        )
        for identity in ("a", "b", "c")
    ]
    monkeypatch.setattr(
        executor,
        "_candidates",
        lambda ctx: [
            SimpleNamespace(model=SimpleNamespace(context_tokens=8192, max_output_tokens=8192))
        ],
    )
    monkeypatch.setattr(executor, "_heads", lambda ctx, pending: dict.fromkeys(pending, 0))
    persisted = []

    def process(ctx, batch, *args):
        identity = batch[0].id
        if identity == "a":
            raise ValueError("provider-secret")
        if identity == "b":
            raise DomainError("CONFIG_BLOCKED", 409, "expected failure")
        persisted.append(identity)
        raise TypeError("other-secret")

    monkeypatch.setattr(executor, "_process_batch", process)
    with pytest.raises(UnexpectedBatches) as error:
        executor.run(context, units, None)
    result = error.value.diagnostic()
    assert result["round"] == 1
    assert result["batch_failure_count"] == (2 if workers > 1 else 1)
    assert [(batch["batch"], batch["type"]) for batch in result["batches"]] == (
        [(1, "ValueError"), (3, "TypeError")] if workers > 1 else [(1, "ValueError")]
    )
    assert "secret" not in str(result)
    assert persisted == (["c"] if workers > 1 else [])


@pytest.mark.parametrize(
    "number, expected", [([], None), (True, None), ("2", None), (errno.ENOENT, "ENOENT")]
)
def test_safe_failure_only_maps_integer_errno(number, expected):
    error = OSError(number, "private provider payload")
    result = safe_failure(error)
    batch = UnexpectedBatches(1, [(1, error)]).diagnostic()["batches"][0]
    assert result.get("errno") == batch.get("errno") == expected
    assert "private provider payload" not in str(result)
