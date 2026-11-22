#!/usr/bin/env bash
# ==============================================================================
# Start Docker Desktop at login on the Mac mini (macOS only).
# ==============================================================================
# Docker Desktop's own "start at login" relies on a login item that can silently
# disappear, which left the compose stack (Jellyfin, ...) down after a reboot.
# This installs a LaunchAgent that waits for the external drive holding
# DOCKER_DIR, then launches Docker Desktop. Containers come back on their own via
# `restart: unless-stopped`.
#
# Usage: install-docker-autostart.sh install|uninstall
# ==============================================================================
set -euo pipefail

LABEL="com.home.docker-autostart"
AGENTS="$HOME/Library/LaunchAgents"
PLIST="$AGENTS/$LABEL.plist"
LOG="$HOME/Library/Logs/$LABEL.log"
DOMAIN="gui/$(id -u)"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[ "$(uname -s)" = "Darwin" ] || { echo "ERROR: macOS only"; exit 1; }

# DOCKER_DIR from .env (parsed literally, not sourced), falling back to the default.
docker_dir() {
  local v=""
  [ -f "$REPO/.env" ] && v="$(sed -n 's/^DOCKER_DIR=//p' "$REPO/.env" | tail -n1 | tr -d '"'"'")"
  echo "${v:-/Volumes/drive001/docker}"
}

install() {
  [ -d /Applications/Docker.app ] || { echo "ERROR: /Applications/Docker.app not found; install Docker Desktop first"; exit 1; }
  local dir; dir="$(docker_dir)"
  # Wait up to 10 minutes for the drive so Docker never bind-mounts a missing path.
  local cmd="for i in \$(seq 1 120); do if [ -d '$dir' ]; then echo \"\$(date) drive ready, starting Docker\"; exec /usr/bin/open -g -a Docker; fi; sleep 5; done; echo \"\$(date) $dir not mounted, Docker not started\"; exit 1"

  echo "==> Installing $PLIST (waits for $dir)"
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  mkdir -p "$AGENTS"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>/bin/bash</string>
		<string>-c</string>
		<string>$cmd</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>StandardOutPath</key>
	<string>$LOG</string>
	<key>StandardErrorPath</key>
	<string>$LOG</string>
</dict>
</plist>
EOF
  plutil -lint "$PLIST" >/dev/null
  launchctl bootstrap "$DOMAIN" "$PLIST"
  sleep 2
  tail -n 2 "$LOG" 2>/dev/null || true
  echo "==> Docker Desktop will start at login; compose services restart via 'unless-stopped'."
}

uninstall() {
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "==> Removed $LABEL"
}

case "${1:-}" in
  install) install ;;
  uninstall) uninstall ;;
  *) echo "Usage: $0 install|uninstall"; exit 2 ;;
esac
