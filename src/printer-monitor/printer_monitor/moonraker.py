"""Moonraker REST API client and camera snapshot fetcher."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from .discovery import replace_url_host


class MoonrakerError(RuntimeError):
    """Raised when Moonraker or the camera cannot be reached."""


@dataclass(frozen=True)
class PrinterStatus:
    state: str  # standby | printing | paused | complete | cancelled | error
    filename: str
    message: str
    progress: float  # 0.0 .. 1.0
    print_duration: float  # seconds of active printing
    total_duration: float  # seconds since print started
    filament_used_mm: float
    current_layer: int | None
    total_layer: int | None
    z_pos: float | None
    extruder_temp: float
    extruder_target: float
    bed_temp: float
    bed_target: float

    @property
    def is_heating(self) -> bool:
        """True while the extruder or bed is significantly below its active target."""
        if self.extruder_target > 0 and self.extruder_temp < self.extruder_target - 15.0:
            return True
        if self.bed_target > 0 and self.bed_temp < self.bed_target - 10.0:
            return True
        return False

    def format_duration(self) -> str:
        secs = int(max(self.print_duration or self.total_duration, 0))
        hours, rem = divmod(secs, 3600)
        mins, s = divmod(rem, 60)
        if hours > 0:
            return f"{hours}h {mins:02d}m"
        if mins > 0:
            return f"{mins}m {s:02d}s"
        return f"{s}s"

    def telemetry_summary(self) -> str:
        parts = [
            f"file={self.filename or 'unknown'}",
            f"progress={self.progress * 100:.1f}%",
            f"elapsed={self.format_duration()}",
        ]
        if self.current_layer is not None:
            if self.total_layer:
                parts.append(f"layer={self.current_layer}/{self.total_layer}")
            else:
                parts.append(f"layer={self.current_layer}")
        if self.z_pos is not None:
            parts.append(f"z={self.z_pos:.2f}mm")
        parts.append(f"nozzle={self.extruder_temp:.0f}/{self.extruder_target:.0f}C")
        parts.append(f"bed={self.bed_temp:.0f}/{self.bed_target:.0f}C")
        return ", ".join(parts)


class MoonrakerClient:
    """Thin stdlib HTTP client for Moonraker and MJPG-Streamer snapshots."""

    QUERY_PATH = (
        "/printer/objects/query"
        "?print_stats&virtual_sdcard&display_status&heater_bed&extruder&toolhead"
    )

    def __init__(self, moonraker_url: str, snapshot_url: str, timeout: float = 8.0) -> None:
        self.moonraker_url = moonraker_url.rstrip("/")
        self.snapshot_url = snapshot_url
        self.timeout = timeout

    @property
    def moonraker_port(self) -> int:
        parsed = urllib.parse.urlsplit(self.moonraker_url)
        return parsed.port or (443 if parsed.scheme == "https" else 80)

    def update_host(self, new_host: str) -> None:
        self.moonraker_url = replace_url_host(self.moonraker_url, new_host).rstrip("/")
        self.snapshot_url = replace_url_host(self.snapshot_url, new_host)

    def get_hostname(self) -> str:
        """Query /printer/info to learn Klipper's reported hostname."""
        data = self._get_json(f"{self.moonraker_url}/printer/info")
        return str(data.get("result", {}).get("hostname") or "").strip()

    def get_status(self) -> PrinterStatus:
        url = f"{self.moonraker_url}{self.QUERY_PATH}"
        data = self._get_json(url)
        status: dict[str, Any] = data.get("result", {}).get("status", {})
        if not status:
            raise MoonrakerError(f"Empty Moonraker status payload from {url}")

        ps = status.get("print_stats", {}) or {}
        vsd = status.get("virtual_sdcard", {}) or {}
        ds = status.get("display_status", {}) or {}
        bed = status.get("heater_bed", {}) or {}
        ext = status.get("extruder", {}) or {}
        th = status.get("toolhead", {}) or {}
        info = ps.get("info", {}) or {}

        progress = vsd.get("progress")
        if progress is None:
            progress = ds.get("progress", 0.0)

        current_layer = info.get("current_layer")
        if current_layer is None and vsd.get("layer"):
            current_layer = vsd.get("layer")
        total_layer = info.get("total_layer")
        if total_layer is None and vsd.get("layer_count"):
            total_layer = vsd.get("layer_count")

        z_pos = ps.get("z_pos")
        if z_pos is None:
            pos = th.get("position")
            if isinstance(pos, list) and len(pos) >= 3:
                z_pos = pos[2]

        return PrinterStatus(
            state=str(ps.get("state") or "standby").lower(),
            filename=str(ps.get("filename") or ""),
            message=str(ps.get("message") or ""),
            progress=float(progress or 0.0),
            print_duration=float(ps.get("print_duration") or 0.0),
            total_duration=float(ps.get("total_duration") or 0.0),
            filament_used_mm=float(ps.get("filament_used") or 0.0),
            current_layer=int(current_layer) if current_layer is not None else None,
            total_layer=int(total_layer) if total_layer is not None else None,
            z_pos=float(z_pos) if z_pos is not None else None,
            extruder_temp=float(ext.get("temperature") or 0.0),
            extruder_target=float(ext.get("target") or 0.0),
            bed_temp=float(bed.get("temperature") or 0.0),
            bed_target=float(bed.get("target") or 0.0),
        )

    def get_snapshot(self) -> bytes:
        req = urllib.request.Request(self.snapshot_url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MoonrakerError(f"Failed to fetch camera snapshot from {self.snapshot_url}: {exc}") from exc

        if len(data) < 100 or not data.startswith(b"\xff\xd8"):
            raise MoonrakerError(
                f"Camera snapshot from {self.snapshot_url} is not a valid JPEG ({len(data)} bytes)"
            )
        return data

    def pause_print(self) -> dict[str, Any]:
        return self._post_json(f"{self.moonraker_url}/printer/print/pause")

    def resume_print(self) -> dict[str, Any]:
        return self._post_json(f"{self.moonraker_url}/printer/print/resume")

    def cancel_print(self) -> dict[str, Any]:
        return self._post_json(f"{self.moonraker_url}/printer/print/cancel")

    def emergency_stop(self) -> dict[str, Any]:
        return self._post_json(f"{self.moonraker_url}/printer/emergency_stop")

    def _post_json(self, url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, data=b"", method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MoonrakerError(f"Moonraker POST failed ({url}): {exc}") from exc
        if not body:
            return {"result": "ok"}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"result": body}

    def _get_json(self, url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MoonrakerError(f"Moonraker request failed ({url}): {exc}") from exc

        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise MoonrakerError(f"Invalid JSON from Moonraker ({url}): {exc}") from exc
