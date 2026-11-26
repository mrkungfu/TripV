"""OpenRouter AI fallback parser for travel confirmation emails."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from server.parsers import ParseResult
from server.parsers.mime import ExtractedEmail

SYSTEM_PROMPT = """You extract travel bookings from forwarded confirmation emails into strict JSON for the tripv schema.

Return ONLY a JSON object with this exact shape:
{
  "is_booking": true/false,
  "confidence": 0.0-1.0,
  "summary": "Short human-readable summary of what was booked",
  "places": {
    "short_key": {
      "n": "City or place name",
      "r": "Region / state (optional)",
      "cc": "Country name or ISO code",
      "lat": 0.0,
      "lon": 0.0,
      "off": 0
    }
  },
  "legs": [
    {
      "mode": "flight|bus|car|train|ferry",
      "from": "place_key",
      "to": "place_key",
      "from_airport": "IATA code if flight (e.g. SEA)",
      "to_airport": "IATA code if flight (e.g. NRT)",
      "dep": "ISO-8601 with UTC offset if known, e.g. 2026-09-05T10:45:00-07:00",
      "arr": "ISO-8601 with UTC offset if known",
      "title": "SEA -> NRT or descriptive title",
      "op": "Airline + flight number or operator (e.g. DL 1070)",
      "conf": "Confirmation / PNR code",
      "seat": "Seat assignment if present",
      "phone": "Phone number if present",
      "depAddr": "Departure terminal/station/address if present",
      "arrAddr": "Arrival terminal/station/address if present",
      "det": "Important extra notes (baggage, terminal, gate, check-in rules)"
    }
  ],
  "stays": [
    {
      "place": "place_key",
      "name": "Hotel / Airbnb / lodging name",
      "addr": "Full street address",
      "phone": "Phone number",
      "conf": "Confirmation number",
      "in": "ISO-8601 check-in datetime with offset",
      "out": "ISO-8601 check-out datetime with offset",
      "det": "Door codes, check-in instructions, cancellation policy"
    }
  ],
  "events": [
    {
      "kind": "activity",
      "place": "place_key",
      "title": "Activity / tour / restaurant / ticket title",
      "start": "ISO-8601 start datetime with offset",
      "end": "ISO-8601 end datetime with offset (if known)",
      "addr": "Meeting point or venue address",
      "phone": "Phone number",
      "conf": "Booking reference / ticket code",
      "det": "Important notes"
    }
  ],
  "warnings": ["Any ambiguities, missing times, or assumed years/offsets"]
}

Rules:
- If the email is NOT a travel booking (e.g. marketing promo, newsletter, OTP), set "is_booking": false and leave arrays empty.
- Preserve exact confirmation numbers, flight numbers, airport IATA codes, addresses, and local times.
- Always include explicit UTC offsets in ISO timestamps when deducible; otherwise include a warning.
- Omit null/empty optional keys cleanly.
"""


class OpenRouterError(RuntimeError):
    pass


class OpenRouterParser:
    """Calls OpenRouter chat completions to extract tripv bookings when no dedicated parser matches."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "google/gemini-2.5-flash",
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_sec: int = 45,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _build_user_message(self, email_obj: ExtractedEmail) -> str:
        body = email_obj.best_text
        if len(body) > 16000:
            body = body[:16000] + "\n...[truncated]..."

        parts = [
            f"From: {email_obj.from_addr}",
            f"To: {email_obj.to_addr}",
            f"Date: {email_obj.email_date or ''}",
            f"Subject: {email_obj.subject}",
        ]
        if email_obj.ics_events:
            parts.append("Calendar (.ics) events attached:")
            parts.append(json.dumps(email_obj.ics_events, indent=2))
        if email_obj.attachments:
            att_list = [f"{a.filename} ({a.content_type}, kind={a.kind})" for a in email_obj.attachments]
            parts.append("Attachments: " + ", ".join(att_list))
        parts.append("\n--- EMAIL BODY ---\n" + body)
        return "\n".join(parts)

    def parse(self, email_obj: ExtractedEmail) -> ParseResult:
        if not self.configured:
            raise OpenRouterError("OPENROUTER_API_KEY is not configured.")

        payload = {
            "model": self.model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": self._build_user_message(email_obj)},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://tripv.local",
                "X-Title": "tripv-email-parser",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw_resp = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            raise OpenRouterError(f"OpenRouter HTTP {exc.code}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise OpenRouterError(f"OpenRouter network error: {exc.reason}") from exc

        try:
            content = raw_resp["choices"][0]["message"]["content"]
            parsed = _parse_json_block(content)
        except Exception as exc:
            raise OpenRouterError(f"Failed to decode OpenRouter JSON response: {exc}") from exc

        return ParseResult(
            is_booking=bool(parsed.get("is_booking", False)),
            parser_name=f"openrouter:{self.model}",
            parse_method=f"ai:{self.model}",
            needs_dedicated_parser=True,  # Always flag AI-parsed emails for future dedicated parser work
            confidence=float(parsed.get("confidence", 0.5) or 0.0),
            summary=str(parsed.get("summary", "") or ""),
            places=parsed.get("places") if isinstance(parsed.get("places"), dict) else {},
            legs=parsed.get("legs") if isinstance(parsed.get("legs"), list) else [],
            stays=parsed.get("stays") if isinstance(parsed.get("stays"), list) else [],
            events=parsed.get("events") if isinstance(parsed.get("events"), list) else [],
            warnings=parsed.get("warnings") if isinstance(parsed.get("warnings"), list) else [],
            raw_output=parsed,
        )


def _parse_json_block(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data
