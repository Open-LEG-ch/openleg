#!/usr/bin/env bash
# Run one gitleaks 8.21.2 pass and fail unless gitleaks read everything it was
# given.
#
# Usage: scripts/gitleaks_scan.sh "<git log options>" [more gitleaks flags]
#
# gitleaks runs `git -C <source> log -p -U0 <options>`. It ignores how that git
# process exits, and only logs what git writes to stderr. So a git that is
# killed, exits 128 without a word, or prints an error and exits 0 still scans
# as clean. A git shim on PATH records whether that git log finished cleanly,
# and the pass also fails on any error gitleaks logs.
set -euo pipefail

log_opts="$1"
shift
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
real_git="$(command -v git)"

cat > "${work}/git" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " != *" log -p "* ]]; then
  exec "${GITLEAKS_SCAN_REAL_GIT}" "$@"
fi
record="${GITLEAKS_SCAN_RECORD}"
echo started >> "${record}"
status=0
"${GITLEAKS_SCAN_REAL_GIT}" "$@" 2> "${record}.stderr" || status=$?
cat "${record}.stderr" >&2
# Like gitleaks, accept only the rename limit warnings, which leave every patch
# whole. grep exits 1 when no other line is there, and 2 when it fails.
other=0
grep -v \
  -e 'inexact rename detection was skipped' \
  -e 'you may want to set your diff.renameLimit' \
  "${record}.stderr" > /dev/null || other=$?
if [[ "${status}" == 0 && "${other}" == 1 ]]; then
  echo finished >> "${record}"
fi
exit "${status}"
EOF
chmod +x "${work}/git"

status=0
GITLEAKS_SCAN_REAL_GIT="${real_git}" \
  GITLEAKS_SCAN_RECORD="${work}/record" \
  PATH="${work}:${PATH}" \
  gitleaks detect \
  --source . \
  --log-opts="${log_opts}" \
  --redact \
  --verbose \
  --no-banner \
  --no-color \
  --exit-code 1 \
  "$@" 2> "${work}/gitleaks.log" || status=$?
cat "${work}/gitleaks.log" >&2

record="$(cat "${work}/record" 2> /dev/null || true)"
if [[ "${record}" != $'started\nfinished' ]]; then
  echo "::error::git log did not finish cleanly for: ${log_opts}. See the errors above."
  exit 1
fi
# grep exits 0 on a match and 2 when it fails; only 1 means a clean log.
errors=0
grep -E '^[^ ]+ ERR ' "${work}/gitleaks.log" > /dev/null || errors=$?
if [[ "${errors}" != 1 ]]; then
  echo "::error::gitleaks could not read all of: ${log_opts}. See its errors above."
  exit 1
fi
exit "${status}"
