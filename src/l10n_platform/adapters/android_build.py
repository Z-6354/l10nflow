"""Android build script shared by the Kaggle runner and isolated smoke builds."""

from l10n_platform.package_data import render_template
from l10n_platform.toolchains import Toolchains, default_toolchains


def render_android_build(toolchains: Toolchains) -> str:
    return render_template("android/build.py.tmpl", **toolchains.model_dump())


ANDROID_SCRIPT = render_android_build(default_toolchains())
