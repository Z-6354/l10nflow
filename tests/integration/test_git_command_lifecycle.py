import sys
import time

import pytest

from l10n_platform.adapters.sources.git_https import command_runner
from l10n_platform.domain.errors import DomainError


@pytest.mark.parametrize("cancel", [False, True])
def test_git_command_stops_parent_and_helper(tmp_path, cancel):
    helper_pid = tmp_path / "helper.pid"
    program = """
import subprocess
import sys
import time
from pathlib import Path

helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
Path(sys.argv[1]).write_text(str(helper.pid))
time.sleep(60)
"""

    def guard():
        assert helper_pid.exists()
        raise DomainError("STALE_LEASE", 409, "lease revoked")

    with pytest.raises(DomainError) as error:
        command_runner(
            [sys.executable, "-c", program, str(helper_pid)],
            timeout=10 if cancel else 1,
            guard=guard if cancel else None,
        )
    assert error.value.code == ("STALE_LEASE" if cancel else "NETWORK_UNAVAILABLE")
    from pathlib import Path

    proc = Path("/proc") / helper_pid.read_text() / "stat"
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            if proc.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
        except (FileNotFoundError, ProcessLookupError):
            break
        time.sleep(0.02)
    else:
        pytest.fail("Git helper survived command cleanup")
