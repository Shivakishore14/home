# 🖨️ 3D Printer Monitor (Moonraker + Local Ollama VLM + ntfy)

Monitors a Klipper/Moonraker 3D printer (e.g. Creality Ender-3 V3 KE), inspects live camera snapshots locally on the **Mac mini** using **Ollama (Apple Silicon Metal GPU)**, and sends push notifications with attached camera photos to your self-hosted **ntfy** server on the VPS.

- **Zero third-party Python dependencies** (Python 3.10+ stdlib only).
- **100% local inference** — runs natively on the Mac mini so Ollama uses Apple Silicon Metal GPU and unloads to 0 RAM (`OLLAMA_KEEP_ALIVE=2m`) whenever you aren't printing.

---

## What It Detects & Notifies

1. **Print Finished (`printing` → `complete`)**
   - Waits a few seconds for end-G-code bed presentation, captures a final JPEG snapshot, and sends an ntfy notification with duration, filament used, photo, and an **Open Fluidd** button.
2. **Klipper / Moonraker Error (`printing` → `error`)**
   - Immediate urgent ntfy alert with the Klipper error message and camera snapshot.
3. **Smart Camera Failure Detection (while `printing`)**
   - Compares the current live snapshot against the previous healthy frame (ignoring static background objects behind the bed) along with live telemetry (progress %, Z height, layer, temperatures).
   - Catches:
     - **Spaghetti / loose extruded strands**
     - **Nozzle blobs / molten plastic clumping on the hotend**
     - **Detached, shifted, or fallen prints**
     - **Air printing** (nozzle printing above an empty/missing part)
     - **Severe warping, curling, collapsed supports, or layer shifts**
   - **False-positive protection:**
     - Skips heating and the initial warmup grace period (`VISION_GRACE_SECONDS=180` & `VISION_MIN_PROGRESS=0.05`).
     - Requires **2 consecutive failure strikes** (`FAILURE_STRIKES_REQUIRED=2`), automatically doing a fast re-check in `25s` on the first strike before alerting.
     - Enforces a cooldown (`ALERT_COOLDOWN_SECONDS=600`) so you don't get spammed while walking over to stop the print.
   - Failure alerts attach the JPEG snapshot + **Open Fluidd** and **Pause Print** action buttons (the Pause button calls Moonraker directly when your phone is on home LAN or Tailscale).

---

## Setup on the Mac mini

### 1. Install Ollama natively (for Apple Silicon Metal GPU)

```bash
brew install ollama
brew services start ollama
```

> [!TIP]
> `brew services start ollama` runs Ollama natively on macOS and starts it automatically at login. Using `OLLAMA_KEEP_ALIVE=2m` (the default) means the vision model stays unloaded when no print is running.

### 2. Create an ntfy access token (if you don't already have one)

On your VPS (since `NTFY_AUTH_DEFAULT_ACCESS=deny-all`):

```bash
docker compose -f docker-compose.vps.yml exec ntfy ntfy token add <username>
```

### 3. Install the monitor as a native LaunchAgent

```bash
git pull
make printer-monitor-install
```

The installer will:
- Prompt for your printer IP (e.g., `192.168.1.100`), ntfy URL, topic (e.g., `3d-printer`), and ntfy token (saved to `~/.config/printer-monitor/monitor.env`, mode `600`, never committed to git).
- Auto-recommend `qwen2.5vl:7b` (16 GB+ RAM) or `qwen2.5vl:3b` (8 GB RAM) and pull it via `ollama pull`.
- Install and start the macOS LaunchAgent `com.home.printer-monitor` (`RunAtLoad` + `KeepAlive`, logs at `~/Library/Logs/com.home.printer-monitor.log`).

### 4. Verify end-to-end & Open the Built-in Web UI

The service includes an embedded dashboard on port **`8195`** (reachable on LAN and Tailscale, e.g. `http://<mac-mini-ip>:8195`) showing live printer status, a proxied live camera view, every rolling inspected snapshot + reference frame, raw model JSON output, and a **Run Vision Check Now** button.

```bash
# Check Moonraker + camera + Ollama vision analysis right now:
make printer-monitor-check

# Send a test notification with a live camera snapshot to your phone:
make printer-monitor-notify-test

# Tail live monitor logs on Mac mini:
tail -f ~/Library/Logs/com.home.printer-monitor.log
```

---

