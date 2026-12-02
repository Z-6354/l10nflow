"""Render the sole workflow allowed on a Windows build candidate branch."""

from textwrap import indent

from l10n_platform.adapters.github.trusted_desktop_update import DESKTOP_UPDATE_SCRIPT
from l10n_platform.adapters.github.trusted_snapshot import SNAPSHOT_BUILD, render_snapshot_job
from l10n_platform.adapters.github.windows_artifact import VERSION
from l10n_platform.domain.errors import DomainError
from l10n_platform.package_data import render_template
from l10n_platform.settings import Settings
from l10n_platform.toolchains import Toolchains, default_toolchains

WORKFLOW_PATH = ".github/workflows/l10nflow-windows.yml"


def dispatch_header(label: str) -> str:
    return render_template("workflows/dispatch-header.yml", workflow_label=label) + "jobs:\n"


def render_dispatch_workflow(toolchains: Toolchains) -> str:
    return dispatch_header("Windows installer") + render_template(
        "workflows/windows-dispatch.yml",
        **toolchains.model_dump(),
        snapshot_job=render_snapshot_job(toolchains),
        snapshot_build=SNAPSHOT_BUILD,
        desktop_update=indent(DESKTOP_UPDATE_SCRIPT, " " * 10),
    )


def _push_workflow(toolchains: Toolchains) -> str:
    return render_template("workflows/windows-push.yml", **toolchains.model_dump())


WORKFLOW = _push_workflow(default_toolchains())
DISPATCH_WORKFLOW = render_dispatch_workflow(default_toolchains())


def render_workflow(version: str, *, toolchains: Toolchains | None = None) -> str:
    match = VERSION.fullmatch(version)
    if match is None or any(int(field) > 65535 for field in match.groups()):
        raise DomainError("BUILD_INVALID", 409, "Windows 构建版本无效")
    return _push_workflow(toolchains or Settings().toolchains).replace("__VERSION__", version)
