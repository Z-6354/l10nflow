def estimate_tokens(text: str) -> int:
    """Conservative estimate used only for batch sizing; provider usage stays authoritative."""
    return max(1, (len(text) + 2) // 3)


def batch_tokens(items) -> int:
    return sum(
        estimate_tokens(item.source) + estimate_tokens(item.context or "") + 16 for item in items
    )


def output_tokens(items) -> int:
    # Chinese output is usually shorter than English source; keep a safe margin.
    return sum(estimate_tokens(item.source) + 8 for item in items)
