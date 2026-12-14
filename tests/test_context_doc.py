# SPDX-License-Identifier: AGPL-3.0-or-later
"""CONTEXT.md is maintained privately and must stay out of the repository."""

import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_context_doc_is_ignored_and_untracked() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "CONTEXT.md"],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
    )
    assert tracked.returncode != 0, "CONTEXT.md must not be tracked"

    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", "CONTEXT.md"],
        cwd=PROJECT_ROOT,
        check=False,
    )
    assert ignored.returncode == 0, "CONTEXT.md must be ignored by .gitignore"
