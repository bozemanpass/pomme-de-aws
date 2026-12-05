#!/bin/bash
# Runs ON the Mac as ec2-user, via `pomme xcode [version]`. Interactive: xcodes asks for
# your Apple ID, password and a two-factor code to download Xcode from Apple.
set -euo pipefail

VERSION="${1:-}"
if [ -x /opt/homebrew/bin/brew ]; then eval "$(/opt/homebrew/bin/brew shellenv)"; else eval "$(/usr/local/bin/brew shellenv)"; fi
command -v xcodes >/dev/null || { echo "xcodes is missing: run 'pomme bootstrap' first." >&2; exit 1; }

# A failed download (e.g. Apple ID not yet a developer account) can leave an error web page saved
# as Xcode-*.xip, which xcodes then tries to reuse. A real .xip is several GB; delete anything tiny.
CACHE="$HOME/Library/Application Support/com.robotsandpencils.xcodes"
find "$CACHE" -maxdepth 1 -name 'Xcode-*.xip' -size -100M -print -delete 2>/dev/null \
  | sed 's/^/Removed incomplete download: /' || true

echo "==> Installing Xcode ${VERSION:-(latest release)}. xcodes will ask for your Apple ID."
echo "    (An 'OSStatus error' about saving the password to the keychain is harmless over SSH.)"
echo "    Near the end it asks several times for the 'macOS User Password': that's the ec2-user"
echo "    password set by 'pomme bootstrap'."
if [ -n "$VERSION" ]; then
  xcodes install "$VERSION" --experimental-unxip --select --empty-trash
else
  xcodes install --latest --experimental-unxip --select --empty-trash
fi

echo "==> Accepting the licence and finishing first-launch setup"
sudo xcodebuild -license accept
sudo xcodebuild -runFirstLaunch

echo "==> Downloading the iOS Simulator runtime (several GB)"
xcodebuild -downloadPlatform iOS

xcodebuild -version
xcrun simctl list runtimes
