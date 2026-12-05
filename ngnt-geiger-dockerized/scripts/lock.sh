#!/usr/bin/env bash
# fleet-copy: .fleet@f2ddb54 templates/python/lock.sh
# Regenerates the hashed lock files from pyproject.toml, for each project dir given (default: the repo root):
#   requirements.lock      [project.dependencies]
#   requirements-dev.lock  the same plus the `dev` dependency group, constrained to requirements.lock,
#                          so tests run exactly the production versions
# Only releases at least a day old (like .npmrc min-release-age); LOCK_PLATFORM=windows for a Windows app.
# Existing pins are kept (a new dependency changes nothing else); --upgrade moves every package to its newest
# release. Run:
#   mise x uv@0.13.13 -- bash scripts/lock.sh [--upgrade] [dir...]
# Install with: pip install --require-hashes --no-deps -r requirements.lock
set -euo pipefail
cd "$(dirname "$0")/.."
cutoff=$(date -u -d '1 day ago' +%Y-%m-%dT%H:%M:%SZ)
upgrade=()
if [ "${1:-}" = --upgrade ]; then upgrade=(--upgrade); shift; fi
for dir in "${@:-.}"; do
  py=$(sed -n 's/^requires-python *= *">=\([0-9][0-9.]*\)".*/\1/p' "$dir/pyproject.toml")
  opts=(--quiet "${upgrade[@]}" --generate-hashes --python-version "${py:?no requires-python in $dir/pyproject.toml}"
    --python-platform "${LOCK_PLATFORM:-linux}" --exclude-newer "$cutoff")
  (
    cd "$dir"
    uv pip compile "${opts[@]}" pyproject.toml -o requirements.lock
    uv pip compile "${opts[@]}" pyproject.toml --group pyproject.toml:dev -c requirements.lock -o requirements-dev.lock
  )
done
