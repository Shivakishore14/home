#!/usr/bin/env bash
# Install printer-monitor as a native boot/login service (macOS LaunchAgent or Linux systemd).
#
#   scripts/install-printer-monitor.sh install      make printer-monitor-install
#   scripts/install-printer-monitor.sh uninstall    make printer-monitor-uninstall
#
# Configuration and ntfy credentials live in ~/.config/printer-monitor/monitor.env
# (mode 600, never written to git).
set -euo pipefail

ACTION="${1:-}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PKG_DIR="$REPO/src/printer-monitor"
ENV_DIR="$HOME/.config/printer-monitor"
ENV_FILE="$ENV_DIR/monitor.env"
PRIVATE_NTFY_ENV="$REPO/private/services/ntfy.env"
PRIVATE_PRINTER_ENV="$REPO/private/services/printer.env"
OS="$(uname -s)"
MAC_LABEL="com.home.printer-monitor"
MAC_AGENTS="$HOME/Library/LaunchAgents"
LINUX_UNIT="printer-monitor.service"
LINUX_UNIT_DIR="$HOME/.config/systemd/user"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { echo "usage: $0 install|uninstall" >&2; exit 2; }

# ---------------------------------------------------------------- env file

get_env() {
  local key="$1" file="${2:-$ENV_FILE}"
  [ -f "$file" ] || return 0
  local k value
  while IFS='=' read -r k value || [ -n "$k" ]; do
    [ "$k" = "$key" ] || continue
    value="${value%$'\r'}"
    if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi
    printf '%s' "$value"
    return 0
  done < "$file"
}

preview() {
  local v="$1"
  if [ -z "${2:-}" ]; then printf '%s' "$v"
  elif [ "${#v}" -ge 12 ]; then printf '%s...%s' "${v:0:4}" "${v: -4}"
  else printf '****'; fi
}

set_env() {
  mkdir -p "$ENV_DIR"
  local tmp
  tmp="$(umask 077; mktemp "$ENV_DIR/.monitor.env.XXXXXX")"
  if [ -f "$ENV_FILE" ]; then grep -v "^$1=" "$ENV_FILE" > "$tmp" || true; fi
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
}

# prompt_env KEY PROMPT DEFAULT [secret] [optional]
prompt_env() {
  local key="$1" prompt="$2" default_val="$3" secret="${4:-}" optional="${5:-}" stored input display
  stored="$(get_env "$key")"
  display="${stored:-$default_val}"
  if [ -t 0 ]; then
    if [ -n "$display" ]; then
      prompt="$prompt [$(preview "$display" "$secret"), Enter to keep]"
    elif [ -n "$optional" ]; then
      prompt="$prompt [optional, Enter to skip]"
    fi
    if [ -n "$secret" ]; then
      read -r -s -p "$prompt: " input; echo >&2
    else
      read -r -p "$prompt: " input
    fi
    if [ -n "$input" ]; then
      set_env "$key" "$input"
      stored="$input"
    elif [ -z "$stored" ] && [ -n "$default_val" ]; then
      set_env "$key" "$default_val"
      stored="$default_val"
    fi
  else
    if [ -z "$stored" ] && [ -n "$default_val" ]; then
      set_env "$key" "$default_val"
      stored="$default_val"
    fi
  fi
  if [ -z "$stored" ] && [ -z "$optional" ]; then
    die "$key missing in $ENV_FILE (add '$key=...', mode 600) or rerun in a terminal to be prompted."
  fi
  [ -f "$ENV_FILE" ] && chmod 600 "$ENV_FILE"
  printf '%s' "$stored"
}

# ---------------------------------------------------------------- helpers

detect_recommended_model() {
  local mem_gb=8
  if [ "$OS" = "Darwin" ]; then
    local bytes
    bytes="$(sysctl -n hw.memsize 2>/dev/null || echo 0)"
    mem_gb=$(( bytes / 1024 / 1024 / 1024 ))
  elif [ -r /proc/meminfo ]; then
    local kb
    kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
    mem_gb=$(( kb / 1024 / 1024 ))
  fi
  if [ "$mem_gb" -ge 16 ]; then
    echo "qwen2.5vl:7b"
  else
    echo "qwen2.5vl:3b"
  fi
}

find_python() {
  local py
  for py in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)" /usr/bin/python3; do
    if [ -n "$py" ] && [ -x "$py" ]; then
      if "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        echo "$py"
        return 0
      fi
    fi
  done
  die "Python 3.10+ not found. On macOS install via: brew install python3"
}

