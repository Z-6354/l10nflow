"""Read shipped data from installed distributions or the development checkout."""

import re
from functools import cache
from importlib.resources import files
from pathlib import Path

_TOKEN = re.compile(r"@@([A-Za-z_][A-Za-z_0-9]*)@@")


def read_data(packaged: str, checkout: str) -> str:
    resource = files("l10n_platform").joinpath(*packaged.split("/"))
    try:
        return resource.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (Path(__file__).resolve().parents[2] / checkout).read_text(encoding="utf-8")


@cache
def template_text(name: str) -> str:
    return read_data(f"_templates/{name}", f"templates/{name}")


def render_template(name: str, /, **values: object) -> str:
    # Substitute once so shell, GraphQL, GitHub and Kotlin braces are left intact.
    return _TOKEN.sub(lambda match: str(values[match[1]]), template_text(name))
