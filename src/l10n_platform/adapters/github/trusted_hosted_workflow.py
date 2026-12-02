"""Reviewed platform workflows for the managed build repository."""

from functools import cache
from textwrap import indent
from types import MappingProxyType

from l10n_platform.adapters.github.trusted_desktop_update import DESKTOP_UPDATE_SCRIPT
from l10n_platform.adapters.github.trusted_snapshot import SNAPSHOT_BUILD, render_snapshot_job
from l10n_platform.adapters.github.trusted_windows_workflow import (
    dispatch_header,
    render_dispatch_workflow,
)
from l10n_platform.adapters.updates.android_source import android_patch_script
from l10n_platform.package_data import render_template
from l10n_platform.toolchains import Toolchains, build_arches, default_toolchains

ARTIFACT_NAMES = {
    "web": "l10nflow-web",
    "linux": "l10nflow-linux-x64",
    "android": "l10nflow-android",
}
BUILD_KINDS = {
    "windows": "installer",
    "linux": "installer",
    "web": "web_bundle",
    "android": "installer",
}
BUILD_ARCHES = build_arches(default_toolchains())


def output_name(platform, version):
    if platform == "web":
        return "web-bundle.zip"
    if platform == "android":
        return "app-release.apk"
    suffix = "exe" if platform == "windows" else "AppImage"
    return f"T3-Code-{version}-{BUILD_ARCHES[platform]}.{suffix}"


@cache
def render_hosted_workflow(platform: str, toolchains: Toolchains) -> str:
    if platform == "windows":
        return render_dispatch_workflow(toolchains)
    filename = output_name(platform, "${{ env.BUILD_VERSION }}")
    values = toolchains.model_dump()
    steps = {}
    if platform == "linux":
        steps["desktop_update"] = indent(DESKTOP_UPDATE_SCRIPT, " " * 10)
    elif platform == "android":
        steps["android_update"] = indent(android_patch_script(toolchains), " " * 10)
    return dispatch_header(platform) + render_template(
        "workflows/hosted-dispatch.yml",
        **values,
        snapshot_job=render_snapshot_job(toolchains),
        snapshot_build=SNAPSHOT_BUILD,
        checkout=render_template("workflows/hosted-checkout.yml", **values),
        build=render_template(f"workflows/{platform}-steps.yml", **values, **steps),
        r2_upload=render_template(
            "workflows/r2-upload.yml", filename=filename, upload_retries=toolchains.upload_retries
        ),
        filename=filename,
        artifact_name=ARTIFACT_NAMES[platform],
        build_timeout_minutes=(
            toolchains.android_timeout_minutes
            if platform == "android"
            else toolchains.hosted_timeout_minutes
        ),
    )


WORKFLOWS = MappingProxyType(
    {platform: render_hosted_workflow(platform, default_toolchains()) for platform in BUILD_KINDS}
)
