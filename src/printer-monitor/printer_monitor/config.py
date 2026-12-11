"""Configuration loading for printer-monitor (env vars + optional env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ENV_FILE = Path.home() / ".config" / "printer-monitor" / "monitor.env"


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE file literally (never shell-evaluated)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _get(env: dict[str, str], key: str, default: str = "") -> str:
    return env.get(key, default).strip()


def _get_bool(env: dict[str, str], key: str, default: bool) -> bool:
    raw = _get(env, key)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _get_int(env: dict[str, str], key: str, default: int) -> int:
    raw = _get(env, key)
    if not raw:
        return default
    return int(raw)


def _get_float(env: dict[str, str], key: str, default: float) -> float:
    raw = _get(env, key)
    if not raw:
        return default
    return float(raw)


@dataclass(frozen=True)
class Config:
    # Printer (Moonraker + camera + auto-rediscovery)
    printer_name: str
    printer_host: str
    printer_hostname: str
    printer_mac: str
    auto_discover: bool
    rediscovery_cooldown_seconds: int
    moonraker_url: str
    snapshot_url: str
    fluidd_url: str

    # Local Ollama VLM
    ollama_url: str
    ollama_model: str
    ollama_keep_alive: str
    ollama_timeout_seconds: int
    compare_previous_frame: bool

    # ntfy push notifications
    ntfy_url: str
    ntfy_topic: str
    ntfy_token: str
    ntfy_user: str
    ntfy_password: str
    ntfy_include_pause_action: bool

    # Polling, warmup, strike & cooldown tuning
    poll_interval_seconds: int
    offline_poll_interval_seconds: int
    vision_check_interval_seconds: int
    vision_recheck_interval_seconds: int
    vision_grace_seconds: int
    vision_min_progress: float
    confidence_threshold: float
    failure_strikes_required: int
    alert_cooldown_seconds: int
    completion_snapshot_delay_seconds: int
    notify_on_start: bool

    # Diagnostics / logging / Web UI
    log_level: str
    save_failure_snapshots_dir: str
    history_dir: str
    history_max_entries: int
    web_host: str
    web_port: int
    public_web_url: str

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Config":
        """Load config with process environment overriding the env file."""
        file_path = env_file
        if file_path is None:
            override = os.environ.get("PRINTER_MONITOR_ENV_FILE", "").strip()
            file_path = Path(override).expanduser() if override else DEFAULT_ENV_FILE

        merged = parse_env_file(file_path)
        merged.update(os.environ)

        host = _get(merged, "PRINTER_HOST", "192.168.1.100")
        moonraker_url = _get(merged, "MOONRAKER_URL", f"http://{host}:7125").rstrip("/")
        snapshot_url = _get(merged, "SNAPSHOT_URL", f"http://{host}:8080/?action=snapshot")
        fluidd_url = (
            _get(merged, "PRINTER_UI_URL")
            or _get(merged, "FLUIDD_URL")
            or f"http://{host}:4409"
        ).rstrip("/")

        return cls(
            printer_name=_get(merged, "PRINTER_NAME", "Ender-3 V3 KE"),
            printer_host=host,
            printer_hostname=_get(merged, "PRINTER_HOSTNAME", ""),
            printer_mac=_get(merged, "PRINTER_MAC", ""),
            auto_discover=_get_bool(merged, "AUTO_DISCOVER", True),
            rediscovery_cooldown_seconds=_get_int(merged, "REDISCOVERY_COOLDOWN_SECONDS", 60),
            moonraker_url=moonraker_url,
            snapshot_url=snapshot_url,
            fluidd_url=fluidd_url,
            ollama_url=_get(merged, "OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            ollama_model=_get(merged, "OLLAMA_MODEL", "qwen2.5vl:7b"),
            ollama_keep_alive=_get(merged, "OLLAMA_KEEP_ALIVE", "2m"),
            ollama_timeout_seconds=_get_int(merged, "OLLAMA_TIMEOUT_SECONDS", 120),
            compare_previous_frame=_get_bool(merged, "COMPARE_PREVIOUS_FRAME", True),
            ntfy_url=_get(merged, "NTFY_URL", "").rstrip("/"),
            ntfy_topic=_get(merged, "NTFY_TOPIC", "3d-printer").strip("/"),
            ntfy_token=_get(merged, "NTFY_TOKEN", ""),
            ntfy_user=_get(merged, "NTFY_USER", ""),
            ntfy_password=_get(merged, "NTFY_PASSWORD", ""),
            ntfy_include_pause_action=_get_bool(merged, "NTFY_INCLUDE_PAUSE_ACTION", True),
            poll_interval_seconds=_get_int(merged, "POLL_INTERVAL_SECONDS", 5),
            offline_poll_interval_seconds=_get_int(merged, "OFFLINE_POLL_INTERVAL_SECONDS", 15),
            vision_check_interval_seconds=_get_int(merged, "VISION_CHECK_INTERVAL_SECONDS", 90),
            vision_recheck_interval_seconds=_get_int(merged, "VISION_RECHECK_INTERVAL_SECONDS", 25),
            vision_grace_seconds=_get_int(merged, "VISION_GRACE_SECONDS", 180),
            vision_min_progress=_get_float(merged, "VISION_MIN_PROGRESS", 0.05),
            confidence_threshold=_get_float(merged, "CONFIDENCE_THRESHOLD", 0.70),
            failure_strikes_required=_get_int(merged, "FAILURE_STRIKES_REQUIRED", 2),
            alert_cooldown_seconds=_get_int(merged, "ALERT_COOLDOWN_SECONDS", 600),
            completion_snapshot_delay_seconds=_get_int(merged, "COMPLETION_SNAPSHOT_DELAY_SECONDS", 4),
            notify_on_start=_get_bool(merged, "NOTIFY_ON_START", False),
            log_level=_get(merged, "LOG_LEVEL", "INFO").upper(),
            save_failure_snapshots_dir=_get(merged, "SAVE_FAILURE_SNAPSHOTS_DIR", ""),
            history_dir=_get(
                merged,
                "HISTORY_DIR",
                str(Path.home() / ".local" / "share" / "printer-monitor" / "history"),
            ),
            history_max_entries=_get_int(merged, "HISTORY_MAX_ENTRIES", 120),
            web_host=_get(merged, "WEB_HOST", "0.0.0.0"),
            web_port=_get_int(merged, "WEB_PORT", 8195),
            public_web_url=_get(merged, "PUBLIC_WEB_URL", "").rstrip("/"),
        )
