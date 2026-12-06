"""Pseudo places "any active airport" / "any active area" in the filter engine."""

import json
from typing import Any

import httpx
import pytest
import respx

from app.backup import remap_places
from app.filters.engine import CompiledFilter, describe
from app.filters.facts import (
    ANY_AIRPORT,
    ANY_AREA,
    ANY_VIEWPOINT,
    EvalContext,
    LiveFacts,
    SnapshotFacts,
    display_place,
)
from app.filters.models import Condition, FilterDefinition, Group
from app.places.models import Place
from app.sources.base import SourceBatch
from tests.conftest import Harness
from tests.test_filters import HOME, NOW, RANGE, cond, make_facts
from tests.test_pipeline import HOME as HOME_IN
from tests.test_pipeline import NTFY, _feed, c17

SLN = Place(id=10, name="Salina", role="airport", airport_icao="KSLN", lat=38.79, lon=-97.65,
            elevation_ft=1288, created_at=0, updated_at=0)  # fmt: skip
ICT = Place(id=11, name="Wichita", role="airport", airport_icao="KICT", lat=37.65, lon=-97.43,
            elevation_ft=1333, created_at=0, updated_at=0)  # fmt: skip
OFF = Place(id=12, name="Closed field", role="airport", lat=38.86, lon=-97.60, enabled=False,
            created_at=0, updated_at=0)  # fmt: skip


def places(*extra: Place) -> dict[int, Place]:
    return {p.id: p for p in (HOME, RANGE, SLN, ICT, OFF, *extra)}


def facts(ps: dict[int, Place] | None = None, **kw: Any) -> LiveFacts:
    f = make_facts(**kw)
    return LiveFacts(f.track, EvalContext(NOW, ps or places(), f.ctx.tz))


def compiled(*children: Condition | Group, mode: str = "all", ps: dict[int, Place] | None = None,
             display: int | None = None) -> CompiledFilter:  # fmt: skip
    d = FilterDefinition(root=Group(mode=mode, children=list(children)), display_place_id=display)
    return CompiledFilter(d, ps or places())


def leaves(node: dict[str, Any]) -> list[dict[str, Any]]:
    if node["type"] == "cond":
        return [node]
    return [x for c in node["children"] for x in leaves(c)]


def test_candidates_are_active_places_of_the_role_nearest_first() -> None:
    f = facts()
    assert f.candidates(ANY_AIRPORT) == [SLN.id, ICT.id]  # the disabled field isn't one
    assert f.candidates(ANY_AREA) == [RANGE.id]
    assert f.candidates(ANY_VIEWPOINT) == [HOME.id]
    far = facts(lat=37.66, lon=-97.43)
    assert far.candidates(ANY_AIRPORT) == [ICT.id, SLN.id]


def test_matches_the_airport_that_satisfies_it_and_says_which() -> None:
    near_sln = compiled(cond("distance_nm", "le", 10, ANY_AIRPORT, id="d"))
    f = facts()
    assert near_sln.valid and near_sln.matches(f)
    assert near_sln.bound_places(f) == {ANY_AIRPORT: SLN.id}
    (leaf,) = leaves(near_sln.explain(f))
    assert leaf["result"] is True and leaf["place_id"] == SLN.id
    assert "any active airport: Salina (KSLN)" in leaf["text"]
    assert leaf["value"] == pytest.approx(f.get("distance_nm", SLN.id))
    # Near Wichita instead: the same filter matches there.
    g = facts(lat=37.66, lon=-97.43)
    assert near_sln.matches(g) and near_sln.bound_places(g) == {ANY_AIRPORT: ICT.id}
    # Summary and funnel text name the pseudo place without a concrete one.
    assert describe(near_sln.definition, places()) == "Distance (from any active airport) ≤ 10 nm"


def test_no_match_explains_the_nearest_candidate() -> None:
    flt = compiled(cond("distance_nm", "le", 1, ANY_AIRPORT, id="d"))
    f = facts()
    assert not flt.matches(f)
    assert flt.bound_places(f) == {}
    (leaf,) = leaves(flt.explain(f))
    assert leaf["result"] is False and leaf["place_id"] == SLN.id


