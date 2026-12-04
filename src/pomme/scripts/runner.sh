#!/bin/bash
# Runs ON the Mac as ec2-user, via `pomme runner ...`.
#   runner.sh install URL TOKEN NAME LABELS
#   runner.sh remove TOKEN
#   runner.sh status
set -euo pipefail
DIR="$HOME/actions-runner"

case "${1:-}" in
install)
  URL=$2 TOKEN=$3 NAME=$4 LABELS=$5
  if [ -f "$DIR/.runner" ]; then
    echo "A runner is already configured in $DIR. Remove it first: pomme runner remove --repo ..." >&2
    exit 1
  fi
  case "$(uname -m)" in arm64) ARCH=arm64 ;; *) ARCH=x64 ;; esac
  VERSION=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest \
    | sed -n 's/.*"tag_name": *"v\([^"]*\)".*/\1/p')
  [ -n "$VERSION" ] || { echo "Could not find the latest runner version." >&2; exit 1; }
  echo "==> Installing GitHub Actions runner $VERSION ($ARCH) in $DIR"
  mkdir -p "$DIR" && cd "$DIR"
  curl -fsSL -o runner.tar.gz \
    "https://github.com/actions/runner/releases/download/v${VERSION}/actions-runner-osx-${ARCH}-${VERSION}.tar.gz"
  tar xzf runner.tar.gz && rm runner.tar.gz
  ./config.sh --unattended --url "$URL" --token "$TOKEN" --name "$NAME" --labels "$LABELS" --replace
  ./svc.sh install
  if ! ./svc.sh start; then
    echo "The service could not start yet (it needs the logged-in desktop session)."
    echo "Make sure 'pomme bootstrap' set a password, then reboot: pomme ssh -- sudo reboot"
  fi
  ;;
remove)
  cd "$DIR"
  ./svc.sh stop || true
  ./svc.sh uninstall || true
  ./config.sh remove --token "$2"
  ;;
status)
  cd "$DIR" && ./svc.sh status
  ;;
*)
  echo "usage: runner.sh install|remove|status ..." >&2
  exit 2
  ;;
esac
