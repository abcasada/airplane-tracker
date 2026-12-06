"""Flightradar24 (paid): parsing, credit cap, cache, gap-fill planning. All HTTP is mocked and
every payload is synthetic."""

import gzip
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.clock import FakeClock
from app.db import Database
from app.enrich.routes import Route, RouteLeg
from app.filters.facts import LiveFacts
from app.ingest.credits import CreditMeter, month_bounds, month_key
from app.ingest.fr24 import (
    GAP_FILL_INTERVAL_S,
    ROUTE_TTL_S,
    FR24Routes,
    FR24Service,
    GapFiller,
    GapTarget,
    LookupRefusedError,
    matched_by,
)
from app.ingest.planner import QueryCircle
from app.main import create_app
from app.sources.base import Observation, SourceBatch
from app.sources.fr24 import POSITIONS_URL, USAGE_URL, FR24Source, parse_positions
from tests.conftest import Harness, make_settings

T = datetime(2026, 11, 15, 12, 0, tzinfo=UTC).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def flight(**kw: Any) -> dict[str, Any]:
    base = {
        "fr24_id": "3a1b2c3d", "flight": "RC452", "callsign": "RCH452", "lat": 38.9,
        "lon": -97.5, "track": 90, "alt": 9000, "gspeed": 300, "vspeed": -640,
        "squawk": "4521", "timestamp": iso(T - 5), "source": "ADSB", "hex": "AE5420",
        "type": "C17", "reg": "05-5140", "painted_as": None, "operating_as": None,
        "orig_iata": None, "orig_icao": "KDOV", "dest_iata": None, "dest_icao": "KSLN",
        "eta": iso(T + 1800),
    }  # fmt: skip
    base.update(kw)
    return base


@pytest.fixture
async def db(tmp_path: Path) -> Any:
    d = Database(tmp_path / "t.sqlite3")
    await d.connect()
    await d.migrate()
    yield d
    await d.close()


def test_parse_full_positions() -> None:
    payload = {
        "data": [
            flight(),
            flight(fr24_id="x2", hex=None, source="ESTIMATED", squawk="0"),
            {"fr24_id": "bad", "lat": "x"},
        ]
    }
    fl = parse_positions(payload)
    assert len(fl) == 2
    f = fl[0]
    assert (f.hex, f.registration, f.callsign, f.type_code) == (
        "ae5420",
        "05-5140",
        "RCH452",
        "C17",
    )
    assert (f.orig_icao, f.dest_icao) == ("KDOV", "KSLN")
    assert f.eta == pytest.approx(T + 1800)
    o = f.to_observation(T)
    assert o is not None
    assert (o.source, o.alt_baro_ft, o.gs_kt, o.baro_rate_fpm, o.pos_source) == (
        "fr24", 9000.0, 300.0, -640.0, "adsb",
    )  # fmt: skip
    assert o.pos_time == pytest.approx(T - 5)
    # Estimated positions (and flights without a hex) are shown, never fed into tracks.
    assert fl[1].estimated and fl[1].to_observation(T) is None and fl[1].squawk is None
    ground = parse_positions({"data": [flight(alt=0, gspeed=12)]})[0].to_observation(T)
    assert ground is not None and ground.on_ground and ground.alt_baro_ft is None


def test_credit_meter_cap_pace_and_month_rollover() -> None:
    m = CreditMeter(cap=3000)
    start, end = month_bounds(T)
    assert month_key(T) == "2026-11" and end - start == 30 * 86400
    early = start + 3600
    assert m.pace_limit(early) == pytest.approx(3000 * (3600 + 86400) / (30 * 86400))
    assert m.refusal(early, 50, paced=True) is None
    m.spend(early, 120)
    assert m.refusal(early, 8, paced=True) is not None  # ahead of pace: background waits
    assert m.refusal(early, 8, paced=False) is None  # the user's own lookup still goes
    m.spend(early, 2870)
    assert "cap" in (m.refusal(early, 20, paced=False) or "")
    m.mark_exhausted(early)
    assert "used up" in (m.refusal(early, 1, paced=False) or "")
    held = CreditMeter(cap=100)
    held.reserve(early, 80)  # a request in flight holds its worst case…
    assert held.refusal(early, 40, paced=False) is not None  # …so a concurrent one can't overshoot
    held.settle(early, 80, 16)
    assert held.used == 16 and held.requests == 1
    restored = CreditMeter(cap=3000)
    restored.load(m.to_json())
    assert restored.used == 2990 and restored.exhausted
    assert restored.refusal(end + 1, 8, paced=False) is None  # a new month starts from zero
    assert restored.used == 0 and not restored.exhausted


