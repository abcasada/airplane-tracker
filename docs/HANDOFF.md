# Handoff (2026-12-14)

For whoever (human or LLM) continues this project. Read `CLAUDE.md` first (rules and architecture
map), then this file. Deeper docs: `docs/PLAN.md` (design and history), `docs/SOURCES.md` (data
sources and sign-ups), `docs/NTFY.md`, `docs/DEPLOY.md`. Delete or update this file when it stops
being true.

## Autonomous sessions 2026-12-06 and 2026-12-14 (summary)

- **Shipped and deployed** (PR #9, PR #10; container healthy at ~90 MB): review fixes from PRs
  #5–#7 (FR24 credits charged for every returned row, callsign fallback, military suggestions
  500), FR24 gap-fill followed-only by default plus an opt-in setting, FR24 route fallback, "Look
  up on FR24" for lost followed aircraft, "any active airport/area" places (-1/-2) as simple-mode
  defaults, simple-mode "within N min", opt-in alerts for filed flights not yet on ADS-B
  (migration 0010), SWIM store prune/load/flush fixes, phone layout fixes (Sources report cards,
  filed-flights option).
- **UI checked in a headless browser** (Playwright image `mcr.microsoft.com/playwright/python`,
  phone 390 px and desktop 1366 px) against a dev server with `RUN_BACKGROUND=false`.
- **Decisions made for the user** are below under "Decided without the user (revisit)".
- **The user's to-do page** is a private claude.ai artifact (link in the session memory, not in
  the repo). Its open questions: a "Filed to arrive" row in simple mode, sound when a filed flight
  appears, cancellation notices, re-alerting between airports, unifying "any active viewpoint",
  coverage around airport/area places instead of home, a `route_source` field, and when to go
  public. Read the answers there only when the user asks, then act on them.
- **Still waiting on the user:** first-run setup (0 users, 0 places), so nothing is polled yet.
- **Agent tip:** run npm in Docker with `--user $(id -u):$(id -g)`; root-owned `node_modules`
  left in worktrees can't be removed without a container.

## Where we are

