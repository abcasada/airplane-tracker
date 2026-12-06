# Data sources: plan and sign-up checklist

Status: approved (2026-10-31). Built: adsb.fi, adsb.lol, the multi-source merge with the Sources
report, FlyItalyADSB, OpenSky and the local receiver source (all 2026-11-10), the enrichment
datasets and the FAA airspace search. Terms and prices were checked on 2026-10-31 and
change often; re-check each before signing up.

Secrets (keys, tokens, passwords) go in `.env` or the `/data` volume, never in the repo. Keyed
sources turn on when their keys are set. Every source shows its status, budget use, errors and
unique contribution in the Sources report on the System page, where each source can also be
switched off and on.

## How the sources fit together

| Role | What it does | Sources |
|---|---|---|
| **Live, polled** | Positions around your places, every few seconds | Your receiver, adsb.fi, adsb.lol, airplanes.live, FlyItalyADSB, OpenSky |
| **Live, on demand (paid)** | Only for aircraft a filter cares about: fill gaps when free feeds lose them, and answer "where is it going" | Flightradar24, ADS-B Exchange (optional) |
| **Schedule** | Filed flight plans hours ahead (civil IFR only) | FAA SWIM SCDS, FlightAware AeroAPI |
| **Enrichment** | Who/what the aircraft is, routes, photos | tar1090-db, plane-alert-db, FAA aircraft registry, hexdb.io, adsb.im, adsbdb, VRS standing data, Planespotters |
| **Places** | Airports, airspace, elevation | OurAirports, FAA ADDS airspace, USGS elevation |

All live sources feed one merge step keyed by ICAO hex: the freshest position wins, and each
aircraft remembers which sources saw it. That gives two new filter fields (`sources`,
`seen_by_my_receiver`) and a **Sources report**: for each source, how many aircraft it saw that no
other source did, over the last day/week. That report is how you decide whether a paid source is
worth keeping.

## Free live sources

### 1. Your own receiver (software built, hardware planned)

- **Built 2026-11-10:** set `RECEIVER_URL` to the receiver's `aircraft.json` (ultrafeeder/tar1090:
  `http://<pi>/tar1090/data/aircraft.json`, or readsb's `/data/aircraft.json`) and, for UAT,
  `RECEIVER_UAT_URL` to dump978's (`http://<pi>/skyaware978/data/aircraft.json`). They're read
  every second (`RECEIVER_INTERVAL_S`), parsed with the readsb parser and dated by the app's clock
  (the Pi's clock doesn't matter). Source names `receiver` and `receiver-uat` drive the
  `seen_by_my_receiver` filter field. Everything the receiver hears is tracked, but the Sources
  report counts only aircraft inside the polled areas, so it compares like with like.

- **Gives:** the best low-altitude coverage near home (pattern traffic, helicopters, low military),
  1-second updates, no rate limits, no terms.
- **Hardware:** an RTL-SDR dongle for 1090 MHz (e.g. FlightAware Pro Stick Plus, which has a
  built-in filter and amplifier, or an RTL-SDR Blog V4) and an outdoor 1090 antenna mounted as high
  as practical. Optional second dongle + 978 MHz antenna for **UAT**: in the US, many GA aircraft
  below 18,000 ft broadcast only on 978, and 1090-only receivers never see them.
- **Software:** the `sdr-enthusiasts/docker-adsb-ultrafeeder` container (readsb + tar1090 map +
  MLAT), plus `dump978` if you add UAT. The app reads its `aircraft.json` over the network every
  second.
