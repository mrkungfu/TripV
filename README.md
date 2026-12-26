# Trip visualizer

An interactive, dependency-free trip visualizer: an animated world map, a space–time
"journey" chart, a calendar, and a searchable itinerary — driven entirely by a JSON
config so it works for **any** trip, plus an editor page for building and maintaining
those configs.

No build step required. You can use the frontend standalone as static files (data stays
in your browser's `localStorage`), or run the optional Python + Flask + SQLite backend
server (`server/`). With the server, the pages can sign in, sync trips between devices, and look
up flights, airports, hotels and cities while you add items; sharing, inbound email parsing,
live flight status, journals, and saved places are available through its API but don't have
any UI yet:

| Page | What it does |
|---|---|
| `index.html` | The viewer. Loads the active saved trip, or the bundled fictional demo. You can also drag-and-drop a `.trip.json` file onto it. |
| `editor.html` | Create/edit trip configs: validate, format, import/export files, manage the trips saved in your browser, and convert pasted TripIt-style itinerary text (flights, buses/transfers, lodging, activities and their notes) into a draft config. |

> Tip: browsers are happiest when the pages are served over HTTP. Static-only:
> `python3 -m http.server 8000` then open <http://localhost:8000/>. With the backend dev
> server: `uv run tripv-server serve` then open <http://127.0.0.1:5000/>.

## Privacy model

No trip data is baked into the pages. The bundled demo trip (`js/demo-trip.js`) is
fictional. Your real trips live in your browser's `localStorage` (and in any files you
export) — they are never embedded in the published HTML, so you can host the tool
publicly without publishing your bookings, door codes or addresses.

Trips leave the browser only if you sign in to an account on the backend server. Trips that
were already in the browser stay there until you click **Upload to your account**; trips you
save while signed in are uploaded automatically.

## Accounts and sync

When the pages are served by the backend, an account button appears next to **Edit** in the
viewer and in the editor's header. On plain static hosting it stays hidden and nothing else
changes.

- **The browser copy is the working copy.** Saving never waits for the network. Changes sync
  right after a save, when the page loads, when you come back to the tab, and when the
  connection returns.
- **Nothing is overwritten silently.** If a trip changed both here and elsewhere, the server's
  version keeps the name and yours is saved next to it as "… (conflict copy)". Editing a trip
  shared with you as view-only saves your version as "… (my copy)".
- **Deleting** a trip you own deletes it from the account and your other devices. Removing a
  trip someone shared with you only hides it in this browser.
- **Signing out** removes synced trips from the browser. Trips that were never uploaded, or
  have changes that didn't sync, stay.

The sync code is `js/trip-sync.js`; its header comment describes the stored state.

## The config format

One JSON object. Times are ISO 8601 **with an explicit UTC offset** (that's what makes
all the timezone math work without a timezone database). Full field-by-field docs live
in the editor's **Schema help** tab; the short version:

```jsonc
{
  "title": "Seattle → Japan → Korea → Home",
  "places": {                    // keyed by a short id you invent
    "sea": {"n":"Seattle","r":"Washington, USA","cc":"USA",
            "lat":47.6062,"lon":-122.3321,"off":-420}
    //      off = UTC offset in MINUTES during your visit
    //      optional: "c" (hex colour), "lbl" ([dx,dy,anchor,zoomTier] label placement)
  },
  "legs": [                      // the spine — each leg starts where the last ended
    {"mode":"flight","from":"sea","to":"tyo",
     "dep":"2026-09-05T10:45:00-07:00","arr":"2026-09-06T13:10:00+09:00",
     "title":"SEA → NRT","op":"Example Air 810","conf":"EXQ7R2","seat":"32K","warn":"…","det":"…"}
    // optional on legs: phone, depAddr/arrAddr (where you board / get off)
    // modes: flight · bus · car · train · ferry · gap (gap = unbooked stretch, drawn dashed)
  ],
  "stays": [                     // lodging; lat/lon optional (pins appear at street zoom)
    {"place":"tyo","name":"Shinjuku Garden Hotel","addr":"…",
     "in":"2026-09-06T15:00:00+09:00","out":"2026-09-10T11:00:00+09:00",
     "phone":"+81 3-5555-0100","conf":"SGH-240906","det":"…"}
  ],
  "events": [                    // kind: activity | note | gapnote
    {"kind":"activity","place":"tyo","title":"teamLab Planets",
     "start":"2026-09-08T17:00:00+09:00","end":"2026-09-08T19:00:00+09:00",
     "lat":35.649,"lon":139.789,"addr":"Toyosu","conf":"…","phone":"…","warn":"…","det":"…"}
  ],
  "focus": ["tyo","kyo"],        // optional: what the map's Focus button fits
  "calendarOffset": 540          // optional: which clock the calendar's colour bands and missing-bed checks use
}
```

