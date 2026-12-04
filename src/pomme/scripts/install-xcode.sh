#!/bin/bash
# Runs ON the Mac as ec2-user, via `pomme xcode [version]`. Interactive: xcodes asks for
# your Apple ID, password and a two-factor code to download Xcode from Apple.
set -euo pipefail

VERSION="${1:-}"
if [ -x /opt/homebrew/bin/brew ]; then eval "$(/opt/homebrew/bin/brew shellenv)"; else eval "$(/usr/local/bin/brew shellenv)"; fi
command -v xcodes >/dev/null || { echo "xcodes is missing: run 'pomme bootstrap' first." >&2; exit 1; }

echo "==> Installing Xcode ${VERSION:-(latest release)}. xcodes will ask for your Apple ID."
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
