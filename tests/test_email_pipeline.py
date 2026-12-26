"""Tests for inbound email storage, attachment filtering, AI fallback flagging, and dedicated parser re-run."""

from __future__ import annotations

from email.message import EmailMessage

from server.parsers import EmailParser, ParseResult, ParserRegistry
from server.parsers.mime import ExtractedEmail


def _build_sample_flight_eml(to_addr: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "reservations@exampleair.com"
    msg["To"] = to_addr
    msg["Subject"] = "Flight Confirmation EXQ7R2 - SEA to NRT"
    msg["Message-ID"] = "<flight-123@exampleair.com>"
    msg["Date"] = "Sat, 01 Aug 2026 12:00:00 +0000"
    msg.set_content("Your flight EX 810 departs SEA on 2026-09-05 at 10:45 AM and arrives NRT on 2026-09-06 at 1:10 PM. PNR: EXQ7R2.")

    # Add a PDF boarding pass attachment (should be saved)
    msg.add_attachment(
        b"%PDF-1.4 fake boarding pass content",
        maintype="application",
        subtype="pdf",
        filename="boarding_pass_EX810.pdf",
    )
    # Add an inline QR code image (should be saved)
    msg.add_attachment(
        b"\x89PNG\r\n\x1a\n" + (b"Q" * 3000),
        maintype="image",
        subtype="png",
        filename="qr_boarding.png",
        disposition="inline",
        cid="qr1",
    )
    # Add a tiny 1x1 tracking pixel (should be skipped!)
    msg.add_attachment(
        b"GIF89a\x01\x00\x01\x00",
        maintype="image",
        subtype="gif",
        filename="pixel.gif",
        disposition="inline",
        cid="track1",
    )
    # Add an .ics invite (should be saved & parsed!)
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
        "SUMMARY:Flight EX 810 SEA-NRT\r\n"
        "DTSTART:20260905T174500Z\r\nDTEND:20260906T041000Z\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode("utf-8")
    msg.add_attachment(ics, maintype="text", subtype="calendar", filename="flight.ics")
    return msg.as_bytes()


class _FakeOpenRouterParser:
    configured = True

    def parse(self, email_obj: ExtractedEmail) -> ParseResult:
        return ParseResult(
            is_booking=True,
            parser_name="openrouter:test-model",
            parse_method="ai:test-model",
            needs_dedicated_parser=True,
            confidence=0.92,
            summary="Flight EX 810 SEA -> NRT",
            places={
                "sea": {"n": "Seattle", "cc": "USA", "lat": 47.6062, "lon": -122.3321, "off": -420},
                "tyo": {"n": "Tokyo", "cc": "Japan", "lat": 35.6762, "lon": 139.6503, "off": 540},
            },
            legs=[
                {
                    "id": "L_AI_1",
                    "mode": "flight",
                    "from": "sea",
                    "to": "tyo",
                    "from_airport": "SEA",
                    "to_airport": "NRT",
                    "dep": "2026-09-05T10:45:00-07:00",
                    "arr": "2026-09-06T13:10:00+09:00",
                    "title": "SEA → NRT",
                    "op": "EX 810",
                    "conf": "EXQ7R2",
                }
            ],
        )


class _ExampleAirDedicatedParser(EmailParser):
    name = "exampleair"

    def can_parse(self, email_obj: ExtractedEmail) -> bool:
        return email_obj.sender_domain == "exampleair.com"

    def parse(self, email_obj: ExtractedEmail) -> ParseResult | None:
        return ParseResult(
            is_booking=True,
            parser_name=self.name,
            parse_method=f"dedicated:{self.name}",
            needs_dedicated_parser=False,
            confidence=0.99,
            summary="Dedicated parsed EX 810",
            legs=[
                {
                    "mode": "flight",
                    "from": "sea",
                    "to": "tyo",
                    "dep": "2026-09-05T10:45:00-07:00",
                    "arr": "2026-09-06T13:10:00+09:00",
                    "title": "SEA → NRT",
                    "op": "EX 810",
                    "conf": "EXQ7R2",
                }
            ],
        )


def test_inbound_email_ai_fallback_attachments_proposal_and_reparse(app, client, auth_user, auth_headers):
    app.config["AI_PARSER"] = _FakeOpenRouterParser()
    app.config["PARSER_REGISTRY"] = ParserRegistry()  # starts empty!

    # Create a city-only trip covering Sep 2026 so the incoming email auto-matches it
    trip = client.post(
        "/api/v1/trips",
        headers=auth_headers,
        json={
            "title": "Japan Sept 2026",
            "stops": [
                {"place_key": "tyo", "name": "Tokyo", "arrive_at": "2026-09-06", "depart_at": "2026-09-12"}
            ],
        },
    ).get_json()["trip"]

    inbound_addr = auth_user["user"]["inbound_email"]
    raw_eml = _build_sample_flight_eml(inbound_addr)

    # Simulate Cloudflare Email Worker webhook POST
    resp = client.post(
        "/api/v1/inbound/email",
        data=raw_eml,
        content_type="message/rfc822",
        headers={"X-Inbound-Secret": "test-inbound-secret", "X-Envelope-To": inbound_addr},
    )
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["duplicate"] is False
    em = body["email"]
    assert em["parse_status"] == "parsed"
    assert em["parse_method"] == "ai:test-model"
    assert em["needs_dedicated_parser"] is True
    assert em["trip_id"] == trip["id"]

    # Saved PDF + QR + ICS, skipped 1x1 tracking pixel!
    att_names = {a["filename"] for a in body["attachments"]}
    assert att_names == {"boarding_pass_EX810.pdf", "qr_boarding.png", "flight.ics"}
    att_kinds = {a["filename"]: a["kind"] for a in body["attachments"]}
    assert att_kinds["boarding_pass_EX810.pdf"] == "boarding_pass"
    assert att_kinds["qr_boarding.png"] == "qrcode"
    assert att_kinds["flight.ics"] == "ics"

    # Created a booking_import proposal on the matched trip
    assert len(body["proposals"]) == 1
    prop_id = body["proposals"][0]["id"]

    # Approving the proposal merges the parsed flight into the trip config
    approved = client.post(
        f"/api/v1/trips/{trip['id']}/proposals/{prop_id}/resolve",
        headers=auth_headers,
        json={"action": "approve"},
    )
    assert approved.status_code == 200
    updated_trip = client.get(f"/api/v1/trips/{trip['id']}", headers=auth_headers).get_json()["trip"]
    assert len(updated_trip["config"]["legs"]) == 1
    assert updated_trip["config"]["legs"][0]["conf"] == "EXQ7R2"

    # Flagged emails list highlights exampleair.com
    flagged = client.get("/api/v1/emails?needs_dedicated_parser=true", headers=auth_headers).get_json()
    assert len(flagged["emails"]) == 1
    assert flagged["flagged_domains"] == [{"sender_domain": "exampleair.com", "count": 1}]

    # Raw .eml download works
    raw_dl = client.get(f"/api/v1/emails/{em['id']}/raw", headers=auth_headers)
    assert raw_dl.status_code == 200
    assert b"EXQ7R2" in raw_dl.data

    # Register a new dedicated parser later and reparse the saved email -> flag clears!
    app.config["PARSER_REGISTRY"].register(_ExampleAirDedicatedParser())
    reparsed = client.post(f"/api/v1/emails/{em['id']}/reparse", headers=auth_headers)
    assert reparsed.status_code == 200
    em2 = reparsed.get_json()["email"]
    assert em2["parse_method"] == "dedicated:exampleair"
    assert em2["needs_dedicated_parser"] is False