The editor also accepts a relaxed JS object literal (unquoted keys, trailing commas),
so data lifted out of an old `<script>` block pastes straight in — hit **Format** to
normalize it to JSON.

## Views and small screens

The tabs switch between **Map**, **Journey**, **Calendar** and **Chapters** (keys 1–4), plus **List**
(key 5) on narrow screens; the choice is remembered. On wide screens the itinerary always
sits beside the current view. Each filter chip shows how many
bookings it covers within the current search (a stay counts once, not once for check-in and again for check-out).

The Calendar has a month view and a week view (tap a day to open its week); the last one you
picked is remembered. Opening the month view scrolls to the month of the day being shown, and
opening Chapters scrolls to the current chapter. In the week view, swipe the day strip sideways
for the previous / next week, or swipe the day's items for the previous / next day.

Both calendar views flag holes in the bookings. A marker in a day's top-left corner means you
move between towns that day with nothing booked: an unbooked `gap` leg, or a leg that starts
somewhere other than where the previous one ended. A marker in the top-right corner means no
stay covers that night (checked at 2 am local time). Nights at the trip's starting place, on
an overnight flight / train / bus, or during a stopover under 6 hours are not flagged. The week
view also lists the day's flags above its items.

## Days and what's next

A day is a local calendar date: every item belongs to the date on its own clock, and "today" is
the date where the itinerary has you right now (at home before the trip, at the last stop after it).
Day 1 is the departure date at the origin and each date after it counts on by one, so the list,
the calendar, the item card and the date readout always agree, even across the date line.

While the time is live (the **Now** button), the itinerary highlights the flight / train / bus / car /
ferry you're on. Otherwise a departure takes the highlight early, ahead of anything scheduled before
it: 3.5 h before an international flight, 2.5 h before a domestic one (both ends in the same `cc`),
1 h before a train, bus or ferry, and 30 min before a car. Failing that, an activity still under way
keeps it; once that's over (or after a check-in / check-out, or during an unbooked gap) the next item
that hasn't started is highlighted. Scrubbing or picking an item highlights
the item at the playhead as before.

On a travel card the clock change (e.g. "+16 h") sits in the middle column, level with the
date and UTC offset shown under each end.

On narrow screens (≤ 940 px) the selected view fills the space between the header and the
footer. The header keeps only the day count next to the trip name; tapping it opens a card with
the places / countries / distance summary and the rest of the trip stats. The tabs move
into the footer above the time and current-item readout, and the itinerary appears only
in List view.

## Item cards

Clicking anything in the itinerary list (or a route, pin or journey-chart mark) opens a
card laid out for that kind of item: the route with departure/arrival times and any
day change for legs, check-in → check-out for stays, start → end for activities, plus a
live status ("Departs in 3 days", "En route · 2 h to go"); while an open card's item is
under way, its status and progress bar refresh on each minute boundary. Confirmation numbers, seats,
flight numbers, addresses and phone numbers are tap-to-copy. When a leg/stay/event has no
`conf` / `phone` field, the card looks for one in its notes (e.g. "Confirmation #ABC123",
"Phone: +49 …") and labels it "from notes".

Bottom-left: **Directions** (Google Maps, to the pin, address, `depAddr` or departure
airport) and **Call** when there is a phone number. Bottom-right: **Edit**, which edits the
item's text fields and times in place and saves to the trip library. Editing the demo trip
or a dropped file saves it as a new trip in your browser first. Places, modes and ordering
are still edited in the full editor.

The edit form also has **Delete**. Deleting a stay removes both its check-in and check-out.
A deleted item is not removed from the config: its entry gets `"deleted": true` and a
`"deletedAt"` timestamp and is then ignored everywhere (map, list, calendar, counts), so a
future undo only has to clear the flag. Default ids (`L3`, `S2`, …) come from the
entry's position in its array, so deleting one item never renumbers the others. A trip's
last remaining leg can't be deleted.

## Adding items and cities

