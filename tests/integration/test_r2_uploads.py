import time
from types import SimpleNamespace

from pydantic import SecretStr

from l10n_platform.storage.models import Run
from l10n_platform.storage.transactions import write_transaction


def test_r2_upload_complete_registers_artifact_atomically(app, admin, m2):
    app.state.settings.r2_upload_ticket_secret = SecretStr("ticket-secret")
    app.state.r2 = SimpleNamespace(
        enabled=True,
        presign_put=lambda key, **kw: ("https://object.example/put", {}),
        head_object=lambda key: {"content_length": 3, "etag": "e"},
    )
    now = int(time.time())
    with write_transaction(app.state.sessions) as db:
        run = Run(
            project_id=m2["project_id"],
            state="RUNNING",
            phase="BUILD",
            spec={"source_head": "a" * 40},
            lease_token=1,
            lease_expires_at=now + 900,
            created_at=now,
            updated_at=now,
        )
        db.add(run)
        db.flush()
        run_id = run.id
    issued = admin.post(f"/api/admin/v1/runs/{run_id}/r2-ticket")
    assert issued.status_code == 200, issued.text
    data = issued.json()["data"]
    completed = admin.post(
        f"/api/r2/uploads/{data['ticket']}/complete",
        json={"storage_key": data["storage_key"], "size": 3, "sha256": "a" * 64},
    )
    assert completed.status_code == 200, completed.text
    artifact_id = completed.json()["data"]["artifact_id"]
    with app.state.sessions() as db:
        artifact = db.get(
            __import__("l10n_platform.storage.models", fromlist=["Artifact"]).Artifact, artifact_id
        )
        assert artifact.storage_backend == "r2" and artifact.storage_key == data["storage_key"]
