# Airplane Tracker — Build Plan (v3)

Status: **draft v3, awaiting approval**. Nothing in here is built yet.
Research and live API checks were done on 2026-10-14/15. Re-check terms before each phase that adds a new source.

Personal ADS-B alert service. It runs in one Docker container on a home server and has a PWA web UI reachable at your own domain. Live aircraft data from free public APIs is enriched and classified (military especially), then run through **filters you build and fine-tune in a dashboard**. A filter can ask:

- is it **visible from where you are**, now or soon?
- is it **headed to an airport**?
- is it **headed into an area**?
- or anything else the aircraft data supports.

Matches are pushed to your Android phone through Home Assistant.

### What changed since v2 (from your answers)

- **Filters are the product.** The filter dashboard (§10) is the centerpiece: a visual builder, a live match preview with a "funnel" view, a backtest against recorded traffic, shadow mode, version history, and one-tap tuning from any alert. "Rules" are now called **filters**.
- **No built-in special cases.** There's no KSLN logic, flight-school or pattern-traffic detection, and no practice-approach labelling. KSLN and Smoky Hill are just places you define, and everything about what alerts is up to your filters. The app supplies generic facts (arrival score, inside-area, visibility, military score…) as filter fields.
- **Repeat suppression is opt-in.** The only always-on de-duplication is "one notification per aircraft per episode, updated in place". "Don't notify about the same aircraft again within X minutes" is an optional filter setting, **off by default** (§9).
- **Free sources only to start.** Paid sources (FlightAware, FR24) stay as future plug-ins (§3.4).
- **Cloudflare Tunnel** deployment (a `cloudflared` container next to the app). Home Assistant is reached directly on the same server.
- **New free data found:**
  - **plane-alert-db**: ~17k "interesting" aircraft with military/government/police categories and tags (ODbL).
  - **adsb.im route API**: working, with a plausibility flag.
- **JetTip** researched: it runs on the **FAA's flight-plan feed (SWIM SCDS)**, not ADS-B. That feed is free and could become an optional source (§3.5).
- **Existing GitHub projects** reviewed for reuse (§11).

---

## 1. Decisions so far

| Topic | Decision |
|---|---|
| Phone / notifications | Android, **Home Assistant Companion app**. HA runs in a container on the same server; long-lived access token approved. |
| Access | `adsb.<your-domain>` via a **Cloudflare Tunnel** container (DNS is on Cloudflare). No ports opened. |
| Server | x86-64. RAM isn't a constraint, but the app stays small. |
| Language | Python |
| Data | **Free sources only** for now; paid sources stay pluggable for later |
| Places | Home viewpoint (Salina); targets such as KSLN and the Smoky Hill range are entered as *your* config. No special handling for any of them. |
| Alerting logic | Entirely user-defined filters. Visibility defaults (15° elevation, 20/12/5 nm slant range by size) are approved as starting values and fully adjustable. |
| Repeat suppression | Optional per-filter setting, **off by default** |
| Repo | Private until the first working version (Phase 1), then public under **MIT** |

---

## 2. Recommended stack

The design goal is **one small container, one process, no extra databases**.

| Layer | Choice | Why |
|---|---|---|
| Backend | **Python 3.13, FastAPI, uvicorn (single worker), asyncio** | One event loop runs the pollers, the evaluation loop and the HTTP API. |
| HTTP client | `httpx` (async, gzip) | |
| Storage | **SQLite** (WAL) via `aiosqlite`, numbered SQL migrations | Config, places, filters (+ versions), alert history, sightings, caches, imported aircraft DBs |
| Live state | In-process memory (per-aircraft ring buffers) | Rebuilt within one poll after a restart |
| Numerics | `numpy` (prediction ensemble), `shapely` (polygon areas) | |
| Validation | `pydantic` v2 | One schema for the filter AST, API, engine and DB |
| Auth | Built-in single-user login + **TOTP 2FA** (argon2id, `pyotp`) | Internet-facing |
| Frontend | **Svelte + Vite** SPA, served by FastAPI as static files | Good fit for a rich, form-heavy filter builder with a small bundle |
| Map | **Leaflet** + OSM raster tiles (URL configurable) | Light |
| Live updates | Server-Sent Events | Heartbeat every 20 s, because Cloudflare closes idle responses after ~100 s |
| PWA | Manifest + small service worker (app shell only) | Android Chrome installs it as an app |
| Tooling | `uv`, `ruff`, `mypy --strict`, `pytest`, `respx`; `npm`, `svelte-check`, `vitest` | |
| Container | Multi-stage build, `python:3.13-slim`, non-root, `/data` volume, healthcheck | Targets: under 200 MB image, under 150 MB RSS (backtests may briefly use more), under 2% CPU average |

### 2.1 Deployment: Cloudflare Tunnel + Home Assistant on the same host

```yaml
# compose.yaml (sketch; real values come from .env)
services:
  airplane-tracker:
    image: airplane-tracker:latest
    volumes: [ "./data:/data" ]
    env_file: .env                      # HA_URL, HA_TOKEN, SECRET_KEY, TRUSTED_PROXIES…
    extra_hosts: [ "host.docker.internal:host-gateway" ]   # reach HA if it runs with network_mode: host
    mem_limit: 256m
    restart: unless-stopped
    # no "ports:" — only cloudflared reaches it
  cloudflared:
    image: cloudflare/cloudflared:<pinned>
    command: tunnel run
    environment: [ "TUNNEL_TOKEN=${CF_TUNNEL_TOKEN}" ]
    restart: unless-stopped
```

- In the Cloudflare Zero Trust dashboard, the tunnel's public hostname `adsb.<your-domain>` points to `http://airplane-tracker:8080`. This is the same pattern as your other apps.
- **Don't** put Cloudflare Access in front: it breaks PWA background requests. The app's own login + TOTP protects it.
  - *Optional extra:* a free Cloudflare WAF rate-limiting rule on `/api/auth/*`.
- Client IP for login lockout comes from `CF-Connecting-IP`, trusted only when the request arrives from the `cloudflared` container's network.
- **Home Assistant:** the app calls HA's REST and WebSocket API at `HA_URL`:
  - `http://host.docker.internal:8123` if HA uses host networking (the usual setup), or
  - the HA container name if both share a Docker network.

  The setup wizard has a "Test connection" button and lists your `notify.mobile_app_*` services to pick from.

**Auth hardening:**

- password + TOTP + 10 recovery codes; 30-day sliding `HttpOnly` / `Secure` / `SameSite=Lax` session
- lockout with exponential backoff per IP and per account
- CSRF (Origin check + token); CSP / HSTS / frame-deny headers; `/docs` off in production
- audit log of logins and changes
- nothing sent off-box (notifications etc.) contains your home coordinates

---

## 3. Data sources

> **v4 (2026-10-31, approved; merge built 2026-11-10):** use every free source plus your own receiver, merged by ICAO hex, and use paid sources (Flightradar24 first) only on demand for aircraft a filter cares about. The full list, terms, feeder perks and a sign-up checklist are in **[SOURCES.md](SOURCES.md)**. Changes to the design below:
> - **Failover becomes merge.** Every enabled live source is polled within its own budget (≤50% of its published limit) and merged by hex; the freshest position wins. Each aircraft records which sources saw it (`sources` and `seen_by_my_receiver` fields), and a **Sources report** shows how many aircraft each source saw that no other did.
> - **Local receiver** (readsb/ultrafeeder `aircraft.json`, optional 978 MHz UAT) is a source with no rate limit, polled every second over the Docker network.
> - **Paid sources are never polled continuously.** They answer only for filter candidates that the free feeds lost, and on-demand lookups, behind a monthly budget cap with a credit meter.
> - **Container images are not published** (no GHCR releases), per your decision.

### 3.1 Free live position sources (checked 2026-10-14/15)

| Source | Access | Rate limit | Terms | Live check | Verdict |
|---|---|---|---|---|---|
| **adsb.fi Open Data** — `opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{nm}` (≤250 nm) | No key | **1 req/s**; 4xx responses count toward a **temporary IP block** | Personal, **non-commercial**; **must cite and link adsb.fi** | 200 OK. Has `r`, `t`, `desc`, `ownOp`, `year`, **`dbFlags`**, `nav_heading`, `nav_altitude_mcp`, vertical rates, `squawk`, `emergency`, `category`. | **Primary** |
| **adsb.lol** — `api.adsb.lol/v2/point/{lat}/{lon}/{nm}` (≤250 nm) | No key today (a key "obtained by feeding" is planned) | Unpublished, "dynamic" | **ODbL**; contact them for production use | 200 OK, same JSON shape | **Merged** (was failover) |
| airplanes.live | — | — | — | **403** "Please contact us…" | Excluded |
| **FlyItalyADSB** — `api.flyitalyadsb.com/v2/lat/{lat}/lon/{lon}/dist/{km}` (≤500 km free) | Free key (`X-Api-Key`) | 30 req/min, 300,000/month per key | CC BY-SA 4.0, one-line credit | not polled (mock-tested only) | **Merged, opt-in** (`FLYITALY_API_KEY`) |
| **OpenSky Network** — `opensky-network.org/api/states/all` (bounding box) | OAuth2 client credentials | 4,000 credits/day (8,000 as a feeder); 1–4 credits per box by area | Non-commercial (research/education); cite OpenSky | not polled (mock-tested only) | **Merged, opt-in** (`OPENSKY_CLIENT_ID`/`_SECRET`), credit-metered. No type or registration. |

**Coverage around Salina** (live check, 80 nm around KSLN on 2026-10-15):

