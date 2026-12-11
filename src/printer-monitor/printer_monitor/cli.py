"""CLI entrypoint for printer-monitor."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from pathlib import Path

from .config import Config
from .discovery import discover_printer_ip
from .history import CheckHistory
from .monitor import PrintMonitor
from .moonraker import MoonrakerClient, MoonrakerError
from .notifier import NtfyNotifier, NotifyError
from .vision import OllamaVisionAnalyzer, VisionError
from .webui import WebUIServer


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def _build_clients(cfg: Config) -> tuple[MoonrakerClient, OllamaVisionAnalyzer, NtfyNotifier]:
    moonraker = MoonrakerClient(cfg.moonraker_url, cfg.snapshot_url)
    vision = OllamaVisionAnalyzer(
        ollama_url=cfg.ollama_url,
        model=cfg.ollama_model,
        keep_alive=cfg.ollama_keep_alive,
        timeout=cfg.ollama_timeout_seconds,
        compare_previous_frame=cfg.compare_previous_frame,
    )
    notifier = NtfyNotifier(
        ntfy_url=cfg.ntfy_url,
        topic=cfg.ntfy_topic,
        token=cfg.ntfy_token,
        user=cfg.ntfy_user,
        password=cfg.ntfy_password,
        fluidd_url=cfg.fluidd_url,
        moonraker_url=cfg.moonraker_url,
        public_web_url=cfg.public_web_url,
        include_pause_action=cfg.ntfy_include_pause_action,
    )
    return moonraker, vision, notifier


def cmd_check_once(cfg: Config, skip_vision: bool = False) -> int:
    moonraker, vision, _ = _build_clients(cfg)
    try:
        status = moonraker.get_status()
    except MoonrakerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Printer:  {cfg.printer_name} ({cfg.moonraker_url})")
    print(f"State:    {status.state}")
    print(f"Details:  {status.telemetry_summary()}")

    try:
        snapshot = moonraker.get_snapshot()
        print(f"Camera:   OK ({len(snapshot):,} bytes JPEG from {cfg.snapshot_url})")
    except MoonrakerError as exc:
        print(f"Camera:   ERROR ({exc})", file=sys.stderr)
        return 1

    if skip_vision:
        return 0

    print(f"Vision:   Querying Ollama ({cfg.ollama_url}, model={cfg.ollama_model})...")
    try:
        result = vision.analyze(snapshot, status=status)
    except VisionError as exc:
        print(f"Vision:   ERROR ({exc})", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "model": result.model,
                "status": result.status,
                "failure_type": result.failure_type,
                "confidence": result.confidence,
                "summary": result.summary,
            },
            indent=2,
        )
    )
    return 0


def cmd_analyze_image(cfg: Config, image_path: Path, ref_path: Path | None) -> int:
    _, vision, _ = _build_clients(cfg)
    if not image_path.is_file():
        print(f"ERROR: image not found: {image_path}", file=sys.stderr)
        return 1
    current = image_path.read_bytes()
    ref = ref_path.read_bytes() if ref_path and ref_path.is_file() else None
    try:
        result = vision.analyze(current, status=None, reference_jpeg=ref)
    except VisionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "model": result.model,
                "status": result.status,
                "failure_type": result.failure_type,
                "confidence": result.confidence,
                "summary": result.summary,
            },
            indent=2,
        )
    )
    return 0


def cmd_test_notify(cfg: Config) -> int:
    moonraker, _, notifier = _build_clients(cfg)
    if not notifier.is_configured:
        print("ERROR: NTFY_URL and NTFY_TOPIC must be set to test notifications.", file=sys.stderr)
        return 1

    snapshot: bytes | None = None
    status_line = "Printer unreachable during test"
    try:
        status = moonraker.get_status()
        status_line = f"State: {status.state} | {status.telemetry_summary()}"
    except MoonrakerError as exc:
        print(f"WARN: {exc}", file=sys.stderr)

    try:
        snapshot = moonraker.get_snapshot()
    except MoonrakerError as exc:
        print(f"WARN: could not fetch snapshot ({exc}); sending text-only test", file=sys.stderr)

    try:
        notifier.send(
            title=f"Printer Monitor Ready: {cfg.printer_name}",
            message=f"Test alert from printer-monitor | {status_line}",
            priority="default",
            tags=["white_check_mark", "printer"],
            snapshot_jpeg=snapshot,
            filename="test-snapshot.jpg",
            include_pause=False,
        )
    except NotifyError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Sent test notification to {cfg.ntfy_url}/{cfg.ntfy_topic}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="printer-monitor",
        description="Monitor Klipper/Moonraker 3D prints with local Ollama VLM + ntfy alerts.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Path to env file (default: ~/.config/printer-monitor/monitor.env)",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check-once",
        action="store_true",
        help="Check printer status, camera snapshot, and run one Ollama vision check.",
    )
    group.add_argument(
        "--check-printer",
        action="store_true",
        help="Check Moonraker status and camera snapshot only (skip Ollama).",
    )
    group.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a test ntfy notification with a live camera snapshot.",
    )
    group.add_argument(
        "--discover",
        action="store_true",
        help="Run LAN auto-rediscovery (mDNS -> ARP MAC -> /24 scan) and print the found IP.",
    )
    group.add_argument(
        "--analyze-image",
        type=Path,
        metavar="IMAGE",
        help="Run the Ollama vision analyzer on a local JPEG file.",
    )
    parser.add_argument(
        "--reference-image",
        type=Path,
        default=None,
        help="Optional earlier reference JPEG when using --analyze-image.",
    )
    args = parser.parse_args(argv)

    cfg = Config.load(args.env_file)
    _setup_logging(cfg.log_level)

    if args.check_once:
        return cmd_check_once(cfg, skip_vision=False)
    if args.check_printer:
        return cmd_check_once(cfg, skip_vision=True)
    if args.test_notify:
        return cmd_test_notify(cfg)
    if args.discover:
        found = discover_printer_ip(
            current_host=cfg.printer_host,
            expected_hostname=cfg.printer_hostname,
            printer_mac=cfg.printer_mac,
        )
        if not found:
            print("Printer not found on LAN.", file=sys.stderr)
            return 1
        ip, method = found
        print(f"Found printer at {ip} (via {method})")
        return 0
    if args.analyze_image:
        return cmd_analyze_image(cfg, args.analyze_image, args.reference_image)

    moonraker, vision, notifier = _build_clients(cfg)
    history = CheckHistory(Path(cfg.history_dir), max_entries=cfg.history_max_entries)
    monitor = PrintMonitor(cfg, moonraker, vision, notifier, history=history)

    webui: WebUIServer | None = None
    if cfg.web_port > 0:
        webui = WebUIServer(
            host=cfg.web_host,
            port=cfg.web_port,
            history=history,
            get_status_payload=monitor.get_status_payload,
            get_live_snapshot=moonraker.get_snapshot,
            trigger_manual_check=monitor.run_manual_vision_check,
            printer_actions={
                "pause": moonraker.pause_print,
                "resume": moonraker.resume_print,
                "cancel": moonraker.cancel_print,
                "emergency-stop": moonraker.emergency_stop,
            },
        )
        try:
            webui.start()
        except OSError as exc:
            logging.getLogger(__name__).error(
                "Could not start Web UI on %s:%d (%s); continuing monitor without Web UI",
                cfg.web_host,
                cfg.web_port,
                exc,
            )
            webui = None

    stopping = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stopping
        logging.getLogger(__name__).info("Received signal %s; shutting down...", signum)
        stopping = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        monitor.run_forever(stop_flag=lambda: stopping)
    finally:
        if webui is not None:
            webui.stop()
    return 0
