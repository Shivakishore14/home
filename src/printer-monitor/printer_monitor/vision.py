"""Local Ollama Vision LLM analyzer for 3D print failure detection."""

from __future__ import annotations

import base64
import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .moonraker import PrinterStatus

LOG = logging.getLogger(__name__)

VALID_STATUSES = {"ok", "warning", "failed"}
VALID_FAILURE_TYPES = {
    "none",
    "spaghetti",
    "nozzle_blob",
    "detached_or_fallen",
    "air_printing",
    "warping_or_shift",
    "other",
}

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "warning", "failed"]},
        "failure_type": {
            "type": "string",
            "enum": [
                "none",
                "spaghetti",
                "nozzle_blob",
                "detached_or_fallen",
                "air_printing",
                "warping_or_shift",
                "other",
            ],
        },
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "summary": {"type": "string"},
    },
    "required": ["status", "failure_type", "confidence", "summary"],
}

SYSTEM_PROMPT = """\
You are a conservative, accurate 3D print failure inspector watching a side-profile camera \
on an FDM 3D printer (Creality Ender-3 V3 KE).

Default to status="ok" and failure_type="none" unless you see CLEAR, UNMISTAKABLE visual \
evidence of an active print failure.

Normal printer hardware you MUST IGNORE (these are NOT failures):
- The black square/rectangular toolhead fan shroud and heatsink.
- The small black cylindrical CR-Touch auto-leveling probe (often glowing purple/blue) \
mounted directly to the right of the nozzle.
- The black bed heater cable clamp and braided wire sleeve attached to the back edge of \
the build plate.
- Everything in the static background behind the printer (paper bags, cables, spools, \
metal lead screws, gantry uprights, desk clutter).

Failure modes to detect (set status="failed" ONLY when clearly visible on the build plate \
or extruded filament):
1. spaghetti: Loose tangled strands, bird's-nest filament, or messy extruded loops on/around the bed or print.
2. nozzle_blob: An obvious abnormal mass/ball of melted filament stuck around the nozzle tip (NOT the black fan shroud or CR-Touch probe).
3. detached_or_fallen: The printed object has clearly come unstuck from the build plate, tipped over, is being dragged sideways, or fell off the bed.
4. air_printing: The nozzle is actively extruding in mid-air well above the bed/part with nothing underneath it (only flag when telemetry shows significant progress/Z height).
5. warping_or_shift: Severe corner lifting/curling off the bed, collapsed supports, or a major horizontal layer shift.
6. other: Any other obvious catastrophic print defect.

Additional rules:
- If two images are provided, Image 1 is an EARLIER frame from the same print and Image 2 is the CURRENT live frame. If the two images look identical or show normal upward growth with no tangled plastic, detached part, or blob, return status="ok", failure_type="none".
- Minor wisps, tiny stringing hairs, motion blur of the moving head, or normal infill/support geometry are NOT failures ("ok").
- If uncertain, return status="ok" or status="warning" with confidence <= 0.5 rather than "failed".
- Keep "summary" concise (1 short sentence, under 140 chars) describing what you actually see on the build plate and nozzle.

Respond ONLY with valid JSON matching the requested schema.
"""


class VisionError(RuntimeError):
    """Raised when Ollama inference fails."""


@dataclass(frozen=True)
class VisionResult:
    status: str  # ok | warning | failed
    failure_type: str
    confidence: float
    summary: str
    model: str
    raw_response: str = ""

    def is_failure(self, confidence_threshold: float) -> bool:
        return self.status == "failed" and self.confidence >= confidence_threshold

    def human_failure_type(self) -> str:
        labels = {
            "none": "None",
            "spaghetti": "Spaghetti / Loose Filament",
            "nozzle_blob": "Nozzle Blob / Clump",
            "detached_or_fallen": "Detached or Fallen Print",
            "air_printing": "Air Printing",
            "warping_or_shift": "Severe Warping / Layer Shift",
            "other": "Print Defect",
        }
        return labels.get(self.failure_type, self.failure_type)


