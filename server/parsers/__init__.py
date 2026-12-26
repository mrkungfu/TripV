"""Pluggable email parser registry + fallback orchestration.

How to add a dedicated parser later (e.g. Delta, United, Booking.com, Airbnb):
    1. Create ``server/parsers/platforms/delta.py`` subclassing ``EmailParser``.
    2. Implement ``can_parse(self, email: ExtractedEmail) -> bool`` and
       ``parse(self, email: ExtractedEmail) -> ParseResult | None``.
    3. Register an instance on ``DEFAULT_REGISTRY`` below.
    4. Re-run saved flagged emails via ``POST /api/v1/emails/<id>/reparse`` or
       ``uv run tripv-server reparse-emails --domain delta.com``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from server.parsers.mime import ExtractedEmail


@dataclass
class ParseResult:
    """Normalized booking data extracted from an email (compatible with tripv schema)."""

    is_booking: bool
    parser_name: str
    parse_method: str  # e.g. "dedicated:delta" or "ai:google/gemini-2.5-flash"
    needs_dedicated_parser: bool
    confidence: float = 0.0
    summary: str = ""
    places: dict[str, dict[str, Any]] = field(default_factory=dict)
    legs: list[dict[str, Any]] = field(default_factory=list)
    stays: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_output: dict[str, Any] = field(default_factory=dict)

    def to_extracted_dict(self) -> dict[str, Any]:
        return {
            "is_booking": self.is_booking,
            "summary": self.summary,
            "confidence": self.confidence,
            "places": self.places,
            "legs": self.legs,
            "stays": self.stays,
            "events": self.events,
            "warnings": self.warnings,
        }


class EmailParser(ABC):
    """Base interface for dedicated platform-specific email parsers."""

    name: str = "unnamed"
    version: str = "1.0"

    @abstractmethod
    def can_parse(self, email_obj: ExtractedEmail) -> bool:
        """Fast check (sender domain, subject keywords, headers) before parsing."""

    @abstractmethod
    def parse(self, email_obj: ExtractedEmail) -> ParseResult | None:
        """Return a ParseResult on success, or None to fall back to other parsers / AI."""


class ParserRegistry:
    """Ordered registry of dedicated email parsers (intentionally empty to start)."""

    def __init__(self, parsers: list[EmailParser] | None = None) -> None:
        self._parsers: list[EmailParser] = list(parsers or [])

    def register(self, parser: EmailParser) -> None:
        self._parsers.append(parser)

    @property
    def parsers(self) -> list[EmailParser]:
        return list(self._parsers)

    def try_dedicated(self, email_obj: ExtractedEmail) -> tuple[ParseResult | None, list[str]]:
        """Run all matching dedicated parsers in order. Returns ``(result, errors)``."""
        errors: list[str] = []
        for parser in self._parsers:
            try:
                if not parser.can_parse(email_obj):
                    continue
                res = parser.parse(email_obj)
                if res is not None:
                    res.parser_name = parser.name
                    res.parse_method = f"dedicated:{parser.name}"
                    res.needs_dedicated_parser = False
                    return res, errors
            except Exception as exc:
                errors.append(f"{parser.name}: {exc}")
        return None, errors


# Intentionally empty initially — add dedicated airline/hotel/OTA parsers here as examples arrive.
DEFAULT_REGISTRY = ParserRegistry()
