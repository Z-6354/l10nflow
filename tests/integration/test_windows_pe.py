import json
import struct
import time
from hashlib import sha256
from uuid import uuid4

import pytest

from l10n_platform.adapters.github.windows_pe import verify_windows_installer
from l10n_platform.application.preview_build import PreviewBuild, digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import Project, Run


def pe_fixture(*, x64=False):
    raw = bytearray(1024)
    raw[:2] = b"MZ"
    struct.pack_into("<I", raw, 60, 64)
    directory = 112 if x64 else 96
    optional_size = directory + 24
    struct.pack_into(
        "<4sHHIIIHH",
        raw,
        64,
        b"PE\0\0",
        0x8664 if x64 else 0x14C,
        1,
        0,
        0,
        0,
        optional_size,
        2,
    )
    struct.pack_into("<H", raw, 88, 0x20B if x64 else 0x10B)
    struct.pack_into("<I", raw, 88 + directory - 4, 3)
    struct.pack_into("<II", raw, 88 + directory + 16, 0x1000, 256)
    struct.pack_into("<4I", raw, 88 + optional_size + 8, 256, 0x1000, 512, 512)
    for offset, key, child in [(0, 16, 0x80000018), (24, 1, 0x80000030), (48, 1033, 72)]:
        struct.pack_into("<HHII", raw, 512 + offset + 12, 0, 1, key, child)
    struct.pack_into("<4I", raw, 584, 0x1000 + 96, 92, 0, 0)
    start = 608
    struct.pack_into("<3H", raw, start, 92, 52, 0)
    key = "VS_VERSION_INFO\0".encode("utf-16-le")
    raw[start + 6 : start + 6 + len(key)] = key
    struct.pack_into("<6I", raw, start + 40, 0xFEEF04BD, 0x10000, 0, 0, 1, 11 << 16)
    return raw


@pytest.mark.parametrize("x64", [False, True])
@pytest.mark.parametrize("structure_version", [0, 0x00010000])
def test_valid_installer_product_version(tmp_path, x64, structure_version):
    installer = tmp_path / "installer.exe"
    raw = pe_fixture(x64=x64)
    struct.pack_into("<I", raw, 608 + 40 + 4, structure_version)
    installer.write_bytes(raw)
    assert verify_windows_installer(installer, "0.1.11", guard=lambda: None) is True


@pytest.mark.parametrize(
    "case",
    [
        "wrong_version",
        "truncated",
        "bad_pe",
        "large_resource",
        "bad_rva",
        "dll",
        "structure_version",
    ],
)
def test_invalid_installer_rejected(tmp_path, case):
    raw = pe_fixture()
    if case == "truncated":
        raw = raw[:700]
    elif case == "bad_pe":
        raw[64] = 0
    elif case == "large_resource":
        struct.pack_into("<I", raw, 88 + 96 + 20, 10 * 1024 * 1024)
    elif case == "bad_rva":
        struct.pack_into("<I", raw, 584, 0x2000)
    elif case == "dll":
        struct.pack_into("<H", raw, 64 + 22, 0x2002)
    elif case == "structure_version":
        struct.pack_into("<I", raw, 608 + 40 + 4, 0x00020000)
    installer = tmp_path / "installer.exe"
    installer.write_bytes(raw)
    with pytest.raises(DomainError) as caught:
        verify_windows_installer(
            installer, "0.1.12" if case == "wrong_version" else "0.1.11", guard=lambda: None
        )
    assert caught.value.code == "BUILD_INVALID"


def test_windows_preview_uses_configured_pe_limit(app, project, tmp_path):
    project_id = project["project_id"]
    run_id = str(uuid4())
    catalogs = {"web": {"settings": "设置"}}
    now = int(time.time())
    with app.state.sessions.begin() as db:
        db.get(Project, project_id).enabled = True
        db.add(
            Run(
                id=run_id,
                project_id=project_id,
                created_at=now,
                updated_at=now,
                spec={
                    "source_head": "a" * 40,
                    "frozen_catalogs": catalogs,
                    "build_execution": "local",
                },
            )
        )

    def stage_fixture(argv, *, cwd, env, timeout, guard):
        guard()
        request = json.loads((cwd / "request.json").read_text())
        raw = pe_fixture()
        (cwd / "installer.exe").write_bytes(raw)
        receipt = {key: request[key] for key in ("run_id", "source_sha", "catalog_digest")}
        receipt.update(size=len(raw), sha256=sha256(raw).hexdigest(), version="0.1.11")
        (cwd / "receipt.json").write_text(json.dumps(receipt))

    executable = tmp_path / "windows-runner"
    executable.touch(mode=0o700)
    settings = app.state.settings
    settings.windows_local_build_command = executable
    settings.pe_max_resource_bytes = 255
    build = PreviewBuild(
        app.state.sessions, settings, app.state.artifact_store, None, runner=stage_fixture
    )

    def tick():
        return build.tick(
            "windows", run_id, fence=lambda db: db.get(Run, run_id), frozen_digest=digest(catalogs)
        )

    with pytest.raises(DomainError) as caught:
        tick()
    assert caught.value.code == "BUILD_INVALID"
    settings.pe_max_resource_bytes = 256
    assert tick()["state"] == "VERIFIED"