The **+** button on the itinerary opens a form for an activity, stay, travel leg, note or city.
Its lookups work out which cities are involved: a city the trip already has is selected, and any
other is marked "(new)" and saved together with the item.

- **Travel → Flight number or airports.** `DL 1070` plus a date fills in both cities, the local
  times, terminals and aircraft. Two airport codes (`SEA NRT`) fill in the cities and title, and
  you type the times. Entering a flight number in the itinerary's search box and pressing **+**
  starts here too.
- **Stay / Activity → Find** searches Google Maps for the name and fills in the address, phone,
  map pin and city.
- **+ Add a city…** in any place list, or the **City** tab, searches cities and airports. Cities
  can also be entered by hand.

| | Needs |
|---|---|
| Two airport codes, cities with an airport | the server with `sync-airports` run; without it, the airports and cities built into `js/trip-core.js` |
| Any city, **Find**, exact UTC offsets | signing in, and `GOOGLE_MAPS_API_KEY` |
| Flight numbers | signing in, and `FLIGHTAWARE_API_KEY` or `AERODATABOX_RAPIDAPI_KEY` |

Without Google, a new city's UTC offset is an estimate and the form asks you to check it. A place
has a single UTC offset, so if the clocks change between two visits the form points that out.

## How map locations are determined

The map only ever draws coordinates that are in the config. The add form's lookups (above) save
the coordinates they find there; nothing is looked up when a trip is displayed:

- **Places** are the anchor: every place needs an explicit `lat`/`lon` (decimal
  degrees), and those drive the city dots, the labels, and both ends of every leg.
- **Legs — including buses** — are drawn as a great-circle line between the `from`
  and `to` places' coordinates, colored by mode. A bus is *not* routed along roads
  and a train not along tracks; it's a straight chord on the (Mercator) map, exactly
  like a flight. The animated traveler dot interpolates along that same line.
- **Stays** pin at their own `lat`/`lon` if given, otherwise at their place's
  coordinates. **Events** only get a pin when they carry an explicit `lat`/`lon`.
  Both appear at street-level zoom.

The paste importer fills coordinates from two built-in lookup tables in
`js/trip-core.js`: `AIRPORTS` (major IATA codes) for flights, and `CITIES`
(European + a few world cities, with local-name aliases like München/Wien/Roma)
for everything else. Bus, car and transfer endpoints are matched by scanning the
station name / street address text for a known city name, so a "FlixBus —
Frankfurt Airport → …Heidelberg…" leg lands on Frankfurt and Heidelberg city
coordinates. Anything the importer can't match is created with `lat: 0, lon: 0`
and called out in the import report so you can fill it in by hand.

### Migrating a trip out of the old single-file page

The schema intentionally matches the old page's inline `PLACES` / `LEGS` / `STAYS` /
`EVENTS` structures. Paste them into the editor's Config tab as:

```js
{ title:"…", places:{ …PLACES… }, legs:[ …LEGS… ], stays:[ …STAYS… ], events:[ …EVENTS… ] }
```

then Validate, name, and save. (The old per-place `LBL` map is now an optional `lbl`
array on each place.)

## Backend server (dev)

An optional, minimal-dependency **Python + Flask + raw SQLite** (no ORM) backend managed
with [`uv`](https://docs.astral.sh/uv/). Runtime dependencies are just `flask` (everything
else uses the Python 3.13 standard library). It serves both the existing static frontend
(`/` and `/editor.html`) and a versioned JSON API under `/api/v1/` designed for the web
app and a future native iOS app.

### What the server can do

- **Trip sync & normalized SQLite storage**: Stores trips across normalized tables
  (`trips`, `trip_places`, `trip_legs`, `trip_stays`, `trip_events`) while round-tripping
  losslessly to the viewer's JSON config format. Supports full-config sync and granular
  per-item CRUD, monotonic `version` + `ETag` (`If-Match` / `If-None-Match` → `304` /
  `409 Conflict`), and delta sync with deletion tombstones
  (`GET /api/v1/trips?since=<iso>&include_deleted=1`; `since` is inclusive, so a trip can
  be listed twice but never missed).
  - A full-config `PUT` matches items by their `id`, so data the config doesn't show (gates,
    door PINs, flight tracking, source emails) survives. Send `base_version` to be told about
    conflicts: the `409` response includes the current `trip`.
  - `POST /api/v1/trips` accepts a client-generated UUID as `id`, which makes retries safe:
    repeating the request returns the existing trip. `name` is the trip's name in the library,
    separate from its `title`.
