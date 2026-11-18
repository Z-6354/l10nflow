from l10n_platform.domain.catalog import TranslationItem
from l10n_platform.domain.errors import DomainError
from l10n_platform.translation.prompts import SYSTEM_PROMPT
from l10n_platform.translation.token_estimator import batch_tokens, estimate_tokens, output_tokens


def to_items(units):
    return [
        TranslationItem(
            id=unit.id,
            source=unit.source_text,
            context=unit.semantic_context,
            format=unit.format,
            placeholders=list(unit.placeholders),
        )
        for unit in units
    ]


def batches(
    units, *, max_items, max_input_tokens, max_output_tokens, model_context=None, model_output=None
):
    items = to_items(units)
    system_tokens = estimate_tokens(SYSTEM_PROMPT)
    input_limit = max_input_tokens - system_tokens
    if model_context:
        input_limit = min(input_limit, int(model_context * 0.6) - system_tokens)
    output_limit = min(max_output_tokens, model_output) if model_output else max_output_tokens
    for item in items:
        if batch_tokens([item]) > input_limit or output_tokens([item]) > output_limit:
            raise DomainError("CAPABILITY_MISSING", 409, "单条文本超出当前模型窗口，需配置更大窗口")
    result, current = [], []
    for item in items:
        candidate = [*current, item]
        if (
            len(candidate) > max_items
            or batch_tokens(candidate) > input_limit
            or output_tokens(candidate) > output_limit
        ):
            if not current:
                raise DomainError(
                    "CAPABILITY_MISSING", 409, "单条文本超出当前模型窗口，需配置更大窗口"
                )
            result.append(current)
            current = [item]
        else:
            current = candidate
    if current:
        result.append(current)
    return result