def test_conditions_on_any_airport_share_one_airport() -> None:
    # Within 10 nm of an airport AND more than 50 nm from an airport: each holds for some
    # airport, but never for the same one, so it doesn't match.
    both = compiled(
        cond("distance_nm", "le", 10, ANY_AIRPORT, id="near"),
        cond("distance_nm", "gt", 50, ANY_AIRPORT, id="far"),
    )
    f = facts()
    assert not both.matches(f)
    # Why not: the place that came closest is shown, here the nearer one (first tried on a tie).
    texts = [x["text"] for x in leaves(both.explain(f))]
    assert all("Salina" in t for t in texts)
    # Funnel: after the second condition no airport is left for the aircraft.
    counts = [s["count"] for s in both.funnel([f])]
    assert counts == [1, 1, 0]
    # A concrete place next to the pseudo place is unaffected.
    mixed = compiled(
        cond("distance_nm", "le", 10, ANY_AIRPORT), cond("distance_nm", "gt", 50, ICT.id)
    )
    assert mixed.matches(f)
    mixed2 = compiled(
        cond("distance_nm", "le", 10, ANY_AIRPORT), cond("distance_nm", "gt", 50, SLN.id)
    )
    assert not mixed2.matches(f)


def test_arriving_soon_within_n_min_keeps_the_confidence_gate() -> None:
    """Simple mode's "Arriving soon: yes, within 10 min" on any active airport: the ETA must
    belong to the airport whose arrival prediction is confident (active)."""
    from app.predict.engine import Prediction, PredictionState, _Hysteresis

    f = facts()
    state = PredictionState()
    # Confident arrival at Wichita in 20 min; a short but unconfident ETA for Salina.
    state.by_place[ICT.id] = Prediction("arrival", 0.9, 0.9, 1200.0, active=True)
    state.hysteresis[ICT.id] = _Hysteresis(active=True)
    state.by_place[SLN.id] = Prediction("arrival", 0.2, 0.2, 300.0)
    f.track.extra["prediction"] = state
    within = compiled(
        cond("predicted_arrival", "is_true", None, ANY_AIRPORT, id="s-predicted_arrival"),
        cond("arrival_eta_s", "le", 600, ANY_AIRPORT, id="s-arrival_eta_s"),
    )
    assert not within.matches(f)
    state.by_place[ICT.id].eta_s = 480.0
    g = LiveFacts(f.track, f.ctx)  # fresh memo
    assert within.matches(g) and within.bound_places(g) == {ANY_AIRPORT: ICT.id}
    texts = [x["text"] for x in leaves(within.explain(g))]
    assert texts == [
        "Arriving soon (from any active airport: Wichita (KICT))",
        "Arrives in (from any active airport: Wichita (KICT)) ≤ 600 s",
    ]


def test_airport_and_area_are_chosen_independently() -> None:
    inside = facts(lat=38.70, lon=-97.85, alt_baro_ft=8000)
    flt = compiled(
        cond("inside_area", "is_true", None, ANY_AREA, id="in"),
        cond("distance_nm", "lt", 20, ANY_AIRPORT, id="d"),
    )
    assert flt.matches(inside)
    assert flt.bound_places(inside) == {ANY_AIRPORT: SLN.id, ANY_AREA: RANGE.id}
    texts = {x["id"]: x["text"] for x in leaves(flt.explain(inside))}
    assert texts["in"] == "Inside area (any active area: Range)"
    assert not flt.matches(facts())  # not inside the range


def test_negative_tests_and_none_groups_mean_no_active_airport() -> None:
    f = facts()  # ~5 nm from Salina, ~73 nm from Wichita
    # "None of: within 10 nm of any active airport" → it is near one, so no match.
    none_near = compiled(
        cond("military", "is_true"),
        Group(mode="none", children=[cond("distance_nm", "le", 10, ANY_AIRPORT, id="d")]),
    )
    assert not none_near.matches(f)
    (_, leaf) = leaves(none_near.explain(f))
    assert leaf["result"] is True and leaf["place_id"] == SLN.id  # the airport that broke it
    assert none_near.matches(facts(lat=39.6, lon=-96.5))  # far from both
    # "Arriving soon: no" with any airport: not arriving at any of them.
    not_arriving = compiled(cond("predicted_arrival", "is_false", None, ANY_AIRPORT))
    assert not_arriving.matches(f)
    # "≠" holds only if it holds at every airport.
    ne = compiled(cond("direction_from_place", "not_in", ["N"], ANY_AIRPORT, id="dir"))
    dirs = {f.get("direction_from_place", SLN.id), f.get("direction_from_place", ICT.id)}
    assert dirs == {"NE", "N"}
    assert not ne.matches(f)
    (leaf,) = leaves(ne.explain(f))
    assert leaf["result"] is False and leaf["place_id"] == ICT.id