- **Where it connects (server in the basement):** the dongle has a USB plug; the antenna connects
  to the dongle by coax. The rule is: keep the coax short, because 1090 MHz signal loss in cable is
  steep (cheap RG-58 loses about half the signal every ~15 ft; LMR-400 ~4 dB per 100 ft).
  1. **Raspberry Pi near the antenna (recommended).** Your **Pi 2** works for 1090: readsb uses a
     fraction of it. It has no Wi-Fi, so run Ethernet to it (a PoE splitter can power it over the
     same cable). It runs ultrafeeder and feeds the networks; the app reads it over your LAN.
     Adding 978 UAT on the same Pi 2 is borderline on CPU; a Pi 3/4 or a second Pi handles both.
  2. **Dongle on the server, antenna on the roof, long coax down.** Works only with low-loss cable
     (LMR-400) and an LNA/filter at the antenna end; otherwise you lose the far and low traffic
     you bought the receiver for.
  3. **Dongle near the antenna, USB back to the server** through a powered USB-over-Ethernet
     extender. Works, but costs about as much as a Pi and is less robust.
- **Feed the aggregators from it.** Ultrafeeder can feed adsb.fi, adsb.lol, airplanes.live,
  ADS-B Exchange, FlyItalyADSB and OpenSky; FR24, FlightAware and RadarBox have their own small
  feeder containers. Feeding unlocks perks you'd otherwise pay for or can't get:

  | Feed to | Feeder perk |
  |---|---|
  | adsb.fi | `/v2/snapshot` endpoint (unlocked by your IP) |
  | adsb.lol | `re-api` access by IP now; the API key they plan to require is "obtained by feeding" |
  | airplanes.live | likely the way to get API access (it currently answers 403 "contact us") |
  | OpenSky | 8,000 API credits/day instead of 4,000 (needs ≥30% uptime that month) |
  | FlyItalyADSB | Pro limits free (300 req/min, whole world), non-commercial |
  | FlightAware | free Enterprise website account; AeroAPI free allowance $10/month instead of $5 |
  | Flightradar24 | free Business app subscription (not API credits) |
  | ADS-B Exchange | only rare reduced-fee exceptions now |

- **Your part:** buy the hardware, decide where it lives (USB into this server, or a Raspberry Pi
  near the antenna), and tell me the feeder accounts you create.

### 2. adsb.fi (built)

- No key. 1 request/s public limit (we use ≤0.5/s), ≤250 nm radius. Personal, non-commercial;
  must link adsb.fi (done on the Live and System pages). Feeders get `/v2/snapshot`.
- **Your part:** nothing. Optionally feed it.

### 3. adsb.lol (built, merged)

- No key today; rate limits "dynamic"; ODbL. A key "obtained by feeding" is announced, undated.
- **Your part:** nothing now. Feed it once your receiver runs.

### 4. airplanes.live

- Same JSON format as adsb.fi. Its API page describes access for "contributors, developers and
  customers", personal non-commercial use. It returned 403 "Please contact us" to us on 2026-10-14,
  so per our rules it stays off until they approve.
- **Your part:** either feed it from your receiver, or email them (they ask to be contacted) and
  ask whether a personal, non-commercial alert app polling ≤0.5 req/s around a few places is OK.

### 5. FlyItalyADSB (built, opt-in)

- **Built 2026-11-10:** `GET https://api.flyitalyadsb.com/v2/lat/{lat}/lon/{lon}/dist/{km}` with
  the `X-Api-Key` header (radius in **km**; our 250 nm cap is 463 km). Response is readsb JSON
  (`now` in seconds, `ac`), parsed by `readsb.parse_payload`. It's also a lookup source
  (`/v2/icao/{hex,hex}`, `/v2/reg/{reg}`), used only if adsb.fi and adsb.lol are both down.
- **Budget:** the monthly quota binds before the per-minute one (300,000/month ≈ 0.11 req/s vs
  30/min = 0.5 req/s), so the app keeps to ≤0.056 req/s, about one request every 18 s. With the
  inner (10 s) and outer (30 s) circles that's not enough for both, so FlyItalyADSB polls only the
  outer circle (it contains the inner one) every 30 s: ~86,000 requests/month (with a single
  circle, the budget spaces polls ~18 s apart).

