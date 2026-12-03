#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# --check re-resolves each input using its lock as a seed. The resolved pins
# and install options must match, and every package needs a committed hash.
# Each committed hash must still be available for its pin. Extra index hashes
# are allowed. A resolver failure also fails the check.
set -euo pipefail

cd "$(dirname "$0")/.."
repo_root="$PWD"

case "${1:-}" in
  "") ;;
  --check)
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
    # Seed the resolver with the committed pins so new releases do not
    # change unrelated versions. Fetch hashes independently of the seed.
    cp -- .pip-tools.toml requirements*.in requirements*.txt "$scratch/"
    cd "$scratch"
    # pip-tools can pass seed hashes to pip even with --no-reuse-hashes.
    sed -zEi 's/\\\n[[:blank:]]*/ /g; s/[[:blank:]]+--hash=[^[:space:]]+//g' requirements*.txt
    ;;
  *)
    echo "Usage: bash scripts/compile_requirements.sh [--check]" >&2
    exit 2
    ;;
esac

status=0
if [[ "${1:-}" == --check ]]; then
  for output in requirements*.txt; do
    if [[ ! -f "${output%.txt}.in" ]]; then
      printf 'Missing input for %s\n' "$output" >&2
      status=1
    fi
  done
fi
for source in requirements*.in; do
  output="${source%.in}.txt"
  python -m piptools compile --quiet --no-reuse-hashes --output-file "$output" "$source"
  if [[ "${1:-}" == --check ]]; then
    python - "$repo_root/$output" "$output" <<'PY' || status=1
import re
import sys
from pathlib import Path


def entries(path):
    result = {}
    for line in path.read_text().replace("\\\n", "").splitlines():
        line = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        if not line:
            continue
        requirement, *hashes = re.split(r"\s+--hash=", line)
        if requirement in result:
            sys.exit(f"{path.name}: duplicate entry: {requirement}")
        result[requirement] = {value.strip() for value in hashes}
    return result


committed, compiled = map(Path, sys.argv[1:])
old, fresh = entries(committed), entries(compiled)
if old.keys() != fresh.keys():
    sys.exit(
        f"{committed.name}: compiled requirements differ\n"
        f"  committed only: {', '.join(sorted(old.keys() - fresh.keys()))}\n"
        f"  compiled only: {', '.join(sorted(fresh.keys() - old.keys()))}"
    )
for pin in sorted(old):
    if not pin.startswith("--") and not old[pin]:
        sys.exit(f"{committed.name}: {pin} is missing a committed hash")
    if unavailable := old[pin] - fresh[pin]:
        sys.exit(
            f"{committed.name}: {pin} hashes no longer available: "
            f"{', '.join(sorted(unavailable))}"
        )
PY
  fi
done
exit "$status"