def test_no_active_airport_means_unknown() -> None:
    ps = {HOME.id: HOME, RANGE.id: RANGE}
    f = facts(ps)
    assert f.candidates(ANY_AIRPORT) == []
    assert not compiled(cond("distance_nm", "lt", 500, ANY_AIRPORT), ps=ps).matches(f)
    # Missing values: negative tests pass, as for a single place.
    assert compiled(cond("distance_nm", "not_exists", None, ANY_AIRPORT), ps=ps).matches(f)
    assert compiled(cond("distance_nm", "lt", 500, ANY_AIRPORT), ps=ps).valid


def test_field_roles_are_checked() -> None:
    assert "can't use 'any active airport'" in " ".join(
        compiled(cond("inside_area", "is_true", None, ANY_AIRPORT)).errors
    )
    assert "can't use 'any active area'" in " ".join(
        compiled(cond("predicted_arrival", "is_true", None, ANY_AREA)).errors
    )
    assert "can't use 'any active airport'" in " ".join(
        compiled(cond("visible_now", "is_true", None, ANY_AIRPORT)).errors
    )
    # Fields without an aggregate (strings) work: each place is tested on its own.
    assert compiled(cond("direction_from_place", "in", ["NE"], ANY_AIRPORT)).matches(facts())


def test_display_place_is_the_matched_place_else_the_nearest() -> None:
    f = facts()
    assert display_place(ANY_AIRPORT, f, {ANY_AIRPORT: ICT.id}) is ICT
    assert display_place(ANY_AIRPORT, f) is SLN
    assert display_place(ANY_AREA, f) is RANGE
    assert display_place(ANY_AIRPORT, facts({HOME.id: HOME})) is None