- Free key by email (`POST /v2/keys`, instant), no receiver needed. Free tier: 30 req/min, 300,000/month, 500 km radius;
  commercial use allowed, attribution one line (CC BY-SA 4.0). ~3,200 receivers, unfiltered
  (military included), ADS-B Exchange v2 format, so it plugs into our existing parser.
- Coverage is mostly Europe and North America; how much it adds around Salina will show in the
  Sources report.
- **Your part:** request a free key at flyitalyadsb.com → `FLYITALY_API_KEY`.

### 6. OpenSky Network (built, opt-in)

- **Built 2026-11-10:** `GET https://opensky-network.org/api/states/all?lamin=…&lomin=…&lamax=…&lomax=…&extended=1`
  with a Bearer token from the client-credentials grant at
  `auth.opensky-network.org/…/openid-connect/token` (tokens last 30 min; the app renews a minute
  early, and once more on a 401). The query circle becomes its bounding box. State vectors are
  converted from m, m/s to ft, kt, ft/min; `extended=1` adds the emitter category.
- **Budget = credits:** 1 credit for a box ≤25 sq°, 2 ≤100, 3 ≤400, 4 above (a 250 nm circle at
  39° N is ~89 sq° = 2 credits; the usual 35–85 nm circles cost 1). The app's bucket counts
  credits and keeps to half the daily allowance (`OPENSKY_DAILY_CREDITS`, default 4,000 → 2,000 a
  day, one 1-credit request every ~43 s). It polls only the outer circle when there are two. A 429
  backs off for as long as `X-Rate-Limit-Retry-After-Seconds` says; the System page shows the
  remaining credits from `X-Rate-Limit-Remaining`.
- **Terms to check:** OpenSky licenses its data for non-profit research and education, government
  and internal evaluation; personal hobby use isn't named explicitly. Credit: "The OpenSky
  Network, https://opensky-network.org" (shown on the Live and System pages when enabled).

- Free account. OAuth2 client credentials only (basic auth was retired). 4,000 credits/day
  (8,000 as an active feeder); a regional `/states/all` box costs 1–4 credits, so at 1 credit per
  call that's one poll every ~22 s (every ~11 s as a feeder). No registration/type in the
  data; non-commercial; its own state-vector format (new parser).
- Best used as a slower extra source and for its own receiver network's gaps.
- **Your part:** create an account at opensky-network.org, then create an API client in your
  account page → `OPENSKY_CLIENT_ID`, `OPENSKY_CLIENT_SECRET`.

### Not planned

- **ADSB One:** API archived in 2026 and moved under airplanes.live.
- **ADS-B Hub, RadarBox, Plane Finder:** no public free API for this use (RadarBox's API is paid
  and enterprise-priced). Feeding RadarBox from your receiver is still possible.

## Paid live sources

These are **never polled continuously**: credits would run out in days. They're used only for
aircraft a filter is watching or predicting, when the free feeds have lost them, plus on-demand
lookups from the aircraft page. Each has a monthly budget cap in the app, a credit meter, and
stops cleanly at the cap. Responses are cached and never exported or committed.

### Flightradar24 API (recommended first)

- Plans (check the live price page): **Explorer ~$9/month** (30,000 credits, ~10 req/min; FR24's
  blog has mentioned double credits during promotions), Essential ~$90/month, Advanced ~$900
  (commercial). Credits per call aren't published per endpoint; we'll measure with `/api/usage`.
- **Budget = credits, not dollars.** Explorer is a flat $9; it doesn't bill overages. When the
  month's credits run out, calls fail until they refresh (or you buy a top-up, which expires after
  6 months). Credits don't roll over. A third-party integration reports ~6 credits per flight
  returned by the live-positions endpoint, so 30,000 credits ≈ 5,000 aircraft lookups a month
  (~160/day). That's plenty for on-demand lookups and filling gaps for followed aircraft every few
  minutes, but nowhere near enough to poll an area continuously. The app will enforce a monthly
  credit cap (default ~90% of the plan) and space gap-fill lookups out (e.g. one per followed
  aircraft per 5 minutes while the free feeds have lost it).