@respx.mock
async def test_lookup_charges_credits_caches_and_enforces_cap(db: Database) -> None:
    clock = FakeClock(T)
    async with httpx.AsyncClient() as http:
        svc = FR24Service(FR24Source(http, clock, "test-key"), db, clock, 20, 8.0)
        await svc.load()
        route = respx.get(POSITIONS_URL).mock(
            return_value=httpx.Response(200, json={"data": [flight()]})
        )
        r = await svc.lookup(["05-5140"], ["RCH452"], "on_demand")
        req = route.calls[0].request
        assert req.headers["Authorization"] == "Bearer test-key"
        assert req.headers["Accept-Version"] == "v1"
        assert req.url.params["registrations"] == "05-5140"
        assert req.url.params["callsigns"] == "RCH452"
        assert req.url.params["limit"] == "2"
        assert r.credits == 8.0 and not r.from_cache
        assert [o.hex for o in r.batch.observations] == ["ae5420"]
        assert svc.meter.used == 8.0
        # Persisted, so a restart keeps counting the same month.
        assert (await db.get_json("fr24_credits"))["used"] == 8.0
        # Served from the cache: no request, no credits.
        clock.advance(30)
        r2 = await svc.lookup(["05-5140"], [], "on_demand")
        assert r2.from_cache and r2.credits == 0 and route.call_count == 1
        # Cap 20: another 2-identifier lookup could cost 16 > 12 left, so it's refused unsent.
        clock.advance(120)
        with pytest.raises(LookupRefusedError, match="cap"):
            await svc.lookup(["N12345"], ["ABC123"], "on_demand")
        assert route.call_count == 1
        # A miss is charged one flight's worth and cached as a miss.
        route.mock(return_value=httpx.Response(200, json={"data": []}))
        r3 = await svc.lookup(["N12345"], [], "on_demand")
        assert r3.flights == [] and svc.meter.used == 16.0
        clock.advance(60)
        assert (await svc.lookup(["N12345"], [], "on_demand")).from_cache


@respx.mock
async def test_unparseable_rows_still_count_against_the_cap(db: Database) -> None:
    # Regression: credits were charged only for rows we could parse, but FR24 bills every row
    # it returns, so the meter could fall behind FR24's own count and the cap be overrun.
    clock = FakeClock(T)
    async with httpx.AsyncClient() as http:
        svc = FR24Service(FR24Source(http, clock, "test-key"), db, clock, 1000, 8.0)
        bad = flight(callsign="RCH453", lat=None)  # no position: dropped by the parser
        respx.get(POSITIONS_URL).mock(
            return_value=httpx.Response(200, json={"data": [flight(), bad]})
        )
        r = await svc.lookup([], ["RCH452", "RCH453"], "on_demand")
        assert len(r.flights) == 1
        assert r.credits == 16.0 and svc.meter.used == 16.0


