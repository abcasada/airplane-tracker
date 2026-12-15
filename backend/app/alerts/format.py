"""Notification text. Templates use {placeholders}; no attribute access or code, by design."""

import re
from datetime import datetime

from app import geo
from app.filters.facts import LiveFacts
from app.filters.fields import _same_airport
from app.filters.filed import FiledFacts, flight_of
from app.ingest.swimstore import FiledFlight
from app.places.models import Place
from app.predict.engine import prediction_for

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")

TEMPLATE_KEYS = {
    "aircraft": "Type description, or type code",
    "type_code": "ICAO type code",
    "registration": "Registration",
    "callsign": "Callsign",
    "operator": "Operator / owner",
    "hex": "ICAO hex",
    "place": "Display place name",
    "distance": "Distance from the display place",
    "direction": "Direction from the display place",
    "altitude": "Altitude",
    "speed": "Ground speed",
    "vertical": "climbing / descending / level",
    "elevation": "Elevation angle from the display place",
    "military": "'military' when classified military",
    "military_reasons": "Why it was classified military",
    "category": "plane-alert-db category",
    "tags": "plane-alert-db tags",
    "squawk": "Squawk code",
    "filters": "Names of the matching filters",
    "eta": "Predicted arrival or visibility, e.g. 'in ~4 min' (empty if not predicted)",
    "near": "Where it is relative to the nearest airport, e.g. '12 nm SW of Dover AFB (KDOV)'",
    "event": "For take-off/landing notifications, e.g. 'took off from Salina Regional (KSLN)'",
    "filed": "FAA flight plan, e.g. 'filed into Dover AFB (KDOV), ETA 14:20' (empty without one)",
    "filed_route": "Flight plan route and times, e.g. 'KDEN → KDOV · departs 12:05 · ETA 14:20'",
}

# Beyond this from the display place, the title says where the aircraft is instead.
FAR_NM = 100.0

DEFAULT_TITLE = "✈ {aircraft} · {distance} {direction} of {place}"
FILED_TITLE = "📋 {aircraft} {callsign} {filed}"


def fmt_alt(ft: float | None, on_ground: bool = False) -> str:
    if on_ground:
        return "on the ground"
    if ft is None:
        return "altitude unknown"
    if ft >= 18000:
        return f"FL{round(ft / 100)}"
    return f"{round(ft):,} ft"


def _vertical(rate: float | None) -> str:
    if rate is None:
        return ""
    if rate > 300:
        return "climbing"
    if rate < -300:
        return "descending"
    return "level"


def _outbound(f: FiledFlight, place: Place | None) -> bool:
    """The display place is this plan's departure airport (and not also its arrival)."""
    return (
        place is not None and place.role == "airport"
        and _same_airport(f.origin, place) and not _same_airport(f.destination, place)
    )  # fmt: skip


def eta_seconds(facts: LiveFacts, place: Place | None) -> float | None:
    """Predicted seconds until the display place's event (visible/entry/arrival), if any. For a
    filed flight not on ADS-B yet: until its filed arrival."""
    if isinstance(facts, FiledFacts):
        f = facts.flight
        arr = f.arrival_time
        return None if arr is None or _outbound(f, place) else arr - facts.ctx.now
    if place is None:
        return None
    pred = prediction_for(facts.track, place.id)
    if pred is None or not pred.active or pred.eta_s is None:
        return None
    return pred.eta_s


def fmt_eta(eta_s: float | None) -> str:
    if eta_s is None:
        return ""
    if eta_s <= 0:
        return "now"
    if eta_s < 90:
        return f"in ~{round(eta_s / 10) * 10:.0f} s"
    if eta_s >= 5400:
        return f"in ~{round(eta_s / 3600, 1):g} h"
    return f"in ~{round(eta_s / 60):.0f} min"


def _clock(t: float, facts: LiveFacts) -> str:
    """Local time; with the weekday when it isn't today."""
    tz = facts.ctx.tz
    d, today = datetime.fromtimestamp(t, tz), datetime.fromtimestamp(facts.ctx.now, tz)
    return d.strftime("%H:%M" if d.date() == today.date() else "%a %H:%M")


def _airport_label(code: str, facts: LiveFacts) -> str:
    """Your place's name when it's one of your airports, else the airport's name; plus code."""
    name = next(
        (p.name for p in facts.ctx.places.values()
         if p.role == "airport" and _same_airport(code, p)),
        None,
    )  # fmt: skip
    if name is None:
        store = facts.ctx.extras.get("swim")
        ref = store.airports.get(code) if store is not None else None
        name = ref.name if ref is not None else None
    return f"{name} ({code})" if name else code


