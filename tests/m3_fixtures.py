import pytest

from l10n_platform.release.service import initialize_signing_key


@pytest.fixture
def m3(app, admin, project):
    settings = app.state.settings
    settings.public_base_url = "https://downloads.example.test"
    initialize_signing_key(settings.signing_key_file)
    return {"settings": settings, "project_id": project["project_id"], "admin": admin}