## Configuration Reference (`~/.config/printer-monitor/monitor.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PRINTER_HOST` | `192.168.1.100` | Printer LAN IP / hostname |
| `PRINTER_HOSTNAME` | *(auto-learned)* | Klipper/mDNS hostname (e.g. `PrinterHost-0001`) used to verify rediscovered IP |
| `PRINTER_MAC` | *(optional)* | Printer MAC address (e.g. `aa:bb:cc:00:11:22`) for instant ARP rediscovery |
| `AUTO_DISCOVER` | `true` | Automatically rediscover printer IP via mDNS → ARP → `/24` scan if DHCP changes it |
| `REDISCOVERY_COOLDOWN_SECONDS` | `60` | Minimum seconds between rediscovery attempts while printer is offline |
| `PRINTER_NAME` | `Ender-3 V3 KE` | Friendly name used in alert titles |
| `MOONRAKER_URL` | `http://<host>:7125` | Moonraker REST endpoint |
| `SNAPSHOT_URL` | `http://<host>:8080/?action=snapshot` | Camera JPEG snapshot URL |
| `PRINTER_UI_URL` | `http://<host>:4409` | Mainsail/Fluidd web UI link attached to alerts and Web UI (legacy alias: `FLUIDD_URL`) |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Local Ollama endpoint |
| `OLLAMA_MODEL` | `qwen2.5vl:7b` (or `:3b`) | Vision model (`qwen2.5vl:7b`, `qwen2.5vl:3b`, `gemma3:4b`, `gemma3:12b`) |
| `OLLAMA_KEEP_ALIVE` | `2m` | Unload model from RAM after idle duration |
| `COMPARE_PREVIOUS_FRAME` | `true` | Pass previous healthy frame alongside current frame |
| `NTFY_URL` | *(required)* | Base URL of your VPS ntfy instance |
| `NTFY_TOPIC` | `3d-printer` | ntfy topic name |
| `NTFY_TOKEN` | *(recommended)* | ntfy Bearer token (`tk_...`); or set `NTFY_USER` + `NTFY_PASSWORD` |
| `NTFY_INCLUDE_PAUSE_ACTION` | `true` | Include a Moonraker Pause button on failure alerts |
| `VISION_CHECK_INTERVAL_SECONDS` | `90` | Normal check interval while printing |
| `VISION_RECHECK_INTERVAL_SECONDS` | `25` | Fast re-check delay after 1st failure strike |
| `VISION_GRACE_SECONDS` | `180` | Skip vision while `print_duration < 180s` and `progress < 5%` |
| `VISION_MIN_PROGRESS` | `0.05` | Minimum progress (0..1) before exiting warmup early |
| `CONFIDENCE_THRESHOLD` | `0.70` | Minimum VLM confidence to count as a failure strike |
| `FAILURE_STRIKES_REQUIRED` | `2` | Consecutive failure detections before alerting |
| `ALERT_COOLDOWN_SECONDS` | `600` | Minimum seconds between repeated failure alerts |
| `NOTIFY_ON_START` | `false` | Set `true` to also notify when a print starts |
| `SAVE_FAILURE_SNAPSHOTS_DIR` | *(empty)* | Optional directory to archive snapshots that triggered alerts |
| `HISTORY_DIR` | `~/.local/share/printer-monitor/history` | Rolling folder storing recent inspected snapshots + JSON verdicts |
| `HISTORY_MAX_ENTRIES` | `120` | Max rolling history entries kept on disk (~5 MB) |
| `WEB_HOST` | `0.0.0.0` | Listen address for the built-in Web UI |
| `WEB_PORT` | `8195` | Port for the built-in Web UI (`0` disables Web UI) |
| `PUBLIC_WEB_URL` | *(empty)* | Reachable URL of this Web UI (e.g. Tailscale URL); when set, ntfy alerts open this Web UI and proxy Pause through it |

After editing `~/.config/printer-monitor/monitor.env`, restart the LaunchAgent:

```bash
launchctl kickstart -k "gui/$(id -u)/com.home.printer-monitor"
```

---

## Testing & Troubleshooting

- **Run unit tests:** `make printer-monitor-test`
- **Test the vision prompt on any saved photo:**
  ```bash
  PYTHONPATH=src/printer-monitor python3 -m printer_monitor --analyze-image /path/to/photo.jpg
  ```
- **Uninstall service:** `make printer-monitor-uninstall`
- **Printer powered off when idle:** Expected! The monitor logs once when Moonraker is unreachable, polls quietly every 15s, and reconnects automatically when you switch the printer on.