@respx.mock
async def test_lookup_rate_switch_breaker_and_402(db: Database) -> None:
    clock = FakeClock(T)
    async with httpx.AsyncClient() as http:
        svc = FR24Service(FR24Source(http, clock, "k"), db, clock, 20000, 8.0)
        route = respx.get(POSITIONS_URL).mock(
            return_value=httpx.Response(200, json={"data": [flight()]})
        )
        await svc.lookup(["05-5140"], [], "on_demand")
        # Half of FR24's ~10 req/min: one request per 12 s.
        with pytest.raises(LookupRefusedError, match="rate") as e:
            await svc.lookup(["N1"], [], "on_demand")
        assert e.value.retry_in_s == pytest.approx(12.0)
        clock.advance(12)
        svc.enabled = False
        with pytest.raises(LookupRefusedError, match="switched off"):
            await svc.lookup(["N1"], [], "on_demand")
        svc.enabled = True
        route.mock(return_value=httpx.Response(402, json={"message": "no credits"}))
        with pytest.raises(LookupRefusedError, match="402"):
            await svc.lookup(["N1"], [], "on_demand")
        assert svc.meter.exhausted and svc.breaker.is_open(clock.now())
        clock.advance(3600)
        with pytest.raises(LookupRefusedError, match="used up"):
            await svc.lookup(["N2"], [], "on_demand")
        assert route.call_count == 2
        st = svc.status()
        assert st["month"]["exhausted"] and st["errors"] == 1 and st["kind"] == "lookup"


@respx.mock
async def test_gap_fill_is_paced_and_can_be_off(db: Database) -> None:
    start, _ = month_bounds(T)
    clock = FakeClock(start + 3600)  # first hour of the month: pace allows ~1 day's share
    async with httpx.AsyncClient() as http:
        svc = FR24Service(FR24Source(http, clock, "k"), db, clock, 300, 8.0)
        respx.get(POSITIONS_URL).mock(return_value=httpx.Response(200, json={"data": []}))
        await svc.lookup(["N1"], [], "gap_fill")  # 8 ≤ 300/30 = 10
        clock.advance(20)
        with pytest.raises(LookupRefusedError, match="pace"):
            await svc.lookup(["N2"], [], "gap_fill")
        await svc.lookup(["N2"], [], "on_demand")  # the user's own lookups aren't paced
        svc.gap_fill_enabled = False
        clock.advance(20)
        with pytest.raises(LookupRefusedError, match="gap-fill is off"):
            await svc.lookup(["N3"], [], "gap_fill")


@respx.mock
async def test_usage_report(db: Database) -> None:
    clock = FakeClock(T)
    async with httpx.AsyncClient() as http:
        svc = FR24Service(FR24Source(http, clock, "k"), db, clock, 20000, 8.0)
        route = respx.get(USAGE_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "endpoint": "live/flight-positions/full",
                            "request_count": 3,
                            "credits": 24,
                        }
                    ]
                },
            )
        )
        rows = await svc.usage()
        assert rows == [{"endpoint": "live/flight-positions/full", "requests": 3, "credits": 24}]
        assert route.calls[0].request.url.params["period"] == "30d"
        await svc.usage()  # cached for 10 minutes
        assert route.call_count == 1


def test_gap_filler_schedule_and_batching() -> None:
    g = GapFiller()
    now = T
    a = GapTarget("watch:reg:N123AB", registration="N123AB")
    b = GapTarget("hex:ae5420", registration="05-5140", callsign="RCH452")
    c = GapTarget("hex:a00001", callsign="SKW1")
    nothing = GapTarget("hex:a00002")  # no registration or callsign: FR24 can't be asked
    dup = GapTarget("watch:hex:ae5420", registration="055140")  # same airframe as b
    due = g.due([a, b, c, nothing, dup], now)
    assert [t.key for t in due] == ["watch:reg:N123AB", "hex:ae5420", "hex:a00001"]
    g.done(a, True, now)
    g.done(b, False, now)
    assert [t.key for t in g.due([a, b, c], now + 60)] == ["hex:a00001"]
    assert {t.key for t in g.due([a, b, c], now + GAP_FILL_INTERVAL_S)} == {
        "watch:reg:N123AB", "hex:a00001",
    }  # fmt: skip
    assert "hex:ae5420" in {t.key for t in g.due([a, b, c], now + 2 * GAP_FILL_INTERVAL_S)}
    g.done(b, False, now + 600)  # still not found: the wait doubles
    assert g.state["hex:ae5420"][1] == 2 * 2 * GAP_FILL_INTERVAL_S
    g.due([a], now + 700)  # b heard again by a free source: forgotten
    assert "hex:ae5420" not in g.state
    fl = parse_positions({"data": [flight()]})
    assert matched_by(fl, b) and matched_by(fl, GapTarget("x", callsign="rch452"))
    assert not matched_by(fl, a)


