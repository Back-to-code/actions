#!/usr/bin/env bash
# One restore per cache folder and job, whichever action asks. A later one that misses
# would have to empty the folder, along with what earlier installs put there.
# CACHE_ID names the folder; `restored=true` means an earlier step of this job has it.
set -euo pipefail

claimed="$RUNNER_TEMP/runway-restored-caches"
if grep -qxF -- "$CACHE_ID" "$claimed" 2>/dev/null; then
  echo "restored=true" >> "$GITHUB_OUTPUT"
else
  echo "$CACHE_ID" >> "$claimed"
fi