- 34 aircraft: mostly airliners in cruise, plus bizjets and regional jets below 3,000 ft near other airports.
- **`SAM491` (98-0001, C-32A)** was flagged military via `dbFlags=1`.
- Low-altitude coverage near Salina is measured by a Phase 1 **coverage report** (lowest altitude seen by distance from each place).
- Fighters often fly with ADS-B off. Expect heavies and helicopters more than fighters.

### 3.2 Query planning (efficient polling)

- **Never pulls global feeds.**
  - Each active place gets an **inner circle** (radius + 25 nm, polled every 10 s, 5 s while something is under 2 min out).
  - It also gets an **outer circle** (radius + horizon × 8 nm/min, ≈ 85 nm for a 10-min horizon, polled every 30 s).
  - Everything slows to 60 s when nothing is in reach.
  - Overlapping circles merge. Places within ~15 nm of each other (home, KSLN, the range) collapse into one inner and one outer query.
- **Every enabled source is polled for every circle, each on its own schedule** (one asyncio loop per source, so a slow source never delays the others). Each has its own token bucket at ≤50% of its published sustained limit, and its own circuit breaker with exponential backoff on any 4xx/429 (30 s doubling to 5 min). The Salina setup uses ~0.13 req/s per source.
- A source whose budget can't poll every circle at its interval (credit- or month-limited ones) skips circles that lie inside another circle, so it still covers the whole area, just less often.
- Credit-metered sources (OpenSky) declare a cost per request; the bucket counts credits, not requests. A source that says how long to wait (OpenSky's `X-Rate-Limit-Retry-After-Seconds`) is left alone that long, even past the 5-minute cap.
- Lookups of followed aircraft (`watch.py`) are not merged: the first healthy lookup source answers, spending its own budget.
- Bandwidth: a few KB per poll around Salina (tens of MB/day). Even very busy JFK was 32–38 KB per 80 nm poll.

### 3.3 Pluggable source interface

`Source` protocol → normalized `Observation` (nm, kt, ft, ft/min, degrees true, UTC epoch seconds). The merge layer keys on ICAO hex and keeps the freshest position.

**Merge rules** (`tracks/store.py`, built 2026-11-10): every batch from every source goes through the same track store.

- The freshest position wins (by position time). State (altitude, speed, squawk…) comes from the freshest report; a report more than 2 s older than what the track has (a slower source) only fills in what's missing (database fields, callsign, category), unless it carries a newer position (e.g. an aggregator's MLAT fix for an aircraft the receiver hears only as Mode S).
- Database fields (registration, type, owner, year, `dbFlags`) are only ever filled in, never cleared by a source that lacks them.
- Each track remembers when each source last heard it: filter fields `sources` (heard in the last 60 s) and `seen_by_my_receiver`.
- History points are kept ≥4 s apart, so 40 points still span ≥2.5 min when positions arrive every second.
- Prediction runs at most every 5 s (`MIN_CYCLE_S`), live and in replay: its on/off hysteresis counts cycles and was tuned on ~10 s polling, and merged sources deliver batches faster.

**Sources report** (`ingest/sourcestats.py`, System page): per source, status, use vs budget, aircraft seen and aircraft *only* that source saw, for the last hour, the last 24 h and per UTC day (14 days, persisted). Only positions inside the polled circles count, so receiver reports from beyond the areas and worldwide lookups don't inflate a source. Memory: 15-minute buckets of hex → source bitmask for 24 h, capped at 20,000 aircraft per bucket. Each configured source can be switched off and on from the report (setting `sources`, in backups); a switched-off source is neither polled nor used for lookups, and keeps its keys.

Kinds:

