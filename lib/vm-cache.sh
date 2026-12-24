#!/usr/bin/env bash
# The env context in an `if:` does not hold the runner's own environment, so a shell
# reads the variable and gives it to the conditions as an output.
set -euo pipefail

echo "enabled=${RUNWAY_CACHE_URL:+true}" >> "$GITHUB_OUTPUT"