def filed_texts(facts: LiveFacts, place: Place | None) -> tuple[str, str]:
    """('filed into Dover AFB (KDOV), ETA 14:20', 'KDEN → KDOV · departs 12:05 · ETA 14:20')
    for the FAA plan behind these facts; empty strings without one. Airport names and codes
    only: never coordinates."""
    f = flight_of(facts)
    if f is None:
        return "", ""
    dep, arr = f.departure_time, f.arrival_time
    if _outbound(f, place) and f.origin:
        text = f"filed out of {_airport_label(f.origin, facts)}"
        text += f", departs {_clock(dep, facts)}" if dep is not None else ""
    elif f.destination:
        text = f"filed into {_airport_label(f.destination, facts)}"
        text += f", ETA {_clock(arr, facts)}" if arr is not None else ""
    else:
        text = "filed"
    route = [f"{f.origin or '?'} → {f.destination or '?'}"]
    if dep is not None:
        route.append(f"{'departed' if f.departed_at else 'departs'} {_clock(dep, facts)}")
    if arr is not None:
        route.append(f"ETA {_clock(arr, facts)}")
    if f.status:
        route.append(f.status)
    return text, " · ".join(route)


def template_values(
    facts: LiveFacts, place: Place | None, filter_names: list[str]
) -> dict[str, str]:
    t = facts.track
    cls = t.classification
    pa = t.info.plane_alert if t.info else None
    pid = place.id if place else None
    dist = facts.get("distance_nm", pid) if place else None
    elev = facts.get("elevation_angle_deg", pid) if place and place.role == "viewpoint" else None
    bearing = facts.get("bearing_from_place_deg", pid) if place else None
    filed, filed_route = filed_texts(facts, place)
    filed_only = isinstance(facts, FiledFacts)
    values = {
        "aircraft": t.type_desc or t.type_code or "Unknown aircraft",
        "type_code": t.type_code or "",
        "registration": t.registration or "",
        "callsign": t.callsign or "",
        "operator": facts.get("operator") or "",
        "hex": t.hex,
        "place": place.name if place else "",
        "distance": f"{dist:.1f} nm" if dist is not None else "",
        "direction": geo.compass16(bearing) if bearing is not None else "",
        "altitude": fmt_alt(t.altitude_ft, t.on_ground),
        "speed": f"{round(t.gs_kt)} kt" if t.gs_kt is not None else "",
        "vertical": _vertical(t.vertical_rate_fpm),
        "elevation": f"{round(elev)}° up" if elev is not None and round(elev) >= 1 else "",
        "military": "military" if cls and cls.military else "",
        "military_reasons": "; ".join(cls.reasons) if cls and cls.military else "",
        "category": (pa.category or "") if pa else "",
        "tags": ", ".join(pa.tags) if pa else "",
        "squawk": t.squawk or "",
        "filters": ", ".join(filter_names),
        "eta": fmt_eta(eta_seconds(facts, place)),
        "near": facts.get("near_description") or "",
        "event": "",
        "filed": filed,
        "filed_route": filed_route,
        "filed_only": "yes" if filed_only else "",
    }
    if filed_only:  # nothing measured yet
        values.update(altitude="", speed="", vertical="")
    return values


def render(template: str, values: dict[str, str]) -> str:
    out = _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)
    # Tidy separators left dangling by empty values.
    out = re.sub(r"(\s*·\s*){2,}", " · ", out)
    out = re.sub(r"^\s*·\s*|\s*·\s*$", "", out, flags=re.MULTILINE)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def default_title(values: dict[str, str]) -> str:
    if values.get("filed_only"):
        return render(FILED_TITLE, values)
    far = not values["distance"] or float(values["distance"].split()[0]) > FAR_NM
    if far and values["near"]:
        return render("✈ {registration} {aircraft} · {near}", values)
    if values["eta"] and values["eta"] != "now" and values["place"]:
        return render("✈ {aircraft} · {eta} · {distance} {direction} of {place}", values)
    if values["place"] and values["distance"]:
        return render(DEFAULT_TITLE, values)
    return render("✈ {registration} {aircraft}", values)


def event_title(values: dict[str, str], kind: str) -> str:
    icon = "🛫" if kind == "takeoff" else "🛬"
    return render(f"{icon} {{registration}} {{aircraft}} {{event}}", values)


def default_message(values: dict[str, str]) -> str:
    ident = "{callsign} · {operator}"
    if values["registration"] != values["callsign"]:  # GA callsigns are often the tail number
        ident += " · {registration}"
    lines = [
        render(ident, values),
        render("{altitude} · {speed} · {vertical} · {elevation}", values),
    ]
    if values["squawk"] in ("7500", "7600", "7700"):
        lines.insert(0, f"Squawking {values['squawk']}")
    if values.get("filed_route"):
        lines.append(f"Filed plan: {values['filed_route']}")
    if values.get("filed_only"):
        lines.append("Not on ADS-B yet")
    if values["military_reasons"]:
        lines.append(f"Military: {values['military_reasons']}")
    if values["category"]:
        lines.append(render("plane-alert: {category} · {tags}", values))
    lines.append(f"Filter: {values['filters']}")
    return "\n".join(line for line in lines if line)


def distance_for(facts: LiveFacts, place: Place | None) -> float | None:
    if place is None:
        return None
    d = facts.get("distance_nm", place.id)
    return float(d) if d is not None else None
