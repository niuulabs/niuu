#!/bin/sh
# Pinned Antigravity CLI (`agy`, Google Gemini) from Google's release manifest
# (https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/<platform>.json).
# Never run Google's install.sh here: its `agy install` step edits every shell profile.
# To upgrade, read both manifests and copy each new url and sha512.
set -eu
release=https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.23-4790387785728000
case "${1:?target architecture required}" in
  amd64) artifact=linux-x64/cli_linux_x64.tar.gz; checksum=cc4e39f1b45ea810ffebb0616d0d411202462429078fc95bd70ca944f6d9845c55b07c2a768107b19460aa8b7cdd83ec6894d050d43eba56dcee36414ca88397 ;;
  arm64) artifact=linux-arm/cli_linux_arm64.tar.gz; checksum=88cae256113f33260a6bff218c23e69724f07d2e62a50637b0195b5082abd73e7d2189fde58ed7ee8d6014b1720e71feab529f9a3579ddc26834c3c9eeeaa4e3 ;;
  *) echo "Unsupported Antigravity CLI architecture: $1" >&2; exit 1 ;;
esac
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
curl --fail --show-error --location --retry 3 "$release/$artifact" --output "$staging/agy.tar.gz"
printf '%s  %s\n' "$checksum" "$staging/agy.tar.gz" | sha512sum --check -
tar -xzf "$staging/agy.tar.gz" -C "$staging" antigravity
install -m 0755 "$staging/antigravity" /usr/local/bin/agy
agy --version
