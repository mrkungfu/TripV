"""RFC 822 MIME email extraction using only the Python standard library."""

from __future__ import annotations

import email
import email.policy
import email.utils
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any


class _TextExtractor(HTMLParser):
    """Minimal HTML-to-plain-text converter for HTML-only booking emails."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "head"):
            self._skip = True
        elif t in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "head"):
            self._skip = False
        elif t in ("p", "div", "tr", "li"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        out: list[str] = []
        blank = False
        for ln in lines:
            if not ln:
                if not blank and out:
                    out.append("")
                blank = True
            else:
                out.append(ln)
                blank = False
        return "\n".join(out).strip()


def html_to_text(html_str: str) -> str:
    parser = _TextExtractor()
    parser.feed(html_str or "")
    return parser.get_text()


@dataclass
class ExtractedAttachment:
    filename: str
    content_type: str
    data: bytes
    kind: str
    content_id: str | None = None
    is_inline: bool = False


@dataclass
class ExtractedEmail:
    message_id: str | None
    from_addr: str
    to_addr: str
    subject: str
    email_date: str | None
    sender_domain: str
    headers: dict[str, str]
    text_body: str
    html_body: str
    attachments: list[ExtractedAttachment] = field(default_factory=list)
    ics_events: list[dict[str, str]] = field(default_factory=list)

    @property
    def best_text(self) -> str:
        if self.text_body.strip():
            return self.text_body.strip()
        if self.html_body.strip():
            return html_to_text(self.html_body)
        return ""


_KEEP_INLINE_NAME_RE = re.compile(
    r"(qr|bar\s?code|aztec|pass|ticket|boarding|voucher|itinerary|confirm)", re.IGNORECASE
)
_JUNK_INLINE_NAME_RE = re.compile(
    r"(facebook|twitter|instagram|linkedin|youtube|tiktok|pinterest|logo|spacer|pixel|track|icon|badge|footer|header|social)",
    re.IGNORECASE,
)


def _classify_attachment(filename: str, content_type: str) -> str:
    fn = filename.lower()
    ct = content_type.lower()
    if fn.endswith(".pkpass") or ct == "application/vnd.apple.pkpass":
        return "pkpass"
    if fn.endswith(".ics") or ct == "text/calendar":
        return "ics"
    if "qr" in fn:
        return "qrcode"
    if "barcode" in fn or "aztec" in fn:
        return "barcode"
    if "boarding" in fn:
        return "boarding_pass"
    if "ticket" in fn or "voucher" in fn:
        return "ticket"
    if "receipt" in fn or "invoice" in fn:
        return "receipt"
    if ct.startswith("image/"):
        return "photo"
    return "file"


def _should_keep_attachment(
    *,
    filename: str,
    content_type: str,
    size_bytes: int,
    is_inline: bool,
) -> bool:
    """Keep useful booking artifacts (PDFs, pkpass, ics, QR/barcodes) while skipping tracking pixels."""
    if size_bytes == 0:
        return False
    ct = content_type.lower()
    fn = filename.lower()

    # Always keep high-value travel attachment formats
    if ct in (
        "application/pdf",
        "application/vnd.apple.pkpass",
        "text/calendar",
    ) or fn.endswith((".pdf", ".pkpass", ".ics")):
        return True

    # Non-inline attachments (explicitly attached by sender)
    if not is_inline:
        if ct.startswith("image/") and size_bytes < 512:
            return False
        return True

    # Inline images: keep likely QR/barcodes/tickets, skip tiny pixels & obvious brand logos
    if ct.startswith("image/"):
        if _KEEP_INLINE_NAME_RE.search(filename):
            return size_bytes >= 256
        if _JUNK_INLINE_NAME_RE.search(filename):
            return False
        # Many inline QR codes are 2 KB - 150 KB PNGs; skip tiny < 2 KB icons/pixels
        return size_bytes >= 2048

    return False


def parse_ics_events(ics_text: str) -> list[dict[str, str]]:
    """Lightweight stdlib parser for VEVENT blocks inside .ics attachments."""
    # Unfold folded lines (RFC 5545)
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text)
    events: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if line == "BEGIN:VEVENT":
            current = {}
            continue
        if line == "END:VEVENT":
            if current:
                events.append(current)
            current = None
            continue
        if current is None or ":" not in line:
            continue
        key_part, value = line.split(":", 1)
        key = key_part.split(";", 1)[0].upper()
        if key in ("SUMMARY", "DTSTART", "DTEND", "LOCATION", "DESCRIPTION", "UID", "STATUS"):
            current[key.lower()] = value.replace("\\n", "\n").replace("\\,", ",")
    return events


def extract_email(raw_bytes: bytes) -> ExtractedEmail:
    """Parse raw RFC 822 bytes into structured headers, bodies, and filtered attachments."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)

    from_addr = str(msg.get("From", "") or "")
    to_addr = str(msg.get("To", "") or "")
    subject = str(msg.get("Subject", "") or "")
    message_id = str(msg.get("Message-ID", "") or "").strip() or None
    email_date = str(msg.get("Date", "") or "").strip() or None

    _, parsed_from = email.utils.parseaddr(from_addr)
    sender_domain = parsed_from.split("@", 1)[1].lower() if "@" in parsed_from else ""

    keep_headers = (
        "From",
        "To",
        "Cc",
        "Reply-To",
        "Delivered-To",
        "X-Original-To",
        "Subject",
        "Date",
        "Message-ID",
    )
    headers: dict[str, str] = {}
    for h in keep_headers:
        val = msg.get(h)
        if val is not None:
            headers[h] = str(val)

    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[ExtractedAttachment] = []
    ics_events: list[dict[str, str]] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ct = (part.get_content_type() or "application/octet-stream").lower()
            disp = (part.get_content_disposition() or "").lower()
            filename = part.get_filename() or ""
            cid = part.get("Content-ID")

            if disp == "attachment" or filename or ct in (
                "application/pdf",
                "application/vnd.apple.pkpass",
                "text/calendar",
            ) or (disp == "inline" and ct.startswith("image/")):
                payload = part.get_payload(decode=True) or b""
                if not filename:
                    ext = ct.split("/")[-1].split(";")[0]
                    filename = f"inline.{ext}" if ext else "attachment.bin"
                is_inline = disp == "inline" or (disp == "" and bool(cid))
                if ct == "text/calendar" or filename.lower().endswith(".ics"):
                    try:
                        ics_events.extend(parse_ics_events(payload.decode("utf-8", errors="replace")))
                    except Exception:
                        pass
                if _should_keep_attachment(
                    filename=filename,
                    content_type=ct,
                    size_bytes=len(payload),
                    is_inline=is_inline,
                ):
                    attachments.append(
                        ExtractedAttachment(
                            filename=filename,
                            content_type=ct,
                            data=payload,
                            kind=_classify_attachment(filename, ct),
                            content_id=str(cid).strip("<>") if cid else None,
                            is_inline=is_inline,
                        )
                    )
                continue

            if ct == "text/plain":
                try:
                    text_parts.append(part.get_content())
                except Exception:
                    raw_p = part.get_payload(decode=True) or b""
                    text_parts.append(raw_p.decode("utf-8", errors="replace"))
            elif ct == "text/html":
                try:
                    html_parts.append(part.get_content())
                except Exception:
                    raw_p = part.get_payload(decode=True) or b""
                    html_parts.append(raw_p.decode("utf-8", errors="replace"))
    else:
        ct = (msg.get_content_type() or "text/plain").lower()
        try:
            body = msg.get_content()
        except Exception:
            raw_p = msg.get_payload(decode=True) or b""
            body = raw_p.decode("utf-8", errors="replace")
        if ct == "text/html":
            html_parts.append(str(body))
        else:
            text_parts.append(str(body))

    return ExtractedEmail(
        message_id=message_id,
        from_addr=from_addr,
        to_addr=to_addr,
        subject=subject,
        email_date=email_date,
        sender_domain=sender_domain,
        headers=headers,
        text_body="\n\n".join(p.strip() for p in text_parts if p and p.strip()),
        html_body="\n\n".join(p.strip() for p in html_parts if p and p.strip()),
        attachments=attachments,
        ics_events=ics_events,
    )


def extract_inbound_token_from_address(to_addr: str) -> str | None:
    """Extract per-user routing token from addresses like ``trips+<token>@domain`` or ``<token>@domain``."""
    for _, addr in email.utils.getaddresses([to_addr or ""]):
        if "@" not in addr:
            continue
        local = addr.split("@", 1)[0].strip()
        if "+" in local:
            return local.split("+", 1)[1].strip() or None
        if local and local.lower() not in ("trips", "trip", "plans", "inbound", "bookings"):
            return local
    return None