class OllamaVisionAnalyzer:
    """Calls local Ollama /api/chat with structured JSON output."""

    def __init__(
        self,
        ollama_url: str,
        model: str,
        keep_alive: str = "2m",
        timeout: int = 120,
        compare_previous_frame: bool = True,
    ) -> None:
        self.ollama_url = ollama_url.rstrip("/")
        self.model = model
        self.keep_alive = keep_alive
        self.timeout = timeout
        self.compare_previous_frame = compare_previous_frame

    def analyze(
        self,
        current_jpeg: bytes,
        status: PrinterStatus | None = None,
        reference_jpeg: bytes | None = None,
    ) -> VisionResult:
        use_ref = self.compare_previous_frame and reference_jpeg is not None
        images: list[str] = []
        if use_ref and reference_jpeg is not None:
            images.append(base64.b64encode(reference_jpeg).decode("ascii"))
        images.append(base64.b64encode(current_jpeg).decode("ascii"))

        user_prompt = self._build_user_prompt(status, has_reference=use_ref)

        try:
            raw_content = self._call_ollama(user_prompt, images, use_schema=True)
        except VisionError as exc:
            # Graceful fallbacks: some models only accept 1 image, or older Ollama
            # versions reject JSON-schema `format` objects.
            err_lower = str(exc).lower()
            if use_ref and ("image" in err_lower or "400" in err_lower):
                LOG.warning("Multi-image call rejected by Ollama; retrying with current frame only")
                user_prompt = self._build_user_prompt(status, has_reference=False)
                raw_content = self._call_ollama(user_prompt, [images[-1]], use_schema=True)
            elif "format" in err_lower or "400" in err_lower:
                LOG.warning("Schema format rejected by Ollama; retrying with format='json'")
                raw_content = self._call_ollama(user_prompt, images, use_schema=False)
            else:
                raise

        return parse_vision_response(raw_content, model=self.model)

    def _build_user_prompt(self, status: PrinterStatus | None, has_reference: bool) -> str:
        lines: list[str] = []
        if has_reference:
            lines.append(
                "Image 1 is an earlier reference frame from this print. "
                "Image 2 is the CURRENT live frame to evaluate."
            )
        else:
            lines.append("Inspect this CURRENT live frame from the 3D printer camera.")

        if status is not None:
            lines.append(f"Printer telemetry: {status.telemetry_summary()}")
        lines.append(
            "Evaluate the CURRENT frame for print failures (spaghetti, nozzle blob, "
            "detached/moved/fallen print, air printing, severe warping/shift). Return JSON only."
        )
        return "\n".join(lines)

    def _call_ollama(self, user_prompt: str, images_b64: list[str], use_schema: bool) -> str:
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "keep_alive": self.keep_alive,
            "format": RESPONSE_SCHEMA if use_schema else "json",
            "options": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt, "images": images_b64},
            ],
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.ollama_url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise VisionError(f"Ollama HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise VisionError(f"Ollama request failed ({self.ollama_url}): {exc}") from exc
        except json.JSONDecodeError as exc:
            raise VisionError(f"Invalid JSON envelope from Ollama: {exc}") from exc

        content = resp_data.get("message", {}).get("content", "")
        if not content:
            raise VisionError(f"Ollama returned empty message content: {resp_data}")
        return str(content)


def parse_vision_response(raw_content: str, model: str = "") -> VisionResult:
    """Parse and normalize JSON returned by the vision model."""
    text = raw_content.strip()
    # Strip markdown code fences if a model wraps its JSON despite format="json"
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise VisionError(f"Vision model did not return valid JSON: {raw_content[:200]}")
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise VisionError(f"Malformed JSON from vision model: {raw_content[:200]}") from exc

    if not isinstance(parsed, dict):
        raise VisionError(f"Expected JSON object from vision model, got {type(parsed).__name__}")

    status = str(parsed.get("status", "ok")).strip().lower()
    if status not in VALID_STATUSES:
        status = "warning" if "fail" in status or "warn" in status else "ok"

    failure_type = str(parsed.get("failure_type", "none")).strip().lower()
    if failure_type not in VALID_FAILURE_TYPES:
        failure_type = "other" if status == "failed" else "none"

    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    summary = str(parsed.get("summary", "")).strip() or "No details provided."
    summary = " ".join(summary.split())  # collapse any newlines for headers/logs

    return VisionResult(
        status=status,
        failure_type=failure_type,
        confidence=confidence,
        summary=summary,
        model=model,
        raw_response=raw_content,
    )
