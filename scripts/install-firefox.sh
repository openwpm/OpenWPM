#!/usr/bin/env bash
set -e
# Use the Unbranded build that corresponds to a specific Firefox version
# To upgrade:
#    1. Go to: https://hg.mozilla.org/releases/mozilla-release/tags.
#    2. Find the commit hash for the Firefox release version you'd like to upgrade to.
#    3. Update the `TAG` variable below to that hash.
#    4. Update the checksums from public/chain-of-trust.json, next to each build on TaskCluster.
# `python scripts/firefox_version.py update` does all of this.

# Note this script is **destructive** and will
# remove the existing Firefox in the OpenWPM directory

# OpenWPM tracks the latest available stable Firefox release.
TAG='b9752a64d66f3a56ba7c6ae2811da23650f41a50' # FIREFOX_162_0_2_RELEASE
SHA256_LINUX='19a2a804c26b40317344277f63f207a67273ab281841bbae33b88938d50899fa'
SHA256_MACOSX='1e1b86dd4d4dbd601a1abb12a2dc6d4c276464d0eb85a29f9da0ddf92a838924'

case "$(uname -s)" in
Darwin)
  echo 'Installing for Mac OSX'
  OS='macosx'
  TARGET_SUFFIX='.dmg'
  SHA256=$SHA256_MACOSX
  ;;
Linux)
  echo 'Installing for Linux'
  OS='linux'
  TARGET_SUFFIX='.tar.xz'
  SHA256=$SHA256_LINUX
  ;;
*)
  echo 'Your OS is not supported. Aborting'
  exit 1
  ;;
esac

UNBRANDED_RELEASE_BUILD="https://firefox-ci-tc.services.mozilla.com/api/index/v1/task/gecko.v2.mozilla-release.revision.${TAG}.firefox.${OS}64-add-on-devel/artifacts/public/build/target${TARGET_SUFFIX}"
ARCHIVED_BUILD="https://github.com/openwpm/firefox-builds/releases/download/rev-${TAG}/firefox-${OS}64${TARGET_SUFFIX}"

if command -v sha256sum &> /dev/null; then
  SHA256_TOOL='sha256sum'
else
  SHA256_TOOL='shasum -a 256'
fi

download() {
  echo "Downloading Firefox from: $1"
  wget -q --show-progress --tries=5 --waitretry=10 --retry-connrefused \
    --retry-on-http-error=429,500,502,503,504 \
    -O "target${TARGET_SUFFIX}" "$1" || return 1
  if ! echo "$SHA256  target${TARGET_SUFFIX}" | $SHA256_TOOL -c - > /dev/null 2>&1; then
    echo "Error: Checksum mismatch for $1"
    return 1
  fi
}

if ! download "$ARCHIVED_BUILD" && ! download "$UNBRANDED_RELEASE_BUILD"; then
  rm -f "target${TARGET_SUFFIX}"
  echo "Error: Failed to download Firefox. Check your network connection."
  echo "If your connection is fine, this Firefox version is neither in our archive nor on TaskCluster."
  echo "See https://github.com/openwpm/OpenWPM/issues/964 for more details."
  exit 1
fi

case "$(uname -s)" in
Darwin)
  rm -rf Nightly.app || true
  hdiutil attach -nobrowse -mountpoint /Volumes/firefox-tmp target.dmg
  cp -r /Volumes/firefox-tmp/Nightly.app .
  hdiutil detach /Volumes/firefox-tmp
  rm target.dmg
  ;;
Linux)
  if ! tar Jxf target.tar.xz; then
    echo "Error: Failed to extract Firefox archive."
    exit 1
  fi
  rm -rf firefox-bin
  mv firefox firefox-bin
  rm target.tar.xz
  ;;
esac

echo 'Firefox succesfully installed'
