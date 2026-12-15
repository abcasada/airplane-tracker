"""Alerts for FAA-filed flights not yet on ADS-B (PLAN.md §10.1c), with synthetic SWIM flights."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from app.alerts.manager import AlertingSettings, suppression_reason
from app.clock import FakeClock
from app.filters.engine import CompiledFilter
from app.filters.filed import FiledFacts, filed_id, is_filed_id
from app.filters.models import FilterDefinition, NotifySettings
from app.ingest.swimstore import FiledFlight, SwimFlights
from app.main import create_app
from app.sources.base import Observation, SourceBatch
from app.sources.swim import FlightUpdate
from tests.conftest import Harness, make_settings
from tests.test_swim import SWIM_ENV, add_airports, ts

NTFY = "http://ntfy"
T0 = ts("2027-01-15T12:00:00")
ICT = {"name": "Test field", "role": "airport", "airport_icao": "KICT", "lat": 37.65,
       "lon": -97.43, "elevation_ft": 1333, "radius_nm": 15}  # fmt: skip
HOME = {"name": "Home", "lat": 38.8412, "lon": -97.6123, "elevation_ft": 1220, "radius_nm": 10,
        "is_home": True}  # fmt: skip


@pytest.fixture
async def app_(tmp_path: Path) -> AsyncIterator[Harness]:
    clock = FakeClock(T0)
    app = create_app(make_settings(tmp_path, **SWIM_ENV), clock)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = Harness(app, client, clock, app.state.ctx)
            await h.setup_account()
            await add_airports(h.ctx.db)
            yield h


def plan(**kw: Any) -> FlightUpdate:
    base: dict[str, Any] = dict(
        key="ref:900001", acid="RCH123", msg_type="flightPlanInformation", sent_at=T0 - 600,
        origin="KDEN", destination="KICT", aircraft_type="C17", status="SCHEDULED",
        etd=T0 + 3600, eta=T0 + 3 * 3600,
    )  # fmt: skip
    base.update(kw)
    return FlightUpdate(**base)


def c17(now: float, **kw: Any) -> Observation:
    base: dict[str, Any] = dict(
        hex="ae1234", source="adsb.fi", seen_at=now, pos_time=now, lat=39.5, lon=-103.0,
        alt_baro_ft=24000, gs_kt=420, track_deg=100, callsign="RCH123", category="A5",
        type_code="C17", registration="05-5140", db_flags=1,
    )  # fmt: skip
    base.update(kw)
    return Observation(**base)


def definition(place_id: int, include_filed: bool = True, **notify: Any) -> dict[str, Any]:
    """C-17s arriving at the airport: predicted from ADS-B, or filed there."""
    return {
        "display_place_id": place_id,
        "include_filed": include_filed,
        "notify": notify,
        "root": {"mode": "all", "children": [
            {"type": "cond", "id": "t", "field": "type_code", "op": "in", "value": ["C17"]},
            {"type": "group", "id": "g", "mode": "any", "children": [
                {"type": "cond", "id": "p", "field": "predicted_arrival", "op": "is_true",
                 "place": place_id},
                {"type": "cond", "id": "f", "field": "filed_to_place", "op": "is_true",
                 "place": place_id},
            ]},
        ]},
    }  # fmt: skip


async def setup(h: Harness, include_filed: bool = True, **notify: Any) -> tuple[int, int]:
    c = h.client
    await c.post("/api/places", json=HOME)
    pid = (await c.post("/api/places", json=ICT)).json()["id"]
    await c.put("/api/settings/ntfy", json={"url": NTFY, "topic": "planes", "token": "tk_test"})
    body = {"name": "C-17s to the field", "definition": definition(pid, include_filed, **notify)}
    r = await c.post("/api/filters", json=body)
    assert r.status_code == 201 and r.json()["errors"] == [], r.text
    return pid, r.json()["id"]


async def file(h: Harness, **kw: Any) -> None:
    rt = h.ctx.rt()
    assert rt.swim is not None
    await rt.swim.ingest([plan(**kw)])


async def feed(h: Harness, *obs: Observation) -> None:
    rt = h.ctx.rt()
    if obs:
        await rt.ingest(SourceBatch("adsb.fi", h.clock.now(), list(obs)))
    rt.store.expire(h.clock.now())
    await rt.evaluate()


def payloads(route: respx.Route) -> list[dict[str, Any]]:
    return [json.loads(c.request.content) for c in route.calls]


@respx.mock
async def test_filed_then_aircraft_appears_updates_the_same_notification(app_: Harness) -> None:
    h = app_
    await setup(h)
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    assert sent.call_count == 1
    first = payloads(sent)[0]
    assert first["title"] == "📋 C17 RCH123 filed into Test field (KICT), ETA 15:00"
    assert first["message"].startswith("ETA 15:00\n")
    assert "Filed plan: KDEN → KICT · departs 13:00 · ETA 15:00 · SCHEDULED" in first["message"]
    assert "Not on ADS-B yet" in first["message"]
    assert first["sequence_id"] == f"aircraft-{filed_id('ref:900001')}"
    assert "actions" not in first  # nothing to mute without a hex (and no public URL here)

    alerts = (await h.client.get("/api/alerts")).json()
    assert len(alerts) == 1
    a = alerts[0]
    assert is_filed_id(a["hex"]) and a["filed_key"] == "ref:900001"
    assert a["adsb_seen_at"] is None and a["notified"] == 1 and a["state"] == "active"
    detail = (await h.client.get(f"/api/alerts/{a['id']}")).json()
    assert detail["facts"]["filed_only"] is True and detail["facts"]["_position"] is None
    assert detail["facts"]["_filed"]["destination"] == "KICT"
    assert detail["explanation"]["result"] is True  # "why did this fire?" from stored facts

    # Still filed: the same episode, no new notification.
    h.clock.advance(30)
    await feed(h)
    assert sent.call_count == 1

    # The aircraft departs and shows up on ADS-B: the episode continues, updated in place.
    h.clock.t = T0 + 3700
    await feed(h, c17(h.clock.now()))
    assert sent.call_count == 2
    second = payloads(sent)[1]
    assert second["sequence_id"] == first["sequence_id"]
    assert second["title"].startswith("✈ ")
    assert "Filed plan: KDEN → KICT" in second["message"]
    alerts = (await h.client.get("/api/alerts")).json()
    assert len(alerts) == 1
    a = alerts[0]
    assert a["hex"] == "ae1234" and a["adsb_seen_at"] == h.clock.now()
    assert a["registration"] == "05-5140" and a["state"] == "active"
    detail = (await h.client.get(f"/api/alerts/{a['id']}")).json()
    assert [n["kind"] for n in detail["notifications"]] == ["new", "appeared"]
    rt = h.ctx.rt()
    assert rt.swim_flights.flights["ref:900001"].seen_at == h.clock.now()

    # Still matching on ADS-B: nothing new.
    h.clock.advance(10)
    await feed(h, c17(h.clock.now(), lon=-102.9))
    assert sent.call_count == 2

    # Lost: the track expires and the episode ends, but the flight never counts as "filed,
    # not seen" again, so there's no second filed alert.
    for _ in range(7):
        h.clock.advance(60)
        await feed(h)
    assert sent.call_count == 2
    alerts = (await h.client.get("/api/alerts")).json()
    assert len(alerts) == 1 and alerts[0]["state"] == "ended"
    assert await rt.filed_facts(rt.eval_context()) == []

    # Nothing sent off-box carries home coordinates.
    for p in payloads(sent):
        text = json.dumps(p)
        assert "38.84" not in text and "97.61" not in text


@respx.mock
async def test_filed_then_cancelled_ends_the_episode(app_: Harness) -> None:
    h = app_
    await setup(h)
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    assert sent.call_count == 1
    h.clock.advance(60)
    await file(h, sent_at=h.clock.now(), msg_type="flightPlanCancellation", cancelled=True)
    await feed(h)
    alerts = (await h.client.get("/api/alerts")).json()
    assert len(alerts) == 1 and alerts[0]["state"] == "ended"
    assert sent.call_count == 2
    first, update = payloads(sent)
    assert update["sequence_id"] == first["sequence_id"]
    assert update["title"].startswith("✖ Cancelled · 📋 C17 RCH123")
    assert "cancelled" in update["message"] and not update["message"].startswith("ETA")
    # A cancelled plan isn't a candidate any more.
    h.clock.advance(60)
    await feed(h)
    assert sent.call_count == 2
    assert len((await h.client.get("/api/alerts")).json()) == 1


@respx.mock
async def test_arrival_reported_without_being_seen_ends_quietly(app_: Harness) -> None:
    h = app_
    await setup(h)
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    h.clock.t = T0 + 3 * 3600
    await file(h, sent_at=h.clock.now(), msg_type="arrivalInformation", arrived_at=h.clock.now())
    for _ in range(3):
        h.clock.advance(60)
        await feed(h)
    alerts = (await h.client.get("/api/alerts")).json()
    assert len(alerts) == 1 and alerts[0]["state"] == "ended"
    assert sent.call_count == 1


@respx.mock
async def test_opt_in_off_means_no_filed_alerts(app_: Harness) -> None:
    h = app_
    pid, fid = await setup(h, include_filed=False)
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    assert sent.call_count == 0
    assert (await h.client.get("/api/alerts")).json() == []

    off = (await h.client.post("/api/filters/preview",
                               json={"definition": definition(pid, False)})).json()  # fmt: skip
    assert off["filed_available"] is True
    assert off["filed_count"] == 0 and off["filed_matches"] == []
    assert off["filed_candidates"] == 1  # still listed, so "why not?" can explain it
    assert off["filed_waiting"][0]["key"] == "ref:900001"
    on = (await h.client.post("/api/filters/preview",
                              json={"definition": definition(pid, True)})).json()  # fmt: skip
    assert on["filed_candidates"] == 1 and on["filed_count"] == 1
    m = on["filed_matches"][0]
    assert m["key"] == "ref:900001" and m["callsign"] == "RCH123"
    assert m["text"] == "filed into Test field (KICT), ETA 15:00"
    assert on["match_count"] == 0  # the funnel and live matches stay about tracked aircraft

    # Turning it on later alerts on the waiting flight.
    f = (await h.client.get(f"/api/filters/{fid}")).json()
    f["definition"]["include_filed"] = True
    r = await h.client.put(f"/api/filters/{fid}", json={
        "name": f["name"], "definition": f["definition"], "mode": "live"})  # fmt: skip
    assert r.status_code == 200, r.text
    h.clock.advance(10)
    await feed(h)
    assert sent.call_count == 1


async def test_unknown_fields_and_why_not(app_: Harness) -> None:
    h = app_
    pid, _ = await setup(h)
    await file(h)
    rt = h.ctx.rt()
    facts = await rt.filed_facts(rt.eval_context())
    assert len(facts) == 1
    f = facts[0]
    assert isinstance(f, FiledFacts) and is_filed_id(f.hex)
    assert f.get("callsign") == "RCH123" and f.get("type_code") == "C17"
    assert f.get("has_filed_plan") is True and f.get("filed_only") is True
    assert f.get("filed_to_place", pid) is True and f.get("filed_eta_s", pid) == 3 * 3600
    assert f.get("route_destination") == "KICT"
    assert f.get("military_signals") is not None  # the classifier still ran (callsign, type)
    for key, place in [("altitude_ft", None), ("on_ground", None), ("distance_nm", pid),
                       ("predicted_arrival", pid), ("arrival_score", pid), ("hex", None),
                       ("plane_alert_listed", None), ("visits_prev_30d", pid),
                       ("seconds_tracked", None), ("route_plausible", None)]:  # fmt: skip
        assert f.get(key, place) is None, key

    def compiled(*children: dict[str, Any]) -> CompiledFilter:
        d = FilterDefinition.model_validate(
            {"root": {"mode": "all", "children": list(children)}, "include_filed": True}
        )
        return CompiledFilter(d, rt.places_by_id())

    c17_ = {"type": "cond", "field": "type_code", "op": "in", "value": ["C17"]}
    low = {"type": "cond", "field": "altitude_ft", "op": "lt", "value": 10000}
    grounded = {"type": "cond", "field": "on_ground", "op": "is_true"}
    not_sq = {"type": "cond", "field": "squawk", "op": "not_in", "value": ["7700"]}
    assert compiled(c17_).matches(f)
    assert not compiled(c17_, low).matches(f)  # positive test on an unknown fails
    assert compiled(c17_, {"type": "group", "mode": "none", "children": [grounded]}).matches(f)
    assert compiled(c17_, not_sq).matches(f)  # negative test on an unknown passes

    # "Why not?" for a filed flight explains the unknowns.
    d = definition(pid)
    d["root"]["children"].append({"type": "cond", "id": "alt", "field": "altitude_ft",
                                  "op": "lt", "value": 10000})  # fmt: skip
    r = await h.client.post("/api/filters/explain", json={"definition": d, "filed": "ref:900001"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["matches"] is False and "unknown" in body["note"]
    alt = body["explanation"]["children"][-1]
    assert alt["value"] is None and alt["result"] is False
    assert body["filed"]["callsign"] == "RCH123"
    d["include_filed"] = False
    d["root"]["children"].pop()
    body = (await h.client.post("/api/filters/explain",
                                json={"definition": d, "filed": "ref:900001"})).json()  # fmt: skip
    assert body["matches"] is False and "doesn't include filed flights" in body["note"]
    missing = await h.client.post("/api/filters/explain", json={"definition": d, "filed": "nope"})
    assert missing.status_code == 404


async def test_a_filed_registration_gets_the_aircraft_database(app_: Harness) -> None:
    h = app_
    await setup(h)
    await h.ctx.db.execute(
        "INSERT INTO aircraft_db(icao, reg, type_code, descr, own_op, year, flags) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("a1b2c3", "N123TS", "GLF6", "GULFSTREAM G650", "TEST AVIATION LLC", "2015", "0000"),
    )
    await file(h, key="ref:900002", acid="N123TS", aircraft_type=None)
    rt = h.ctx.rt()
    f = next(x for x in await rt.filed_facts(rt.eval_context()) if x.flight.key == "ref:900002")
    assert f.get("hex") == "a1b2c3" and f.get("registration") == "N123TS"
    assert f.get("type_code") == "GLF6" and f.get("type_description") == "GULFSTREAM G650"
    assert f.get("operator") == "TEST AVIATION LLC" and f.get("plane_alert_listed") is False
    assert is_filed_id(f.hex)  # episodes still key by the flight, never the real hex


@respx.mock
async def test_ceiling_and_opt_in_suppression_apply(app_: Harness) -> None:
    h = app_
    await setup(h, on_match=False, quiet_hours={"start": "11:00", "end": "13:00"})
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    assert sent.call_count == 0
    a = (await h.client.get("/api/alerts")).json()[0]
    assert a["suppressed_reason"] == "filter quiet hours" and a["notified"] == 0

    # Without a filed notification there is nothing to update when the aircraft appears.
    h.clock.t = T0 + 3700
    await feed(h, c17(h.clock.now()))
    assert sent.call_count == 0
    assert (await h.client.get("/api/alerts")).json()[0]["hex"] == "ae1234"

    rt = h.ctx.rt()
    rt.alerts.settings.daily_ceiling = 1
    await h.ctx.db.execute(
        "INSERT INTO notifications(hex, alert_ids, channel, kind, sent_at, ok) "
        "VALUES ('abcdef', '[]', 'Aircraft', 'new', ?, 1)",
        (h.clock.now(),),
    )
    await file(h, key="ref:900003", acid="RCH777", etd=T0 + 7200, eta=T0 + 5 * 3600)
    await feed(h)
    newest = (await h.client.get("/api/alerts")).json()[0]
    assert newest["callsign"] == "RCH777"
    assert newest["suppressed_reason"] == "daily safety limit reached"
    assert sent.call_count == 0


def test_suppression_reason_treats_filed_as_a_new_match() -> None:
    n = NotifySettings(on_match=False)
    g = AlertingSettings()
    z = ZoneInfo(g.timezone)
    assert suppression_reason("live", n, g, T0, z, None, None, 0) is not None
    assert suppression_reason("live", n, g, T0, z, None, None, 0, filed=True) is None
    assert suppression_reason("shadow", n, g, T0, z, None, None, 0, filed=True) == "shadow mode"
    capped = NotifySettings(max_per_day=1)
    assert suppression_reason("live", capped, g, T0, z, None, None, 1, filed=True)


def flight(key: str, **kw: Any) -> FiledFlight:
    base: dict[str, Any] = dict(key=key, acid="RCH1", updated_at=T0 - 60, first_seen=T0 - 600,
                                etd=T0 + 600, eta=T0 + 3600)  # fmt: skip
    base.update(kw)
    return FiledFlight(**base)


def test_filed_candidates() -> None:
    store = SwimFlights.__new__(SwimFlights)
    store.flights = {}
    store.dirty = set()
    for f in [
        flight("ok"),
        flight("cancelled", cancelled=True),
        flight("arrived", arrived_at=T0 - 10),
        flight("seen", seen_at=T0 - 100),
        flight("flown"),
        flight("old", etd=T0 - 20 * 3600, eta=T0 - 3600),
        flight("no-times", etd=None, eta=None),
        flight("later", first_seen=T0 + 60, etd=T0 + 7200, eta=T0 + 9000),
    ]:
        store.flights[f.key] = f
    live = [f.key for f in store.filed_candidates(T0, {"flown"})]
    assert live == ["ok", "later"]
    # Replay judges what was known then (first message), and "seen" is up to the replay.
    replay = [f.key for f in store.filed_candidates(T0, {"flown"}, replay=True)]
    assert replay == ["ok", "seen"]
    store.mark_seen({"ok", "missing"}, T0)
    assert store.flights["ok"].seen_at == T0 and store.dirty == {"ok"}


@respx.mock
async def test_a_later_filed_eta_updates_the_notification_in_place(app_: Harness) -> None:
    h = app_
    await setup(h)
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    h.clock.advance(120)
    await file(h, sent_at=h.clock.now(), msg_type="ncsmFlightTimes", eta=T0 + 3 * 3600 + 900)
    await feed(h)
    assert sent.call_count == 2
    first, update = payloads(sent)
    assert update["sequence_id"] == first["sequence_id"]
    assert update["message"].startswith("ETA 15:15\n")
    assert update["title"].endswith("ETA 15:15")


async def test_backtest_counts_filed_flights_and_their_continuation(app_: Harness) -> None:
    h = app_
    pid, fid = await setup(h, include_filed=False)
    await file(h)
    await file(h, key="ref:900009", acid="RCH999", cancelled=True)  # never counted
    await file(h, key="ref:900005", acid="RCH555", eta=T0 + 4 * 3600)
    rt = h.ctx.rt()
    for i in range(0, 7200, 60):
        t = T0 + i
        obs = [Observation(hex="a00001", source="adsb.fi", seen_at=t, pos_time=t, lat=37.0,
                           lon=-99.0, alt_baro_ft=30000, gs_kt=400, track_deg=0,
                           callsign="UAL1")]  # fmt: skip
        if i >= 3720:
            obs.append(c17(t, lon=-103.0 + i / 3600))
        rt.recorder.write(SourceBatch("adsb.fi", t, obs))
    h.clock.t = T0 + 7300
    r = await h.client.post("/api/filters/backtest", json={
        "definition": definition(pid, True), "filter_id": fid, "days": 1})  # fmt: skip
    assert r.status_code == 202, r.text
    for _ in range(500):
        job = (await h.client.get(f"/api/filters/backtest/{r.json()['id']}")).json()
        if job["status"] != "running":
            break
        await asyncio.sleep(0.01)
    assert job["status"] == "done", job
    res = job["result"]
    # Draft: RCH123 filed from the first cycle and continued when it appears (one episode),
    # plus RCH555, filed but never seen.
    assert res["totals"]["draft"] == {"episodes": 2, "notified": 2, "aircraft": 2}
    # Saved (filed flights off): the same aircraft, only once it's on ADS-B.
    assert res["totals"]["saved"] == {"episodes": 1, "notified": 1, "aircraft": 1}
    assert res["both"] == 1 and res["only_saved"] == []
    assert [(a["hex"], a["callsign"]) for a in res["only_draft"]] == [
        (filed_id("ref:900005"), "RCH555")
    ]


@respx.mock
async def test_filed_into_any_active_airport(app_: Harness) -> None:
    # "Any active airport" (-1) binds to the airport the plan is filed into, for the match, the
    # notification text and the alert's place, even when another airport is closer to nothing.
    h = app_
    c = h.client
    await c.post("/api/places", json=HOME)
    other = {**ICT, "name": "Other field", "airport_icao": "KDEN", "lat": 39.86, "lon": -104.67}
    await c.post("/api/places", json=other)
    ict = (await c.post("/api/places", json=ICT)).json()["id"]
    await c.put("/api/settings/ntfy", json={"url": NTFY, "topic": "planes", "token": "tk_test"})
    body = {"name": "C-17s to any airport", "definition": definition(-1)}
    r = await c.post("/api/filters", json=body)
    assert r.status_code == 201 and r.json()["errors"] == [], r.text
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))
    await file(h)
    await feed(h)
    assert sent.call_count == 1
    assert payloads(sent)[0]["title"] == "📋 C17 RCH123 filed into Test field (KICT), ETA 15:00"
    [a] = (await c.get("/api/alerts")).json()
    assert a["place_id"] == ict
    preview = (await c.post("/api/filters/preview", json={"definition": definition(-1)})).json()
    assert preview["filed_count"] == 1
    assert "Test field" in preview["filed_waiting"][0]["text"]
