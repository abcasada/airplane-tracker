import asyncio
from collections.abc import AsyncIterator
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app import USER_AGENT, __version__
from app.auth.deps import Ctx, CurrentUser
from app.enrich.photos import planespotters_photo
from app.enrich.routes import fit_route
from app.filters.facts import LiveFacts
from app.filters.fields import FIELDS
from app.ingest.poller import SourcePrefs
from app.runtime import aircraft_summary

router = APIRouter(prefix="/api", tags=["live"])

# Cloudflare drops responses that are idle for ~100 s.
HEARTBEAT_S = 15.0


@router.get("/aircraft")
async def aircraft(ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    rt = ctx.rt()
    ectx = rt.eval_context()
    home = rt.home()
    return {
        "now": ectx.now,
        "home_id": home.id if home else None,
        "aircraft": rt.summaries(rt.facts_for_all(ectx)),
        "sources": [s["name"] for s in rt.source_status()],  # for the attribution line
    }


@router.get("/aircraft/{hex_}")
async def aircraft_detail(hex_: str, ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    rt = ctx.rt()
    track = rt.store.get(hex_.lower()[:10])
    if track is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not in range right now")
    ectx = rt.eval_context()
    facts = LiveFacts(track, ectx)
    general = {k: facts.get(k) for k, fd in FIELDS.items() if not fd.place}
    per_place = []
    for p in rt.active_places():
        values = {
            k: facts.get(k, p.id)
            for k, fd in FIELDS.items()
            if fd.place and (not fd.place_roles or p.role in fd.place_roles)
        }
        per_place.append({"place_id": p.id, "name": p.name, "role": p.role, "facts": values})
    info = track.info
    pa = info.plane_alert if info else None
    cls = track.classification
    route = None
    if track.route and (fit := fit_route(track.route, track.lat, track.lon)) is not None:
        # source: faa-swim (filed plan), adsb.im, or fr24 (carried by an FR24 answer)
        route = {
            "origin": fit.origin, "destination": fit.destination, "plausible": fit.plausible,
            "source": track.route.source,
        }  # fmt: skip
    return {
        "summary": aircraft_summary(facts, rt.home(), rt.matches.get(track.hex, [])),
        "route": route,
        "facts": general,
        "places": per_place,
        "military_reasons": list(cls.reasons) if cls else [],
        "plane_alert": (
            {
                "operator": pa.operator,
                "type": pa.type_desc,
                "category": pa.category,
                "tags": list(pa.tags),
                "cmpg": pa.cmpg,
                "link": pa.link,
                "images": list(pa.images),
            }
            if pa
            else None
        ),
        "faa": asdict(info.faa) if info and info.faa else None,
        # Fields filled from the FAA registry or hexdb.io because nothing earlier had them.
        "filled_from": dict(info.provenance) if info else {},
        "history": [[p.t, p.lat, p.lon, p.alt_ft] for p in track.history],
        "first_seen": track.first_seen,
    }


@router.get("/photos/{hex_}")
async def photo(hex_: str, ctx: Ctx, _: CurrentUser) -> dict[str, Any] | None:
    hex_ = hex_.lower()[:10]
    rt = ctx.rt()
    track = rt.store.get(hex_)
    info = track.info if track and track.info else await rt.enricher.lookup(hex_)
    pa = info.plane_alert
    if pa and pa.images:
        return {"source": "plane-alert-db", "src": pa.images[0], "link": pa.link, "credit": None}
    ua = f"{USER_AGENT.rstrip(')')}; +{ctx.settings.contact_url})"
    return await planespotters_photo(ctx.db, ctx.http, ctx.clock, hex_, ua)


@router.get("/status")
async def status_(ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    rt = ctx.rt()
    now = ctx.clock.now()
    return {
        "version": __version__,
        "now": now,
        "tracks": len(rt.store),
        "places_active": len(rt.active_places()),
        "circles": [c.__dict__ for c in rt.circles()],
        "sources": rt.source_status(),
        "datasets": await rt.datasets.status(),
        "dataset_busy": rt.datasets.busy,
        "recordings": rt.recorder.usage(),
        "sightings": await rt.sightings.stats(),
        "watch": {
            "aircraft": len(rt.watch.entries),
            "last_run": rt.watch.last_run,
            "last_found": rt.watch.last_found,
        },
        "coverage": rt.coverage.report(),
        "notifications_today": await rt.alerts.sent_today(now),
        "daily_ceiling": rt.alerts.settings.daily_ceiling,
        "ceiling_hit_at": rt.alerts.ceiling_hit_at,
        "last_eval_ms": round(rt.last_eval_ms, 1),
        "last_eval_at": rt.last_eval_at,
        "live_clients": rt.broker.clients,
        "notifier": {"configured": await rt._notifier() is not None},
        "routes": {
            "cached": len(rt.routes.routes),
            "pending": len(rt.routes.pending),
            "requests": rt.routes.requests,
            "last_error": rt.routes.last_error,
        },
        "hexdb": rt.hexdb.status(),
        "background": ctx.settings.run_background,
    }


@router.get("/sources")
async def sources_report(ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    """Per source: status, use vs budget, and aircraft seen / seen by no other source."""
    rt = ctx.rt()
    status_ = rt.source_status()
    report = rt.source_stats.report(ctx.clock.now(), [s["name"] for s in status_])
    return {"status": status_, **report}


@router.get("/sources/swim/flights")
async def swim_flights(ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    """Filed FAA flights to or from your airport places that haven't arrived yet."""
    rt = ctx.rt()
    codes = {p.airport_icao for p in rt.places if p.role == "airport" and p.airport_icao}
    flights = rt.swim_flights.upcoming(codes, ctx.clock.now()) if rt.swim else []
    return {"configured": rt.swim is not None, "flights": [f.summary() for f in flights]}


class SourceToggle(BaseModel):
    enabled: bool


@router.put("/sources/{name}")
async def toggle_source(
    name: str, body: SourceToggle, ctx: Ctx, user: CurrentUser
) -> dict[str, Any]:
    """Switch a configured source on or off (it stays configured; keys still come from env)."""
    rt = ctx.rt()
    if name not in rt.source_names():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such source")
    prefs = SourcePrefs.model_validate(await ctx.db.get_json("sources", {}))
    off = [n for n in prefs.disabled if n != name] + ([] if body.enabled else [name])
    prefs = prefs.model_copy(update={"disabled": off})
    await ctx.db.set_json("sources", prefs.model_dump())
    await ctx.db.audit(ctx.clock.now(), user.username, "sources.toggle", {name: body.enabled})
    await rt.reload_sources()
    return {"name": name, "enabled": body.enabled}


@router.post("/datasets/refresh")
async def refresh_datasets(ctx: Ctx, _: CurrentUser) -> dict[str, Any]:
    rt = ctx.rt()
    if rt.datasets.busy:
        return {"started": False, "busy": rt.datasets.busy}

    async def run() -> None:
        if await rt.datasets.refresh_due(force=True):
            await rt.refresh_enrichment()

    task = asyncio.create_task(run())
    ctx.extras.setdefault("tasks", set()).add(task)
    task.add_done_callback(ctx.extras["tasks"].discard)
    return {"started": True}


@router.get("/stream")
async def stream(request: Request, ctx: Ctx, _: CurrentUser) -> StreamingResponse:
    rt = ctx.rt()
    try:
        queue = rt.broker.subscribe()
    except RuntimeError as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from e

    async def events() -> AsyncIterator[str]:
        try:
            ectx = rt.eval_context()
            first = {"now": ectx.now, "aircraft": rt.summaries(rt.facts_for_all(ectx))}
            yield rt_event("aircraft", first)
            while True:
                if await request.is_disconnected():
                    break
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            rt.broker.unsubscribe(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def rt_event(event: str, data: Any) -> str:
    import json

    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


@router.get("/watch")
async def watchlist(ctx: Ctx, _: CurrentUser) -> list[dict[str, Any]]:
    """Aircraft followed anywhere (from filters' registration/hex conditions) and where they are."""
    rt = ctx.rt()
    names = {f.id: f.name for f in rt.filters}
    ectx = rt.eval_context()
    out = []
    for e in rt.watch.status():
        tracks = [t for h in e["hexes"] if (t := rt.store.get(h)) is not None]
        live = None
        if tracks:
            t = max(tracks, key=lambda x: x.last_seen)
            f = LiveFacts(t, ectx)
            live = {
                "hex": t.hex, "callsign": t.callsign, "altitude_ft": t.altitude_ft,
                "on_ground": t.on_ground, "gs_kt": t.gs_kt, "near": f.get("near_description"),
                "seen_s": round(ectx.now - t.last_seen, 1), "sources": t.sources(ectx.now),
            }  # fmt: skip
        # Lost: no free source heard it lately (an FR24 position alone doesn't count), so the
        # UI offers an on-demand FR24 lookup.
        lost = not any(rt.free_heard(t, ectx.now) for t in tracks)
        filters = [names.get(i, "?") for i in e["filter_ids"]]
        out.append({**e, "filters": filters, "live": live, "lost": lost})
    return out
