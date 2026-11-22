"""Conservative cleanup for terminal-run temporary state."""

import shutil
from pathlib import Path

from sqlalchemy import select

from l10n_platform.storage.models import Run


def cleanup_run_workspace(db, settings, run):
    active = db.scalar(
        select(Run.id).where(
            Run.project_id == run.project_id,
            Run.id != run.id,
            Run.state.in_(
                {"PENDING", "RUNNING", "WAITING_RESOURCE", "WAITING_NETWORK", "CONFIG_BLOCKED"}
            ),
        )
    )
    if active:
        return
    sources = Path(settings.workspace_root) / run.project_id / "sources"
    if not sources.is_dir() or sources.is_symlink():
        return
    for entry in sources.iterdir():
        if entry.name.startswith(".incomplete-") or (
            entry.name.startswith(".") and entry.name.endswith(".tmp")
        ):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            elif entry.is_file():
                entry.unlink(missing_ok=True)