def test_snapshot_replays_the_same_answer() -> None:
    flt = compiled(
        cond("military", "is_true", id="m"),
        cond("distance_nm", "le", 10, ANY_AIRPORT, id="d"),
        cond("height_above_place_ft", "lt", 5000, ANY_AIRPORT, id="h"),
    )
    f = facts()
    assert flt.matches(f)
    values = f.snapshot(flt.referenced())
    assert values["_places@-1"] == [SLN.id, ICT.id]
    assert f"distance_nm@{SLN.id}" in values and f"distance_nm@{ICT.id}" in values
    assert "distance_nm@-1" not in values
    snap = SnapshotFacts(f.hex, values)
    assert flt.matches(snap) and flt.bound_places(snap) == {ANY_AIRPORT: SLN.id}

    def shown(e: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [(x["text"], x["result"], x["place_id"]) for x in leaves(e)]

    assert shown(flt.explain(snap)) == shown(flt.explain(f))
    # Older snapshots without the candidate list don't match (and don't crash).
    assert not flt.matches(SnapshotFacts(f.hex, {}))


def test_pseudo_places_pass_validation_and_backup_remap() -> None:
    d = FilterDefinition.model_validate(
        {
            "display_place_id": ANY_AIRPORT,
            "root": {"children": [
                {"type": "cond", "field": "predicted_arrival", "op": "is_true",
                 "place": ANY_AIRPORT},
                {"type": "cond", "field": "inside_area", "op": "is_true", "place": ANY_AREA},
                {"type": "cond", "field": "visible_now", "op": "is_true", "place": ANY_VIEWPOINT},
                {"type": "cond", "field": "distance_nm", "op": "lt", "value": 5, "place": SLN.id},
            ]},
        }
    )  # fmt: skip
    out = remap_places(FilterDefinition.model_validate_json(d.model_dump_json()), {SLN.id: 99})
    assert out.display_place_id == ANY_AIRPORT
    assert [c.place for c in out.root.children if isinstance(c, Condition)] == [
        ANY_AIRPORT, ANY_AREA, ANY_VIEWPOINT, 99
    ]  # fmt: skip


# ---- end to end: live alerting, preview/funnel/why-not, backup ------------------------------


SLN_IN = {"name": "Salina", "role": "airport", "airport_icao": "KSLN", "lat": 38.79,
          "lon": -97.65, "elevation_ft": 1288, "radius_nm": 10}  # fmt: skip
ICT_IN = {"name": "Wichita", "role": "airport", "airport_icao": "KICT", "lat": 37.65,
          "lon": -97.43, "elevation_ft": 1333, "radius_nm": 10}  # fmt: skip
NEAR_ANY_AIRPORT: dict[str, Any] = {
    "name": "Military near an airport",
    "definition": {
        "display_place_id": ANY_AIRPORT,
        "root": {"mode": "all", "children": [
            {"type": "cond", "id": "m", "field": "military", "op": "is_true"},
            {"type": "cond", "id": "d", "field": "distance_nm", "op": "le", "value": 10,
             "place": ANY_AIRPORT},
        ]},
    },
}  # fmt: skip


@respx.mock
async def test_live_alert_records_and_names_the_matched_airport(authed: Harness) -> None:
    c = authed.client
    await c.post("/api/places", json=HOME_IN)
    ict = (await c.post("/api/places", json=ICT_IN)).json()["id"]
    sln = (await c.post("/api/places", json=SLN_IN)).json()["id"]
    await c.put("/api/settings/ntfy", json={"url": NTFY, "topic": "planes", "token": "tk_test"})
    r = await c.post("/api/filters", json=NEAR_ANY_AIRPORT)
    assert r.status_code == 201 and r.json()["errors"] == [], r.text
    sent = respx.post(f"{NTFY}/").mock(return_value=httpx.Response(200, json=[]))

    await _feed(authed, c17(authed.clock.now()))
    assert sent.call_count == 1
    assert json.loads(sent.calls[0].request.content)["title"].endswith("of Salina")
    alerts = (await c.get("/api/alerts")).json()
    assert len(alerts) == 1 and alerts[0]["place_id"] == sln
    detail = (await c.get(f"/api/alerts/{alerts[0]['id']}")).json()
    assert detail["facts"]["_places@-1"] == [sln, ict]
    assert detail["explanation"]["result"] is True
    texts = [x["text"] for x in leaves(detail["explanation"])]
    assert "Distance (from any active airport: Salina (KSLN)) ≤ 10 nm" in texts

    # Preview, funnel and why-not run the same engine.
    rt = authed.ctx.rt()
    far = c17(authed.clock.now(), hex="ae9999", lat=39.6, lon=-96.5)
    await rt.ingest(SourceBatch("adsb.fi", authed.clock.now(), [far]))
    definition = NEAR_ANY_AIRPORT["definition"]
    body = (await c.post("/api/filters/preview", json={"definition": definition})).json()
    assert body["match_count"] == 1 and body["matches"][0]["hex"] == "ae1234"
    assert [s["count"] for s in body["funnel"]] == [2, 2, 1]
    ex = await c.post("/api/filters/explain", json={"definition": definition, "hex": "ae9999"})
    leaf = leaves(ex.json()["explanation"])[1]
    assert leaf["result"] is False and "any active airport: Salina" in leaf["text"]


async def test_backup_round_trip_keeps_pseudo_places(authed: Harness) -> None:
    c = authed.client
    await c.post("/api/places", json=HOME_IN)
    body = json.loads(json.dumps(NEAR_ANY_AIRPORT))
    body["definition"]["root"]["children"].append(
        {"type": "cond", "id": "a", "field": "inside_area", "op": "is_true", "place": ANY_AREA}
    )
    fid = (await c.post("/api/filters", json=body)).json()["id"]
    data = (await c.get("/api/backup")).json()
    await c.delete(f"/api/filters/{fid}")
    r = await c.post("/api/backup/restore", json=data)
    assert r.status_code == 200 and r.json()["filters"] == 1, r.text
    flt = next(f for f in (await c.get("/api/filters")).json() if f["name"] == body["name"])
    places_ = [ch.get("place") for ch in flt["definition"]["root"]["children"]]
    assert places_ == [None, ANY_AIRPORT, ANY_AREA]
    assert flt["definition"]["display_place_id"] == ANY_AIRPORT
    assert flt["errors"] == []
