#!/usr/bin/env bash
# Runs a pinned deslop-please, downloading the release binary on first use.
# To upgrade: change VERSION and copy the checksums from the release's .sha256 files.
set -euo pipefail

VERSION='0.3.0'

case "$(uname -s)-$(uname -m)" in
Linux-x86_64)
  TARGET='x86_64-unknown-linux-musl'
  SHA256='e14473cc75c707dbfb277cecebc336ba88de27412dfc534da69b24513ac98676'
  ;;
Linux-aarch64)
  TARGET='aarch64-unknown-linux-musl'
  SHA256='566bfd7b111eb9f45a3dba123639e771878624e8ff8042f8c046e00b1afca6fb'
  ;;
Darwin-arm64)
  TARGET='aarch64-apple-darwin'
  SHA256='589a0bc4795301273a3d5c973231bf9ed2ced0970f559720eeb91f757f8dc847'
  ;;
*)
  echo "No deslop-please release for $(uname -sm). Skip it with SKIP=deslop-please; CI runs it." >&2
  exit 1
  ;;
esac

CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/openwpm"
BIN="$CACHE/deslop-please-$VERSION-$TARGET"

if [[ ! -x "$BIN" ]]; then
  mkdir -p "$CACHE"
  # A subshell, because exec below would skip the trap
  (
    TMP="$(mktemp -d "$CACHE/deslop-please.XXXXXX")"
    trap 'rm -rf "$TMP"' EXIT
    curl -fsSL --retry 3 -o "$TMP/release.tar.gz" \
      "https://github.com/deterministic-machines/deslop-please/releases/download/v$VERSION/deslop-please-$TARGET-v$VERSION.tar.gz"
    # macOS ships shasum, not sha256sum
    if command -v sha256sum >/dev/null; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
    echo "$SHA256  $TMP/release.tar.gz" | "${SUM[@]}" -c - >&2
    tar -xzf "$TMP/release.tar.gz" -C "$TMP" deslop-please
    mv -f "$TMP/deslop-please" "$BIN"
  )
fi

exec "$BIN" "$@"
