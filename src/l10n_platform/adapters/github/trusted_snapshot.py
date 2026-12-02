"""Trusted Actions job that turns a locked translation package into a source snapshot."""

from textwrap import indent

from l10n_platform.package_data import render_template, template_text
from l10n_platform.settings import Settings
from l10n_platform.toolchains import Toolchains, default_toolchains

_POLICY_FIELDS = (
    "git_commit_author_name",
    "git_commit_author_email",
    "max_patch_bytes",
    "max_patch_expanded_bytes",
    "max_patch_files",
)


def snapshot_policy(settings: Settings | None = None) -> dict:
    if settings is None:
        # Locks written before snapshot_policy used the built-in defaults.
        return {field: Settings.model_fields[field].default for field in _POLICY_FIELDS}
    return {field: getattr(settings, field) for field in _POLICY_FIELDS}


# The snapshot job never checks out or executes upstream files. Its write token
# is scoped to the build repository and is unavailable in the read-only build job.
SNAPSHOT_SCRIPT = (
    template_text("scripts/trusted-snapshot.py.tmpl")
    .strip()
    .replace("__DEFAULT_SNAPSHOT_POLICY__", ascii(snapshot_policy()))
)
SNAPSHOT_BUILD = template_text("workflows/snapshot-build.yml")


def render_snapshot_job(toolchains: Toolchains) -> str:
    return render_template(
        "workflows/snapshot-job.yml",
        snapshot_script=indent(SNAPSHOT_SCRIPT, " " * 10),
        snapshot_runner=toolchains.snapshot_runner,
        snapshot_timeout_minutes=toolchains.snapshot_timeout_minutes,
    )


SNAPSHOT_JOB = render_snapshot_job(default_toolchains())
