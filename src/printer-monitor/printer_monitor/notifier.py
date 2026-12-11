"""ntfy push notification client with JPEG snapshot attachments and action buttons."""

from __future__ import annotations

import base64
import logging
import urllib.error
import urllib.request

from .discovery import replace_url_host

LOG = logging.getLogger(__name__)


class NotifyError(RuntimeError):
    """Raised when ntfy rejects or fails a notification request."""


def _sanitize_header(value: str) -> str:
    """Keep header values single-line and safe for HTTP/1.1 headers."""
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


class NtfyNotifier:
    """Sends notifications (with optional JPEG snapshot attachment) to self-hosted ntfy."""

    def __init__(
        self,
        ntfy_url: str,
        topic: str,
        token: str = "",
        user: str = "",
        password: str = "",
        fluidd_url: str = "",
        moonraker_url: str = "",
        public_web_url: str = "",
        include_pause_action: bool = True,
        timeout: float = 15.0,
    ) -> None:
        self.ntfy_url = ntfy_url.rstrip("/")
        self.topic = topic.strip("/")
        self.token = token
        self.user = user
        self.password = password
        self.fluidd_url = fluidd_url.rstrip("/")
        self.moonraker_url = moonraker_url.rstrip("/")
        self.public_web_url = public_web_url.rstrip("/")
        self.include_pause_action = include_pause_action
        self.timeout = timeout

    @property
    def is_configured(self) -> bool:
        return bool(self.ntfy_url and self.topic)

    def update_printer_host(self, new_host: str) -> None:
        if self.fluidd_url:
            self.fluidd_url = replace_url_host(self.fluidd_url, new_host).rstrip("/")
        if self.moonraker_url:
            self.moonraker_url = replace_url_host(self.moonraker_url, new_host).rstrip("/")

    def send(
        self,
        title: str,
        message: str,
        *,
        priority: str = "default",
        tags: list[str] | None = None,
        snapshot_jpeg: bytes | None = None,
        filename: str = "printer-snapshot.jpg",
        include_pause: bool = False,
    ) -> None:
        if not self.is_configured:
            LOG.warning("ntfy not configured (NTFY_URL/NTFY_TOPIC missing); skipping alert: %s", title)
            return

        endpoint = f"{self.ntfy_url}/{self.topic}"
        headers = self._base_headers(
            title=title,
            priority=priority,
            tags=tags or [],
            include_pause=include_pause,
        )

        if snapshot_jpeg:
            # In ntfy, PUT with binary image body attaches the image and reads
            # notification body text from the Message header.
            attach_headers = dict(headers)
            attach_headers["Filename"] = filename
            attach_headers["Message"] = _sanitize_header(message)
            attach_headers["Content-Type"] = "image/jpeg"
            try:
                self._request("PUT", endpoint, data=snapshot_jpeg, headers=attach_headers)
                return
            except NotifyError as exc:
                LOG.warning("ntfy attachment upload failed (%s); falling back to text-only alert", exc)

        text_headers = dict(headers)
        text_headers["Content-Type"] = "text/plain; charset=utf-8"
        self._request("POST", endpoint, data=message.encode("utf-8"), headers=text_headers)

    def _base_headers(
        self,
        *,
        title: str,
        priority: str,
        tags: list[str],
        include_pause: bool,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "Title": _sanitize_header(title),
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = ",".join(tags)

        actions: list[str] = []
        if self.public_web_url:
            headers["Click"] = self.public_web_url
            actions.append(f"view, Open Monitor, {self.public_web_url}")
        elif self.fluidd_url:
            headers["Click"] = self.fluidd_url
            ui_label = "Open Fluidd" if ":4408" in self.fluidd_url else "Open Mainsail" if ":4409" in self.fluidd_url else "Open Printer UI"
            actions.append(f"view, {ui_label}, {self.fluidd_url}")
        if include_pause and self.include_pause_action:
            if self.public_web_url:
                actions.append(
                    f"http, Pause Print, {self.public_web_url}/api/printer/pause, method=POST"
                )
            elif self.moonraker_url:
                actions.append(
                    f"http, Pause Print, {self.moonraker_url}/printer/print/pause, method=POST"
                )
        if actions:
            headers["Actions"] = "; ".join(actions)

        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.user and self.password:
            raw = f"{self.user}:{self.password}".encode("utf-8")
            headers["Authorization"] = f"Basic {base64.b64encode(raw).decode('ascii')}"

        return headers

    def _request(self, method: str, url: str, data: bytes, headers: dict[str, str]) -> None:
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise NotifyError(f"ntfy HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NotifyError(f"ntfy request failed ({url}): {exc}") from exc
