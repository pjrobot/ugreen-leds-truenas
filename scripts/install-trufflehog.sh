#!/bin/sh
# Install the pinned TruffleHog into DIR/bin, checked against the release's checksums.
# Shared by the Forgejo and GitHub secret-scan workflows, so both forges scan with the
# same version.
#
# Usage: scripts/install-trufflehog.sh DIR

set -eu
dir="${1:?usage: $0 DIR}"

# renovate: datasource=github-releases depName=trufflesecurity/trufflehog
TRUFFLEHOG_VERSION="v3.100.1"

v="${TRUFFLEHOG_VERSION#v}"
base="https://github.com/trufflesecurity/trufflehog/releases/download/${TRUFFLEHOG_VERSION}"
tarball="trufflehog_${v}_linux_amd64.tar.gz"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

curl -fsSL --retry 3 -o "$tmp/$tarball" "$base/$tarball"
curl -fsSL --retry 3 -o "$tmp/checksums.txt" "$base/trufflehog_${v}_checksums.txt"
(cd "$tmp" && grep " ${tarball}\$" checksums.txt | sha256sum -c -)

mkdir -p "$dir/bin"
tar -xz -C "$dir/bin" -f "$tmp/$tarball" trufflehog
"$dir/bin/trufflehog" --version
