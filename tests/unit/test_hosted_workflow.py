from l10n_platform.adapters.github.trusted_hosted_workflow import (
    BUILD_ARCHES,
    BUILD_KINDS,
    WORKFLOWS,
    output_name,
)


def test_android_hosted_workflow_is_pinned_and_uses_apk_validation():
    workflow = WORKFLOWS["android"]
    assert "ubuntu-24.04" in workflow
    assert "java-version: '21'" in workflow
    assert "expo prebuild --platform android --no-install" in workflow
    assert "apksigner verify" in workflow
    assert "-PreactNativeArchitectures=arm64-v8a" in workflow
    assert "${{ inputs.r2_upload_ticket == '' || inputs.r2_callback_url == '' }}" in workflow
    assert "${{ inputs.r2_upload_ticket != '' && inputs.r2_callback_url != '' }}" in workflow
    assert BUILD_ARCHES["android"] == "arm64-v8a"
    assert BUILD_KINDS["android"] == "installer"
    assert output_name("android", "1.0.1") == "app-release.apk"
