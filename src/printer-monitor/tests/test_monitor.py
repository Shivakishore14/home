"""Unit tests for printer_monitor."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

# Allow running directly via `python3 -m unittest discover -s src/printer-monitor/tests`
PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from printer_monitor.config import Config, parse_env_file
from printer_monitor.discovery import (
    normalize_mac,
    parse_arp_output,
    parse_dns_sd_output,
    replace_url_host,
)
from printer_monitor.history import CheckHistory
from printer_monitor.monitor import PrintMonitor
from printer_monitor.moonraker import MoonrakerError, PrinterStatus
from printer_monitor.notifier import NtfyNotifier, NotifyError
from printer_monitor.vision import VisionError, VisionResult, parse_vision_response
from printer_monitor.webui import WebUIServer

FAKE_JPEG_1 = b"\xff\xd8\xff\xe0" + b"\x00" * 120 + b"\xff\xd9"
FAKE_JPEG_2 = b"\xff\xd8\xff\xe0" + b"\x11" * 120 + b"\xff\xd9"


def make_status(
    state: str = "printing",
    filename: str = "benchy.gcode",
    progress: float = 0.25,
    print_duration: float = 600.0,
    extruder_temp: float = 210.0,
    extruder_target: float = 210.0,
    bed_temp: float = 60.0,
    bed_target: float = 60.0,
    message: str = "",
) -> PrinterStatus:
    return PrinterStatus(
        state=state,
        filename=filename,
        message=message,
        progress=progress,
        print_duration=print_duration,
        total_duration=print_duration + 30.0,
        filament_used_mm=1450.0,
        current_layer=12,
        total_layer=100,
        z_pos=2.4,
        extruder_temp=extruder_temp,
        extruder_target=extruder_target,
        bed_temp=bed_temp,
        bed_target=bed_target,
    )


def make_config(**overrides) -> Config:
    base = dict(
        printer_name="Ender-3 V3 KE",
        printer_host="192.168.1.100",
        printer_hostname="PrinterHost-0001",
        printer_mac="aa:bb:cc:00:11:22",
        auto_discover=False,
        rediscovery_cooldown_seconds=60,
        moonraker_url="http://192.168.1.100:7125",
        snapshot_url="http://192.168.1.100:8080/?action=snapshot",
        fluidd_url="http://192.168.1.100:4408",
        ollama_url="http://127.0.0.1:11434",
        ollama_model="qwen2.5vl:7b",
        ollama_keep_alive="2m",
        ollama_timeout_seconds=120,
        compare_previous_frame=True,
        ntfy_url="https://ntfy.example.com",
        ntfy_topic="3d-printer",
        ntfy_token="tk_secret",
        ntfy_user="",
        ntfy_password="",
        ntfy_include_pause_action=True,
        poll_interval_seconds=5,
        offline_poll_interval_seconds=15,
        vision_check_interval_seconds=90,
        vision_recheck_interval_seconds=25,
        vision_grace_seconds=180,
        vision_min_progress=0.05,
        confidence_threshold=0.70,
        failure_strikes_required=2,
        alert_cooldown_seconds=600,
        completion_snapshot_delay_seconds=0,
        notify_on_start=False,
        log_level="WARNING",
        save_failure_snapshots_dir="",
        history_dir="",
        history_max_entries=120,
        web_host="127.0.0.1",
        web_port=0,
        public_web_url="",
    )
    base.update(overrides)
    return Config(**base)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeMoonraker:
    def __init__(self) -> None:
        self.status: PrinterStatus | Exception = make_status(state="standby")
        self.snapshot: bytes | Exception = FAKE_JPEG_1
        self.moonraker_url = "http://192.168.1.100:7125"
        self.snapshot_url = "http://192.168.1.100:8080/?action=snapshot"
        self.moonraker_port = 7125
        self.updated_hosts: list[str] = []

    def get_status(self) -> PrinterStatus:
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def get_snapshot(self) -> bytes:
        if isinstance(self.snapshot, Exception):
            raise self.snapshot
        return self.snapshot

    def update_host(self, new_host: str) -> None:
        self.updated_hosts.append(new_host)
        self.moonraker_url = replace_url_host(self.moonraker_url, new_host)
        self.snapshot_url = replace_url_host(self.snapshot_url, new_host)


class FakeVision:
    def __init__(self) -> None:
        self.results: list[VisionResult | Exception] = []
        self.calls: list[dict] = []

    def analyze(self, current_jpeg: bytes, status=None, reference_jpeg=None) -> VisionResult:
        self.calls.append(
            {
                "current_jpeg": current_jpeg,
                "reference_jpeg": reference_jpeg,
                "status": status,
            }
        )
        if not self.results:
            return VisionResult("ok", "none", 0.95, "Looks clean.", "test-model")
        nxt = self.results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fluidd_url = "http://192.168.1.100:4409"
        self.updated_hosts: list[str] = []

    def send(self, title: str, message: str, **kwargs) -> None:
        self.sent.append({"title": title, "message": message, **kwargs})

    def update_printer_host(self, new_host: str) -> None:
        self.updated_hosts.append(new_host)
        self.fluidd_url = replace_url_host(self.fluidd_url, new_host)


class TestVisionParsing(unittest.TestCase):
    def test_parses_clean_json(self) -> None:
        raw = '{"status":"failed","failure_type":"nozzle_blob","confidence":0.92,"summary":"Large plastic blob around nozzle."}'
        res = parse_vision_response(raw, model="qwen2.5vl:7b")
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.failure_type, "nozzle_blob")
        self.assertAlmostEqual(res.confidence, 0.92)
        self.assertTrue(res.is_failure(0.70))

    def test_parses_markdown_fenced_json(self) -> None:
        raw = '```json\n{"status": "ok", "failure_type": "none", "confidence": 0.88, "summary": "Layers look smooth."}\n```'
        res = parse_vision_response(raw)
        self.assertEqual(res.status, "ok")
        self.assertFalse(res.is_failure(0.70))

    def test_clamps_confidence_and_normalizes_unknown_type(self) -> None:
        raw = '{"status":"failed","failure_type":"melted_alien","confidence":1.7,"summary":"Weird\\nmultiline"}'
        res = parse_vision_response(raw)
        self.assertEqual(res.failure_type, "other")
        self.assertEqual(res.confidence, 1.0)
        self.assertEqual(res.summary, "Weird multiline")

    def test_raises_on_non_json(self) -> None:
        with self.assertRaises(VisionError):
            parse_vision_response("Sorry, I cannot inspect that image.")


class TestConfigParsing(unittest.TestCase):
    def test_env_file_parsing_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "monitor.env"
            env_path.write_text(
                '# comment\nPRINTER_HOST=192.168.1.99\nNTFY_URL="https://ntfy.test"\nNTFY_TOPIC=prints\n',
                encoding="utf-8",
            )
            parsed = parse_env_file(env_path)
            self.assertEqual(parsed["PRINTER_HOST"], "192.168.1.99")
            self.assertEqual(parsed["NTFY_URL"], "https://ntfy.test")

            with patch.dict(os.environ, {"PRINTER_HOST": "192.168.1.100"}, clear=False):
                cfg = Config.load(env_path)
                self.assertEqual(cfg.printer_host, "192.168.1.100")
                self.assertEqual(cfg.ntfy_url, "https://ntfy.test")
                self.assertEqual(cfg.ntfy_topic, "prints")


class TestPrintMonitorStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.moonraker = FakeMoonraker()
        self.vision = FakeVision()
        self.notifier = FakeNotifier()
        self.cfg = make_config()
        self.monitor = PrintMonitor(
            self.cfg,
            self.moonraker,
            self.vision,
            self.notifier,
            clock=self.clock,
            sleeper=lambda _: None,
        )

    def test_print_finished_sends_snapshot_notification(self) -> None:
        self.moonraker.status = make_status(state="standby")
        self.monitor.step()
        self.assertEqual(len(self.notifier.sent), 0)

        self.moonraker.status = make_status(state="printing", progress=0.01, print_duration=10.0)
        self.monitor.step()
        self.assertEqual(len(self.notifier.sent), 0)

        self.moonraker.status = make_status(state="complete", progress=1.0, print_duration=3720.0)
        self.monitor.step()

        self.assertEqual(len(self.notifier.sent), 1)
        alert = self.notifier.sent[0]
        self.assertIn("Print Finished", alert["title"])
        self.assertIn("benchy.gcode", alert["title"])
        self.assertEqual(alert["snapshot_jpeg"], FAKE_JPEG_1)
        self.assertFalse(alert["include_pause"])

    def test_klipper_error_notifies_immediately(self) -> None:
        self.moonraker.status = make_status(state="printing", progress=0.01, print_duration=10.0)
        self.monitor.step()

        self.moonraker.status = make_status(state="error", message="Heater extruder not heating")
        self.monitor.step()

        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(self.notifier.sent[0]["priority"], "urgent")
        self.assertIn("Heater extruder not heating", self.notifier.sent[0]["message"])

    def test_warmup_and_heating_skip_vision(self) -> None:
        # Heating -> skip
        self.moonraker.status = make_status(
            state="printing", progress=0.0, print_duration=500.0, extruder_temp=120.0, extruder_target=210.0
        )
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 0)

        # Heated, but inside grace period (both duration < 180s and progress < 5%) -> skip
        self.moonraker.status = make_status(
            state="printing", progress=0.01, print_duration=60.0, extruder_temp=210.0, extruder_target=210.0
        )
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 0)

        # Past grace period -> runs vision
        self.moonraker.status = make_status(state="printing", progress=0.10, print_duration=240.0)
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 1)

    def test_two_strikes_fast_recheck_and_cooldown(self) -> None:
        self.moonraker.status = make_status(state="printing", progress=0.20, print_duration=400.0)
        self.vision.results = [
            VisionResult("ok", "none", 0.95, "Normal print.", "m"),
            VisionResult("failed", "detached_or_fallen", 0.88, "Part detached from bed.", "m"),
            VisionResult("failed", "detached_or_fallen", 0.93, "Part clearly fallen off bed.", "m"),
            VisionResult("failed", "detached_or_fallen", 0.95, "Still fallen.", "m"),
        ]

        # Check 1: healthy -> sets last_ok_jpeg
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 1)
        self.assertEqual(len(self.notifier.sent), 0)

        # Advance 90s -> Check 2: 1st strike (no alert yet!)
        self.clock.advance(90)
        self.moonraker.snapshot = FAKE_JPEG_2
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 2)
        self.assertEqual(self.vision.calls[1]["reference_jpeg"], FAKE_JPEG_1)
        self.assertEqual(len(self.notifier.sent), 0)

        # Only 10s later -> still waiting for fast re-check (25s)
        self.clock.advance(10)
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 2)

        # 15s more (total 25s since strike 1) -> Check 3: 2nd strike -> ALERT!
        self.clock.advance(15)
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 3)
        # Reference frame is still the last healthy frame, NOT the failing frame!
        self.assertEqual(self.vision.calls[2]["reference_jpeg"], FAKE_JPEG_1)
        self.assertEqual(len(self.notifier.sent), 1)
        alert = self.notifier.sent[0]
        self.assertIn("Detached or Fallen Print", alert["title"])
        self.assertEqual(alert["priority"], "high")
        self.assertTrue(alert["include_pause"])
        self.assertEqual(alert["snapshot_jpeg"], FAKE_JPEG_2)

        # 30s later -> 3rd strike, but suppressed by 600s cooldown
        self.clock.advance(30)
        self.monitor.step()
        self.assertEqual(len(self.vision.calls), 4)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_single_false_positive_resets_without_alert(self) -> None:
        self.moonraker.status = make_status(state="printing", progress=0.20, print_duration=400.0)
        self.vision.results = [
            VisionResult("failed", "spaghetti", 0.80, "Maybe loose strand.", "m"),
            VisionResult("ok", "none", 0.94, "Print is clean.", "m"),
        ]

        self.monitor.step()
        self.assertEqual(len(self.notifier.sent), 0)

        self.clock.advance(25)
        self.monitor.step()
        self.assertEqual(len(self.notifier.sent), 0)
        self.assertEqual(self.monitor._session.consecutive_strikes, 0)

    def test_offline_printer_backs_off_cleanly(self) -> None:
        self.moonraker.status = MoonrakerError("connection refused")
        delay = self.monitor.step()
        self.assertEqual(delay, 15.0)
        self.assertEqual(len(self.notifier.sent), 0)


class TestNtfyNotifier(unittest.TestCase):
    def test_headers_include_auth_fluidd_and_pause_action(self) -> None:
        notifier = NtfyNotifier(
            ntfy_url="https://ntfy.example.com",
            topic="3d-printer",
            token="tk_abc123",
            fluidd_url="http://192.168.1.100:4408",
            moonraker_url="http://192.168.1.100:7125",
            include_pause_action=True,
        )
        captured: list[tuple] = []

        def fake_req(method, url, data, headers):
            captured.append((method, url, data, headers))

        notifier._request = fake_req  # type: ignore[method-assign]
        notifier.send(
            title="Print Failure: Nozzle Blob",
            message="Blob on nozzle\nline 2",
            priority="high",
            tags=["warning"],
            snapshot_jpeg=FAKE_JPEG_1,
            include_pause=True,
        )

        self.assertEqual(len(captured), 1)
        method, url, data, headers = captured[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(url, "https://ntfy.example.com/3d-printer")
        self.assertEqual(data, FAKE_JPEG_1)
        self.assertEqual(headers["Authorization"], "Bearer tk_abc123")
        self.assertEqual(headers["Message"], "Blob on nozzle line 2")
        self.assertIn("Open Fluidd", headers["Actions"])
        self.assertIn("Pause Print", headers["Actions"])
        self.assertIn("/printer/print/pause", headers["Actions"])

    def test_public_web_url_overrides_notification_link_and_pause_proxy(self) -> None:
        notifier = NtfyNotifier(
            ntfy_url="https://ntfy.example.com",
            topic="3d-printer",
            fluidd_url="http://192.168.1.100:4409",
            moonraker_url="http://192.168.1.100:7125",
            public_web_url="http://mac-mini.ts.net:8195",
            include_pause_action=True,
        )
        captured: list[tuple] = []
        notifier._request = lambda method, url, data, headers: captured.append((method, url, data, headers))  # type: ignore[method-assign]
        notifier.send(title="Fail", message="Blob", include_pause=True)
        _, _, _, headers = captured[0]
        self.assertEqual(headers["Click"], "http://mac-mini.ts.net:8195")
        self.assertIn("view, Open Monitor, http://mac-mini.ts.net:8195", headers["Actions"])
        self.assertIn("http, Pause Print, http://mac-mini.ts.net:8195/api/printer/pause, method=POST", headers["Actions"])

    def test_attachment_failure_falls_back_to_text_post(self) -> None:
        notifier = NtfyNotifier(ntfy_url="https://ntfy.example.com", topic="3d-printer")
        calls: list[str] = []

        def fake_req(method, url, data, headers):
            calls.append(method)
            if method == "PUT":
                raise NotifyError("413 entity too large")

        notifier._request = fake_req  # type: ignore[method-assign]
        notifier.send(title="Done", message="Finished!", snapshot_jpeg=FAKE_JPEG_1)
        self.assertEqual(calls, ["PUT", "POST"])


class TestHistoryAndWebUI(unittest.TestCase):
    def test_history_prunes_oldest_entries_and_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_dir = Path(tmp) / "history"
            hist = CheckHistory(hist_dir, max_entries=3)
            ids = []
            for i in range(5):
                e = hist.record(
                    event="vision_check",
                    filename="cube.gcode",
                    printer_state="printing",
                    progress=0.1 * (i + 1),
                    elapsed="10m",
                    layer="10/100",
                    z_pos=2.0,
                    nozzle_temp="210/210°C",
                    bed_temp="60/60°C",
                    model="qwen2.5vl:3b",
                    status="failed" if i == 4 else "ok",
                    failure_type="spaghetti" if i == 4 else "none",
                    confidence=0.9,
                    summary=f"Check {i}",
                    alert_sent=(i == 4),
                    current_jpeg=FAKE_JPEG_1,
                    reference_jpeg=FAKE_JPEG_2,
                )
                ids.append(e.id)

            entries = hist.list_entries()
            self.assertEqual(len(entries), 3)
            # Newest first
            self.assertEqual(entries[0]["id"], ids[-1])
            self.assertEqual(entries[-1]["id"], ids[2])
            # Oldest images pruned
            self.assertIsNone(hist.get_image_bytes(f"{ids[0]}.jpg"))
            self.assertEqual(hist.get_image_bytes(f"{ids[-1]}.jpg"), FAKE_JPEG_1)
            self.assertEqual(hist.get_image_bytes(f"{ids[-1]}_ref.jpg"), FAKE_JPEG_2)
            # Path traversal blocked
            self.assertIsNone(hist.get_image_bytes("../secret.jpg"))
            self.assertIsNone(hist.get_image_bytes("foo/bar.jpg"))
            # Alert filter works
            self.assertEqual(len(hist.list_entries(status_filter="alerts")), 1)

    def test_webui_endpoints_and_manual_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist = CheckHistory(Path(tmp) / "history", max_entries=10)
            moonraker = FakeMoonraker()
            moonraker.status = make_status(state="printing", filename="cube.gcode", progress=0.42)
            vision = FakeVision()
            vision.results = [VisionResult("ok", "none", 0.96, "Clean layers.", "qwen2.5vl:3b", '{"status":"ok"}')]
            notifier = FakeNotifier()
            monitor = PrintMonitor(make_config(), moonraker, vision, notifier, history=hist)

            called_actions: list[str] = []
            server = WebUIServer(
                host="127.0.0.1",
                port=0,
                history=hist,
                get_status_payload=monitor.get_status_payload,
                get_live_snapshot=moonraker.get_snapshot,
                trigger_manual_check=monitor.run_manual_vision_check,
                printer_actions={
                    "pause": lambda: (called_actions.append("pause") or {"result": "ok"}),
                    "emergency-stop": lambda: (called_actions.append("emergency-stop") or {"result": "ok"}),
                },
            )
            server.start()
            base = f"http://127.0.0.1:{server.port}"
            try:
                # Dashboard HTML
                with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("3D Printer Monitor", html)

                # Trigger manual vision check via POST
                req = urllib.request.Request(f"{base}/api/check-now", method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    created = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(created["status"], "ok")
                    self.assertEqual(created["event"], "manual_check")
                    img_name = created["image"]
                    self.assertTrue(img_name.endswith(".jpg"))

                # History lists the recorded check
                with urllib.request.urlopen(f"{base}/api/history", timeout=5) as r:
                    hist_data = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(len(hist_data["entries"]), 1)

                # Image endpoint serves saved JPEG
                with urllib.request.urlopen(f"{base}/api/images/{img_name}", timeout=5) as r:
                    self.assertEqual(r.read(), FAKE_JPEG_1)

                # Live snapshot proxy works
                with urllib.request.urlopen(f"{base}/api/live-snapshot", timeout=5) as r:
                    self.assertEqual(r.read(), FAKE_JPEG_1)

                # Status reflects active print
                with urllib.request.urlopen(f"{base}/api/status", timeout=5) as r:
                    st = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(st["filename"], "cube.gcode")
                    self.assertTrue(st["online"])

                # Printer control actions proxy cleanly
                for act in ("pause", "emergency-stop"):
                    req = urllib.request.Request(f"{base}/api/printer/{act}", method="POST")
                    with urllib.request.urlopen(req, timeout=5) as r:
                        body = json.loads(r.read().decode("utf-8"))
                        self.assertTrue(body["ok"])
                        self.assertEqual(body["action"], act)
                self.assertEqual(called_actions, ["pause", "emergency-stop"])
            finally:
                server.stop()


class TestDiscoveryAndFailover(unittest.TestCase):
    def test_mac_normalization_and_arp_mdns_parsing(self) -> None:
        self.assertEqual(normalize_mac("aa:bb:cc:0:11:22"), "aa:bb:cc:00:11:22")
        self.assertEqual(normalize_mac("AA-BB-CC-00-11-22"), "aa:bb:cc:00:11:22")

        arp_out = "? (192.168.1.1) at 11:22:33:44:55:66 on en1\n? (192.168.1.42) at aa:bb:cc:0:11:22 on en1 ifscope [ethernet]\n"
        self.assertEqual(parse_arp_output(arp_out, "aa:bb:cc:00:11:22"), "192.168.1.42")

        dns_sd_out = "17:20:09.802  Add  2  14  PrinterHost-0001.local.  192.168.1.42  10\n"
        self.assertEqual(parse_dns_sd_output(dns_sd_out), "192.168.1.42")

        self.assertEqual(
            replace_url_host("http://192.168.1.100:8080/?action=snapshot", "192.168.1.42"),
            "http://192.168.1.42:8080/?action=snapshot",
        )

    def test_monitor_rediscovers_printer_ip_after_offline_polls(self) -> None:
        clock = FakeClock()
        moonraker = FakeMoonraker()
        vision = FakeVision()
        notifier = FakeNotifier()
        cfg = make_config(auto_discover=True, rediscovery_cooldown_seconds=60)

        calls: list[dict] = []

        def fake_discover(**kwargs):
            calls.append(kwargs)
            return ("192.168.1.42", "mdns")

        monitor = PrintMonitor(
            cfg,
            moonraker,
            vision,
            notifier,
            discoverer=fake_discover,
            clock=clock,
            sleeper=lambda _: None,
        )

        # Online initially
        moonraker.status = make_status(state="standby")
        monitor.step()
        self.assertEqual(len(calls), 0)

        # Printer changes IP -> 2 offline polls don't trigger rediscovery yet
        moonraker.status = MoonrakerError("no route to host")
        self.assertEqual(monitor.step(), 15.0)
        self.assertEqual(monitor.step(), 15.0)
        self.assertEqual(len(calls), 0)

        # 3rd offline poll triggers rediscovery and updates host live
        self.assertEqual(monitor.step(), 1.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(moonraker.updated_hosts, ["192.168.1.42"])
        self.assertEqual(notifier.updated_hosts, ["192.168.1.42"])
        self.assertEqual(monitor.get_status_payload()["printer_host"], "192.168.1.42")
        self.assertEqual(monitor.get_status_payload()["fluidd_url"], "http://192.168.1.42:4409")


if __name__ == "__main__":
    unittest.main()
