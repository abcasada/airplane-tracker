"""Facts for flights filed with the FAA (SWIM) that no live aircraft is flying yet.

A filed flight is evaluated by the same compiled filter as tracked aircraft, through a
position-less synthetic track (PLAN.md §10.1c). Only what a flight plan and the databases (by
registration or type) can answer is known. Position, state, place geometry, prediction and
history are unknown (None), so the engine treats them like any missing fact: positive tests
fail, negative ones pass.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from typing import Any

from app.db import Database
from app.enrich.enricher import Enricher
from app.ingest.swimstore import FiledFlight, SwimFlights
from app.tracks.store import Track

from .facts import EvalContext, Facts, LiveFacts
from .fields import _filed

FILED_PREFIX = "filed-"
MAX_CACHED = 2000

# Answerable for a flight that isn't on ADS-B. Anything not listed (including fields added
# later) is unknown, which is the safe default.
KNOWN_FIELDS = frozenset({
    "hex", "registration", "callsign", "airline_code", "operator", "registrant_type",
    "type_code", "type_description", "year_built", "faa_aircraft_type", "faa_engine_type",
    "military", "military_score", "military_signals", "government", "police",
    "plane_alert_listed", "plane_alert_cmpg", "plane_alert_category", "plane_alert_tags",
    "interesting_flag", "ladd", "pia",
    "schedule_active",
    "route_known", "route_origin", "route_destination",
    "has_filed_plan", "filed_origin", "filed_destination", "filed_aircraft_type",
    "filed_status", "filed_departure_in_s", "filed_arrival_in_s", "filed_to_place",
    "filed_from_place", "filed_eta_s", "filed_only",
    "local_hour", "day_of_week", "sun_elevation_deg", "daylight", "dark",
})  # fmt: skip
# Need the aircraft's database entry, i.e. a filed id that is a known registration.
INFO_FIELDS = frozenset({
    "registrant_type", "year_built", "faa_aircraft_type", "faa_engine_type",
    "plane_alert_listed", "plane_alert_cmpg", "plane_alert_category", "plane_alert_tags",
    "interesting_flag", "ladd", "pia",
})  # fmt: skip

UNKNOWN_NOTE = (
    "Filed flight, not on ADS-B yet: position, state, place, prediction and history "
    "conditions are unknown here, so they fail (negative ones like 'is not' pass). Put "
    "filed-plan conditions next to them in an 'any of' group."
)


def filed_id(key: str) -> str:
    """Episode/notification id for a filed flight: never a valid ICAO hex, safe as an ntfy
    sequence id, stable per TFMS flight."""
    return FILED_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:12]


def is_filed_id(hex_: str) -> bool:
    return hex_.startswith(FILED_PREFIX)


class FiledFacts(LiveFacts):
    filed_only = True

    def __init__(self, track: Track, flight: FiledFlight, ctx: EvalContext) -> None:
        super().__init__(track, ctx)
        self.hex = filed_id(flight.key)
        self.flight = flight
        self._memo["__filed"] = flight  # the plan *is* this flight; no callsign matching

    def get(self, field_key: str, place_id: int | None = None) -> Any:
        if field_key not in KNOWN_FIELDS:
            return None
        if field_key in INFO_FIELDS and self.track.info is None:
            return None
        if field_key == "hex" and is_filed_id(self.track.hex):
            return None
        return super().get(field_key, place_id)


def flight_of(facts: Facts) -> FiledFlight | None:
    """The filed plan behind these facts: the flight itself, or the plan a live aircraft flies."""
    if isinstance(facts, FiledFacts):
        return facts.flight
    if isinstance(facts, LiveFacts) and facts.ctx.extras.get("swim") is not None:
        return _filed(facts)
    return None


def flown_keys(store: SwimFlights, tracks: Iterable[Track], now: float) -> set[str]:
    """Plans that live aircraft are flying now (same callsign/registration rule as the fields)."""
    out: set[str] = set()
    for t in tracks:
        if (f := store.best_for(t.callsign, t.registration, now)) is not None:
            out.add(f.key)
    return out


class FiledTracks:
    """Synthetic tracks for filed flights, enriched once per plan version and cached."""

    def __init__(
        self,
        db: Database,
        enricher: Enricher,
        classify: Callable[[Track], None],
        store: SwimFlights,
    ) -> None:
        self.db = db
        self.enricher = enricher
        self.classify = classify
        self.store = store
        self._tracks: dict[str, tuple[tuple[Any, ...], Track]] = {}
        self._hexes: dict[str, str | None] = {}

    async def hex_for(self, acid: str) -> str | None:
        """GA plans file under the registration: the hex when exactly one aircraft has it."""
        if acid in self._hexes:
            return self._hexes[acid]
        if len(self._hexes) >= MAX_CACHED:
            self._hexes.clear()
        rows = await self.db.fetchall(
            "SELECT icao FROM aircraft_db WHERE reg = ? "
            "UNION SELECT icao FROM faa_registry WHERE n_number = ?",
            (acid, acid),
        )
        hexes = {str(r["icao"]).lower() for r in rows}
        found = hexes.pop() if len(hexes) == 1 else None
        self._hexes[acid] = found
        return found

    async def track(self, f: FiledFlight) -> Track:
        version = (f.updated_at, f.acid, f.aircraft_type, f.origin, f.destination)
        cached = self._tracks.get(f.key)
        if cached is not None and cached[0] == version:
            return cached[1]
        hex_ = await self.hex_for(f.acid)
        t = Track(hex=hex_ or filed_id(f.key), first_seen=f.first_seen or f.updated_at,
                  last_seen=f.updated_at, source="faa-swim")  # fmt: skip
        t.callsign = f.acid
        t.api_type_code = f.aircraft_type
        if hex_ is not None:
            t.info = await self.enricher.lookup(hex_)
            t.api_registration = f.acid
        if not t.type_desc and (stats := self.enricher.type_info(t.type_code)) is not None:
            t.api_type_desc = stats[2]
        t.airline = self.enricher.airline_for(f.acid)
        t.airline_callsign = f.acid
        t.route = self.store.route_for(f)
        self.classify(t)
        if len(self._tracks) >= MAX_CACHED:
            self._tracks.clear()
        self._tracks[f.key] = (version, t)
        return t

    def forget(self) -> None:
        """After a dataset import or classifier change: rebuild on next use."""
        self._tracks.clear()
        self._hexes.clear()

    async def facts(self, ctx: EvalContext, flights: Iterable[FiledFlight]) -> list[FiledFacts]:
        return [FiledFacts(await self.track(f), f, ctx) for f in flights]
