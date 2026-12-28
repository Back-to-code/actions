#!/usr/bin/env bash
# Install the Flutter SDK in $SDK_DIR, where flutter-action then finds it, if its archive has the sha256 of the release list.
set -euo pipefail

# These channels are cloned with git: there is no archive to check.
case "$CHANNEL" in master | main) exit 0 ;; esac

if [ "$RUNNER_OS" != Linux ]; then
  echo "::error::setup-flutter checks the Flutter SDK on Linux only"
  exit 1
fi

[ ! -x "$SDK_DIR/flutter/bin/flutter" ] || exit 0

releases="${FLUTTER_STORAGE_BASE_URL:-https://storage.googleapis.com}/flutter_infra_release/releases"
list=$(curl -fsSL --connect-timeout 15 --retry 5 "$releases/releases_linux.json")
release=$(jq -er --arg channel "$CHANNEL" --arg version "$VERSION" --arg arch "$ARCHITECTURE" '
  first(.releases[] | select(
    .channel == $channel and (.version | ltrimstr("v")) == $version and (.dart_sdk_arch // "x64") == $arch
  )) | "\(.archive) \(.sha256)"' <<<"$list")
read -r archive expected <<<"$release"

mkdir -p "$(dirname "$SDK_DIR")"
download=$(mktemp "$RUNNER_TEMP/flutter-sdk.XXXXXX")
unpacked=$(mktemp -d "$SDK_DIR.XXXXXX")
trap 'rm -rf "$download" "$unpacked"' EXIT

curl -fsSL --connect-timeout 15 --retry 5 -o "$download" "$releases/$archive"
actual=$(sha256sum "$download" | cut -d ' ' -f 1)
if [ "$actual" != "$expected" ]; then
  echo "::error::$archive has sha256 $actual, the release list says $expected"
  exit 1
fi
echo "$archive matches sha256 $expected"

tar xf "$download" -C "$unpacked"
chmod 755 "$unpacked"
# On a shared tool cache another job may have put the same SDK there in the meantime.
mv -T "$unpacked" "$SDK_DIR" || true
if [ ! -x "$SDK_DIR/flutter/bin/flutter" ]; then
  echo "::error::$SDK_DIR holds no Flutter SDK"
  exit 1
fi
