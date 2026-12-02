from string import Template

from l10n_platform.domain.catalog import TranslationItem
from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.translation.prompts import load_prompt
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
    units,
    *,
    max_items,
    max_input_tokens,
    max_output_tokens,
    model_context=None,
    model_output=None,
    settings=None,
    prompt=None,
):
    settings = settings if settings is not None else Settings()
    items = to_items(units)
    if prompt is None:
        prompt = load_prompt(directory=settings.translation_prompts_dir)
    system_tokens = estimate_tokens(prompt.system, settings=settings)
    user_overhead = Template(prompt.user).substitute(payload="")
    if user_overhead:
        system_tokens += estimate_tokens(user_overhead, settings=settings)
    input_limit = max_input_tokens - system_tokens
    if model_context:
        context_limit = int(model_context * settings.translation_context_input_ratio)
        input_limit = min(input_limit, context_limit - system_tokens)
    output_limit = min(max_output_tokens, model_output) if model_output else max_output_tokens
    for item in items:
        if (
            batch_tokens([item], settings=settings) > input_limit
            or output_tokens([item], settings=settings) > output_limit
        ):
            raise DomainError("CAPABILITY_MISSING", 409, "单条文本超出当前模型窗口，需配置更大窗口")
    result, current = [], []
    for item in items:
        candidate = [*current, item]
        if (
            len(candidate) > max_items
            or batch_tokens(candidate, settings=settings) > input_limit
            or output_tokens(candidate, settings=settings) > output_limit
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
