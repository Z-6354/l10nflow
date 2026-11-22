import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from l10n_platform.release.service import b64url, canonical
from l10n_platform.updater import UpdateError, update_linux, verify_manifest


def envelope(key, sequence=1):
    signed = {
        "schema_version": 1,
        "sequence": sequence,
        "expires_at": 200,
        "platform": "linux",
        "release": {"version": "1.0.1"},
        "artifacts": [
            {"kind": "installer", "url": "https://example.test/app", "sha256": "a" * 64, "size": 2}
        ],
    }
    return {
        "schema_version": 1,
        "signed": signed,
        "signatures": [{"alg": "Ed25519", "sig": b64url(key.sign(canonical(signed)))}],
    }


def test_updater_rejects_tampering_downgrade_and_expiry(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = tmp_path / "key.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    with pytest.raises(UpdateError):
        verify_manifest(
            json.dumps(envelope(key)).replace('"sequence": 1', '"sequence": 0'), public, now=100
        )
    with pytest.raises(UpdateError):
        verify_manifest(
            json.dumps(envelope(key, sequence=2)).replace('"release"', '"changed"'), public, now=100
        )
    with pytest.raises(UpdateError):
        verify_manifest(
            json.dumps(envelope(key)).replace('"expires_at": 200', '"expires_at": 1'),
            public,
            now=100,
        )


def test_updater_idle_gate_and_atomic_linux_replace(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = tmp_path / "key.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    payload = b"ok"
    envelope_json = envelope(key)
    envelope_json["signed"]["artifacts"][0]["sha256"] = (
        __import__("hashlib").sha256(b"ok").hexdigest()
    )
    envelope_json["signed"]["expires_at"] = int(time.time()) + 200
    envelope_json["signatures"] = [
        {"alg": "Ed25519", "sig": b64url(key.sign(canonical(envelope_json["signed"])))}
    ]
    monkeypatch.setattr(
        "l10n_platform.updater._get",
        lambda url, timeout: (
            json.dumps(envelope_json).encode() if url.endswith("manifest") else payload,
            "application/json",
        ),
    )
    target = tmp_path / "app.AppImage"
    target.write_bytes(b"old")
    assert (
        update_linux(
            "https://example.test/manifest", public, {"sequence": 0}, target, idle=lambda: False
        )["state"]
        == "BUSY"
    )
    result = update_linux("https://example.test/manifest", public, {"sequence": 0}, target)
    assert result["state"] == "UPDATED" and target.read_bytes() == payload
    assert (tmp_path / ".app.AppImage.previous").read_bytes() == b"old"


def test_web_update_uses_safe_archive_and_atomic_switch(tmp_path, monkeypatch):
    import io
    import zipfile

    key = Ed25519PrivateKey.generate()
    public = tmp_path / "key.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("index.html", "new")
    payload = bundle.getvalue()
    manifest = envelope(key)
    manifest["signed"]["platform"] = "web"
    manifest["signed"]["artifacts"][0]["kind"] = "web_bundle"
    manifest["signed"]["artifacts"][0].update(
        size=len(payload), sha256=__import__("hashlib").sha256(payload).hexdigest()
    )
    manifest["signed"]["expires_at"] = int(time.time()) + 200
    manifest["signatures"] = [
        {"alg": "Ed25519", "sig": b64url(key.sign(canonical(manifest["signed"])))}
    ]
    monkeypatch.setattr(
        "l10n_platform.updater._get",
        lambda url, timeout: (
            json.dumps(manifest).encode() if url.endswith("manifest") else payload,
            "",
        ),
    )
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text("old")
    from l10n_platform.updater import update_web

    result = update_web("https://example.test/manifest", public, {"sequence": 0}, root)
    assert result["state"] == "UPDATED" and (root / "index.html").read_text() == "new"
