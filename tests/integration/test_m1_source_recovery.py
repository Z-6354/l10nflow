import shutil
import subprocess

import pytest
from pydantic import SecretStr, ValidationError

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings
from l10n_platform.storage.models import Operation, RepositoryJob


@pytest.mark.parametrize("keep_local_cache", [True, False])
def test_recovery_uses_locked_local_or_destination_history_after_upstream_prunes(
    admin, app, m1, keep_local_cache
):
    original_factory = app.state.project_service.source_factory
    interrupt = [True]

    def factory(*args, **kwargs):
        source = original_factory(*args, **kwargs)
        push = source.import_and_verify

        def interrupted_push(*args):
            result = push(*args)
            if interrupt[0]:
                interrupt[0] = False
                raise DomainError("NETWORK_UNAVAILABLE", 503, "receipt lost", retryable=True)
            return result

        source.import_and_verify = interrupted_push
        return source

    app.state.project_service.source_factory = factory
    response = admin.post(
        f"/api/admin/v1/projects/{m1['project']['project_id']}/repository",
        json={"connection_id": m1["connection_id"]},
    )
    identity = response.json()["data"]["id"]
    original_sha = m1["git"]("rev-parse", "main")
    app.state.project_service.step(identity)
    with app.state.sessions.begin() as db:
        assert db.get(Operation, identity).state == "WAITING_NETWORK"
        db.get(RepositoryJob, identity).next_retry_at = 0
    # Really remove the old object graph from the isolated upstream.
    m1["git"]("checkout", "--orphan", "rewritten")
    m1["git"]("rm", "-rf", ".")
    (m1["source"] / "fresh.txt").write_text("unrelated upstream history\n")
    m1["git"]("add", ".")
    m1["git"]("commit", "-m", "rewrite upstream")
    m1["git"]("branch", "-D", "main", "feature")
    m1["git"]("tag", "-d", "v1.0.0")
    m1["git"]("reflog", "expire", "--expire=now", "--all")
    m1["git"]("gc", "--prune=now")
    with pytest.raises(subprocess.CalledProcessError):
        m1["git"]("cat-file", "-e", original_sha)
    if not keep_local_cache:
        # The root is a per-test tmp_path, never a real workspace.
        shutil.rmtree(app.state.settings.workspace_root)
    before = len(m1["commands"])
    app.state.project_service.step(identity)
    with app.state.sessions() as db:
        assert db.get(Operation, identity).state == "SUCCEEDED"
    assert m1["git"]("rev-parse", "main", cwd=m1["target"]) == original_sha
    recovery_commands = [args for args, _ in m1["commands"][before:] if args[1] == "clone"]
    assert not any("https://github.com/pingdotgg/t3code" in args for args in recovery_commands)
    if not keep_local_cache:
        assert any(
            "https://github.com/test-owner/t3code-localization.git" in args
            for args in recovery_commands
        )
    assert m1["fake"].creations == 1


def test_invalid_git_timeout_and_lease_pair_rejected_without_secret_in_error():
    secret = "private-client-secret-must-not-be-displayed"
    with pytest.raises(ValidationError) as error:
        Settings(
            operation_lease_seconds=120,
            git_timeout_seconds=300,
            github_client_secret=SecretStr(secret),
        )
    assert secret not in str(error.value)
    assert (
        Settings(operation_lease_seconds=600, git_timeout_seconds=300).operation_lease_seconds
        == 600
    )
    large = Settings(operation_lease_seconds=3600, git_timeout_seconds=1800)
    assert (large.operation_lease_seconds, large.git_timeout_seconds) == (3600, 1800)
