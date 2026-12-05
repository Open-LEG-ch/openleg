# SPDX-License-Identifier: AGPL-3.0-or-later
"""`scripts/openleg restore` reapplies grants before the app uses the data."""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_restore_runs_the_migration_job_after_loading_the_dump(tmp_path):
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "openleg", project / "scripts" / "openleg")
    calls = tmp_path / "calls.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\ncat > /dev/null\n')
    docker.chmod(0o755)
    dump = tmp_path / "dump.sql"
    dump.write_text("SELECT 1;\n")

    subprocess.run(
        ["bash", str(project / "scripts" / "openleg"), "restore", str(dump)],
        check=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        timeout=30,
    )

    lines = calls.read_text().splitlines()
    psql = [i for i, line in enumerate(lines) if " exec -T postgres psql " in line]
    revoke = next(
        i for i in psql if "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC" in lines[i]
    )
    restore = next(i for i in psql if "REVOKE" not in lines[i])
    migrate = next(
        i for i, line in enumerate(lines) if line.endswith(" run --rm migrate")
    )
    assert revoke < restore < migrate
