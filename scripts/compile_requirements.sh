#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# --check re-resolves each input using its lock as a seed. Derived development
# locks also use the primary development lock's versions as constraints.
# The resolved pins and install options must match. Every package needs a
# committed hash that is still available for its pin. Extra index hashes are
# allowed. A resolver failure also fails the check.
set -euo pipefail

cd "$(dirname "$0")/.."
repo_root="$PWD"

case "${1:-}" in
  ""|--check) ;;
  *)
    echo "Usage: bash scripts/compile_requirements.sh [--check]" >&2
    exit 2
    ;;
esac

python_minor="$(python -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")')"
case "$python_minor" in
  311)
    sources=()
    for source in requirements*.in; do
      [[ "$source" == requirements-dev-py*.in ]] || sources+=("$source")
    done
    ;;
  312|313) sources=("requirements-dev-py${python_minor}.in") ;;
  *)
    echo "Use Python 3.11, 3.12 or 3.13 to compile dependency locks." >&2
    exit 2
    ;;
esac

# Keep temporary outputs on the same filesystem as the committed locks
# so regeneration can replace them atomically once compilation succeeds.
scratch="$(mktemp -d "$repo_root/.requirements.XXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT

# Keep the committed pins as resolver seeds without passing their hashes
# back to pip. --no-reuse-hashes alone does not strip hashes from the seeds.
shopt -s nullglob
cp -- .pip-tools.toml requirements*.in requirements*.txt "$scratch/"
cd "$scratch"
for lock in requirements*.txt; do
  sed -zEi 's/\\\n[[:blank:]]*/ /g; s/[[:blank:]]+--hash=[^[:space:]]+//g' "$lock"
done

# Apply the primary versions only to packages the derived input resolves.
# Drop markers from these pins since the primary lock resolved them on 3.11.
constraints=()
if [[ "$python_minor" != 311 ]]; then
  sed -nE 's/^([[:alnum:]_.-]+==[^;[:space:]]+).*$/\1/p' requirements-dev.txt > primary-dev-constraints.txt
  constraints=(--constraint primary-dev-constraints.txt)
fi

status=0
if [[ "${1:-}" == --check ]]; then
  for output in requirements*.txt; do
    if [[ ! -f "${output%.txt}.in" ]]; then
      printf 'Missing input for %s\n' "$output" >&2
      status=1
    fi
  done
fi
for source in "${sources[@]}"; do
  output="${source%.in}.txt"
  python -m piptools compile --quiet --no-reuse-hashes "${constraints[@]}" --output-file "$output" "$source"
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
if [[ "${1:-}" != --check ]]; then
  for source in "${sources[@]}"; do
    mv -- "${source%.in}.txt" "$repo_root/"
  done
fi
exit "$status"