Personal ADS-B alert service: polls every enabled source (adsb.fi, adsb.lol, optional FlyItalyADSB,
OpenSky and the user's own receiver) around the user's places, merges them by hex,
enriches/classifies aircraft (military focus), runs user-built filters, and pushes matches to the
phone through the user's own **ntfy** server. One Docker container; PWA web UI with a live map.

- **Built and on `main`:** Phases 0–3 and most of 4 (auth+TOTP, ingest, enrichment, military
  classifier, filter engine and dashboard, places/airports/areas, prediction with ETA, replay
  harness, "What if?" backtest, sightings history, day/night, FAA airspace search, backup/restore),
  ntfy notifications, follow-anywhere (`watch.py`), take-off/landing notifications.
- **2026-11-10 (PR #5):** military review suggestions (`classify/suggest.py`, settings for minimum
  marks and "bring back when evidence doubles"); multi-source merge with per-source budgets and a
  Sources report with per-source on/off switch; FlyItalyADSB, OpenSky, local receiver sources;
  simple filter mode (`frontend/src/lib/simple.ts`).
- **2026-11-17 (branch `claude/integration-2`):**
  - Simple mode "At or headed to your places" rows: Arriving soon (`predicted_arrival`), Inside or
    entering soon (`predicted_entry`), Distance and Height above place; place pickers default to
    the first airport/area place. "At the airport" = small distance + height 0 ft.
  - **Flightradar24** (`sources/fr24.py`, `ingest/fr24.py`, `ingest/credits.py`): never polled;
    "Look up on Flightradar24" on the aircraft page and gap-fill for followed/recently matched
    aircraft the free feeds lost ≥90 s. Monthly credit cap (`FR24_MONTHLY_CREDITS`, default
    20,000), even-pace limit for gap-fill, ≤1 request/12 s. Off until `FR24_API_KEY` is set.
  - **FAA registry + hexdb.io** (`enrich/faa.py`, `enrich/hexdb.py`, migration 0008): weekly
    download of `ReleasableAircraft.zip` (streamed import, ~5 MB extra RAM), fills US civil
    aircraft fields after tar1090-db; fields `registrant_type`, `faa_aircraft_type`,
    `faa_engine_type`; classifier setting `government_registrant_types`. hexdb.io only for
    tracked aircraft still missing data (≥2 s apart, ≤2,000/day, cached).
  - **FAA SWIM** (`sources/swim.py`, migration 0009): TFMS flight data over Solace (optional
    `swim` extra, installed in the image, ~7 MB RAM only when configured). Keeps flights to/from
    airport places and followed registrations; "Filed plan" filter fields (`has_filed_plan`,
    `filed_to_place`, `filed_eta_s`, …); filed plans take priority as routes. Off until the five
    `SWIM_*` env vars are set.
  - `docs/NTFY.md` now covers ntfy behind the shared tunnel and an existing ntfy server.
- **2026-12-06 (branch `claude/filed-alerts`):** alerts for FAA-filed flights not yet on ADS-B
  (PLAN.md §10.1c): per-filter "Also alert on filed flights not yet seen on ADS-B"
  (`include_filed`), `filters/filed.py` (position-less facts through the same engine), field
  `filed_only`, episodes that continue (same ntfy notification, updated in place) when the
  aircraft appears, cancellation updates, preview/why-not/backtest support, migration 0010.
  Mock-tested with synthetic SWIM flights only.
- **Last verified 2026-11-17 (`claude/integration-2`):** 231 backend tests, ruff and
  `mypy --strict` clean; frontend check, 37 tests and build clean (host has no Node: run npm in
  `node:22-slim`). **None of the new UI has been looked at in a browser.**
- **Deployment:** shared Cloudflare tunnel; the app publishes `127.0.0.1:8790` and the tunnel
  routes `adsb.<domain>` to it (`docs/DEPLOY.md`). PR #6 is deployed and healthy (2026-11-17).
  **First-run setup still not done** (0 users, 0 places): nothing is polled, recorded or alerted.
  ntfy v2.34.0 runs on the same server with `deny-all` auth; the app container reaches it via its
  public URL. Setup steps for the user: `docs/NTFY.md` step 2 (a write-only `airplane-tracker`
  ntfy user + token).

## Not yet verified against real services

- **ntfy** (mock-tested only). First real check: Settings → "Save & send test notification".
- **Take-off/landing detection** on live traffic (synthetic flights only). Watch for false
  "landed (probably)"; thresholds are constants at the top of `events.py`.
- **FAA registry:** the first production download and import worked on 2026-11-17 (319,417
  aircraft, container at ~121 MB). An earlier 503 was transient. If downloads fail later, put a
  browser-downloaded `ReleasableAircraft.zip` in `/data/datasets/`. Code tables come from
  secondary sources (the FAA layout doc returned 403): spot-check `registrant_type` values.
- **FR24**: per-request credit costs aren't published; `FR24_CREDITS_PER_FLIGHT` (default 8) is an
  estimate. Calibrate with "Check FR24's own count" in the Sources report. Terms/attribution and
  whether the plan resets monthly or on the subscription anniversary are unverified.
- **SWIM** message details (etaType/status values, airport code forms) need checking on first
  connection. The FAA disables SCDS subscriptions idle for ~60 days.

## User decisions

- ntfy only (self-hosted, own hostname); no Home Assistant, no Web Push, **no container registry
  publishing**.
- **Purpose:** what is at or headed to the airport or bombing range, not what's visible from home.
  Design filter UI and defaults around airport/area places.
- Use as many free sources as possible; keep OpenSky (user accepts its terms for personal use);
  adsb.lol polled continuously with a per-source off switch. **Paid: Flightradar24 Explorer**
  (credit-capped, never polled). ADS-B Exchange only if the Sources report shows gaps.
- **FAA SWIM** approved, including the Solace client library.
- **Own receiver** planned: Raspberry Pi 2 near the antenna on Ethernet; use its IP, not `pi.local`.
- Simple mode: Simple is the default view when a filter fits; no "Visible from place" row; two
  conditions on one field stay in Advanced.
- Military suggestions: no registration-pattern suggestions; minimum marks is a setting;
  dismissed stay dismissed unless the opt-in "evidence doubled" setting is on.
- The user approved merging and deploying finished work once all checks pass.
- Repo goes public (MIT) when they choose. Never commit their domain, coordinates, tokens, ntfy
  details or real places.

## Waiting on the user

First-run setup, then ntfy connection and test · API keys: FlyItalyADSB, OpenSky · FR24
subscription · FAA SWIM registration (TFMS → TFMData, see `docs/SOURCES.md`) · receiver hardware
and feeder accounts · airplanes.live access (403 to us; feeding it or emailing them is the way in).

## User answers (2026-12-06)

Claude recommended these and the user adopted them for the autonomous session
(`docs/ORCHESTRATION.md`):

1. FR24 gap-fill: followed aircraft only by default. Add a setting, default off, to also cover
   aircraft that matched a filter.
2. FR24 route data: use it as a route fallback after SWIM and the free route databases. Add
   "Look up on FR24" to the watch status for followed aircraft that are lost.
3. Simple mode: add an optional "within N min" to "Arriving soon" and "Inside or entering soon".
   Write it as an extra ETA condition next to the predicted field, so the confidence gate stays.
4. Add a generic "any active airport" / "any active area" place choice in the engine, next to
   `ANY_VIEWPOINT`, and make it the simple-mode default.
5. Design alerts for filed flights that aren't in ADS-B range yet ("C-17 filed into the airport at
   14:20"). Make it an opt-in per filter, through the same single engine. Write the design in
   PLAN.md, then build it.

## Decided without the user (revisit)

(Autonomous sessions add one line per decision: what, why, how to change it.)

- **FR24 "also gap-fill matched aircraft" is global only** (no place/filter cascade): it decides
  credit spend, not what alerts. Stored in the `sources` setting (backed up with the source
  switches). To make it per filter, add a flag to the filter definition and check it in
  `Runtime.gap_targets`.
- **FR24 routes last 12 h and only while the callsign matches** (`ROUTE_TTL_S` in
  `ingest/fr24.py`), and count as source-plausible (our own position check still runs). An FR24
  route beats an adsb.im "unknown", but never a known adsb.im route or a filed SWIM plan.
- **No `route_source` filter field yet**: the route's source shows on the aircraft page only, to
  stay out of `filters/` while it was being changed in parallel. Add a string field reading
  `track.route.source` if you want to filter on it.
- **"Any active airport/area" are place ids -1/-2** (next to `ANY_VIEWPOINT = 0`). One airport
  (or area) is picked for the whole filter, so "arriving soon" and its ETA can't be met by two
  different airports. Negative tests ("is no", "≠") must hold for every active airport. With no
  active airport, "Arriving soon: no" doesn't match (unknown); change the empty-candidates branch
  in `CompiledFilter._cond` to flip it.
- **"Any active viewpoint" still combines values field by field** instead of picking one viewpoint
  like -1/-2, so existing filters behave as before. Add 0 to `BOUND_PLACES` in `facts.py` to unify.
- **Episodes stay one per filter × aircraft** (as before), not per place: an aircraft going from
  airport A to B in one episode doesn't notify twice, and the alert keeps the first matched place.
  Add the matched place to the key in `AlertManager.process` and the backtest's `_Side.active`.
- **New blank filters measure notification distances from the matched airport** (else area, else
  home), so the ETA shows in the title; templates set to "nearest active viewpoint" keep it.
  `defaultDisplayPlace` in `simple.ts`.
- **Simple mode "within N min" accepts only `≤`**; a tree using `<` opens in Advanced. Loosen
  `fromTree` in `simple.ts` if wanted.

- Filed-flight alerts are a per-filter switch with no global/place cascade: it changes what a
  filter matches, not how loudly. Add a setting in `AlertingSettings` if a global default is wanted.
- Fields a filed flight can't know are unknown, so positive tests on them fail: filters need
  `ANY(Arriving soon, Filed to arrive here)`. The alternative (skip unknown conditions) would
  break "one engine"; change `KNOWN_FIELDS` in `filters/filed.py` to widen what's known.
- When the aircraft appears, the filed notification is replaced silently (`update=True`), not
  re-alerted. To make it sound, drop `update=True` in `AlertManager._appeared`.
- A cancelled plan updates the sent notification in place ("✖ Cancelled · …"), counted against
  the daily ceiling. Remove the `_cancelled` call in `AlertManager.process` to end silently.
- A flight seen on ADS-B once is never "filed, not seen" again (`FiledFlight.seen_at`), even if
  the aircraft is lost before arriving; avoids repeat alerts for aircraft flying through coverage.
- Filed-only notifications open the alert page (no live aircraft page yet) and have no
  "Mute 1 day" button (the signed mute token carries a hex). "Not useful" still works.

## Suggested next work

1. Look at the new UI in a browser (simple mode on a phone, military suggestions, Sources report,
   FR24 lookup card, filed flights list).
2. After setup: watch the logs for source health, FAA import, hexdb.io and filter evaluation ms.
3. Tune prediction on ≥2 weeks of real recordings (`python -m app.replay`); none exist yet.

## Gotchas

- **Two pollers on one IP** double the load on adsb.fi, which IP-blocks after repeated 4xx. Run
  dev copies with `RUN_BACKGROUND=false`, or stop production while testing polling.
- Dev server: `ENV=development DATA_DIR=./.devdata uv run python -m app.main`. Set `SETUP_TOKEN` for a
  known first-run token. TOTP codes can't be reused within 30 s (matters for browser tests).
- After changing prediction code, run the scenarios across many seeds and compare fixture metrics
  (`REPLAY_DUMP=… pytest tests/test_replay.py`); rules in `CLAUDE.md` → Testing.
- Datasets download into `/data` at runtime; never commit them. adsbdb and FR24 data must never be
  exported or committed. The lock file is generated with the uv version the Dockerfile uses.
