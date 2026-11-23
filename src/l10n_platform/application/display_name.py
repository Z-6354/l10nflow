"""Canonical localized application display names."""

import re


def localized_name(original: str) -> str:
    value = re.sub(r"\s+Preview$", "", original.strip(), flags=re.IGNORECASE)
    value = re.sub(r"\s*中文版$", "", value)
    if not value:
        raise ValueError("application name cannot be empty")
    return f"{value}中文版"
