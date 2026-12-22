#!/usr/bin/env bash
# Install the same checksum-pinned npm used in the container image.
set -euo pipefail
umask 077
: "${RUNNER_TEMP:?}" "${GITHUB_PATH:?}"
curl --fail --location --retry 3 --output "$RUNNER_TEMP/npm.tgz" https://registry.npmjs.org/npm/-/npm-12.2.3.tgz
printf '%s  %s\n' 'a2f98d4517bbe89bdca7513a88e78f43a1fd66be1730eaea81f69e18d86d46f3f75d29762e8fdaf42d4de7f8d194b2ebb2a09e9bfa268067591e96796baca7d5' "$RUNNER_TEMP/npm.tgz" | sha512sum --check -
mkdir -p "$RUNNER_TEMP/npm-dist" "$RUNNER_TEMP/npm-bin"
tar -xzf "$RUNNER_TEMP/npm.tgz" -C "$RUNNER_TEMP/npm-dist" --strip-components=1
ln -s "$RUNNER_TEMP/npm-dist/bin/npm-cli.js" "$RUNNER_TEMP/npm-bin/npm"
ln -s "$RUNNER_TEMP/npm-dist/bin/npx-cli.js" "$RUNNER_TEMP/npm-bin/npx"
printf '%s\n' "$RUNNER_TEMP/npm-bin" >> "$GITHUB_PATH"