- **Multi-device auth**: Email/password registration and opaque per-device Bearer tokens
  (SHA-256 hashed in SQLite, ideal for scripts and iOS Keychain). Browsers send
  `"session": true` to login/register and get the token as an `HttpOnly` cookie instead of in
  the response; `GET /api/v1/auth/session` says who is signed in. Each user automatically gets
  a unique inbound forwarding email address (`trips+<token>@<INBOUND_EMAIL_DOMAIN>`).
- **Trip sharing**: Share with another registered user (`viewer` or `editor`) or mint an
  unguessable share link (`GET /api/v1/shared/<token>`) with optional expiry and
  `redact_private: true` (strips `conf`, `phone`, and `det` door codes/notes).
- **City-only trips & reconciliation proposals**: Start a trip with just city stops
  (`trip_stops`) and zero bookings—`GET /api/v1/trips/<id>/viewer-config` synthesizes
  dashed `gap` legs so the map/calendar can render immediately. As bookings arrive, the
  reconciliation engine (`POST /api/v1/trips/<id>/reconcile`) flags or proposes updates
  when stays or legs cross planned city entry/exit dates, overlap another city stop, or
  conflict with each other (`stop_extend_start`, `stop_extend_end`, `stop_insert`,
  `location_mismatch`, `overlap_conflict`). Unlocked stops can optionally auto-adjust
  (`auto_apply_unlocked: true`) with an audit trail; locked stops and conflicts wait for
  user approval/dismissal.
- **Inbound email archive, parsing & AI fallback**:
  - Saves every forwarded raw RFC 822 `.eml` file to disk (`data/emails/`) and indexes
    metadata/text/HTML in `inbound_emails` for quick reference and future re-parsing.
  - Runs a pluggable `ParserRegistry` (empty by default until dedicated platform parsers
    are added). When no dedicated parser matches or one fails, falls back to **OpenRouter**
    and flags `needs_dedicated_parser = 1` so you can see which sender domains need
    dedicated parsers (`GET /api/v1/emails?needs_dedicated_parser=true`).
  - Automatically extracts useful attachments (PDFs, `.pkpass`, `.ics` calendar invites,
    boarding passes, QR/barcode images) into content-addressed storage (`data/blobs/`)
    while skipping tiny tracking pixels and social icons.
  - Auto-matches bookings to a trip by date overlap and queues a reviewable
    `booking_import` proposal.
- **Daily journals (Markdown)**: One Markdown entry per trip day stored in SQLite for
  sync/sharing, with linked photos and portable YAML-frontmatter Markdown export at
  `GET /api/v1/trips/<id>/journals/YYYY-MM-DD.md`.
- **Saved places**: Personal or trip-scoped restaurants, cafes, sights, and memorable
  spots with Markdown notes (`notes_md`), ratings, visited status, tags, Google Place ID,
  and linked photos.
- **OurAirports catalog**: Ingests OurAirports' `airports.csv` into SQLite for fast local
  IATA/ICAO/city lookup (`/api/v1/airports/<code>`, `/api/v1/airports?q=...`) and automatic
  coordinate enrichment of parsed flight legs.
- **Google Maps Platform (cached)**: Geocoding, Places Text Search (New), and Time Zone
  API clients (`/api/v1/geo/{geocode,places,timezone}`) cached in SQLite (`geocode_cache`)
  to minimize API spend. `/api/v1/geo/cities?q=&at=` and `/api/v1/geo/airport/<code>?at=` build
  on them to return cities with their UTC offset on that date.
- **Flight status tracking**: Supports both **FlightAware AeroAPI v4** and **AeroDataBox
  via RapidAPI** (`/api/v1/flights/<ident>`) tracking scheduled/estimated/actual gate times,
  terminals, gates, baggage claim, delays, and aircraft registration—cached in
  `flight_tracking` with change-diff detection on refresh, per-provider daily/monthly usage
  & cost tracking (`flight_provider_usage`), automatic limit fallback, configurable default
  and dev/admin overrides, plus `&itinerary=1` to get the flight as an itinerary leg (cities and
  local times), plus a stub for future `adsb.lol` live aircraft lookups.

### Setup, management & running

