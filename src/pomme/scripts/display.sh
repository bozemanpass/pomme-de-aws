#!/bin/bash
# Runs ON the Mac as ec2-user, via `pomme display [WIDTHxHEIGHT]`. Safe to re-run.
#
# An EC2 Mac has no monitor and its built-in display tops out at 1024x768. This uses
# BetterDisplay to add a virtual screen and mirrors the built-in display onto it at the
# requested resolution, so VNC shows one desktop at that size.
set -euo pipefail

RES="${1:-1920x1080}"
NAME=Pomme
eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || /usr/local/bin/brew shellenv)"

if ! pgrep -qx Dock; then
  echo "Nobody is logged in to the desktop. Run 'pomme bootstrap' (it sets the password and" >&2
  echo "automatic login), then 'pomme ssh -- sudo reboot', then run this again." >&2
  exit 1
fi

echo "==> Installing BetterDisplay and displayplacer"
brew install -q --cask betterdisplay
brew install -q displayplacer jq

# Commands that talk to BetterDisplay must run inside the desktop session, not the SSH session.
gui() { sudo launchctl asuser "$(id -u)" sudo -u "$(id -un)" "$@"; }
bd() { gui "$(brew --prefix)/bin/betterdisplaycli" "$@"; }

echo "==> Starting BetterDisplay now and at every login"
mkdir -p ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/pomme.betterdisplay.plist <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>pomme.betterdisplay</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/open</string><string>-g</string><string>-a</string><string>BetterDisplay</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
gui /usr/bin/open -g -a BetterDisplay
for _ in $(seq 1 30); do
  if bd get -identifiers >/dev/null 2>&1; then break; fi
  sleep 2
done

ids() { echo "[$(bd get -identifiers)]"; }
if ! ids | jq -e --arg n "$NAME" 'any(.[]; .name == $n)' >/dev/null; then
  echo "==> Creating virtual screen '$NAME'"
  bd create -type=VirtualScreen -virtualScreenName="$NAME" -aspectWidth=16 -aspectHeight=9
  sleep 3
fi
bd set -name="$NAME" -connected=on
sleep 5

VIRTUAL=$(ids | jq -r --arg n "$NAME" '.[] | select(.name == $n) | .UUID')
BUILTIN=$(ids | jq -r --arg n "$NAME" '.[] | select(.deviceType == "Display" and .name != $n) | .UUID' | head -1)
[ -n "$VIRTUAL" ] && [ -n "$BUILTIN" ] || { echo "Could not find both displays." >&2; exit 1; }

echo "==> Mirroring the built-in display onto '$NAME' at $RES"
displayplacer "id:$VIRTUAL+$BUILTIN res:$RES hz:60 color_depth:4 scaling:off origin:(0,0) degree:0"
sleep 3
displayplacer list | grep -E "^Resolution:" | sort -u
echo "Done. Reconnect your VNC client to see the new size."