find_ollama() {
  local bin
  for bin in "$(command -v ollama 2>/dev/null || true)" /opt/homebrew/bin/ollama /usr/local/bin/ollama /Applications/Ollama.app/Contents/Resources/ollama; do
    if [ -n "$bin" ] && [ -x "$bin" ]; then
      echo "$bin"
      return 0
    fi
  done
  return 1
}

ensure_ollama_ready() {
  local ollama_url="$1" model="$2"
  local ollama_bin=""
  if ! ollama_bin="$(find_ollama)"; then
    die "Ollama is not installed. On Mac mini install it natively for Metal GPU acceleration:
  brew install ollama
  brew services start ollama
Then re-run: make printer-monitor-install"
  fi

  if ! curl -fsS --max-time 3 "$ollama_url/api/tags" >/dev/null 2>&1; then
    echo "==> Ollama is not responding at $ollama_url; attempting to start it..."
    if [ "$OS" = "Darwin" ]; then
      if command -v brew >/dev/null 2>&1 && brew list --formula ollama >/dev/null 2>&1; then
        brew services start ollama || true
      elif [ -d /Applications/Ollama.app ]; then
        open -g -a Ollama || true
      fi
    fi
    local i
    for i in $(seq 1 15); do
      if curl -fsS --max-time 2 "$ollama_url/api/tags" >/dev/null 2>&1; then
        break
      fi
      sleep 1
    done
    curl -fsS --max-time 3 "$ollama_url/api/tags" >/dev/null 2>&1 || \
      die "Ollama did not come up at $ollama_url. Start it manually (e.g. 'brew services start ollama' or open Ollama.app) and re-run."
  fi

  if ! "$ollama_bin" list 2>/dev/null | awk '{print $1}' | grep -Fxq "$model"; then
    echo "==> Pulling Ollama vision model '$model' (this may take a few minutes)..."
    "$ollama_bin" pull "$model"
  else
    echo "==> Ollama model '$model' is already installed"
  fi
}

