#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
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
    diff -u --label "$output (committed)" --label "$output (compiled)" \
      "$repo_root/$output" "$output" || status=1
  fi
done
exit "$status"