- **Adds:** origin/destination and flight info for airline and many bizjet flights, FR24's very
  large receiver network, and positions where community feeds have gaps.
- **Doesn't add much for military:** FR24 filters aircraft whose operators ask to be hidden, which
  includes much military traffic. The community aggregators are unfiltered.
- **Built 2026-11-17** (mock-tested only): lookups by registration/callsign on
  `/api/live/flight-positions/full` (FR24 can't search by hex), from the aircraft page's "Look up
  on Flightradar24" and as gap-fill for followed aircraft the free feeds lost for 90 s (each every
  5 min while found, backing off to 6 h when not; paced to an even share of the month). A Sources
  report checkbox (default off) extends gap-fill to aircraft that matched a filter in the last
  30 min. Cap enforced per calendar month (UTC); the Sources report shows credits used vs cap,
  has the on/off switch, and can fetch FR24's own 30-day count from `/api/usage`. Origin and
  destination in those answers become the aircraft's route (source "fr24") when no filed plan or
  free route database knows the flight; FR24 is never asked just for a route. Followed aircraft
  the free feeds lost get a "Look up on FR24" button in the filter's "Following anywhere" list. Credits per
  flight are an estimate (`FR24_CREDITS_PER_FLIGHT`, default 8) until that count calibrates it.
  Design: `docs/PLAN.md` §3.4.
- **Terms:** FR24 API data is for the subscriber's own use. The app credits Flightradar24 (with a
  link) wherever its data shows, never records, exports or commits it (routes included), and keeps
  only a short-lived private cache.
- **Your part:** subscribe to Explorer at fr24api.flightradar24.com → `FR24_API_KEY` (the SDK's
  name `FR24_API_TOKEN` works too); optionally `FR24_MONTHLY_CREDITS` (default 20,000),
  `FR24_GAP_FILL=false` for on-demand lookups only. Then check "Check FR24's own count" after a
  few lookups and set `FR24_CREDITS_PER_FLIGHT` to what it shows.

### ADS-B Exchange (optional)

- Personal plan on RapidAPI: **$10/month for 10,000 requests** (about one request every 4–5
  minutes if spread evenly), ≤250 nm, non-commercial. Enterprise is quote-only.
- Since 2023 most hobby feeders also feed adsb.fi/adsb.lol/airplanes.live, so ADSBx rarely sees
  something those don't. **Recommendation:** skip unless the Sources report shows gaps FR24 doesn't
  fill.
- **Your part (if wanted):** subscribe on RapidAPI → `ADSBX_RAPIDAPI_KEY`.

## Schedule sources (flight plans, hours ahead)

### FAA SWIM SCDS (free)

- **Yes, individuals can sign up.** SCDS is for users outside the FAA who need non-sensitive,
  non-operational data; the FAA lists apps built on it as a valid use. Approval is automatic once
  you accept the terms. Not for operational or safety-critical use (fine for this app).
- **Use it or lose it:** subscriptions are disabled after 60 days of inactivity (the app stays
  connected, so that's covered).
- **Adds:** filed flight plans and flight status for US IFR flights, typically many hours before
  departure: "a C-17 has filed into KSLN for 14:20" style alerts. Sensitive flights (most military)
  are reportedly excluded.
- **Cost to the app:** Solace's client library (`solace-pubsubplus`, Apache-2.0, ~15 MB on disk,
  ~7 MB RAM once loaded; installed in the image, loaded only when SWIM is configured) and one
  national stream that the app filters by message header before parsing (modest CPU).
- **Built** (2026-11-17, tested with synthetic messages only; PLAN §3.6). It keeps flights to or
  from your **airport places** and those of aircraft you follow by registration, matches them to
  live aircraft by callsign (or N-number), uses the filed route ahead of adsb.im, and adds the
  "Filed plan" filter fields (`filed_to_place`, `filed_eta_s`, `filed_aircraft_type`, …).

