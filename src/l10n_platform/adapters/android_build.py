"""Android build script shared by the Kaggle runner and isolated smoke builds."""

ANDROID_SCRIPT = r"""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def download(url, sha256, target):
    subprocess.run(
        ["curl", "-fsSL", "--retry", "2", "--max-time", "600", url, "-o", target], check=True
    )
    with open(target, "rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != sha256:
            raise RuntimeError("Toolchain checksum mismatch")


def build(spec, output):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="l10nflow-android-") as work:
        work = Path(work)
        source = work / "source"
        source.mkdir()
        env = os.environ.copy()
        env.pop("KAGGLE_API_TOKEN", None)
        env.update(APP_VARIANT="preview", CI="1", EXPO_NO_GIT_STATUS="1", GIT_TERMINAL_PROMPT="0")

        def run(*command, cwd=work, **kwargs):
            print("Running", command[0], command[1], flush=True)
            return subprocess.run(command, cwd=cwd, env=env, check=True, **kwargs)

        run("git", "init", "--quiet", cwd=source)
        run(
            "git",
            "fetch",
            "--depth=1",
            "--no-tags",
            "--no-recurse-submodules",
            spec["upstream"],
            spec["source_sha"],
            cwd=source,
        )
        run("git", "checkout", "--detach", "--no-recurse-submodules", "FETCH_HEAD", cwd=source)
        actual = run(
            "git", "rev-parse", "HEAD", cwd=source, capture_output=True, text=True
        ).stdout.strip()
        if actual != spec["source_sha"]:
            raise RuntimeError("Unexpected source commit")
        catalog = source / "apps/mobile/src/i18n/translations/zh.json"
        english = json.loads(catalog.with_name("en.json").read_text(encoding="utf-8"))
        if not set(spec["catalog"]) <= english.keys():
            raise RuntimeError("Translation keys do not match the locked catalog")
        chinese = json.loads(catalog.read_text(encoding="utf-8")) if catalog.is_file() else {}
        chinese.update(spec["catalog"])
        catalog.write_text(
            json.dumps(chinese, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )

        if (
            not shutil.which("javac")
            or "21" not in run("javac", "-version", capture_output=True, text=True).stdout
        ):
            run("apt-get", "update", "-qq")
            run("apt-get", "install", "-y", "-qq", "openjdk-21-jdk-headless")
            env["JAVA_HOME"] = "/usr/lib/jvm/java-21-openjdk-amd64"
            env["PATH"] = env["JAVA_HOME"] + "/bin:" + env["PATH"]
        sdk = work / "sdk"
        sdk.mkdir()
        tools = work / "sdk.zip"
        run(
            "curl",
            "-fsSL",
            "--retry",
            "2",
            "--max-time",
            "600",
            "https://dl.google.com/android/repository/commandlinetools-linux-13114758_latest.zip",
            "-o",
            tools,
        )
        with tools.open("rb") as stream:
            if (
                hashlib.file_digest(stream, "sha1").hexdigest()
                != "5fdcc763663eefb86a5b8879697aa6088b041e70"
            ):
                raise RuntimeError("Android tools checksum mismatch")
        command_tools = sdk / "cmdline-tools" / "19.0"
        command_tools.mkdir(parents=True)
        unpacked = work / "sdk-unpack"
        unpacked.mkdir()
        run("unzip", "-q", tools, "-d", unpacked)
        shutil.copytree(unpacked / "cmdline-tools", command_tools, dirs_exist_ok=True)
        manager = command_tools / "bin" / "sdkmanager"
        env["ANDROID_HOME"] = str(sdk)
        run(
            manager,
            "--sdk_root=" + str(sdk),
            "platforms;android-37.0",
            "build-tools;37.0.0",
            "ndk;27.1.12297006",
            "cmake;3.22.1",
            input="y\n" * 30,
            text=True,
        )

        node = work / "node.tar.xz"
        download(
            "https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-x64.tar.xz",
            "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb",
            node,
        )
        node_unpack = work / "node"
        node_unpack.mkdir()
        run("tar", "-xf", node, "-C", node_unpack)
        env["PATH"] = str(node_unpack / "node-v24.22.3-linux-x64/bin") + ":" + env["PATH"]
        run(
            "corepack",
            "pnpm",
            "install",
            "--frozen-lockfile",
            "--ignore-scripts",
            "--config.minimumReleaseAge=0",
            cwd=source,
        )
        mobile = source / "apps/mobile"
        run(
            "corepack",
            "pnpm",
            "exec",
            "expo",
            "prebuild",
            "--platform",
            "android",
            "--no-install",
            cwd=mobile,
        )
        gradle = work / "gradle.zip"
        download(
            "https://downloads.gradle.org/distributions/gradle-9.4.1-bin.zip",
            "2ab2958f2a1e51120c326cad6f385153bb11ee93b3c216c5fccebfdfbb7ec6cb",
            gradle,
        )
        gradle_unpack = work / "gradle"
        gradle_unpack.mkdir()
        run("unzip", "-q", gradle, "-d", gradle_unpack)
        android = mobile / "android"
        run(
            gradle_unpack / "gradle-9.4.1/bin/gradle",
            ":app:assembleRelease",
            "-PreactNativeArchitectures=arm64-v8a",
            "--no-daemon",
            "--max-workers=2",
            "--console=plain",
            cwd=android,
        )
        apk = android / "app/build/outputs/apk/release/app-release.apk"
        run(sdk / "build-tools/37.0.0/apksigner", "verify", apk)
        target = output / "app-release.apk"
        shutil.copyfile(apk, target)
        with target.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        evidence = {key: spec[key] for key in ("source_sha", "catalog_digest", "run_id")}
        evidence.update(
            sha256=sha256, size=target.stat().st_size,
            remote_seconds=int(time.monotonic() - started),
        )
        (output / "receipt.json").write_text(json.dumps(evidence), encoding="utf-8")
"""
