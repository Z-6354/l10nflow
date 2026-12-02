"""Reviewed Web and Linux workflow variants, each in a dedicated repository."""
# ruff: noqa: E501

from textwrap import indent

from l10n_platform.adapters.github.trusted_desktop_update import DESKTOP_UPDATE_SCRIPT
from l10n_platform.adapters.github.trusted_snapshot import SNAPSHOT_BUILD, SNAPSHOT_JOB
from l10n_platform.adapters.github.trusted_windows_workflow import DISPATCH_WORKFLOW
from l10n_platform.adapters.updates.android_source import android_patch_script

CHECKOUT = """      - name: Check out the locked candidate
        env:
          CHECKOUT_TOKEN: ${{ github.token }}
        run: |
          [[ "$L10NFLOW_CANDIDATE_SHA" =~ ^[0-9a-f]{40}$ ]]
          [[ "$BUILD_VERSION" =~ ^[0-9]+\\.[0-9]+\\.[0-9]+$ ]]
          git init source
          credential=$(printf 'x-access-token:%s' "$CHECKOUT_TOKEN" | base64 -w0)
          printf '::add-mask::%s\\n' "$credential"
          GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader \\
            GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $credential" \\
            git -C source fetch --depth=1 --no-tags --no-recurse-submodules \\
              "https://github.com/$GITHUB_REPOSITORY.git" "$L10NFLOW_CANDIDATE_SHA"
          git -C source checkout --detach --no-recurse-submodules FETCH_HEAD
          test "$(git -C source rev-parse HEAD)" = "$L10NFLOW_CANDIDATE_SHA"
      - uses: actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020
        with:
          node-version: '26.13.1'
      - name: Install locked dependencies
        working-directory: source
        run: |
          curl -fsS --max-time 15 https://registry.npmjs.org/pnpm/12.14.0 -o /dev/null
          npm install -g pnpm@12.14.0
          pnpm install --frozen-lockfile
"""

WEB = """      - name: Build the localized Web bundle
        working-directory: source
        env:
          T3CODE_WEB_SOURCEMAP: 'false'
        run: |
          python3 - <<'PY'
          from pathlib import Path
          path = Path('apps/web/src/router.ts')
          text = path.read_text()
          assert text.count('    routeTree,') == 1
          route = '    routeTree,'
          prefix = '    basepath: import.meta.env.BASE_URL,'
          path.write_text(text.replace(route, route + chr(10) + prefix))
          PY
          pnpm --filter @t3tools/web build --base=/l10nflow-nightly/
          cd apps/web/dist
          test -s index.html
          zip -q -r "$RUNNER_TEMP/web-bundle.zip" .
"""

LINUX = """      - name: Install Linux packaging prerequisites
        run: |
          curl -fsS --max-time 15 https://archive.ubuntu.com/ubuntu/dists/noble/Release -o /dev/null
          sudo apt-get update
          sudo apt-get install -y libsecret-1-dev pkg-config imagemagick
      - name: Build the Linux x64 AppImage
        working-directory: source
        env:
          L10NFLOW_UPDATE_URL: ${{ inputs.update_url }}
        run: |
          python3 -I - <<'PY'
{desktop_patch}
          PY
          T3CODE_DESKTOP_VERSION="$BUILD_VERSION" T3CODE_DESKTOP_SIGNED=false \\
            T3CODE_DESKTOP_MOCK_UPDATES=false pnpm run dist:desktop:linux
          mapfile -t files < <(find release -maxdepth 1 -type f -name '*.AppImage')
          test "${#files[@]}" = 1
          cp "${files[0]}" "$RUNNER_TEMP/T3-Code-$BUILD_VERSION-x64.AppImage"
""".replace("{desktop_patch}", indent(DESKTOP_UPDATE_SCRIPT, " " * 10))