# ---- wired into the app ------------------------------------------------------------------------


@pytest.fixture
async def fr24_app(tmp_path: Path) -> AsyncIterator[Harness]:
    clock = FakeClock(T)
    app = create_app(make_settings(tmp_path, fr24_api_key="test-key"), clock)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = Harness(app, client, clock, app.state.ctx)
            await h.setup_account()
            yield h


async def test_not_configured_without_a_key(authed: Harness) -> None:
    r = await authed.client.get("/api/fr24")
    assert r.json()["configured"] is False
    r = await authed.client.post("/api/fr24/lookup", json={"registration": "N1"})
    assert r.status_code == 404
    names = [s["name"] for s in (await authed.client.get("/api/sources")).json()["status"]]
    assert "fr24" not in names


@respx.mock
async def test_on_demand_lookup_ingests_and_meters(fr24_app: Harness) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    route = respx.get(POSITIONS_URL).mock(
        return_value=httpx.Response(200, json={"data": [flight(timestamp=iso(T - 2))]})
    )
    r = await h.client.post("/api/fr24/lookup", json={"registration": "05-5140"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["flights"][0]["dest_icao"] == "KSLN" and body["credits"] == 8.0
    assert body["month"]["used"] == 8.0 and body["attribution"]["label"] == "Flightradar24"
    t = rt.store.get("ae5420")
    assert t is not None and "fr24" in t.sources(h.clock.now())
    assert rt.recorder.bytes_written == 0  # FR24 data is never recorded
    # A lookup by hex resolves the registration from the track and hits the cache.
    r = await h.client.post("/api/fr24/lookup", json={"hex": "AE5420"})
    assert r.json()["from_cache"] is True and route.call_count == 1

    rows = {s["name"]: s for s in (await h.client.get("/api/sources")).json()["status"]}
    fr = rows["fr24"]
    assert fr["kind"] == "lookup" and fr["month"]["cap"] == 20000 and fr["used_today"] == 8.0
    assert fr["lookups"]["on_demand"] == 1 and fr["lookups"]["cache_hits"] == 1

    # The per-source switch covers FR24 too.
    r = await h.client.put("/api/sources/fr24", json={"enabled": False})
    assert r.status_code == 200
    h.clock.advance(600)
    r = await h.client.post("/api/fr24/lookup", json={"registration": "N12345"})
    assert r.status_code == 409 and "switched off" in r.json()["detail"]
    assert route.call_count == 1

    # Credits and cached FR24 data never go into a backup.
    export = (await h.client.get("/api/backup")).text
    assert "fr24_credits" not in export and "KSLN" not in export


@respx.mock
async def test_gap_fill_only_for_lost_followed_aircraft(fr24_app: Harness) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    await h.ctx.db.execute(
        "INSERT INTO aircraft_db(icao, reg, type_code) VALUES ('ae5420', '05-5140', 'C17')"
    )
    body = {
        "name": "Follow",
        "definition": {"root": {"mode": "all", "children": [
            {"type": "cond", "id": "a", "field": "hex", "op": "eq", "value": "ae5420"},
        ]}},
    }  # fmt: skip
    assert (await h.client.post("/api/filters", json=body)).status_code == 201
    route = respx.get(POSITIONS_URL).mock(
        side_effect=lambda _req: httpx.Response(
            200, json={"data": [flight(timestamp=iso(h.clock.now() - 2))]}
        )
    )
    # Heard by a free source just now: no FR24 request.
    rt.store.update(
        Observation(hex="ae5420", source="adsb.fi", seen_at=h.clock.now(), callsign="RCH452")
    )
    assert await rt.fr24_gap_fill() == 0 and route.call_count == 0
    # Lost by the free feeds: one request by registration (from the aircraft database).
    h.clock.advance(120)
    assert await rt.fr24_gap_fill() == 1
    assert route.calls[0].request.url.params["registrations"] == "05-5140"
    assert rt.fr24 is not None and rt.fr24.counts["gap_fill"] == 1
    # FR24 keeps it alive, but it isn't asked again for 5 minutes.
    h.clock.advance(60)
    assert await rt.fr24_gap_fill() == 0 and route.call_count == 1
    h.clock.advance(GAP_FILL_INTERVAL_S)
    assert await rt.fr24_gap_fill() == 1 and route.call_count == 2
    # Switched off: nothing.
    await h.client.put("/api/sources/fr24", json={"enabled": False})
    h.clock.advance(GAP_FILL_INTERVAL_S)
    assert await rt.fr24_gap_fill() == 0 and route.call_count == 2


@respx.mock
async def test_gap_fill_skips_matched_aircraft_unless_switched_on(fr24_app: Harness) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    route = respx.get(POSITIONS_URL).mock(return_value=httpx.Response(200, json={"data": []}))
    fr = {s["name"]: s for s in (await h.client.get("/api/sources")).json()["status"]}["fr24"]
    assert fr["gap_fill_matched"] is False  # default: followed aircraft only
    rt.store.update(
        Observation(hex="a00001", source="adsb.lol", seen_at=h.clock.now(), callsign="SKW1")
    )
    rt.matches = {"a00001": [1]}
    h.clock.advance(100)  # lost by the free feeds
    assert await rt.gap_targets(h.clock.now()) == []
    assert await rt.fr24_gap_fill() == 0 and route.call_count == 0 and rt.lost_matched == {}

    r = await h.client.put("/api/fr24/settings", json={"gap_fill_matched": True})
    assert r.status_code == 200 and r.json()["gap_fill_matched"] is True
    # Switching FR24 off and on again in the Sources report keeps the setting.
    await h.client.put("/api/sources/fr24", json={"enabled": False})
    await h.client.put("/api/sources/fr24", json={"enabled": True})
    assert rt.fr24 is not None and rt.fr24.gap_fill_matched is True
    await rt.fr24_gap_fill()
    assert route.call_count == 1
    assert route.calls[0].request.url.params["callsigns"] == "SKW1"
    # It's a source preference, so it's backed up (unlike FR24 data and credits).
    backup = (await h.client.get("/api/backup")).json()
    assert backup["settings"]["sources"]["fr24_gap_fill_matched"] is True

    await h.client.put("/api/fr24/settings", json={"gap_fill_matched": False})
    assert await rt.gap_targets(h.clock.now()) == [] and rt.lost_matched == {}


@respx.mock
async def test_gap_fill_follows_recently_matched_aircraft_for_a_while(fr24_app: Harness) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    route = respx.get(POSITIONS_URL).mock(return_value=httpx.Response(200, json={"data": []}))
    await h.client.put("/api/fr24/settings", json={"gap_fill_matched": True})
    rt.store.update(
        Observation(hex="a00001", source="adsb.lol", seen_at=h.clock.now(), callsign="SKW1")
    )
    rt.matches = {"a00001": [1]}
    assert await rt.fr24_gap_fill() == 0 and route.call_count == 0  # still heard
    h.clock.advance(100)
    await rt.fr24_gap_fill()
    assert route.calls[0].request.url.params["callsigns"] == "SKW1"  # no registration known
    # Not found: asked again only after 10 min; after 30 min unmatched it's dropped.
    rt.matches = {}
    h.clock.advance(300)
    await rt.fr24_gap_fill()
    assert route.call_count == 1
    h.clock.advance(300)
    await rt.fr24_gap_fill()
    assert route.call_count == 2
    h.clock.advance(1800)
    assert await rt.gap_targets(h.clock.now()) == [] and rt.lost_matched == {}


@respx.mock
async def test_gap_fill_falls_back_to_callsign_when_registration_is_unusable(
    fr24_app: Harness,
) -> None:
    # Regression: the target was planned by callsign (FR24 can't take this registration) but
    # the request sent only the registration, so the aircraft was never looked up at all.
    h = fr24_app
    rt = h.ctx.rt()
    await h.ctx.db.execute(
        "INSERT INTO aircraft_db(icao, reg, type_code) VALUES ('ae5420', 'N 5140/X', 'C17')"
    )
    body = {
        "name": "Follow",
        "definition": {"root": {"mode": "all", "children": [
            {"type": "cond", "id": "a", "field": "hex", "op": "eq", "value": "ae5420"},
        ]}},
    }  # fmt: skip
    assert (await h.client.post("/api/filters", json=body)).status_code == 201
    route = respx.get(POSITIONS_URL).mock(
        side_effect=lambda _req: httpx.Response(
            200, json={"data": [flight(timestamp=iso(h.clock.now() - 2))]}
        )
    )
    rt.store.update(
        Observation(hex="ae5420", source="adsb.fi", seen_at=h.clock.now(), callsign="RCH452")
    )
    h.clock.advance(120)
    assert await rt.fr24_gap_fill() == 1
    params = route.calls[0].request.url.params
    assert params["callsigns"] == "RCH452" and "registrations" not in params


# ---- routes carried by FR24 answers ------------------------------------------------------------

AIRPORTS = [
    ("KDOV", "KDOV", "DOV", "Dover AFB", 39.13, -75.47),
    ("KSLN", "KSLN", "SLN", "Salina Regional", 38.79, -97.65),
    ("KDEN", "KDEN", "DEN", "Denver Intl", 39.86, -104.67),
    ("KICT", "KICT", "ICT", "Wichita Eisenhower", 37.65, -97.43),
]


async def add_airports(db: Database) -> None:
    await db.executemany(
        "INSERT INTO airports(ident, icao, iata, name, type, lat, lon) "
        "VALUES (?, ?, ?, ?, 'large_airport', ?, ?)",
        AIRPORTS,
    )


@respx.mock
async def test_fr24_route_is_a_fallback_after_swim_and_free_routes(
    fr24_app: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    await add_airports(h.ctx.db)
    positions = respx.get(POSITIONS_URL).mock(
        side_effect=lambda _req: httpx.Response(
            200, json={"data": [flight(timestamp=iso(h.clock.now() - 2))]}
        )
    )
    now = h.clock.now()
    obs = Observation(
        hex="ae5420", source="adsb.fi", seen_at=now, pos_time=now, lat=38.9, lon=-97.0,
        alt_baro_ft=9000, gs_kt=300, track_deg=270, callsign="RCH452",
    )  # fmt: skip
    await rt.ingest(SourceBatch("adsb.fi", now, [obs]))
    t = rt.store.get("ae5420")
    assert t is not None and t.route is None
    assert positions.call_count == 0  # a missing route is never a reason to ask FR24
    # adsb.im doesn't know the callsign: an unknown route, until FR24 reports one.
    rt.routes.routes["RCH452"] = Route("RCH452", (), None, "adsb.im", now)
    assert rt.route_for(t) is rt.routes.routes["RCH452"]
    r = await h.client.post("/api/fr24/lookup", json={"hex": "ae5420"})
    assert r.status_code == 200 and positions.call_count == 1
    assert t.route is not None and t.route.source == "fr24" and t.route.known
    detail = (await h.client.get("/api/aircraft/ae5420")).json()
    assert detail["route"]["source"] == "fr24"
    assert (detail["route"]["origin"], detail["route"]["destination"]) == ("KDOV", "KSLN")
    facts = LiveFacts(t, rt.eval_context())
    assert facts.get("route_known") is True and facts.get("route_destination") == "KSLN"

    # A free route database that knows the callsign comes first.
    legs = tuple(RouteLeg(c, i, n, la, lo) for c, _, i, n, la, lo in AIRPORTS[2:])
    rt.routes.routes["RCH452"] = Route("RCH452", legs, True, "adsb.im", now)
    assert (route := rt.route_for(t)) is not None and route.source == "adsb.im"
    # A filed FAA plan comes before both.
    swim_route = Route("RCH452", legs, True, "faa-swim", now)
    monkeypatch.setattr(rt, "swim", object())
    monkeypatch.setattr(rt.swim_flights, "best_for", lambda *_a: object())
    monkeypatch.setattr(rt.swim_flights, "route_for", lambda _f: swim_route)
    assert rt.route_for(t) is swim_route
    monkeypatch.undo()
    del rt.routes.routes["RCH452"]
    assert (route := rt.route_for(t)) is not None and route.source == "fr24"

    # Only for the flight FR24 reported: not after a callsign change, not 12 h later.
    t.callsign = "RCH999"
    assert rt.route_for(t) is None
    t.callsign = "RCH452"
    assert rt.fr24_routes.get("ae5420", "RCH452", now + ROUTE_TTL_S + 60) is None
    # Rebuilt from the private cache after a restart, without asking FR24 again.
    fresh = FR24Routes(h.ctx.db)
    await fresh.load(h.clock.now())
    assert (route := fresh.get("ae5420", "RCH452", now)) is not None and route.source == "fr24"
    assert positions.call_count == 1


@respx.mock
async def test_fr24_routes_from_gap_fill_never_leave_the_box(fr24_app: Harness) -> None:
    h = fr24_app
    rt = h.ctx.rt()
    await add_airports(h.ctx.db)
    await h.ctx.db.execute(
        "INSERT INTO aircraft_db(icao, reg, type_code) VALUES ('ae5420', '05-5140', 'C17')"
    )
    body = {
        "name": "Follow",
        "definition": {"root": {"mode": "all", "children": [
            {"type": "cond", "id": "a", "field": "registration", "op": "eq", "value": "05-5140"},
        ]}},
    }  # fmt: skip
    assert (await h.client.post("/api/filters", json=body)).status_code == 201
    respx.get(POSITIONS_URL).mock(
        side_effect=lambda _req: httpx.Response(
            200, json={"data": [flight(timestamp=iso(h.clock.now() - 2))]}
        )
    )
    h.clock.advance(120)
    assert await rt.fr24_gap_fill() == 1
    t = rt.store.get("ae5420")
    assert t is not None and t.route is not None and t.route.source == "fr24"
    # Only FR24 has it: the watch list still calls it lost (offering an FR24 lookup there).
    [entry] = (await h.client.get("/api/watch")).json()
    assert entry["lost"] is True and entry["live"]["sources"] == ["fr24"]
    r = await h.client.post("/api/fr24/lookup", json={"registration": entry["value"]})
    assert r.status_code == 200 and r.json()["from_cache"] is True
    # A free source hears it again: recorded, but without anything FR24 reported.
    now = h.clock.now()
    obs = Observation(hex="ae5420", source="adsb.fi", seen_at=now, pos_time=now, lat=38.9,
                      lon=-97.0, alt_baro_ft=9000, callsign="RCH452")  # fmt: skip
    circle = QueryCircle("x", 38.9, -97.0, 50, 5, "inner")
    await rt.on_batch(SourceBatch("adsb.fi", now, [obs]), circle)
    assert t.route is not None and t.route.source == "fr24"
    recordings = list(rt.recorder.root.rglob("*.gz"))
    assert recordings
    for path in recordings:
        text = gzip.decompress(path.read_bytes()).decode()
        assert "KSLN" not in text and "KDOV" not in text and "fr24" not in text
    export = (await h.client.get("/api/backup")).text
    assert "KSLN" not in export and "KDOV" not in export
    filters_export = (await h.client.get("/api/filters/export")).text
    assert "KSLN" not in filters_export
