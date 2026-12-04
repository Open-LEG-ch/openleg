#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Environment setup script for OpenAI Codex cloud environments.
# Configure this as the environment "setup script" so dependencies are
# installed while network access is still available. After setup, Codex
# runs with restricted network, so everything the gates need must be
# installed here.
#
# Gates after setup:
#   scripts/tdd_cycle.sh gate   (pytest + ruff check + ruff format --check)

set -euo pipefail

cd "$(dirname "$0")/.."

dev_lock="$(python - <<'PY'
import sys

from scripts.contributor_workbench import DEV_LOCKS, SUPPORTED_PYTHON

if lock := DEV_LOCKS.get(sys.version_info[:2]):
    print(lock)
else:
    sys.exit(f"Use {SUPPORTED_PYTHON} to install development dependencies.")
PY
)"
python -m pip install --require-hashes -r requirements-bootstrap.txt
python -m pip install --require-hashes -r "$dev_lock"

# Prove the full regression gate runs before network access is restricted:
# a green gate here guarantees the offline environment has everything the
# tests and linters need, including native dependencies.
bash scripts/tdd_cycle.sh gate

echo "codex setup complete"
