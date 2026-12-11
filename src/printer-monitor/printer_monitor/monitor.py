"""Core 3D print monitoring state machine."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import Config
from .discovery import discover_printer_ip
from .history import CheckHistory
from .moonraker import MoonrakerClient, MoonrakerError, PrinterStatus
from .notifier import NtfyNotifier, NotifyError
from .vision import OllamaVisionAnalyzer, VisionError, VisionResult

LOG = logging.getLogger(__name__)


@dataclass
class PrintSession:
    filename: str
    started_at: float
    baseline_jpeg: bytes | None = None
    last_ok_jpeg: bytes | None = None
    last_vision_check_at: float = 0.0
    consecutive_strikes: int = 0
    last_failure_alert_at: float = 0.0
    alerts_sent: int = 0


class PrintMonitor:
    """Tracks Moonraker print states and runs local vision failure checks while printing."""

    def __init__(
        self,
        config: Config,
        moonraker: MoonrakerClient,
        vision: OllamaVisionAnalyzer,
        notifier: NtfyNotifier,
        *,
        history: CheckHistory | None = None,
        discoverer: Callable[..., tuple[str, str] | None] = discover_printer_ip,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = config
        self.moonraker = moonraker
        self.vision = vision
        self.notifier = notifier
        self.history = history
        self._discover = discoverer
        self._clock = clock
        self._sleep = sleeper

        self._current_host: str = config.printer_host
        self._learned_hostname: str = config.printer_hostname
        self._last_state: str | None = None
        self._last_status: PrinterStatus | None = None
        self._printer_online: bool | None = None
        self._offline_polls: int = 0
        self._last_discovery_at: float = 0.0
        self._session: PrintSession | None = None

    def step(self) -> float:
        """Execute one polling cycle and return the recommended sleep interval."""
        now = self._clock()
        try:
            status = self.moonraker.get_status()
        except MoonrakerError as exc:
            first_boot_miss = self._printer_online is None
            if self._printer_online is not False:
                LOG.info("Printer unreachable (%s); waiting for it to come online...", exc)
                self._printer_online = False
            self._offline_polls += 1
            if self._maybe_rediscover(now, immediate=first_boot_miss):
                return 1.0
            return float(self.cfg.offline_poll_interval_seconds)

        self._offline_polls = 0
        if self._printer_online is not True:
            LOG.info(
                "Connected to %s (%s) — state=%s, file=%s",
                self.cfg.printer_name,
                self.moonraker.moonraker_url,
                status.state,
                status.filename or "<none>",
            )
            self._printer_online = True
            if not self._learned_hostname and hasattr(self.moonraker, "get_hostname"):
                try:
                    learned = self.moonraker.get_hostname()
                    if learned:
                        self._learned_hostname = learned
                        LOG.info("Learned printer hostname for auto-rediscovery: %s", learned)
                except MoonrakerError:
                    pass

        self._last_status = status
        prev_state = self._last_state
        self._last_state = status.state

        if prev_state is None:
            self._handle_initial_state(status, now)
        elif status.state != prev_state:
            self._handle_state_transition(prev_state, status, now)

        if status.state == "printing":
            self._maybe_run_vision_check(status, now)

        return float(self.cfg.poll_interval_seconds)

    def run_forever(self, stop_flag: Callable[[], bool] | None = None) -> None:
        LOG.info(
            "Starting printer-monitor for %s (%s) | model=%s | ntfy=%s/%s",
            self.cfg.printer_name,
            self.cfg.printer_host,
            self.cfg.ollama_model,
            self.cfg.ntfy_url or "<unset>",
            self.cfg.ntfy_topic,
        )
        while not (stop_flag and stop_flag()):
            delay = self.step()
            # Sleep in 1s slices so SIGTERM exits promptly.
            deadline = self._clock() + delay
            while self._clock() < deadline:
                if stop_flag and stop_flag():
                    break
                remaining = deadline - self._clock()
                if remaining > 0:
                    self._sleep(min(1.0, remaining))

    # ------------------------------------------------------------------ internals

    def _handle_initial_state(self, status: PrinterStatus, now: float) -> None:
        if status.state == "printing":
            LOG.info("Attached to in-progress print: %s (%.1f%%)", status.filename, status.progress * 100)
            self._start_session(status, now, notify=False)
        elif status.state == "paused":
            LOG.info("Printer is currently paused: %s", status.filename)
            self._start_session(status, now, notify=False)

    def _handle_state_transition(self, prev_state: str, status: PrinterStatus, now: float) -> None:
        LOG.info(
            "Printer state changed: %s -> %s (%s)",
            prev_state,
            status.state,
            status.telemetry_summary(),
        )

        if status.state == "printing":
            if prev_state == "paused" and self._session and self._session.filename == status.filename:
                LOG.info("Print resumed: %s", status.filename)
                # Reset strikes on resume since user intervened.
                self._session.consecutive_strikes = 0
            else:
                self._start_session(status, now, notify=self.cfg.notify_on_start)

        elif status.state == "complete" and prev_state in ("printing", "paused"):
            self._notify_complete(status)
            self._session = None

        elif status.state == "error" and prev_state in ("printing", "paused"):
            self._notify_printer_error(status)
            self._session = None

        elif status.state in ("cancelled", "standby"):
            self._session = None

    def _start_session(self, status: PrinterStatus, now: float, *, notify: bool) -> None:
        baseline = self._try_snapshot()
        self._session = PrintSession(
            filename=status.filename,
            started_at=now,
            baseline_jpeg=baseline,
            last_ok_jpeg=baseline,
        )
        if notify:
            self._safe_notify(
                title=f"Print Started: {status.filename or self.cfg.printer_name}",
                message=f"{self.cfg.printer_name} started {status.filename or 'a print'}",
                priority="low",
                tags=["printer", "arrow_forward"],
                snapshot_jpeg=baseline,
                include_pause=False,
            )

    def _maybe_run_vision_check(self, status: PrinterStatus, now: float) -> None:
        if self._session is None or self._session.filename != status.filename:
            self._start_session(status, now, notify=False)
        assert self._session is not None

        if status.is_heating:
            LOG.debug("Skipping vision check while heating (%s)", status.telemetry_summary())
            return

        # Grace period: let bed leveling, purge line, and initial layers complete.
        in_grace_by_time = status.print_duration < self.cfg.vision_grace_seconds
        in_grace_by_progress = status.progress < self.cfg.vision_min_progress
        if in_grace_by_time and in_grace_by_progress:
            LOG.debug(
                "In warmup grace period (duration=%.0fs < %ds, progress=%.1f%% < %.1f%%)",
                status.print_duration,
                self.cfg.vision_grace_seconds,
                status.progress * 100,
                self.cfg.vision_min_progress * 100,
            )
            return

        interval = (
            self.cfg.vision_recheck_interval_seconds
            if self._session.consecutive_strikes > 0
            else self.cfg.vision_check_interval_seconds
        )
        if self._session.last_vision_check_at > 0 and (now - self._session.last_vision_check_at) < interval:
            return

        self._session.last_vision_check_at = now
        current_jpeg = self._try_snapshot()
        if current_jpeg is None:
            return

        reference_jpeg = self._session.last_ok_jpeg or self._session.baseline_jpeg
        t0 = self._clock()
        try:
            result = self.vision.analyze(
                current_jpeg=current_jpeg,
                status=status,
                reference_jpeg=reference_jpeg,
            )
        except VisionError as exc:
            LOG.warning("Vision check failed (will retry next interval): %s", exc)
            return
        duration_ms = int(max(self._clock() - t0, 0.0) * 1000)

        LOG.info(
            "Vision check [%s] (%.1fs): status=%s type=%s conf=%.2f — %s",
            status.filename or "print",
            duration_ms / 1000.0,
            result.status,
            result.failure_type,
            result.confidence,
            result.summary,
        )

        alert_sent = False
        if result.is_failure(self.cfg.confidence_threshold):
            self._session.consecutive_strikes += 1
            LOG.warning(
                "Failure strike %d/%d (%s, conf=%.2f): %s",
                self._session.consecutive_strikes,
                self.cfg.failure_strikes_required,
                result.failure_type,
                result.confidence,
                result.summary,
            )
            if self._session.consecutive_strikes >= self.cfg.failure_strikes_required:
                alert_sent = self._maybe_notify_failure(status, result, current_jpeg, now)
        else:
            if self._session.consecutive_strikes > 0:
                LOG.info("Vision recovered (%s); resetting failure strike counter", result.status)
            self._session.consecutive_strikes = 0
            if result.status == "ok":
                self._session.last_ok_jpeg = current_jpeg

        self._record_history(
            event="vision_check",
            status_obj=status,
            model=result.model,
            verdict_status=result.status,
            failure_type=result.failure_type,
            confidence=result.confidence,
            summary=result.summary,
            raw_response=result.raw_response,
            duration_ms=duration_ms,
            strikes=self._session.consecutive_strikes,
            alert_sent=alert_sent,
            current_jpeg=current_jpeg,
            reference_jpeg=reference_jpeg if self.cfg.compare_previous_frame else None,
        )

    def _maybe_notify_failure(
        self,
        status: PrinterStatus,
        result: VisionResult,
        snapshot_jpeg: bytes,
        now: float,
    ) -> bool:
        assert self._session is not None
        if (
            self._session.last_failure_alert_at > 0
            and (now - self._session.last_failure_alert_at) < self.cfg.alert_cooldown_seconds
        ):
            LOG.info("Failure still detected, suppressing duplicate alert during cooldown")
            return False

        self._save_debug_snapshot(snapshot_jpeg, result.failure_type)

        title = f"Print Failure: {result.human_failure_type()}"
        msg_parts = [
            result.summary,
            f"File: {status.filename or 'unknown'}",
            f"Progress: {status.progress * 100:.0f}% ({status.format_duration()})",
            f"Confidence: {result.confidence * 100:.0f}%",
        ]
        self._safe_notify(
            title=title,
            message=" | ".join(msg_parts),
            priority="high",
            tags=["warning", "rotating_light", "printer"],
            snapshot_jpeg=snapshot_jpeg,
            filename="print-failure.jpg",
            include_pause=True,
        )
        self._session.last_failure_alert_at = now
        self._session.alerts_sent += 1
        return True

    def _notify_complete(self, status: PrinterStatus) -> None:
        if self.cfg.completion_snapshot_delay_seconds > 0:
            self._sleep(float(self.cfg.completion_snapshot_delay_seconds))
        snapshot = self._try_snapshot()
        filament_m = status.filament_used_mm / 1000.0
        parts = [
            f"{self.cfg.printer_name} finished {status.filename or 'print'}",
            f"Duration: {status.format_duration()}",
        ]
        if filament_m > 0:
            parts.append(f"Filament: {filament_m:.2f}m")
        summary = " | ".join(parts)
        self._safe_notify(
            title=f"Print Finished: {status.filename or self.cfg.printer_name}",
            message=summary,
            priority="default",
            tags=["white_check_mark", "tada", "printer"],
            snapshot_jpeg=snapshot,
            filename="print-complete.jpg",
            include_pause=False,
        )
        self._record_history(
            event="print_complete",
            status_obj=status,
            model="",
            verdict_status="complete",
            failure_type="none",
            confidence=1.0,
            summary=summary,
            alert_sent=True,
            current_jpeg=snapshot,
        )

    def _notify_printer_error(self, status: PrinterStatus) -> None:
        snapshot = self._try_snapshot()
        err_msg = status.message or "Klipper reported an error state"
        summary = f"{err_msg} | File: {status.filename or 'unknown'} | Progress: {status.progress * 100:.0f}%"
        self._safe_notify(
            title=f"Printer Error: {self.cfg.printer_name}",
            message=summary,
            priority="urgent",
            tags=["x", "rotating_light", "printer"],
            snapshot_jpeg=snapshot,
            filename="printer-error.jpg",
            include_pause=False,
        )
        self._record_history(
            event="printer_error",
            status_obj=status,
            model="",
            verdict_status="error",
            failure_type="other",
            confidence=1.0,
            summary=summary,
            alert_sent=True,
            current_jpeg=snapshot,
        )

    def get_status_payload(self) -> dict[str, object]:
        st = self._last_status
        layer_str = ""
        if st and st.current_layer is not None:
            layer_str = f"{st.current_layer}/{st.total_layer}" if st.total_layer else str(st.current_layer)
        return {
            "printer_name": self.cfg.printer_name,
            "printer_host": self._current_host,
            "fluidd_url": getattr(self.notifier, "fluidd_url", self.cfg.fluidd_url),
            "ollama_model": self.cfg.ollama_model,
            "online": bool(self._printer_online),
            "printer_state": st.state if st else "unknown",
            "filename": st.filename if st else "",
            "progress": st.progress if st else 0.0,
            "elapsed": st.format_duration() if st else "—",
            "layer": layer_str,
            "z_pos": round(st.z_pos, 2) if (st and st.z_pos is not None) else None,
            "nozzle_temp": f"{st.extruder_temp:.0f}/{st.extruder_target:.0f}°C" if st else "—",
            "bed_temp": f"{st.bed_temp:.0f}/{st.bed_target:.0f}°C" if st else "—",
            "strikes": self._session.consecutive_strikes if self._session else 0,
            "strikes_required": self.cfg.failure_strikes_required,
        }

    def run_manual_vision_check(self) -> dict[str, object]:
        """Trigger an immediate vision check (used by the Web UI button)."""
        status = self.moonraker.get_status()
        self._last_status = status
        self._printer_online = True
        current_jpeg = self.moonraker.get_snapshot()
        ref_jpeg = None
        if self._session is not None and self.cfg.compare_previous_frame:
            ref_jpeg = self._session.last_ok_jpeg or self._session.baseline_jpeg

        t0 = self._clock()
        result = self.vision.analyze(current_jpeg, status=status, reference_jpeg=ref_jpeg)
        duration_ms = int(max(self._clock() - t0, 0.0) * 1000)

        LOG.info(
            "Manual vision check [%s] (%.1fs): status=%s type=%s conf=%.2f — %s",
            status.filename or "idle",
            duration_ms / 1000.0,
            result.status,
            result.failure_type,
            result.confidence,
            result.summary,
        )
        entry = self._record_history(
            event="manual_check",
            status_obj=status,
            model=result.model,
            verdict_status=result.status,
            failure_type=result.failure_type,
            confidence=result.confidence,
            summary=result.summary,
            raw_response=result.raw_response,
            duration_ms=duration_ms,
            strikes=self._session.consecutive_strikes if self._session else 0,
            alert_sent=False,
            current_jpeg=current_jpeg,
            reference_jpeg=ref_jpeg,
        )
        return entry.to_dict() if entry is not None else {
            "status": result.status,
            "failure_type": result.failure_type,
            "confidence": result.confidence,
            "summary": result.summary,
            "duration_ms": duration_ms,
        }

    def _record_history(
        self,
        *,
        event: str,
        status_obj: PrinterStatus,
        model: str,
        verdict_status: str,
        failure_type: str,
        confidence: float,
        summary: str,
        raw_response: str = "",
        duration_ms: int = 0,
        strikes: int = 0,
        alert_sent: bool = False,
        current_jpeg: bytes | None = None,
        reference_jpeg: bytes | None = None,
    ):
        if self.history is None:
            return None
        layer_str = ""
        if status_obj.current_layer is not None:
            layer_str = (
                f"{status_obj.current_layer}/{status_obj.total_layer}"
                if status_obj.total_layer
                else str(status_obj.current_layer)
            )
        try:
            return self.history.record(
                event=event,
                filename=status_obj.filename,
                printer_state=status_obj.state,
                progress=status_obj.progress,
                elapsed=status_obj.format_duration(),
                layer=layer_str,
                z_pos=status_obj.z_pos,
                nozzle_temp=f"{status_obj.extruder_temp:.0f}/{status_obj.extruder_target:.0f}°C",
                bed_temp=f"{status_obj.bed_temp:.0f}/{status_obj.bed_target:.0f}°C",
                model=model,
                status=verdict_status,
                failure_type=failure_type,
                confidence=confidence,
                summary=summary,
                raw_response=raw_response,
                duration_ms=duration_ms,
                strikes=strikes,
                strikes_required=self.cfg.failure_strikes_required,
                alert_sent=alert_sent,
                current_jpeg=current_jpeg,
                reference_jpeg=reference_jpeg,
            )
        except OSError as exc:
            LOG.warning("Failed to write check history: %s", exc)
            return None

    def _maybe_rediscover(self, now: float, *, immediate: bool = False) -> bool:
        if not self.cfg.auto_discover:
            return False
        if not immediate and self._offline_polls < 3:
            return False
        if (
            self._last_discovery_at > 0.0
            and (now - self._last_discovery_at) < self.cfg.rediscovery_cooldown_seconds
        ):
            return False

        self._last_discovery_at = now
        port = getattr(self.moonraker, "moonraker_port", 7125)
        found = self._discover(
            current_host=self._current_host,
            moonraker_port=port,
            expected_hostname=self._learned_hostname,
            printer_mac=self.cfg.printer_mac,
        )
        if not found:
            return False

        new_ip, method = found
        if new_ip != self._current_host:
            old_host = self._current_host
            self._current_host = new_ip
            if hasattr(self.moonraker, "update_host"):
                self.moonraker.update_host(new_ip)
            if hasattr(self.notifier, "update_printer_host"):
                self.notifier.update_printer_host(new_ip)
            LOG.info(
                "Rediscovered printer %s at new IP %s (was %s) via %s",
                self._learned_hostname or self.cfg.printer_name,
                new_ip,
                old_host,
                method,
            )
        else:
            LOG.info("Printer responded again at %s via %s", new_ip, method)
        self._offline_polls = 0
        return True

    def _try_snapshot(self) -> bytes | None:
        try:
            return self.moonraker.get_snapshot()
        except MoonrakerError as exc:
            LOG.warning("Could not capture camera snapshot: %s", exc)
            return None

    def _safe_notify(self, **kwargs) -> None:
        try:
            self.notifier.send(**kwargs)
        except NotifyError as exc:
            LOG.error("Failed to send ntfy notification: %s", exc)

    def _save_debug_snapshot(self, jpeg: bytes, tag: str) -> None:
        if not self.cfg.save_failure_snapshots_dir:
            return
        try:
            out_dir = Path(self.cfg.save_failure_snapshots_dir).expanduser()
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            out_path = out_dir / f"{ts}_{tag}.jpg"
            out_path.write_bytes(jpeg)
            LOG.info("Saved failure snapshot to %s", out_path)
        except OSError as exc:
            LOG.warning("Could not save failure snapshot: %s", exc)
