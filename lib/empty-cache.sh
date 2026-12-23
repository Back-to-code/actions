#!/usr/bin/env bash
# Empties what actions/cache could have filled. CACHE_PATHS holds one path or glob per
# line, as given to the cache step. Run it when `cache-hit` is empty: a failed extract
# ends with success, like a plain miss, and leaves files that pass for complete.
set -euo pipefail
shopt -s nullglob dotglob
IFS=

while read -r pattern; do
  [ -n "$pattern" ] || continue
  # shellcheck disable=SC2088 # the tilde arrives as text and is expanded here
  case "$pattern" in '~/'*) pattern="$HOME/${pattern#??}" ;; esac
  trimmed=${pattern%"${pattern##*[!/]}"}

  case "$trimmed/" in
    / | */./* | */../* | "$HOME/") refused=true ;;
    /*) refused= ;;
    *) refused=true ;;
  esac
  if [ -n "$refused" ]; then
    echo "::warning::not emptying the cache path '$pattern'"
    continue
  fi

  # Unquoted to expand the glob; with IFS empty a space does not split the path.
  for path in $trimmed; do
    if [ "$path" -ef / ] || [ "$path" -ef "$HOME" ]; then
      echo "::warning::not emptying '$path', which is the root or the home folder"
    elif [ -d "$path" ]; then
      # Go makes its module folders read-only.
      chmod -R u+w "$path" || true
      find "$path/" -mindepth 1 -delete
    else
      rm -f -- "$path"
    fi
  done
done <<< "${CACHE_PATHS:-}"
