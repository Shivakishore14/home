"""Rolling on-disk history of inspected camera snapshots and vision verdicts."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)

SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.jpg$")


@dataclass(frozen=True)
class HistoryEntry:
    id: str
    timestamp: str
    event: str  # vision_check | manual_check | print_complete | printer_error
    filename: str
    printer_state: str
    progress: float
    elapsed: str
    layer: str
    z_pos: float | None
    nozzle_temp: str
    bed_temp: str
    model: str
    status: str  # ok | warning | failed | complete | error
    failure_type: str
    confidence: float
    summary: str
    raw_response: str
    duration_ms: int
    strikes: int
    strikes_required: int
    alert_sent: bool
    image: str | None
    reference_image: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CheckHistory:
    """Thread-safe rolling store of JPEG snapshots + JSON metadata."""

    def __init__(self, directory: Path, max_entries: int = 120) -> None:
        self.directory = directory.expanduser()
        self.max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._seq = 0

    def record(
        self,
        *,
        event: str,
        filename: str,
        printer_state: str,
        progress: float,
        elapsed: str,
        layer: str,
        z_pos: float | None,
        nozzle_temp: str,
        bed_temp: str,
        model: str,
        status: str,
        failure_type: str,
        confidence: float,
        summary: str,
        raw_response: str = "",
        duration_ms: int = 0,
        strikes: int = 0,
        strikes_required: int = 2,
        alert_sent: bool = False,
        current_jpeg: bytes | None = None,
        reference_jpeg: bytes | None = None,
    ) -> HistoryEntry:
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._seq += 1
            now_dt = datetime.now().astimezone()
            entry_id = f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000:03d}_{self._seq % 100:02d}"

            img_name: str | None = None
            ref_name: str | None = None
            if current_jpeg:
                img_name = f"{entry_id}.jpg"
                (self.directory / img_name).write_bytes(current_jpeg)
            if reference_jpeg:
                ref_name = f"{entry_id}_ref.jpg"
                (self.directory / ref_name).write_bytes(reference_jpeg)

            entry = HistoryEntry(
                id=entry_id,
                timestamp=now_dt.isoformat(timespec="seconds"),
                event=event,
                filename=filename,
                printer_state=printer_state,
                progress=round(progress, 4),
                elapsed=elapsed,
                layer=layer,
                z_pos=round(z_pos, 2) if z_pos is not None else None,
                nozzle_temp=nozzle_temp,
                bed_temp=bed_temp,
                model=model,
                status=status,
                failure_type=failure_type,
                confidence=round(confidence, 3),
                summary=summary,
                raw_response=raw_response,
                duration_ms=duration_ms,
                strikes=strikes,
                strikes_required=strikes_required,
                alert_sent=alert_sent,
                image=img_name,
                reference_image=ref_name,
            )

            meta_path = self.directory / f"{entry_id}.json"
            tmp_path = self.directory / f".{entry_id}.json.tmp"
            tmp_path.write_text(json.dumps(entry.to_dict(), indent=2), encoding="utf-8")
            tmp_path.replace(meta_path)

            self._prune_locked()
            return entry

    def list_entries(self, limit: int | None = None, status_filter: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if not self.directory.is_dir():
                return []
            meta_files = sorted(self.directory.glob("*.json"), reverse=True)
            entries: list[dict[str, Any]] = []
            for path in meta_files:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if status_filter:
                    if status_filter == "alerts":
                        if not data.get("alert_sent"):
                            continue
                    elif data.get("status") != status_filter:
                        continue
                entries.append(data)
                if limit is not None and len(entries) >= limit:
                    break
            return entries

    def get_image_bytes(self, image_name: str) -> bytes | None:
        if not SAFE_IMAGE_RE.match(image_name):
            return None
        with self._lock:
            path = (self.directory / image_name).resolve()
            root = self.directory.resolve()
            if path.parent != root or not path.is_file():
                return None
            try:
                return path.read_bytes()
            except OSError:
                return None

    def _prune_locked(self) -> None:
        meta_files = sorted(self.directory.glob("*.json"))
        overflow = len(meta_files) - self.max_entries
        if overflow <= 0:
            return
        for old_meta in meta_files[:overflow]:
            stem = old_meta.stem
            for candidate in (
                old_meta,
                self.directory / f"{stem}.jpg",
                self.directory / f"{stem}_ref.jpg",
            ):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError as exc:
                    LOG.debug("Failed to prune %s: %s", candidate, exc)