- **area** (point/radius APIs: adsb.fi, adsb.lol, FlyItalyADSB, OpenSky)
- **lookup** (paid, never polled: Flightradar24, §3.4)
- **feed** (a receiver's `aircraft.json`: everything it hears, no query area, no rate limit). Read every second, dated by our clock, recorded every 5th second, and a feed batch triggers filter evaluation at most about once a second.
- **schedule** (filed flight plans, e.g. FAA SWIM, §3.5)

Enrichment plug-ins (routes, flight plans) have their own interface with a per-source budget guard. Paid ones plug in there without touching the engine.

### 3.4 Paid options (deferred, plug-in ready)

| Service | Price | What it would add |
|---|---|---|
| FlightAware AeroAPI Personal | First $5/month of usage free; $0.005 per `/flights/{ident}`; card required | Filed origin/destination for IFR flights, including GA/bizjets |
| Flightradar24 API Explorer | $9/month, 30,000 credits | Live positions with origin/destination (**built 2026-11-17**, opt-in) |

AeroAPI isn't built until you ask. Any paid source must go through an app-enforced monthly budget cap.

**Flightradar24 (built 2026-11-17, mock-tested only; opt-in with `FR24_API_KEY`).** A lookup-only source, never polled:

- `sources/fr24.py` fetches `GET /api/live/flight-positions/full` by `registrations` and/or `callsigns` (≤15 each; FR24 has no hex filter), with `Accept-Version: v1` and a bearer key, `limit` = number of identifiers. It normalizes to `Observation` (source `fr24`); FR24's `ESTIMATED` positions are shown on demand but never fed into tracks. Flight number and ETA are shown on the aircraft page only. Origin/destination also become a **route fallback** (below).
- `ingest/fr24.py` (`FR24Service`) gates every request: on/off switch (Sources report) → per-identifier cache (`cache` table, namespace `fr24`: 60 s found, 4 min missing, rows dropped after a day) → **monthly credit cap** (`ingest/credits.py`: credits per UTC calendar month, persisted in setting `fr24_credits`, which isn't backed up; default cap `FR24_MONTHLY_CREDITS=20000` of Explorer's 30,000; a request is refused unsent if its worst case would cross the cap; HTTP 402 stops FR24 until next month) → breaker → token bucket at half of Explorer's ~10 req/min (one request per 12 s).
- Credits are estimated, since FR24 doesn't publish a per-endpoint price in its API spec: `FR24_CREDITS_PER_FLIGHT` (default 8, above the ~6 a third party reported) per flight returned, at least one per request. The Sources report's "Check FR24's own count" calls `/api/usage` (30 days) to calibrate it.
- **When FR24 is called:** (a) **on demand**: "Look up on Flightradar24" on the aircraft page, also for an aircraft out of range (hex → registration from the database, or the current callsign), and "Look up on FR24" in a filter's "Following anywhere" list for a followed aircraft no free source has heard for 90 s (`/api/watch` reports `lost`; same lookup API, switch and cap); (b) **gap-fill** (`FR24_GAP_FILL`, default on): every 30 s, one request for filter candidates that no free source has heard for 90 s: followed aircraft (`watch.py`), and, only when the setting `sources.fr24_gap_fill_matched` is on (default off, user decision 2026-12-06; a checkbox next to the FR24 controls in the Sources report, `PUT /api/fr24/settings`), also aircraft that matched a filter in the last 30 min. The setting is global, not per place or filter: it decides how credits are spent, not what alerts. Each is asked again every 5 min while FR24 finds it, backing off to 6 h while it doesn't, and forgotten when a free source hears it. Gap-fill also stays under an even-pace line (the cap spread over the month, plus one day's share), so it can't use up the month before your own lookups.
- **Routes from FR24 answers** (user decision 2026-12-06): when a lookup or gap-fill answer names origin and destination, `FR24Routes` (`ingest/fr24.py`) keeps it as the route of that flight (source `fr24`), keyed by hex and callsign, for 12 h and only while the aircraft keeps that callsign. `Runtime.route_for` uses it **after** a filed SWIM plan and a known free route (adsb.im today; standing-data/adsbdb would slot in before it), so `route_origin`, `route_destination`, `destined_for` and `departed_from` work for flights only FR24 knows. FR24 is never asked just for a route. Kept in memory (≤2,000), rebuilt at start from the private `fr24` cache rows; the aircraft page shows the route with its source.
- FR24 data (positions and routes) is never recorded (so never in replay fixtures), exported, backed up or committed. The Sources report shows credits this month vs the cap, today's credits and lookups by kind; positions FR24 adds aren't counted as "seen" there.

### 3.5 What JetTip does, and whether to copy it

[JetTip](https://blog.jettip.net/real-time-faa-data-is-now-powering-jettips-smart-flight-alert-system) alerts on rare aircraft (special liveries, charters, unusual types) coming to *your* airport. Its post of Oct 2023 says it runs on a **real-time feed from the FAA's SWIM Cloud Distribution Service (SCDS)**, *not* ADS-B. It mentions ADS-B only as a possible future addition. That's why it can warn **hours ahead**: broad flight plans (carrier + flight number) appear **24–36 h before departure**, though tail numbers often only near departure.

**FAA SWIM SCDS:**

- **free** for non-operational use (developers, hobbyists); sign-up via the FAA SWIFT portal, per-service access agreement, approval historically within ~72 h
- streams US flight-plan and flight data (e.g. TFMData) over a Solace JMS connection
- sensitive flights, including military, are reportedly **excluded** (per a pre-launch article; to verify)

**Fit for this app:** a good **optional "schedule" source** for *civil* aircraft ("a 747 has filed a flight plan into KSLN for 14:20 tomorrow"), feeding the same filters with an `arrival_filed` fact. It won't help with military traffic. It adds a Solace client dependency and a continuous national stream to filter locally: more CPU/RAM than ADS-B polling, though still modest.

**Recommendation:** Phase 5, only if you want "scheduled visitor" alerts. ADS-B stays the core because it sees military, unfiled and VFR traffic.

### 3.6 FAA SWIM schedule source (built 2026-11-17, mock-tested; waiting on SCDS registration)

- **Feed:** SCDS subscription to **TFMS Flight Data** (`tfmDataService`, the ASDI successor). It's one national stream of `fltdMessage`s (flight plan, modify, times, track, departure, arrival, cancellation) with the flight's identity as attributes (`acid`, `depArpt`, `arrArpt`, `flightRef`, `sourceTimeStamp`). We use plans, times, aircraft type, status and departure/arrival reports, not TFMS positions (ADS-B has better ones). Airports come as ICAO (KDEN) or FAA (DEN) codes; they're resolved through OurAirports.
- **Opt-in:** on only when `SWIM_HOST`, `SWIM_VPN`, `SWIM_USERNAME`, `SWIM_PASSWORD` and `SWIM_QUEUE` are set. The Solace client (`solace-pubsubplus` 1.11.0, Apache-2.0, ~5 MB wheel, ~15 MB installed, ~7 MB RSS once imported, measured in the image) is an optional `swim` extra that the Dockerfile installs (build arg `UV_EXTRAS=` leaves it out); it is imported lazily, so the app runs without it and tests never load it.
- **Threads → asyncio:** `sources/swim.py` connects (TLS with the system CA store, compressed transport, durable non-exclusive queue, auto-ack) and parses. Solace calls `ingest/swim.py` on its own thread for each message: inflate (bounded to 2 MB), then a byte regex on the message headers keeps only documents that mention one of your **airport places** or the **registrations of followed aircraft** (GA plans file under the N-number). Kept documents go into a bounded queue (500 documents / 8 MB, oldest dropped); an asyncio task drains it, parses in a worker thread and merges into the store. Reconnects back off exponentially from 10 s to 10 min; the System → Sources report shows state, messages/min, kept/irrelevant/dropped counts and the last error, and the per-source switch turns it off (disconnects).
- **Store** (`ingest/swimstore.py`): one record per TFMS flight reference, merged field by field (late messages only fill gaps). At most 20,000 flights in memory, 3 days in SQLite (`swim_flights`, migration 0009), never exported.
- **Matching:** a live aircraft matches a plan by callsign, or by registration for GA, within the plan's window (2 h before departure until 30 min after arrival); a plan in progress wins over the next leg. TFMS carries no ICAO hex.
- **Routes:** a matched plan becomes the aircraft's route (source `faa-swim`) before adsb.im, so `route_origin`, `route_destination`, `destined_for` and `departed_from` use it, with the usual plausibility check; adsb.im isn't asked for those callsigns.
- **Filter fields** (group "Filed plan"): `has_filed_plan`, `filed_origin`, `filed_destination`, `filed_aircraft_type`, `filed_status`, `filed_departure_in_s`, `filed_arrival_in_s`, and per airport place `filed_to_place`, `filed_from_place`, `filed_eta_s`. Unknown (not false) when SWIM isn't configured. The backtest uses the stored plans, so it only knows the last 3 days.
- **Filed flights not yet in ADS-B range** ("a C-17 filed into your airport for 14:20"): opt-in per filter, through the same engine; see §10.1c. The System page lists upcoming filed flights for your airports. Areas aren't used for filtering: TFMS routes are fix names, not cheaply placed on a map.

---

## 4. Places

| Kind | Defined by | Facts it provides to filters |
|---|---|---|
| **Viewpoint** | Point + elevation; visibility settings; optional date window or GPS expiry ("Use my location") | distance, bearing, elevation angle, slant range, `visible_now`, `predicted_visible` + ETA |
| **Airport** | ICAO code; position, elevation and runways auto-filled from OurAirports | distance, `arrival_score` (generic, §6.2), `claimed_destination == this`, ETA |
| **Area** | Polygon (draw, or paste coordinates; FAA airspace search later) or circle; optional altitude band and active schedule | `inside_now`, time inside, `predicted_entry` + ETA |

Places carry no behavior of their own; filters decide what matters. Place conditions can also target **any active viewpoint** (home, or a travel viewpoint while its dates are active), so one filter follows you on trips: yes/no fields are true if true for any viewpoint, distances take the nearest. Places can carry **active dates** (trips) and **weekly active hours** (e.g. a range's published hours, exposed as the "Within the place's active hours" field). Your starting set is entered in the app and stored in `/data`, not the repo:

- **Home viewpoint**
- **KSLN**: auto-filled
- **Smoky Hill R-3601A/B** area: paste the 7 vertices from 80 FR 60528 (38°45′20″N 97°46′01″W … 38°45′20″N 97°56′01″W), surface–FL230

Default visibility settings for a viewpoint (approved as a starting point, all editable):

- minimum elevation angle 15°
- maximum slant range 20 nm for heavy/large, 12 nm for medium, 5 nm for light/rotorcraft

---

## 5. Enrichment and military classification

### 5.1 Enrichment sources (downloaded at runtime, cached in SQLite; never committed)

| Need | Source | License | Notes |
|---|---|---|---|
| Type, registration, description, year, owner, military/LADD/PIA flags | **tar1090-db** `aircraft.csv.gz` (~622k rows) + `ranges.json` (32 military address blocks) | No license file; personal use | Weekly refresh. Also yields `type_stats` (share of military airframes per type). |
| **"Interesting" aircraft list** with categories and tags | **plane-alert-db** (`sdr-enthusiasts/plane-alert-db`) — `plane-alert-db.csv`, ~17.3k aircraft | **ODbL 1.0 / DbCL 1.0** | Columns: ICAO, registration, operator, type, ICAO type, **CMPG** (Civ/Mil/Pol/Gov), **Tag 1–3**, **Category** (54, e.g. *USAF*, *Zoomies* (fast jets), *Oxcart* (intel), *Gunship*, *Special Forces*, *UAV*, *Toy Soldiers* (armies), *Dictator Alert*…), link. Weekly refresh. Optional `plane_images.csv` (~12k photo links) for the UI. |
| US civil register: N-number, registrant name and **registrant type** (individual, corporation, government…), manufacturer/model, year, aircraft and engine type | **FAA Releasable Aircraft Database** `ReleasableAircraft.zip` (~60 MB; MASTER.txt ~200 MB uncompressed, ~300k aircraft) | US government work, public domain | Weekly check with `If-None-Match`/`If-Modified-Since` (the FAA rebuilds it daily). MASTER and ACFTREF are streamed out of the zip and inserted in batches of 5,000, so the import adds ~5 MB peak RSS (measured on a full-size synthetic file) and ~30 MB to the database; street addresses are never imported. Members over 1 GB uncompressed are refused. If the FAA refuses the download, a copy you put in `/data/datasets/ReleasableAircraft.zip` is imported instead. |
| Last resort for registration, type, owner | **hexdb.io** `GET /api/v2/aircraft/{hex}` | No published terms or limits; credited on the System page | Only for tracked aircraft whose registration, type or operator is still unknown after the live data, tar1090-db and the FAA registry; filter matches go first. One request at a time, ≥2 s apart, ≤2,000 a day, never a crawl; circuit breaker with hard backoff (30 s → 5 min, or `Retry-After`) on any 4xx/5xx except its documented "aircraft_not_found" 404. Cached in `cache` (hits 30 days, misses 3 days). `HEXDB_ENABLED=false` turns it off. Its route endpoint isn't used: its routes are old (2014 timestamps) and adsb.im already covers routes with a plausibility flag. |
| Operator from callsign | VRS standing-data airlines | CC0 | `ownOp` is the registered *owner* (often a bank trustee) |
| Routes by callsign | **adsb.im** `POST /api/0/routeset` (batch, returns multi-leg routes + **`plausible`** flag; tested OK). Further sources (standing-data, adsbdb) can plug into the same `RouteService` if adsb.im ever stops answering. | adsbdb route data not redistributable | Cached 24 h (misses 6 h). Batched, ≤1 request per 30 s. adsb.lol's routeset returned empty. Military and GA callsigns come back "unknown", as expected. Our own plausibility check allows 30 nm off-route near airports, growing to 150 nm mid-route. |
| Airports, runways, elevations | OurAirports | Public domain | Airport places, arrival score |
| Viewpoint elevation | USGS Elevation Point Query Service (once per viewpoint) | Public | Manual override |

**Precedence** for registration, type, type description, owner and year (`enrich/enricher.py`, `tracks/store.py`): the live source's own database fields (adsb.fi/adsb.lol send `r`/`t`/`desc`/`ownOp`/`year`) → tar1090-db → FAA registry (only for hexes in the US civil block `a00000–adf7c7`) → cached hexdb.io answer. Each fallback only fills fields that are still empty, and remembers which ones it filled (`AircraftInfo.provenance`). FAA-only facts (registrant type, aircraft type, engine type) are always taken from the registry. Filters that follow a registration also resolve N-numbers through the FAA registry.

### 5.2 Military classifier (FR24-style, explainable)

FR24's military filter isn't publicly documented; it appears to use their own aircraft database. Ours **combines independent signals into a score with visible reasons**. The score and each signal are filter fields, so you decide how strict to be.

| Signal | Default weight | Source / example |
|---|---|---|
| `dbFlags` military bit (API) or tar1090-db flag | 0.9 | `SAM491` 98-0001 C-32A had `dbFlags=1` |
| **plane-alert-db CMPG = Mil** | 0.9 | ~9.9k military airframes, with category/tags explaining *what* it is |
| ICAO address in a military block | 0.85 | tar1090-db `ranges.json` (US `adf7c8–afffff`) |
| Military-only type (≥95% of airframes military) | 0.8 | Derived from tar1090-db: 42 types, e.g. `C17`, `K35R`, `B52`, `B1`, `F35`, `F15`, `A10`, `C30J`, `V22`, `P8`, `E6`, `R135`, `C5M` |
| Dual-use type | 0.2–0.5 (scaled by share) | `H60`, `C130`, `F16`, `T38`, `TEX2`, `BE40` (T-1A), `B350` (C-12), **`B762` (the KC-46A is typed as a 767-200)** |
| Owner/operator text | 0.8 | "AIR FORCE", "NAVY", "ARMY", "MARINE", "NATIONAL GUARD", "COAST GUARD" |
| Callsign list | 0.6 | `RCH`/`REACH`, `SAM`, `SPAR`, `EXEC`, `VENUS`, `PAT`, `CNV`, `NAVY`, … (editable) |
| Tactical-callsign heuristic | 0.3 | Word + 2–3 digits with no airline match, e.g. `HOOK21` |
| Registration pattern | 0.6 | US serial `NN-NNNN(N)`, UK `ZZ123`, … (editable regexes) |
| **Your overrides** | Final | Mark any hex or registration military or not |

- Score = 1 − ∏(1 − wᵢ). Weights and lists are editable in the dashboard.
- **Government** and **police** are separate classes (plane-alert-db CMPG Gov/Pol, owner text such as FAA, CBP, "STATE OF …", and FAA registrant types listed in the classifier setting `government_registrant_types`, default `["government"]`, which the Military page shows as a checkbox). The FAA registrant type is not a military signal: military aircraft aren't on the civil register, while "Government" covers federal, state and local owners, police included. FR24 lumps these together with military; here they're separate fields.
- Validation: compare against the `dbFlags`-only baseline on recordings. The dashboard lists "possible military" (score 0.3–0.6) for review.
- **Suggestions from your overrides** (*done*, `classify/suggest.py`). Marking an aircraft stores a snapshot of what the classifier saw (callsign, registration, owner, flags), because callsigns are transient. The review page re-runs the one classifier over your marks (live track first, then the snapshot, then the datasets) and suggests edits you accept or dismiss: add a callsign prefix (≥3 aircraft marked military with the same letters+number callsign and none marked not military), remove a listed prefix or owner word (≥3 marked not military, none military), add an owner text as an owner word (≥3 marked military, no word matches it yet), or move a signal weight one slider step at a time (0.05) to the smallest change that brings ≥3 of your marks in line without flipping any other mark. Each comes with a reason, the aircraft behind it, and how many tracked aircraft it would flip right now. Nothing changes until you accept; accepting edits the same classifier settings as the sliders and lists, so live alerting, the preview and the backtest follow. Dismissed suggestions stay dismissed (setting `military_suggestions`, in backups) until you restore them. Two settings on the page: the minimum number of agreeing marks (default 3, 2–20; "≥3" above means this number), and an opt-in to bring a dismissed suggestion back once twice as many aircraft support it as when you dismissed it.

---

## 6. Destination and arrival facts (generic)

### 6.1 Claimed destination

- Resolution order (built): filed FAA SWIM plan → adsb.im routeset (→ VRS standing-data → adsbdb, not built) → a route a Flightradar24 answer carried (lookup or gap-fill only; FR24 is never called for a route). An unknown free route counts only when nothing else knows the flight.
- **Plausibility check** always runs: adsb.im's own `plausible` flag, plus our own great-circle check. adsbdb once listed DAL1061 as BOS→SFO while it sat at 75 ft beside JFK.
- Filter fields:
  - `origin`, `destination`, `route_legs`
  - `route_source`
  - `route_plausible`
- Shown as "→ KSLN (adsb.im, plausible)" or "→ KSLN? (route DB, implausible)".

### 6.2 Arrival score (any airport place, no airport-specific logic)

A 0–1 `arrival_score` per aircraft per airport place, from generic signals:

- distance and altitude above the field
- descending, or level low; `nav_altitude_mcp` below current altitude
- decelerating
- track toward the airport, or aligned with any of its runways' extended centerlines
- altitude consistent with a ~3° descent

High scores also switch the predictor to a runway-approach projection (§7). How you use the score is up to your filters. For example:

- `arrival_score ≥ 0.7`
- `destination = KSLN OR arrival_score ≥ 0.5`
- exclude whatever operators you don't care about

### 6.3 Area facts

`inside_now`, `seconds_inside`, `predicted_entry` (+ ETA and confidence), and `in_altitude_band`. The area's optional schedule (e.g. active Mon–Sat 0900–1700) is just another field you can filter on.

---

## 7. Prediction approach

The goal is to produce **predicted facts** (`predicted_visible`, `predicted_entry`, `predicted_arrival`) with ETA and confidence, early enough to step outside, without false alarms from maneuvering aircraft. Filters consume them like any other field.

### 7.1 Geometry
- Local tangent plane per place; error negligible within 250 nm.
- CPA `t* = clamp(-p·v/|v|², 0, H)`; circle-entry ETA from the quadratic; curved paths sampled at 10 s; polygon entry via `shapely`.
- **Visibility:**
  - elevation angle `atan2(alt_ft − viewpoint_elev_ft, ground_dist_ft)` ≥ the viewpoint's minimum, **and**
  - slant range ≤ the size-based limit.
- Optional day/night flag from sun position.

### 7.2 Kinematics per aircraft
From a ring buffer of the last ~40 positions:

- smoothed track/speed; turn rate over ~60 s and its variability over ~2 min (the "maneuvering" signal)
- vertical: `geom_rate`, falling back to `baro_rate`
- **autopilot intent:**
  - a `nav_heading` more than 5° off the current track ⇒ project a standard-rate turn onto it
  - `nav_altitude_mcp` caps the climb/descent

### 7.3 Two-stage prediction
1. **Gate** (all aircraft, every update): straight line + `nav_heading` turn over horizon `H` (default 10 min, configurable). Candidates pass near or toward a place.
2. **Ensemble** (candidates only, numpy): 64 sampled trajectories.
   - track/speed noise by data quality
   - turn rate = observed (decaying) + maneuver-scaled noise
   - some samples follow the `nav_heading` turn
   - vertical rate levels at the selected altitude

   Built once per aircraft per cycle in an aircraft-centred plane and shared by every place (each place only shifts it), vectorized over time with closed forms. About 40 ms per cycle for 60 aircraft and 3 places.

   **Arrivals** don't use the ensemble: `predicted_arrival` comes from `arrival_score` (§6.2) with ETA = (distance + 3 nm if not lined up) / ground speed. Its confidence is discounted while the aircraft is turning or maneuvering (≈0.8 at 1°/s, ≈0.14 at 3°/s) unless it's lined up with a runway, because the score reads the current heading. That's a generic kinematic factor, not pattern detection: the `arrival_score` field itself is unchanged.

   Outputs:
   - `p_success` per predicted fact
   - `eta_p10/p50/p90`
   - CPA, elevation angle, direction
   - predicted-path polyline + uncertainty band

### 7.4 Confidence and lead time
```text
confidence = p_success × q_data × q_horizon × q_corroborate   (clipped to [0, 1])
  q_data        position age, MLAT/TIS-B, NIC/NAC, history length (<30 s ⇒ cap 0.5)
  q_horizon     exp(−ETA/τ); τ ≈ 12 min cruise, ≈ 5 min below 5,000 ft AGL
  q_corroborate claimed destination agrees/disagrees; arrival score; stability over recent updates
```

- **Hysteresis:** a predicted fact turns true at ≥ θ on 2 consecutive evaluations, and false after 3 evaluations below θ − 0.15.
- Lead time and minimum confidence cascade global (Settings → Prediction, 10 min / 0.6 to start) → place (optional override) → filter. At the filter level they're ordinary conditions on the `*_eta_s` and `*_confidence` fields (e.g. "visible ETA ≥ 90 s" for a minimum lead), so they work the same in the live preview and the backtest.
- `predicted_*` is true only while the hysteresis is on. An aircraft that's already visible/inside counts as predicted with ETA 0, so "predicted visible" filters don't drop it as it arrives.

### 7.5 Testing against recorded flight data
1. **Synthetic scenario tests:**
   - straight overflight; near miss at 1.05·R; turns toward/away
   - orbit; holding; straight-in and turn-to-final approaches
   - polygon entry; racetrack inside a polygon
   - stale/MLAT jitter; squawk glitch
2. **Recorder** (on from Phase 1): compact hourly NDJSON.gz under `/data/recordings`, 14-day retention (configurable), scenarios can be pinned.
3. **Replay harness** with an injected clock. Ground truth is taken from the recording's future. It reports:
   - precision, recall, false alarms per day
   - achieved lead time, ETA error, calibration (reliability, Brier)
   - classifier agreement vs `dbFlags` (Phase 4)

   Parameter sweeps; tune on some days, validate on others. The same engine powers the dashboard **backtest** (§10.3).

   Implemented as `app/replay` and `python -m app.replay [--from 2026-10-01T08:00] [--days N] [--lead S] [--confidence C] [--json]`, using the places, filters and settings in `DATA_DIR`. Definitions:
   - **event**: the aircraft becomes visible from a viewpoint (`visible_now`), enters an area (`inside_area`), or reaches an airport (within 2 nm and below 1,000 ft above the field, or on the ground within 3 nm). Onsets within 2 min of the last one are the same event (flicker). Events less than 60 s after first contact count as events but not as *predictable* ones (the recall denominator).
   - **alarm**: `predicted_*` turns on while the event hasn't happened yet. It's true if the event follows within lead time + 2 min, otherwise a false alarm. Alarms still open when the recording ends are left out.
   - **calibration**: confidence sampled every 30 s per pair before the event; outcome = event within the lead time. Reports Brier score and ECE over 10 bins.

   First numbers (defaults): on 5.5 h of real night-time traffic around the home example, *visible*: predictor recall 0.93 (14/15), precision 0.88, median lead 153 s (p10 126 s), median ETA error 6 s, ECE 0.09; adsb-alarm baseline precision 0.54 with about 6× the false alarms. Median lead is under the 3 min target; tuning on more days is Phase 4.
4. **Baseline to beat:** the simple heuristic used by [adsb-alarm](https://github.com/stfnhh/adsb-alarm): "track within 90° of the bearing to you and distance decreasing".
5. **CI fixtures:** synthetic, or short attributed adsb.lol (ODbL) excerpts only.
6. **Initial targets:**
   - ≥90% recall for steady tracks with ≥3 min median lead
   - ≤1 false predicted alert per place per day at defaults
   - calibration error ≤0.1

---

## 8. Data model (SQLite)

```text
settings(key PK, value_json)
users(id PK, username, pw_hash, totp_secret_enc, recovery_codes_hash_json, created_at)
sessions(id PK, user_id, created_at, expires_at, last_seen_at, ip, user_agent)
audit_log(id PK, at, actor, action, detail_json)

places(id PK, name, role ('viewpoint','airport','area'), lat, lon, elevation_ft, radius_nm,
       polygon_geojson, alt_floor_ft, alt_ceiling_ft, airport_icao, visibility_json,
       active_from, active_until, schedule_json, defaults_json,   -- lead/confidence overrides
       enabled, source ('manual','geolocation','airport_lookup'), created_at)
runways(airport_ident, le_ident, he_ident, le_heading, he_heading, le_lat, le_lon, he_lat, he_lon, length_ft)

filters(id PK, name, enabled, mode ('live','shadow'), folder, sort_order,
        current_version_id, created_at, updated_at)
filter_versions(id PK, filter_id, version, definition_json,   -- the filter AST (below)
                note, created_at)
exclusions(id PK, scope ('global', filter_id), kind ('hex','reg','type','operator','callsign','expr'),
           value, until, note, created_at)                     -- quick mutes from notifications/alerts

military_overrides(key PK, is_military, note, created_at,
                   snapshot_json)   -- classifier inputs when marked (feeds review suggestions)
classifier_settings(key PK, value_json)  -- signal weights, callsign/registration/operator lists

alerts(id PK, dedup_key, hex, callsign, reg, type_code, filter_id, filter_version_id, place_id,
       mode ('live','shadow'), state ('predicted','active','ended'),
       first_seen_at, predicted_at, entered_at, closest_at, ended_at,
       best_confidence, eta_at_alert_s, cpa_nm, cpa_alt_ft, cpa_bearing_deg, elevation_deg,
       facts_json,          -- every field value at alert time (powers "why did this fire?")
       feedback ('up','down', NULL))
notifications(id PK, alert_id, channel, sent_at, kind ('new','update','emergency','digest'),
              payload_json, ok, error)
suppression_state(key PK, last_notified_at, count_window)     -- only used by opt-in suppression settings

sightings(hex, place_id, day, type_code, first_at, last_at, min_dist_nm, PK(hex, place_id, day))   -- history fields

aircraft_db(icao PK, reg, type_code, flags, descr, year, own_op, db_version)
plane_alert(icao PK, reg, operator, type, icao_type, cmpg, tag1, tag2, tag3, category, link, db_version)
mil_ranges(start_hex, end_hex)
type_stats(type_code PK, airframes, military_share)
icao_types(type_code PK, description, wtc, engine_type, engine_count)  -- if available from tar1090-db
airlines(icao PK, name, iata, callsign_tele, country)
airports(ident PK, icao, iata, name, lat, lon, elevation_ft, type)
routes(callsign PK, legs_json, plausible, source, fetched_at)
cache(namespace, key, value_json, fetched_at, ttl_s, negative, PK(namespace,key))
source_status(name PK, last_ok_at, last_error, consecutive_failures, requests_today)
```

---

## 9. Notifications (Android)

> **2026-10-31: Home Assistant removed; ntfy is the only notifier (§9.1, built).** The HA table below is kept as history: the episode, de-duplication, suppression, template and photo rules all carry over unchanged.

Notifications go to `notify.mobile_app_<phone>` via HA's REST API. Delivery works off-network through HA's push relay. The cap is 500/day/device.

| HA Android feature | Use |
|---|---|
| `channel` | Each filter picks an Android **notification channel** (e.g. "Aircraft – Military"); sound, vibration and importance are then set per channel in Android |
| `importance: high`, `priority: high`, `ttl: 0` | Immediate delivery |
| `tag` | **Update in place** (ETA changes, predicted → overhead) instead of stacking |
| `chronometer` + `when` | Live ETA countdown. When the ETA moves by ≥60 s, the notification is re-sent in place with `alert_once` (silent): at most 3 updates per notification, ≥60 s apart, counted against the daily ceiling. Per-filter switch, on by default. |
| `timeout` | Auto-dismiss after it has passed |
| `clickAction` | Opens the PWA on that aircraft |
| `actions` | "Mute this aircraft…", "Mute this type for this filter…", "Snooze filter 1 h", "👎 not interesting". Received via HA's WebSocket API (`mobile_app_notification_action`) and written as exclusions/feedback. |
| `image` | Aircraft photo from plane-alert-db links (public URLs, no home data). Planespotters.net photos are shown only in the web UI, because their terms require a visible photographer credit and link next to the image, which a notification can't carry. |
| `channel: alarm_stream` | Optional per filter: sounds even in Do Not Disturb |

**Message content is a per-filter template** built from any fields. The default looks like:

```text
✈ C-17A Globemaster III · visible from Home in ~4 min   [countdown]
RCH452 · USAF (military: DB flag, plane-alert Mil/USAF, type C17)
Passes 1.2 nm NW at ~3,500 ft AGL, ~45° up, heading SE · 280 kt, descending
Route: KDOV → KSLN? (implausible) · Arrival score KSLN 0.82 · confidence 81%
Filter: Military over home
```

**De-duplication:**

- **Always on (not a filter):** one notification per *aircraft × filter × place episode*, updated in place. Without this, every 10 s poll would re-notify.
  - An episode ends when the condition has been false for 2 min, or the aircraft has been lost for 5 min.
  - If it matches again later, that's a **new episode and a new notification**.
  - Multiple filters matching one aircraft at once → one combined notification.
- **Optional (all off by default), per filter or global:**
  - "don't notify about the same aircraft again within X minutes"
  - max notifications per day
  - global rate cap with digest
  - quiet hours (with per-filter bypass)
- **Safety ceiling:** a configurable ceiling (default 400/day) keeps you under HA's 500/day limit. If it's ever reached, the dashboard shows a warning.

**Backup channel:** dropped in favour of ntfy (below).

### 9.1 ntfy (built 2026-10-31; setup guide in NTFY.md)

You'll run **ntfy** in its own container on the same server. The app gets an `NtfyNotifier` behind the same `Notifier` interface, so everything above (episodes, combined notifications, opt-in suppression, shadow mode, backtest) is unchanged.

**Setup:**
- `binwiederhier/ntfy` with `auth-file`, `auth-default-access: deny-all`, `cache-file` (missed messages survive restarts), `attachment-cache-dir`, `base-url` = its public hostname, `behind-proxy: true`.
- Its own Cloudflare Tunnel hostname (e.g. `ntfy.example.com`), so the phone receives notifications away from home. The app publishes to that URL, or to `http://ntfy` if both stacks share a Docker network. ntfy keeps WebSockets alive every 45 s, under Cloudflare's ~100 s idle cut-off.
- The app publishes with a write-only token; the phone subscribes as a read-only user. One private topic with a random name.
- Android app: enable **instant delivery** (a foreground service). Self-hosted servers don't use Firebase, so this is how messages arrive immediately; battery use is reported as negligible.

**Mapping from the HA design:**

| ntfy feature | Use |
|---|---|
| Priority 1–5 | Filter priority low/normal/high/urgent → 2/3/4/5. ntfy's Android app has a channel per priority, so sound, vibration and "override Do Not Disturb" are set per priority level in Android (replaces HA channels and `alarm_stream`; the UI no longer shows them). |
| Title, message, tags | Same templates; tags add emoji (✈️, 🪖 for military). |
| Click | Opens the PWA on that aircraft. |
| Attach (URL) | plane-alert-db photo link (no home data). |
| Actions | "Open" (view), "Mute 1 day" and "Not useful" (http). The phone calls back the app with a **signed, single-purpose token** per notification (expires after 24 h), because it has no web session. That endpoint accepts only those tokens, is rate limited, and can only mute or rate that alert. |
| Sequence ID (ntfy ≥ 2.16) | **Update in place** per aircraft (`aircraft-<hex>`): ETA changes and combined notifications replace the previous one silently. |
| Countdown | ntfy has no live chronometer, so the message starts with the absolute ETA ("ETA 14:32") and the notification is replaced in place when it shifts (same rules as before: ≥60 s shift, ≤3 updates). |

**Limits:** a self-hosted ntfy has no 500/day cap, so the safety ceiling becomes a per-notifier setting (still on by default as a runaway guard). Nothing sent to ntfy contains home coordinates.

---

## 10. The filter dashboard (centerpiece)

The design goal is that tuning "what reaches my phone" is fast, visual, safe to experiment with, and explainable.

### 10.1 Filter model

A filter is a **JSON expression tree**: nested groups **ALL / ANY / NONE** of conditions `field op value`. Each filter also has:

- **places**: each place-related condition names its place ("Distance from Home < 10 nm", "Inside area Smoky Hill"), so one filter can combine several places. A *display place* sets the distance and direction used in notification text.
  - **Pseudo places** (place ids ≤ 0; real ids are ≥ 1): `0` = any active viewpoint, `-1` = any active airport, `-2` = any active area (built 2026-12-06). Any active viewpoint aggregates per field (any/min/max). Any active airport/area **binds one place**: the filter matches if some enabled, active place of that role satisfies it, with every condition naming the pseudo place tested against that same place (so "arriving soon" and "arrives within 10 min" can't be satisfied by two different airports, nor "within 3 nm" and "below 1,000 ft"). Airport and area bind independently. Scoping: the root is one scope; each "none of" group picks its own place ("none of: within 5 nm of any active airport" = near no airport); a negative test on one condition (is no, is not, ≠, doesn't match, includes none of, is unknown) must hold for every active place of the role. Candidates are tried nearest first, so the reported place is the nearest one that matched; "why not?" shows the place that came closest (most top-level conditions passing). The engine (`filters/engine.py`) does this for live alerting, preview, funnel (an aircraft stays in while some place passes every step so far), "why not?" and the backtest. Explanations say which place: "Arriving soon (any active airport: Salina (KSLN))". Stored alert facts expand each pseudo-place fact to every candidate place plus the candidate list (`_places@-1`), so "why did this fire?" replays it. As a display place, `-1`/`-2` mean the place the filter matched (else the nearest active one), and the alert records that concrete place (`alerts.place_id`; with no display place, the matched place). Episodes stay one per filter × aircraft: an aircraft switching from one airport to another mid-episode isn't a new alert. Backup keeps pseudo ids as they are. New filters default their display place to the matched airport (else area, else home).
- **timing**: predicted facts (Phase 3) are fields like any other (`predicted_visible`, ETA, confidence), so "now" vs "soon" is expressed with conditions
- **notification settings**: channel, priority, template, optional suppression

Global and per-filter **exclusions** (quick mutes) apply on top.

**One engine** compiles the tree into fast Python predicates. It is used identically for:

- live alerting
- the live preview
- the backtest over recordings

Preview and backtest therefore always agree with what would actually notify.

**Field catalog** (each with type, units, help text and autocomplete):

| Group | Fields |
|---|---|
| Identity | hex, registration, callsign, flight number, airline (from callsign), owner/operator, FAA registrant type |
| Aircraft | ICAO type, type description, manufacturer, emitter category, wake class, engine type/count (if available), year built, FAA aircraft type, FAA engine type |
| Classification | military score + each military signal, government, police, plane-alert CMPG / category / tags, LADD, PIA |
| State | altitude (baro/geo, MSL/AGL), ground speed, vertical rate, track, squawk, emergency, on-ground, position source (ADS-B/MLAT/TIS-B), data age |
| Relative to place | distance, bearing (or compass sector), elevation angle, slant range, `visible_now`, `inside_now`, `seconds_inside`, `arrival_score` |
| Predicted | `predicted_visible` / `predicted_entry` / `predicted_arrival`, ETA, CPA distance, CPA altitude, confidence |
| Route | origin, destination, legs, route source, route plausible |
| History | times seen at this place in the last N days, first-ever sighting, last seen. This enables JetTip-style **"rare visitor"** filters without any built-in definition of "rare". |
| Time | local time of day, day of week, date range, day/night |

*Built (Phase 4):* a sighting is a local day on which the aircraft came within a place's **watch radius** (`radius_nm`). Fields, all per place: `visits_prev_30d`, `days_since_visit`, `first_visit` and `type_visits_prev_30d` (days any aircraft of the type was there). They count only days **before today**, so being here now doesn't change them, and replays and backtests see only the history before the replayed day. History is kept 180 days. Today's sightings stay in memory and are flushed every minute; past days load lazily per aircraft and type into bounded caches. Day/night: `sun_elevation_deg`, `daylight` (sun above −0.833°) and `dark` (below −6°, after civil twilight), per place, from the NOAA solar equations.

**Operators:** `=`, `≠`, `in list`, `glob`, `regex` (validated), `<`, `≤`, `between`, `exists`, `is true/false`.

### 10.1a Following specific aircraft anywhere (built 2026-10-31)

Any enabled filter condition **"registration is / is any of …"** or **"hex is / is any of …"** (not inside a "none of" group) puts those aircraft on a **watchlist**. The poller looks them up wherever they are, using the aggregators' per-aircraft endpoints (`/v2/hex/{a,b,…}` on adsb.fi with adsb.lol as failover): one request per minute covers up to 40 aircraft, sharing the same budget and circuit breaker as area polls. Registrations resolve to hex through tar1090-db; unknown ones are looked up by registration every 5 minutes until found.

- Such a filter needs no place condition: it alerts once per appearance (episode), anywhere the community feeds see it. A new appearance after it's been gone a few minutes is a new alert.
- New generic facts: `nearest_airport`, `nearest_airport_nm` and `near_description` ("26 nm SW of Dover AFB (KDOV)", "at …" within 3 nm), from the large/medium airports in OurAirports. More than 100 nm from the display place, the default title says where it is instead of a distance from home.
- UI: a "Specific aircraft, anywhere" template, registration autocomplete from the aircraft database, a "Following anywhere" panel in the editor (flying or not, where), and "Follow anywhere" on any aircraft page.
- **Limits:** only while the aircraft transmits and is within some feeder's range (not over oceans); aircraft with ADS-B off, and those using rotating privacy addresses (FAA PIA), can't be followed. Military aircraft often fly with ADS-B off. FR24 (planned) could fill gaps for civil aircraft.

### 10.1b Take-off and landing notifications (built 2026-10-31)

Each filter's notification settings have **"Notify me when a matching aircraft… starts matching / takes off / lands"** (`on_match`, `on_takeoff`, `on_landing`; defaults on/off/off, and on/on/on for the "Specific aircraft, anywhere" template and "Follow anywhere").

Detection (`app/tracks/events.py`, shared by live alerting and the replay/backtest):
- **Observed:** the aircraft reports on-ground → airborne (take-off) or airborne → on-ground (landing), credited to the airfield within 3 nm. Needs receivers that hear it on the ground.
- **Inferred take-off:** first heard climbing (≥300 ft/min) below 2,500 ft above an airfield within 5 nm.
- **Inferred landing:** last heard below 1,000 ft above an airfield within 3 nm, not climbing, then no position for 150 s (longer than the 60 s lookup interval for followed aircraft, shorter than the 180 s track expiry). Shown as "(probably)".
- Airfields: all large/medium/small airports, plus heliports for rotorcraft only (so a helipad next to a runway doesn't take the credit). ~70k in a 0.5° grid, ~26 MB.
- One take-off per flight and one landing per flight (no repeats until the opposite event).

Notifications: a take-off in the same cycle as a new match is announced in that one notification ("🛫 N628TS GULFSTREAM G650 took off from Salina Regional Airport (KSLN)"). Later events go to the filters whose episode for that aircraft is active, as one combined notification that replaces the previous one. Shadow mode, "notifications off", quiet hours and the daily ceiling apply; repeat suppression and daily caps don't (they're about new matches). The `{event}` placeholder is available in custom titles. The backtest counts them the same way.

Generic filter fields: `took_off_recently`, `landed_recently` (last 10 min), `takeoff_airport`, `landing_airport`. For example, "anything that took off from KSLN in the last 10 minutes" works without a watchlist.

**FR24-style "simple mode" (built 2026-11-10):** the builder has a **Simple | Advanced** toggle. Simple is a flat panel of common rows in two sections. **At or headed to your places** comes first, because what's at or headed to an airport or range is the point of the app: arriving soon (`predicted_arrival`, airports), inside or entering soon (`predicted_entry`, areas), distance from a place, and height above a place (on the ground counts as 0 ft, so distance + height covers "at the airport"). **Which aircraft**: registration, callsign, type, airline code, operator/owner, emitter category, military (any/yes/no), altitude and ground-speed ranges, claimed origin and destination. There is deliberately no "visible from place" row (Advanced has it). Empty rows are ignored; an aircraft must match every filled row. It is only a view over the same expression tree (`frontend/src/lib/simple.ts`, a pure tree⇄rows converter with vitest tests), so preview, funnel (counts per row), "why not?", backtest and alerting are unchanged.
- Rows write: exact values → `in`, or `glob` when a value has `*`, `?` or `[`; operator → `contains`; category → `in`; military, arriving soon and inside/entering → `is_true`/`is_false`; ranges → `ge`/`le`, or `between` when both ends are set (`gt`/`lt` from existing trees are kept).
- **"Within N min"** (built 2026-12-06): "Arriving soon: yes" and "Inside or entering soon: yes" take an optional "within N min". It writes a second condition, `arrival_eta_s` / `entry_eta_s` `le` N·60 on the same place, right after the predicted one, so the predicted field's confidence gate and hysteresis still apply (with any active airport/area both bind the same place). Reading a tree back, such an ETA condition (enabled, `le`, a number) folds into its row only when the predicted condition says "yes" for the same place; anything else stays in Advanced. Without it, the lead time (Settings → Prediction, or the place's own) decides how soon counts. The row's funnel count is the one after both conditions.
- **Simple shape:** an enabled "all of" root holding only enabled conditions on those fields (plus the "within" ETA conditions), at most one per field, with those operators. Anything else (nested groups, any/none, other fields, other operators, switched-off conditions) stays in Advanced, which lists why. Simple → Advanced always works. Round trips are lossless (conditions keep their ids and order); conditions with no values yet are dropped on the first simple edit.
- Field labels, units, help, enums, places and autocomplete come from the catalog (route origin/destination now autocomplete airports). Place rows default to **any active airport** when you have an enabled airport and the field accepts one (arriving soon, distance, height), else **any active area** (inside or entering soon; distance and height when you have areas but no airports); with neither, viewpoint-capable fields fall back to "any active viewpoint", then home, then whatever place the field accepts. Pickers offer "any active airport/area" when you have a place of that role. Picking a place on one row carries it to the empty place rows that accept it. A condition's own place always round-trips, pseudo places included. The chosen view is remembered per device (localStorage); with no choice yet, Simple is used whenever the filter fits it.

### 10.1c Alerts for filed flights not yet in ADS-B range (built 2026-12-06, mock-tested)

Goal: "📋 C-17 RCH123 filed into Dover AFB (KDOV), ETA 14:20" hours before the aircraft is in any feeder's range, from FAA SWIM (§3.6). Mock-tested only until SWIM credentials exist.

- **Opt-in per filter:** `FilterDefinition.include_filed` (default off), shown in the editor as "Also alert on filed flights not yet seen on ADS-B". Off ⇒ the filter never sees filed flights (live alerting, preview and backtest alike). It's a per-filter switch only, with no global/place cascade, because it changes *what* a filter matches, not how loudly.
- **Candidates:** every flight in the SWIM store (already limited to your airport places and followed registrations) that is not cancelled, has no arrival report, has a departure or arrival time, hasn't ended more than 30 min ago (arrival, or departure + 18 h), and **has never been seen on ADS-B**. A flight counts as seen once any live track matches it (`SwimFlights.best_for`, the same callsign / GA registration rule as the `filed_*` fields); `FiledFlight.seen_at` records that, persisted with the flight, so an aircraft that flew through coverage and was lost never comes back as "filed".
- **Facts (`app/filters/filed.py`, `FiledFacts`):** a synthetic, position-less track per candidate flight, evaluated by the **same** compiled filter. Identity: callsign = the filed aircraft id; if that id is a registration in tar1090-db/the FAA registry (one match), the real hex and the usual enrichment (plane-alert-db, FAA fields, photo) apply. Type = filed type (else the database type), type description from the type table, airline from the callsign, military/government/police from the same classifier (callsign prefix, type, overrides by registration). Known fields: identity, aircraft, classification, `route_known/origin/destination` (from the plan), every "Filed plan" field, `schedule_active`, and the time fields (evaluated at *now*, like everything else). **Everything else is unknown (None):** position, state, place geometry, prediction, history, route plausibility, emitter category, sources. Unknowns follow the engine's existing rule: positive tests fail, negative tests (`≠`, not in, none of, is unknown) pass. So `ALL(type C17, Arriving soon @KDOV)` never matches a filed flight; write `ALL(type C17, ANY(Arriving soon @KDOV, Filed to arrive here @KDOV))`. "Why not?" shows those values as unknown and says why.
- **New field** `filed_only` ("Filed, not on ADS-B yet", bool): true for these facts, false for every tracked aircraft. Lets a filter alert only before (or only after) the aircraft shows up.
- **Episodes:** a filed match opens an ordinary episode (`alerts` row, `state = 'active'`) keyed by filter × a pseudo id `filed-<hash of the TFMS flight key>` (never a real ICAO hex, so it can't collide with a live episode), with `alerts.filed_key` set and `alerts.adsb_seen_at` NULL (migration 0010). One notification per filter × flight; several filters matching one flight in a cycle → one combined notification, as for live aircraft.
- **The aircraft appears:** when a live aircraft matches filter F and is flying flight K (same matching rule) while F has an open filed episode for K, that episode **continues**: it is re-keyed to the real hex, the row's hex/callsign/registration/type are updated, `adsb_seen_at` is set, and if the filed notification was sent it is **replaced in place** (same ntfy sequence id, silent update) with the live text, which also shows the plan ("Filed plan: KDEN → KDOV · ETA 14:20"). No second notification. If the live aircraft doesn't match F, the filed episode simply ends (the flight is no longer a candidate). Every live episode of an aircraft flying a filed plan records `filed_key` too.
- **Ends:** cancelled ⇒ the episode ends at once and a sent notification is updated in place ("✖ Cancelled · …"). Arrival reported, aged out, or no longer matching ⇒ the usual end after `episode_end_after_s` without a match.
- **Notifications:** default title `📋 {aircraft} {callsign} {filed}` where `{filed}` is "filed into <place or airport name> (<code>), ETA 14:20" (or "filed out of … , departs 14:20" when the display place is the departure airport), local time zone. Message: identity, "Filed plan: KDEN → KDOV · departs 12:05 · SCHEDULED", "Not on ADS-B yet", military reasons, plane-alert, filter names. ntfy's "ETA" line and in-place ETA updates (≥60 s shift, ≤3 updates) use the filed arrival time. Click opens the alert (there's no live aircraft page yet). No "Mute 1 day" button (its token carries a hex; filed notifications use the pseudo id). Only airport names and codes are sent, never coordinates. New template placeholders: `{filed}`, `{filed_route}`.
- **Suppression:** the same opt-in rules (repeat, daily cap, quiet hours, shadow) via the shared `suppression_reason` (a filed episode is a "new match" even when "starts matching" is off), and the daily safety ceiling covers the filed notification, the appearance update and the cancellation update.
- **Mutes:** exclusions apply as for live aircraft (registration, type, operator, callsign); a hex mute matches the real hex when the registration resolved to one.
- **Preview / why-not:** when the filter opts in, the live preview lists filed matches separately ("Filed, not on ADS-B yet", with the filed text and route); every waiting filed flight (opt-in or not) is in the "Why (not)?" picker, which explains it with the unknown-field note (and says when the filter doesn't include filed flights). The funnel stays about tracked aircraft. Alerts show a "filed" badge until the aircraft appears.
- **Backtest:** only approximate, because SWIM keeps each flight's *latest* state, not its history (3 days). At each replayed cycle, flights known by then (`FiledFlight.first_seen`, new field) that no replayed aircraft flies and none has flown yet in the replay are evaluated with their final times; flights cancelled by now are left out entirely (the cancellation time isn't kept). Filed episodes continue into the live aircraft's episode the same way as live. Recordings older than the 3-day SWIM retention have no filed flights.
- **Limits:** US IFR plans only, and only flights to/from airport places or of followed registrations. Military flights often file late or not at all, or under a different callsign than they broadcast; matching is by callsign or registration only (TFMS has no hex). Areas (ranges) aren't supported: TFMS routes are fix names.

### 10.2 Builder and live preview
- **Visual builder:** add/remove/reorder conditions, nest groups, toggle a condition off without deleting it.
  - Value pickers with autocomplete: type codes with descriptions, operators seen recently, plane-alert categories, places.
  - A **plain-English summary** updates as you edit, e.g. "Military (score ≥ 0.6) AND predicted visible from Home within 10 min, 06:00–23:00".
- **Live preview:** aircraft currently in reach that match, updated via SSE, and highlighted on a mini-map.
- **Funnel view:** for each condition, how many aircraft remain, e.g. "34 in reach → 3 military → 2 below 15,000 ft → 1 predicted visible". It shows exactly which condition is too strict or too loose.
- **"Why not?"**: pick any aircraft and see which condition rejected it.
- **Advanced:** a JSON editor with schema validation, for copy/paste and power edits.

### 10.3 Backtest (what-if)
- Run the draft filter over the last 1/3/7/14 days of recordings and see:
  - notifications per day (bar chart)
  - the list of would-be alerts (time, aircraft, mini-map, facts)
  - the **diff against the saved version**: alerts added (+) and removed (−)
- Tune sliders (lead time, confidence, elevation angle, slant range, suppression) and re-run.
- Runs in a background task with progress reporting and is capped by date range, so it never stalls live alerting.

Built (Phase 3): "What if?" on the filter editor runs the draft (and the saved version, when the draft differs) over the last 1/3/7/14 days: daily alerts and notifications, totals, and the aircraft added (+) or removed (−). One backtest runs at a time as an asyncio task that yields after every batch; the predictor runs only if the filter uses prediction fields. Episodes, exclusions and the filter's opt-in suppression use the live code (`suppression_reason` is shared). It uses today's places, mutes, settings and cached routes, and global cross-filter repeat suppression is not modelled because other filters aren't replayed. Not built yet: per-alert mini-map/facts and in-panel sliders (edit the draft and re-run instead).

### 10.4 Safe changes
- **Shadow mode:** a filter evaluates live and logs alerts to history, marked "shadow", but doesn't push. Promote it to live when happy.
- **Versions:** every save creates a version, with diff and one-click revert. Alerts record which version fired them.
- **Import/export** filters as JSON (also how people will share filters once the repo is public).

### 10.5 Tuning from real alerts
- On any alert (in the app or via notification buttons):
  - "Mute this aircraft (1 h / 1 day / forever)"
  - "Exclude this type / operator / callsign pattern from this filter"
  - "Make a new filter from this aircraft"
  - "👍 / 👎"
- **Alert history** with "why did this fire?" (the condition tree evaluated against stored facts) and per-filter stats: notifications per day, 👍/👎 ratio.

### 10.6 Other screens
- **Map:** places (circles, airports with runways, polygons); aircraft colored by matched filter; predicted paths with uncertainty bands; details sheet (all fields, military reasons, route, photo).
- **Places:** home, airports by ICAO, area polygons (draw or paste), travel viewpoints with dates, "Use my location", visibility settings.
- **Military review:** "possible military" list, overrides, signal weights and lists, and list/weight suggestions from your overrides (§5.2).
- **Settings:** sources status, HA connection test and channel list, defaults (global lead/confidence/visibility), safety ceiling, 2FA, data refresh, attribution (adsb.fi link, adsb.lol ODbL, plane-alert-db ODbL, OpenStreetMap, OurAirports).
- Works on phone (stacked cards, bottom sheets) and desktop (side-by-side builder and preview).

---

## 11. Existing projects and what we can reuse

| Project | What it is | Reuse |
|---|---|---|
| [plane-alert-db](https://github.com/sdr-enthusiasts/plane-alert-db) | ~17k curated "interesting" aircraft, CMPG + 54 categories + tags (ODbL/DbCL) | **Use as data** (runtime download): military signal and filter fields |
| [tar1090-db](https://github.com/wiedehopf/tar1090-db) | Aircraft DB + military address ranges | **Use as data** (already planned) |
| adsb.im routeset API | Callsign → route with plausibility | **Use** as the primary route lookup |
| [adsb-monitor](https://github.com/jchisholm59/adsb-monitor) (MIT, Node) | Closest in spirit: adsb.lol/adsb.fi area polling or local receiver, HA webhook/ntfy alerts, military via tar1090-db + address blocks + callsigns, approach detection (within 20 nm, below 6,000 ft, descending) | **Reference** for heuristics and lists (MIT: borrow with attribution). Not forked: it's built around a HA Lovelace card, with no prediction or filter engine. |
| [aerodrome](https://github.com/preston-peterson/aerodrome) (MIT, Python/FastAPI/SQLite) | Same stack. Watchlists, military highlighting (address ranges + callsign prefixes + lists), ntfy | **Reference** for callsign-prefix lists and dashboard ideas. Local receiver only; PRs disabled. |
| [adsb-aircraft-tracker](https://github.com/hook-365/adsb-aircraft-tracker) (MIT, HA custom component) | Military/low-altitude/emergency alerts inside HA | **Reference only.** Needs a local feeder; no prediction. |
| [adsb-alarm](https://github.com/stfnhh/adsb-alarm) (MIT, Go) | Polls adsb.fi; webhook when an aircraft of chosen categories is inbound | **Replay baseline** for our predictor |
| [plane-notify](https://github.com/Jxck-S/plane-notify) (GPL-3.0, Python) | Takeoff/landing notifications for specific aircraft | Ideas only. GPL: no code copied. |
| [docker-planefence](https://github.com/sdr-enthusiasts/docker-planefence) / Plane-Alert | Overhead log + watchlist for local receivers | Ideas only; local receiver required |
| [ha_adsb_lol](https://github.com/vingerha/ha_adsb_lol) | HA integration for adsb.lol | Archived Jan 2026; not usable |

**Conclusion:** nothing existing combines public-API polling, prediction with confidence, and a full filter dashboard. We build our own core and reuse the **data sets** (plane-alert-db, tar1090-db, OurAirports, standing-data) and the adsb.im route API. We borrow lists and heuristics only from MIT projects, with attribution in `NOTICE`.

---

## 12. Phased build order

Each phase ends usable, with tests passing and the container working. **The filter engine and builder come early**, since tuning filters is the core activity.

### Phase 0 — Skeleton and secure access
- Repo layout; uv/ruff/mypy/pytest; Svelte+Vite+vitest scaffold; Dockerfile; `compose.yaml` with app + `cloudflared` + `.env.example`.
- SQLite migrations; auth with TOTP, lockout, CSRF, headers; setup wizard (password, 2FA, home viewpoint, HA URL/token with connection test and notify-service picker).
- CI: lint, typecheck, tests, image build, gitleaks.
- Deployment doc: Cloudflare Tunnel public hostname, HA token.

### Phase 1 — MVP: filters → phone ⭐ (repo goes public after this)
- adsb.fi + adsb.lol failover, query planner, rate limiter, circuit breakers.
- tar1090-db, `ranges.json` and **plane-alert-db** import; **military classifier v1** with reasons.
- **Filter engine** (expression tree, fields: identity, aircraft, classification, state, distance/bearing/elevation/visible-now for viewpoints); exclusions; emergency-squawk starter filter (editable, like everything else).
- **Builder v1:** visual groups and conditions, autocomplete, plain-English summary, **live preview + funnel + "why not?"**.
- HA notifier: channel, tag, clickAction, template, test button. Episode de-duplication; optional suppression settings (off).
- Alert history with "why did this fire?"; recorder on; coverage report.
- ✅ Done when you can build e.g. "military visible from home" in the dashboard, see it in the live preview, and get exactly one updating notification per aircraft episode.
- Then: README, MIT license, `NOTICE` attributions, history check with gitleaks → **flip the repo public**.

### Phase 2 — Places, routes, map, safe tuning
- Airport places (OurAirports + runways), area polygons (draw/paste), travel viewpoints, "Use my location".
- Route lookups (adsb.im → standing-data → adsbdb) with plausibility; `arrival_score`; area facts. All as filter fields.
- Map view with SSE and details sheet; PWA install.
- **Shadow mode, versions with diff and revert, import/export.**
- Notification action buttons (mute/exclude/snooze/👎) via HA WebSocket; per-filter channels and alarm stream; optional photos.
- Military review page.

### Phase 3 — Prediction + backtest
- Ring buffers, kinematics, autopilot intent; two-tier polling.
- Gate + ensemble; `predicted_*` facts, ETA, confidence, hysteresis; runway-approach projection for high arrival scores.
- Predicted paths on the map; countdown notifications.
- Synthetic scenarios, replay harness and metrics vs the adsb-alarm baseline.
- **Dashboard backtest (what-if)** with daily counts and diff vs the saved version.
- *Status: done* (see §7.3–7.5, §9 and §10.3 for what was built and what's deferred).

### Phase 4 — History and refinement
- Sightings history fields ("rare visitor" filters); 👍/👎 stats per filter. *Done.*
- FAA airspace search for area polygons; day/night field. *Done:* the area form searches FAA ADDS special use airspace by name or near a point (on demand, cached 7 days), merges stacked sectors with the same outline (R-3601A + B → surface to FL230), converts AGL limits with the ground elevation, and pre-fills active hours when the published times are a single window (time zone from the FAA GMT offset and DST flag).
- Tune confidence factors on replay data; classifier-list updates from the review loop (*done:* review suggestions, §5.2).

### Phase 5 — Sources, ntfy, extras (re-planned v4, see SOURCES.md)
- ntfy notifier (§9.1) and the military review page's list suggestions from your overrides. *Both done* (suggestions: §5.2).
- Multi-source merge + Sources report (*done*); FlyItalyADSB and OpenSky (*done*); local receiver (*done*, `RECEIVER_URL`, optional `RECEIVER_UAT_URL`); FR24 on demand and gap-fill with a monthly credit cap (*built 2026-11-17*, waiting on the subscription); FAA registry and hexdb.io enrichment (*done*, §5.1); FAA SWIM SCDS schedule source (needs the Solace client library); airplanes.live, AeroAPI and ADS-B Exchange if wanted.
- Dropped: Web Push backup channel (ntfy instead) and GHCR image releases (your decision).
- Backup/restore of places and filters. *Backup/restore done:* Settings → Backup downloads one JSON file (places, filters, mutes, settings, military overrides; never credentials). Restore merges, remaps place ids inside filters and mutes, skips places and filters that already exist, and keeps this install's home.

---

## 13. Public repo plan (decided)

**Private until Phase 1 works, then public under MIT.**

- **Never committed:** home coordinates, domain, HA URL/token, real places/filters. These live in `.env` and `/data`. The repo ships generic examples. This plan names Salina/KSLN at city level only; drop those lines before going public if you prefer.
- **No redistributed data:** fixtures are synthetic or attributed adsb.lol (ODbL) excerpts. All other datasets are downloaded at runtime; adsb.fi, adsbdb and paid-source data are never committed.
- Each user runs their own instance with their own API usage. The README states each source's terms.
- gitleaks in CI from Phase 0, so history is clean when it flips.
- `NOTICE` file for MIT-licensed lists and heuristics borrowed from other projects, and dataset attributions.
- Since it'll be public under your name, do a quick check that your employment agreement doesn't claim side projects.

---

## 14. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Free API changes terms or blocks us | Pluggable sources + failover; ≤50% of limits; paid/SWIM plug-ins identified |
| Low-altitude coverage gaps | Coverage report in Phase 1; options: receiver or paid source |
| Military aircraft with transponders off | Unfixable with ADS-B; the UI says so |
| Wrong claimed routes | adsb.im plausibility flag + own check; route plausibility is a filter field |
| False alarms from maneuvering aircraft | Ensemble probability, hysteresis, confidence as a filter field, backtest |
| Notification overload while tuning | Shadow mode, backtest before going live, quick mutes from notifications, safety ceiling |
| Backtests competing with live alerting | Background task, date-range cap, live loop has priority |
| Internet exposure | Cloudflare Tunnel (no open ports), TOTP, lockout, CSRF/CSP, audit log |

---

## 15. Open questions

> Historical (all answered). Current open items and next steps: [HANDOFF.md](HANDOFF.md).

1. **Approve this plan (v3) and start Phase 0?**
2. **Aircraft photos in notifications:** OK to show plane-alert-db photo links? They load from third-party sites when the notification arrives.
3. **FAA SWIM (JetTip-style scheduled arrivals):** keep it in Phase 5 as an option, or drop it? It only helps with civil traffic.
