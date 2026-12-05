#!/bin/bash
# Runs ON the Mac as ec2-user, via `pomme bootstrap`. Safe to re-run.
set -euo pipefail

SET_PASSWORD=1
for a in "$@"; do
  case "$a" in --no-password) SET_PASSWORD=0 ;; esac
done

step() { printf '\n==> %s\n' "$*"; }

step "Growing the disk to fill the EBS volume"
PDISK=$(diskutil list physical external | head -n1 | cut -d' ' -f1)
APFSCONT=$(diskutil list physical external | grep Apple_APFS | tr -s ' ' | cut -d' ' -f8)
yes | sudo diskutil repairDisk "$PDISK" >/dev/null 2>&1 || true
sudo diskutil apfs resizeContainer "$APFSCONT" 0 >/dev/null 2>&1 || true
df -h /

step "Keeping the machine awake"
sudo pmset -a sleep 0 disksleep 0 displaysleep 0 || true

step "Homebrew"
if [ -x /opt/homebrew/bin/brew ]; then
  BREW=/opt/homebrew/bin/brew
elif [ -x /usr/local/bin/brew ]; then
  BREW=/usr/local/bin/brew
else
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  if [ -x /opt/homebrew/bin/brew ]; then BREW=/opt/homebrew/bin/brew; else BREW=/usr/local/bin/brew; fi
fi
eval "$("$BREW" shellenv)"
grep -q 'brew shellenv' ~/.zprofile 2>/dev/null || echo "eval \"\$($BREW shellenv)\"" >> ~/.zprofile
brew update
brew install xcodesorg/made/xcodes aria2 git gh jq

step "Screen Sharing (reached through the SSH tunnel from 'pomme vnc')"
sudo launchctl enable system/com.apple.screensharing
sudo launchctl load -w /System/Library/LaunchDaemons/com.apple.screensharing.plist 2>/dev/null || true

if [ "$SET_PASSWORD" = 1 ]; then
  step "Password for ec2-user (for Screen Sharing and automatic login)"
  while true; do
    read -r -s -p "New password: " P1; echo
    read -r -s -p "Again: " P2; echo
    if [ -n "$P1" ] && [ "$P1" = "$P2" ]; then break; fi
    echo "Empty or not matching; try again."
  done
  sudo dscl . -passwd /Users/ec2-user "$P1"
  # A logged-in desktop session after every boot: needed by the GitHub runner service and
  # helpful for the iOS Simulator.
  sudo sysadminctl -autologin set -userName ec2-user -password "$P1" \
    || echo "warning: could not turn on automatic login"
  unset P1 P2
fi

step "Done"
echo "Reboot once so automatic login takes effect:  pomme ssh -- sudo reboot"
echo "Then a bigger desktop for VNC:                 pomme display"
echo "And install Xcode with:                        pomme xcode"