xml_escape() { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' <<<"$1"; }

# ---------------------------------------------------------------- install / uninstall

install_macos() {
  local py_bin="$1"
  local domain="gui/$(id -u)"
  local plist="$MAC_AGENTS/$MAC_LABEL.plist"
  local log="$HOME/Library/Logs/$MAC_LABEL.log"

  echo "==> Installing $plist"
  launchctl bootout "$domain/$MAC_LABEL" 2>/dev/null || true
  local wait_i
  for wait_i in $(seq 1 20); do
    if ! launchctl print "$domain/$MAC_LABEL" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
  mkdir -p "$MAC_AGENTS" "$HOME/Library/Logs"
  (umask 077; cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$MAC_LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>$(xml_escape "$py_bin")</string>
		<string>-u</string>
		<string>-m</string>
		<string>printer_monitor</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict>
		<key>PATH</key>
		<string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
		<key>PYTHONPATH</key>
		<string>$(xml_escape "$PKG_DIR")</string>
		<key>PYTHONUNBUFFERED</key>
		<string>1</string>
		<key>PRINTER_MONITOR_ENV_FILE</key>
		<string>$(xml_escape "$ENV_FILE")</string>
	</dict>
	<key>WorkingDirectory</key>
	<string>$(xml_escape "$REPO")</string>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<true/>
	<key>ThrottleInterval</key>
	<integer>30</integer>
	<key>StandardOutPath</key>
	<string>$(xml_escape "$log")</string>
	<key>StandardErrorPath</key>
	<string>$(xml_escape "$log")</string>
</dict>
</plist>
EOF
  )
  plutil -lint "$plist" >/dev/null
  launchctl bootstrap "$domain" "$plist"
  sleep 2
  launchctl print "$domain/$MAC_LABEL" | grep -E "^\s*(state|pid) =" || true
  echo "==> Logs: $log"
  tail -n 5 "$log" 2>/dev/null || true
}

install_linux() {
  local py_bin="$1"
  local path="$LINUX_UNIT_DIR/$LINUX_UNIT"
  mkdir -p "$LINUX_UNIT_DIR"
  echo "==> Installing $path"
  cat > "$path" <<EOF
# Managed by scripts/install-printer-monitor.sh — rerun it instead of editing.
[Unit]
Description=3D Printer Monitor (Moonraker + Ollama + ntfy)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
WorkingDirectory=$REPO
Environment=PYTHONPATH=$PKG_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PRINTER_MONITOR_ENV_FILE=$ENV_FILE
ExecStart=$py_bin -u -m printer_monitor
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable "$LINUX_UNIT" >/dev/null
  systemctl --user restart "$LINUX_UNIT"
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    echo "WARN: lingering is off; enable boot start with: loginctl enable-linger $USER"
  fi
  sleep 2
  systemctl --user --no-pager status "$LINUX_UNIT" | sed -n 1,5p || true
  journalctl --user -u "$LINUX_UNIT" -n 5 --no-pager 2>/dev/null || true
}

do_install() {
  local py_bin rec_model default_ntfy_url default_ntfy_topic default_printer_host default_printer_name printer_host printer_name ntfy_url ntfy_topic ntfy_token ollama_url ollama_model
  py_bin="$(find_python)"
  rec_model="$(detect_recommended_model)"
  default_ntfy_url="$(get_env NTFY_URL "$PRIVATE_NTFY_ENV")"
  default_ntfy_topic="$(get_env PRINTER_NTFY_TOPIC "$PRIVATE_NTFY_ENV")"
  default_ntfy_topic="${default_ntfy_topic:-3d-printer}"
  default_printer_host="$(get_env PRINTER_HOST "$PRIVATE_PRINTER_ENV")"
  default_printer_host="${default_printer_host:-192.168.1.100}"
  default_printer_name="$(get_env PRINTER_NAME "$PRIVATE_PRINTER_ENV")"
  default_printer_name="${default_printer_name:-Ender-3 V3 KE}"

  echo "==> Configuring printer-monitor ($ENV_FILE)"
  printer_host="$(prompt_env PRINTER_HOST "Printer IP/host" "$default_printer_host")"
  printer_name="$(prompt_env PRINTER_NAME "Printer display name" "$default_printer_name")"
  ntfy_url="$(prompt_env NTFY_URL "ntfy server URL (https://...)" "$default_ntfy_url")"
  ntfy_url="${ntfy_url%/}"
  set_env NTFY_URL "$ntfy_url"
  ntfy_topic="$(prompt_env NTFY_TOPIC "ntfy topic" "$default_ntfy_topic")"
  ntfy_token="$(prompt_env NTFY_TOKEN "ntfy Bearer token (tk_..., leave blank to use user/pass)" "" secret optional)"
  if [ -z "$ntfy_token" ]; then
    prompt_env NTFY_USER "ntfy username" "" "" optional >/dev/null
    prompt_env NTFY_PASSWORD "ntfy password" "" secret optional >/dev/null
  fi
  ollama_url="$(prompt_env OLLAMA_URL "Local Ollama URL" "http://127.0.0.1:11434")"
  ollama_model="$(prompt_env OLLAMA_MODEL "Ollama vision model" "$rec_model")"

  echo "==> Checking Ollama & vision model ($ollama_model)..."
  ensure_ollama_ready "$ollama_url" "$ollama_model"

  echo "==> Checking printer reachability ($printer_host)..."
  if curl -fsS --max-time 4 "http://$printer_host:7125/printer/info" >/dev/null 2>&1; then
    echo "==> Moonraker reachable at http://$printer_host:7125"
  else
    echo "WARN: Printer at $printer_host is currently unreachable (that's fine if it's powered off; monitor will auto-connect)."
  fi

  case "$OS" in
    Darwin) install_macos "$py_bin" ;;
    Linux)  install_linux "$py_bin" ;;
    *)      die "Unsupported OS: $OS" ;;
  esac

  echo ""
  echo "==> printer-monitor installed!"
  echo "    Test live printer + Ollama check:  make printer-monitor-check"
  echo "    Send a test ntfy snapshot alert:   make printer-monitor-notify-test"
  echo "    Edit tuning/settings anytime:      $ENV_FILE"
}

do_uninstall() {
  case "$OS" in
    Darwin)
      launchctl bootout "gui/$(id -u)/$MAC_LABEL" 2>/dev/null || true
      rm -f "$MAC_AGENTS/$MAC_LABEL.plist"
      echo "==> Removed $MAC_LABEL"
      ;;
    Linux)
      systemctl --user disable --now "$LINUX_UNIT" 2>/dev/null || true
      rm -f "$LINUX_UNIT_DIR/$LINUX_UNIT"
      systemctl --user daemon-reload
      echo "==> Removed $LINUX_UNIT"
      ;;
    *)
      die "Unsupported OS: $OS"
      ;;
  esac
}

case "$ACTION" in
  install)   do_install ;;
  uninstall) do_uninstall ;;
  *)         usage ;;
esac
