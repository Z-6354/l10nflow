import struct

import pytest

from l10n_platform.adapters.github.windows_pe import verify_windows_installer
from l10n_platform.domain.errors import DomainError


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
