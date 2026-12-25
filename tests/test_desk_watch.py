"""scripts/desk-watch.sh: monitoring only, so a missing display must not fail the unit."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "desk-watch.sh"

# Fake psql: answer each of the watcher's queries by what it selects.
FAKE_PSQL = """#!/bin/bash
q="${@: -1}"
case "$q" in
  *"max(id)"*) echo 120 ;;
  *"NOT IN ('skipped')"*) echo 2 ;;
  *"= 'veto'"*) echo 2 ;;
  *"status = 'error'"*) echo 0 ;;
  *"status = 'executed'"*) echo 0 ;;
  *usage_daily*) echo 0.01 ;;
  *) echo 0 ;;
esac
"""


def _exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_a_failing_desktop_notification_does_not_fail_the_watcher(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _exe(bin_dir / "psql", FAKE_PSQL)
    # Headless box: notify-send exists but has no display to talk to.
    _exe(bin_dir / "notify-send", "#!/bin/bash\nexit 1\n")
    _exe(bin_dir / "systemd-cat", "#!/bin/bash\ncat >/dev/null\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "TRADER_REPO": str(repo),
        "TRADER_DATABASE_URL": "postgresql://u:p@localhost:1/db",
    }

    out = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert out.returncode == 0, out.stderr
    log = (repo / "desk-watch.log").read_text()
    assert "intents=2 (vetoes=2)" in log
    assert (tmp_path / "home/.local/state/trader/desk-watch.last").read_text().strip() == "120"