**How to sign up (about 15 minutes, approval is usually automatic):**

1. Create an account in the **SWIFT portal**, `https://portal.swim.faa.gov` (it may send you
   through the FAA's identity sign-up first). Accept the SCDS terms: non-operational use only.
2. In the portal, open **SCDS** and **subscribe** to a service. Pick **TFMS → "TFMData" / "TFMS
   Flight Data"** (the flight data output, also listed as `tfmDataService`). That's the one this app
   parses. Not needed: TFMS flow information only, SFDPS (en-route FIXM), STDDS (surface/terminal),
   TBFM, ITWS, AIM (NOTAMs).
3. When the subscription is approved, its **connection details** page shows: the JMS/SMF
   connection URL (`tcps://<host>:55443`), the **Message VPN** (e.g. `TFMS`), your **username** and
   **password**, and the **queue name**. Use them as:
   `SWIM_HOST=tcps://<host>:55443`, `SWIM_VPN`, `SWIM_USERNAME`, `SWIM_PASSWORD`, `SWIM_QUEUE`.
4. Put them in `.env`, `docker compose up -d`, and check **System → Sources → faa-swim**: it
   should say "connected" and show messages per minute within a minute. Filed flights for your
   airports appear below the table.
5. **Keep it connected.** SCDS disables subscriptions that stay idle (about 60 days), and the
   queue fills up while nothing reads it. Switching the source off in the Sources report
   disconnects; turn it back on within that time.

Questions about the service: scds@faa.gov. The data is US civil IFR; military and other
sensitive flights are generally not published, so this complements ADS-B rather than replacing it.

### FlightAware AeroAPI (Personal; free allowance)

- Personal tier: pay per query, **first $5/month free ($10 for feeders)**, card required. Used only
  for candidate aircraft: filed route, origin/destination, scheduled times. Personal/academic use.
- **Your part:** create a FlightAware account, open AeroAPI → Personal, add a key →
  `AEROAPI_KEY`; the app caps spending at the free allowance unless you raise it.

## Enrichment (no keys)

| Source | Adds | Status |
|---|---|---|
| tar1090-db | type, registration, military flags/ranges | built |
| plane-alert-db (ODbL) | notable aircraft, categories, photo links | built |
| VRS standing data (CC0) | airlines, operators | built |
| adsb.im routeset | routes by callsign | built |
| Planespotters.net | photos (web UI only, with credit) | built |
| **FAA Releasable Aircraft Registry** | N-number, registrant name and type (individual, corporation, government…), manufacturer/model, year, aircraft and engine type; public domain | built (weekly, conditional download; see PLAN §5.1) |
| **hexdb.io** | registration, type and owner for aircraft the local datasets don't know (on demand, ≤1 request per 2 s, ≤2,000 a day, cached 30 days) | built (aircraft endpoint only; its routes are too old to help) |
| **adsbdb** | routes, third fallback (cached privately, never exported) | planned |

## Order I'd build them

1. **Multi-source merge** + Sources report, then FlyItalyADSB and OpenSky (you only need two free
   keys). *Built.*
2. **Local receiver** source, as soon as your hardware runs (no keys). *Built; waiting on hardware.*
3. **FR24** gap-fill and lookups with the budget cap. *Built; waiting on the subscription.*
4. **FAA registry + hexdb.io** enrichment. *Built.* If the FAA refuses automated downloads
   (it answered 503 to a plain request on 2026-11-17), download `ReleasableAircraft.zip` in a
   browser and put it in `/data/datasets/`; the app imports it on the next check or "Update now".
5. **FAA SWIM** schedule source and `filed_arrival` facts (after you approve the Solace library).
6. airplanes.live, AeroAPI, ADS-B Exchange when you have access and want them.