ANDROID = """      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: '21'
      - name: Install Android SDK toolchain
        run: |
          sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/usr/local/lib/android/sdk}}"
          sdkmanager=$(find "$sdk/cmdline-tools" -maxdepth 3 -name sdkmanager -type f | sort -V | tail -n 1)
          test -x "$sdkmanager"
          printf 'y\\n%.0s' {1..50} | "$sdkmanager" --sdk_root="$sdk" --licenses >/dev/null || true
          "$sdkmanager" --sdk_root="$sdk" "platforms;android-37.0" "build-tools;37.0.0" "ndk;27.1.12297006" "cmake;3.22.1"
          echo "ANDROID_HOME=$sdk" >> "$GITHUB_ENV"
          echo "ANDROID_SDK_ROOT=$sdk" >> "$GITHUB_ENV"
      - name: Build signed Android APK
        working-directory: source
        env:
          APP_VARIANT: preview
          CI: '1'
          EXPO_NO_GIT_STATUS: '1'
          T3CODE_MOBILE_UPDATES_ENABLED: '0'
          T3CODE_MOBILE_VERSION: ${{ inputs.installer_version }}
          L10NFLOW_UPDATE_URL: ${{ inputs.update_url }}
          L10NFLOW_UPDATE_PUBLIC_KEY: ${{ inputs.update_public_key }}
          L10NFLOW_UPDATE_PROJECT_ID: ${{ inputs.update_project_id }}
          GIT_TERMINAL_PROMPT: '0'
          NODE_OPTIONS: --max-old-space-size=4096
        run: |
          cd apps/mobile
          pnpm exec expo prebuild --platform android --no-install
          python3 -I - <<'PY'
{android_patch}
          PY
          cd android
          ./gradlew :app:assembleRelease -PreactNativeArchitectures=arm64-v8a --no-daemon --max-workers=2 --console=plain
          apk=app/build/outputs/apk/release/app-release.apk
          if ! command -v apksigner >/dev/null 2>&1; then
            apksigner_path=$(find "${ANDROID_HOME:-$ANDROID_SDK_ROOT}/build-tools" -maxdepth 2 -name apksigner -type f | sort -V | tail -n 1)
            test -n "$apksigner_path"
            export PATH="$(dirname "$apksigner_path"):$PATH"
          fi
          apksigner verify --verbose "$apk"
          cp "$apk" "$RUNNER_TEMP/app-release.apk"
""".replace("{android_patch}", indent(android_patch_script(), " " * 10))
R2_UPLOAD = """      - name: Direct upload to configured R2
        if: ${{ inputs.r2_upload_ticket != '' && inputs.r2_callback_url != '' }}
        env:
          L10NFLOW_R2_UPLOAD_TICKET: ${{ inputs.r2_upload_ticket }}
          L10NFLOW_R2_CALLBACK_URL: ${{ inputs.r2_callback_url }}
        run: |
          file="${{ runner.temp }}/{filename}"
          size=$(stat -c '%s' "$file")
          sha256=$(sha256sum "$file" | cut -d' ' -f1)
          response=$(curl -fsS "$L10NFLOW_R2_CALLBACK_URL/api/r2/uploads/$L10NFLOW_R2_UPLOAD_TICKET/presign")
          put=$(printf '%s' "$response" | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["put"])')
          key=$(printf '%s' "$response" | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["storage_key"])')
          curl --fail --retry 2 -X PUT -H 'Content-Type: application/octet-stream' --upload-file "$file" "$put"
          curl --fail --retry 2 -X POST -H 'Content-Type: application/json' --data "{\\"storage_key\\":\\"$key\\",\\"size\\":$size,\\"sha256\\":\\"$sha256\\"}" "$L10NFLOW_R2_CALLBACK_URL/api/r2/uploads/$L10NFLOW_R2_UPLOAD_TICKET/complete"
"""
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
BUILD_ARCHES = {"windows": "x64", "linux": "x64", "web": "any", "android": "arm64-v8a"}


def output_name(platform, version):
    if platform == "web":
        return "web-bundle.zip"
    if platform == "android":
        return "app-release.apk"
    suffix = "exe" if platform == "windows" else "AppImage"
    return f"T3-Code-{version}-x64.{suffix}"


def _workflow(platform, build, filename, *, timeout_minutes=45):
    header = DISPATCH_WORKFLOW.split("jobs:\n", 1)[0].replace("Windows installer", platform)
    return (
        header
        + "jobs:\n"
        + SNAPSHOT_JOB
        + "  build:\n"
        + SNAPSHOT_BUILD
        + f"""    runs-on: ubuntu-24.04
    timeout-minutes: {timeout_minutes}
    defaults:
      run:
        shell: bash
    env:
      BUILD_VERSION: ${{{{ inputs.installer_version }}}}
      L10NFLOW_CANDIDATE_SHA: ${{{{ inputs.candidate_sha }}}}
    steps:
"""
        + CHECKOUT
        + build
        + R2_UPLOAD.replace("{filename}", filename)
        + f"""      - uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02
        if: ${{{{ inputs.r2_upload_ticket == '' || inputs.r2_callback_url == '' }}}}
        with:
          name: {ARTIFACT_NAMES[platform]}
          path: ${{{{ runner.temp }}}}/{filename}
          if-no-files-found: error
"""
    )


WORKFLOWS = {
    "windows": DISPATCH_WORKFLOW,
    "web": _workflow("web", WEB, "web-bundle.zip"),
    "linux": _workflow("linux", LINUX, "T3-Code-${{ env.BUILD_VERSION }}-x64.AppImage"),
    "android": _workflow("android", ANDROID, "app-release.apk", timeout_minutes=90),
}