Requires [`uv`](https://docs.astral.sh/uv/) (Python 3.13 is pinned in `.python-version`).

```bash
# 1. Install dependencies (flask + pytest dev group)
uv sync

# 2. Optional: create a local .env from the template (none of the external API keys are
#    required for local dev—unconfigured providers degrade gracefully)
cp .env.example .env

# 3. Initialize / migrate SQLite (default: data/tripv.sqlite3)
uv run tripv-server init-db

# 4. Create a local dev user (prints user_id, inbound_email, and an initial Bearer token)
uv run tripv-server create-user --email you@example.com --password "changeme123" --name "You"

# 5. Optional: load the OurAirports catalog into SQLite (safe to re-run via cron later)
uv run tripv-server sync-airports
# Or only commercial/IATA airports, or from a local clone of davidmegginson/ourairports-data:
uv run tripv-server sync-airports --only-iata
uv run tripv-server sync-airports --source /path/to/ourairports-data/airports.csv

# 6. Start the Flask dev server (serves viewer at http://127.0.0.1:5000/ and API at /api/v1/)
uv run tripv-server serve
# Custom host/port:
uv run tripv-server serve --host 0.0.0.0 --port 5050 --no-debug
```

#### Useful management commands

| Command | What it does |
|---|---|
| `uv run tripv-server init-db` | Creates `data/` and runs any unapplied SQL files in `server/migrations/`. |
| `uv run tripv-server create-user --email … --password … [--admin]` | Creates a user (optionally with admin/dev privileges) and prints their `inbound_email` and a ready-to-use Bearer token. |
| `uv run tripv-server set-admin --email … [--revoke]` | Grants or revokes admin/dev privileges for an existing user. |
| `uv run tripv-server flight-settings [--default …] [--override …]` | Views or updates the default flight provider, global dev/admin override, refresh cooldown, and per-provider daily/monthly limits. |
| `uv run tripv-server flight-usage [--date …] [--month …]` | Prints usage counts, remaining quotas, rate-limit headers, and estimated costs for both FlightAware and AeroDataBox. |
| `uv run tripv-server sync-airports [--source …] [--only-iata]` | Upserts OurAirports `airports.csv` into SQLite (idempotent; suitable for a weekly cron job). |
| `uv run tripv-server ingest-eml path/to/msg.eml --user-email …` | Feeds a local `.eml` file through the full archive → MIME/attachment → parser/AI → proposal pipeline. |
| `uv run tripv-server reparse-emails [--domain delta.com] [--only-flagged]` | Re-runs parsers over saved raw `.eml` files after adding or updating a dedicated parser. |
| `uv run pytest -v` | Runs the automated test suite (isolated temp SQLite DBs; no network required). |

> Resetting the dev database: stop the server, remove `data/tripv.sqlite3*` (and
> optionally `data/emails/` & `data/blobs/`), then run `uv run tripv-server init-db`.

### Getting started with manual testing

With `uv run tripv-server serve` running in one terminal, run these in another:

```bash
BASE=http://127.0.0.1:5000

# 1. Health check (DB status, airport count, registered dedicated parsers, configured keys)
curl -s "$BASE/api/v1/health" | python3 -m json.tool

# 2. Register a user and capture the Bearer token + personal inbound email
AUTH_JSON=$(curl -s -X POST "$BASE/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d '{"email":"dev@example.com","password":"password123","display_name":"Dev","device_name":"curl"}')
echo "$AUTH_JSON" | python3 -m json.tool

TOKEN=$(echo "$AUTH_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")
INBOUND_EMAIL=$(echo "$AUTH_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['user']['inbound_email'])")

# 3. Create a city-only trip (no bookings yet)
TRIP_JSON=$(curl -s -X POST "$BASE/api/v1/trips" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Japan Idea",
    "stops": [
      {"place_key":"tyo","name":"Tokyo","country_code":"JP","lat":35.6762,"lon":139.6503,"utc_offset":540,"arrive_at":"2026-09-06","depart_at":"2026-09-10"},
      {"place_key":"kyo","name":"Kyoto","country_code":"JP","lat":35.0116,"lon":135.7681,"utc_offset":540,"arrive_at":"2026-09-10","depart_at":"2026-09-14","locked":true}
    ]
  }')
TRIP_ID=$(echo "$TRIP_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin)['trip']['id'])")

# Inspect viewer-ready JSON (synthesizes a dashed gap leg between Tokyo and Kyoto)
curl -s "$BASE/api/v1/trips/$TRIP_ID/viewer-config" -H "Authorization: Bearer $TOKEN" | python3 -m json.tool

# 4. Add a stay that crosses Tokyo's planned exit into Kyoto, then run reconciliation
curl -s -X POST "$BASE/api/v1/trips/$TRIP_ID/stays" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"place":"tyo","name":"Shinjuku Hotel","in":"2026-09-06T15:00:00+09:00","out":"2026-09-11T11:00:00+09:00","det":"PIN: 4321"}' \
  | python3 -m json.tool

curl -s -X POST "$BASE/api/v1/trips/$TRIP_ID/reconcile" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"auto_apply_unlocked":false}' | python3 -m json.tool

# 5. Create a redacted public share link and fetch it without authentication
SHARE_TOKEN=$(curl -s -X POST "$BASE/api/v1/trips/$TRIP_ID/shares" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"role":"viewer","redact_private":true,"label":"Family"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['share']['share_token'])")

curl -s "$BASE/api/v1/shared/$SHARE_TOKEN" | python3 -m json.tool

# 6. Write a daily Markdown journal and export it as .md
curl -s -X PUT "$BASE/api/v1/trips/$TRIP_ID/journals/2026-09-07" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title":"Shinjuku & Tsukiji","place_key":"tyo","body_md":"## Morning\n\nGreat coffee and tamagoyaki."}' \
  | python3 -m json.tool

curl -s "$BASE/api/v1/trips/$TRIP_ID/journals/2026-09-07.md" -H "Authorization: Bearer $TOKEN"

# 7. Save a restaurant/sight and search saved places
curl -s -X POST "$BASE/api/v1/saved-places" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"trip_id\":\"$TRIP_ID\",\"place_key\":\"tyo\",\"name\":\"Sushi Dai\",\"category\":\"restaurant\",\"notes_md\":\"Go early for omakase.\",\"tags\":[\"sushi\"]}" \
  | python3 -m json.tool

# 8. Simulate an inbound email webhook (uses INBOUND_EMAIL_SECRET from .env)
curl -s -X POST "$BASE/api/v1/inbound/email" \
  -H "X-Inbound-Secret: dev-inbound-secret" \
  -H "X-Envelope-To: $INBOUND_EMAIL" \
  -H "Content-Type: message/rfc822" \
  --data-binary $'From: bookings@exampleair.com\r\nTo: '"$INBOUND_EMAIL"$'\r\nSubject: Flight Confirmation EXQ7R2\r\nDate: Sat, 01 Aug 2026 12:00:00 +0000\r\n\r\nFlight EX 810 SEA -> NRT departs 2026-09-05 10:45 AM.' \
  | python3 -m json.tool

# List emails flagged as needing a dedicated parser (grouped by sender_domain)
curl -s "$BASE/api/v1/emails?needs_dedicated_parser=true" \
  -H "Authorization: Bearer $TOKEN" | python3 -m json.tool

# 9. Airport lookup (after running `uv run tripv-server sync-airports`)
curl -s "$BASE/api/v1/airports/SEA" | python3 -m json.tool
curl -s "$BASE/api/v1/airports?q=Tokyo" | python3 -m json.tool
```

You can also import an entire existing `.trip.json` export directly into the server:

```bash
curl -s -X POST "$BASE/api/v1/trips" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"config\": $(cat /path/to/my-trip.trip.json)}" | python3 -m json.tool
```

### Inbound email handling tips

- **Cloudflare Email Routing + Email Workers (recommended)**:
  - Free for personal/small-scale use and preserves the exact, unmodified RFC 822 raw
    message (`message.raw`), so PDF boarding passes, Apple Wallet `.pkpass` files, `.ics`
    calendar invites, and inline QR/barcode images arrive intact.
  - A ready-to-adapt starter Worker lives in `tools/cloudflare-email-worker.js`. Point a
    catch-all or sub-addressing rule (e.g. `trips+*@yourdomain.com`) at the Worker and set
    `TRIPV_INBOUND_URL` and `INBOUND_EMAIL_SECRET` as Worker secrets.
  - For local dev against a real forwarded email, expose your dev server temporarily with
    a Cloudflare Tunnel (`cloudflared tunnel --url http://127.0.0.1:5000`), or export a
    message as `.eml` from your mail client and run `uv run tripv-server ingest-eml`.
  - Returning `5xx` from the webhook lets the Worker reject temporarily so upstream SMTP
    retries automatically; you can also configure `BACKUP_FORWARD_TO` in the Worker to
    keep an archive copy in your normal inbox.
- **Alternative — Postmark Inbound**:
  - If you prefer a managed inbound webhook without maintaining a Worker, Postmark's
    Inbound stream gives you a dashboard, automatic webhook retries, and pre-parsed JSON +
    attachments. The trade-off is cost at higher volume and slightly less raw `.eml`
    fidelity than Cloudflare Workers.
- **Building dedicated parsers over time**:
  - Every AI-parsed or failed email is archived in `data/emails/` and flagged with
    `needs_dedicated_parser = 1`. Periodically check `GET /api/v1/emails?needs_dedicated_parser=true`
    to see which `sender_domain` values show up most often.
  - **High-leverage first parser**: many major airlines, hotels, and OTAs (Booking.com,
    United, Delta, British Airways, etc.) embed **Schema.org JSON-LD**
    (`<script type="application/ld+json">` with `@type: "FlightReservation"` or
    `"LodgingReservation"`) or `.ics` attachments inside confirmation emails. A single
    Schema.org JSON-LD parser in `server/parsers/` can cover dozens of providers before
    you need vendor-specific HTML scrapers.
  - Once you register a new `EmailParser` on `DEFAULT_REGISTRY` in
    `server/parsers/__init__.py`, run `uv run tripv-server reparse-emails --domain <domain>`
    to verify it against your archived real emails and clear the flag.

### Flight status providers: FlightAware AeroAPI & AeroDataBox

Both **FlightAware AeroAPI v4** (`flightaware`) and **AeroDataBox via RapidAPI** (`aerodatabox`)
are built in and implement `FlightStatusProvider` in `server/services/flights.py`:

- **FlightAware AeroAPI v4** (`FLIGHTAWARE_API_KEY`):
  - Strongest all-around coverage: scheduled/estimated/actual gate-to-gate (`out`/`in`)
    times, origin & destination terminals and gates, baggage claim carousels,
    delays/cancellations/diversions, and aircraft registration (for bridging into
    `adsb.lol` via `AdsbLolLiveTracker`).
  - Live data covers roughly 10 days back to 2 days ahead. Other dates use the published
    schedules (3 months back to 1 year ahead), which have no gates or status.
- **AeroDataBox via RapidAPI** (`AERODATABOX_RAPIDAPI_KEY`):
  - Budget-friendly alternate provider via RapidAPI (`aerodatabox.p.rapidapi.com`) with
    flight schedules, live status, terminals, gates, baggage belts, aircraft model/reg,
    and computed delays. Explicitly disables optional add-on flags (`withFlightPlan=false`,
    `withAircraftImage=false`, `withLocation=false`) to avoid extra billing multipliers.
- **Usage tracking, limits & cost controls**:
  - Every live lookup (and limit-blocked attempt) for both providers is logged in
    `flight_provider_usage` with billable units, estimated USD cost, HTTP status, and any
    upstream RapidAPI rate-limit headers.
  - Configure daily/monthly limits per provider (`FLIGHTAWARE_DAILY_LIMIT`,
    `FLIGHTAWARE_MONTHLY_LIMIT`, `AERODATABOX_DAILY_LIMIT`, `AERODATABOX_MONTHLY_LIMIT`)
    and optional refresh cooldown (`FLIGHT_MIN_REFRESH_INTERVAL_SEC`).
  - When `fallback_on_limit` is enabled and no explicit override is active, hitting a
    provider's limit (or leaving it unconfigured) automatically falls back to the alternate
    provider; cached reads also reuse existing records across providers to avoid duplicate spend.
- **Default provider & dev/admin overrides**:
  - Set the default via `FLIGHT_PROVIDER_DEFAULT` in `.env` or at runtime via
    `PUT /api/v1/flights/settings` / `uv run tripv-server flight-settings --default aerodatabox`.
  - Admin/dev users (`is_admin=1` or listed in `TRIPV_ADMIN_EMAILS`) can set a global
    override (`provider_override` via `/api/v1/flights/settings`, `FLIGHT_PROVIDER_OVERRIDE`,
    or `flight-settings --override flightaware`), pass a per-request override
    (`GET /api/v1/flights/KL1395?date=2026-09-05&provider=aerodatabox&refresh=1`), force
    past refresh cooldown (`&force=1`), and inspect usage/limits at
    `GET /api/v1/flights/usage` (or `uv run tripv-server flight-usage`).

## Files

```
index.html         viewer page (markup + styles)
editor.html        editor page (markup + styles + schema docs)
js/viewer.js       viewer app — renders whatever config is loaded
js/item-card.js    viewer's item detail card — per-type layouts, copy, directions,
                   in-place editing — and the form for adding items and cities
js/places.js       lookups for that form: flights, airports, cities, hotels and sights
js/editor.js       editor app — validation UI, trip library, text import
js/trip-core.js    shared: helpers, schema normalization/validation, model
                   building, localStorage library, itinerary-text importer
js/demo-trip.js    the fictional bundled demo trip
js/trip-sync.js    shared: account button and dialog, syncing the library with the server
js/world-land.js   simplified world coastline data (Mercator, 4000-unit space),
                   generated from Natural Earth land polygons (public domain)
tools/build-world-land.mjs
                   regenerates js/world-land.js from a Natural Earth GeoJSON file
                   (see the header comment for usage and the data source URL)
tools/cloudflare-email-worker.js
                   starter Cloudflare Email Worker for forwarding raw RFC 822 emails
                   to POST /api/v1/inbound/email

pyproject.toml     uv project config (minimal deps: flask; dev: pytest)
.env.example       documented environment variables for the backend server
server/
  app.py           Flask app factory, health endpoint, static frontend serving
  cli.py           `tripv-server` CLI (serve, init-db, create-user, sync-airports,
                   ingest-eml, reparse-emails)
  config.py        settings + stdlib .env loader
  db.py            raw sqlite3 connection helper (WAL, FK) & migration runner
  auth.py          password hashing, opaque Bearer tokens, trip access helpers
  migrations/      numbered SQLite schema migrations (001_initial.sql, …)
  routes/          REST API blueprints (auth, trips, shares, emails, attachments,
                   journals, saved_places, airports, flights, geo)
  parsers/         RFC 822 MIME + .ics extractor, pluggable EmailParser registry,
                   and OpenRouter AI fallback parser
  services/        normalized trip_store, reconciliation engine, blob storage,
                   OurAirports sync, Google geo cache, FlightAware / adsb.lol clients,
                   travel (flights and airports → cities and local times)
tests/             pytest suite covering sync, sharing, reconciliation, email
                   pipeline, journals, saved places, airports, and flight tracking
```

## Bugs fixed while generalizing

The original single-file page had several issues that are fixed here:

- **Hardcoded dates everywhere**: the calendar months, the journey chart's month/week
  grid, and the scrubber's month ticks were all hardcoded to Jul–Oct 2026. They are
  now derived from the trip's actual time window.
- **Hardcoded timezones**: day boundaries used a baked-in UTC+2 and day numbering a
  baked-in Phoenix offset. Both now come from the trip data (`calendarOffset` defaults
  to the offset where the most time is spent; day numbers count local dates from the
  departure date).
- **Antimeridian smear**: a route crossing ±180° longitude (e.g. Seattle → Tokyo, as in
  the new demo) drew a line right across the map. Route paths now split at the
  antimeridian.
- **Unescaped HTML in tooltips/labels**: leg titles/operators in the journey-chart
  tooltip (and several other interpolations) were inserted without escaping, breaking
  on `&`/`<` and unsafe with untrusted configs. All user data is now escaped.
- **Duplicate event listeners**: `buildCalendar()`/`buildChapters()` re-registered
  click/hover handlers on every rebuild. Handlers are now bound once and delegated,
  which matters now that trips can be switched at runtime.
- **Hidden-map resize corruption**: resizing while on the Calendar/Journey tab ran the
  fit math against a 0×0 rect, producing an `Infinity` viewBox. Fitting is now deferred
  until the map is actually visible.
- **Scrubber max mismatch**: the HTML said `max="1000"` while the JS used 10000 (a
  momentary wrong position before JS ran). Now consistent.
- **Division by zero** in the journey chart when a trip has fewer than two places, and
  a spread-on-empty crash when a config has no events/stays — both guarded.
- **Dead code / markup**: unused `dayKeyList()`, a stray `j-hitm` class, a pointless
  `/1`, and the missing `</html>` are cleaned up.
- **"In town" readout** could show a hotel from a different city when stays overlapped
  a transit stop; it now also matches on the current place.
