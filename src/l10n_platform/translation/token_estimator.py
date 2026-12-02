from l10n_platform.settings import Settings


def estimate_tokens(text: str, *, settings: Settings | None = None) -> int:
    """Approximate token count for sizing and reuse metrics. Provider usage stays authoritative."""
    settings = settings if settings is not None else Settings()
    chars = settings.token_estimator_chars_per_token
    return max(1, (len(text) + chars - 1) // chars)


def batch_tokens(items, *, settings: Settings | None = None) -> int:
    settings = settings if settings is not None else Settings()
    return sum(
        estimate_tokens(item.source, settings=settings)
        + estimate_tokens(item.context or "", settings=settings)
        + settings.token_estimator_item_input_overhead
        for item in items
    )


def output_tokens(items, *, settings: Settings | None = None) -> int:
    # Chinese output is usually shorter than English source. Keep a safe margin.
    settings = settings if settings is not None else Settings()
    return sum(
        estimate_tokens(item.source, settings=settings)
        + settings.token_estimator_item_output_overhead
        for item in items
    )
