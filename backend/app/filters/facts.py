"""Facts: lazily computed, memoized field values for one aircraft at one moment.

`LiveFacts` computes from a Track; `SnapshotFacts` replays values stored with an alert, so
"why did this fire?" re-evaluates exactly what the engine saw.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from app.places.models import Place

if TYPE_CHECKING:
    from app.tracks.store import Track

    from .fields import FieldDef


@dataclass
class EvalContext:
    now: float
    places: dict[int, Place]
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    extras: dict[str, Any] = field(default_factory=dict)


# Pseudo place ids. Real place ids are SQLite rowids, so they're always ≥ 1.
# "Any active viewpoint" (home or a travel viewpoint): per-viewpoint values are aggregated
# (FieldDef.aggregate), so a condition reads "visible from any of them".
ANY_VIEWPOINT = 0
# "Any active airport" / "any active area": the filter matches if one active place of that role
# satisfies it, with every condition naming the sentinel tested against that same place
# (scoping rules in engine.py).
ANY_AIRPORT = -1
ANY_AREA = -2
ANY_PLACE_ROLE = {ANY_VIEWPOINT: "viewpoint", ANY_AIRPORT: "airport", ANY_AREA: "area"}
ANY_PLACE_TEXT = {
    ANY_VIEWPOINT: "any active viewpoint",
    ANY_AIRPORT: "any active airport",
    ANY_AREA: "any active area",
}
BOUND_PLACES = (ANY_AIRPORT, ANY_AREA)
# Pseudo place id → the concrete place id its conditions are tested against.
Binding = dict[int, int]


def is_any_place(place_id: int | None) -> bool:
    return place_id is not None and place_id in ANY_PLACE_ROLE


def active_viewpoints(ctx: EvalContext) -> list[Place]:
    return [p for p in ctx.places.values() if p.role == "viewpoint" and p.is_active(ctx.now)]


def display_place(
    place_id: int | None, facts: LiveFacts, bound: Binding | None = None
) -> Place | None:
    """The place notification text measures from. "Any active airport/area" means the one the
    filter matched (`bound`), else the nearest; "any viewpoint" means the nearest one."""
    if place_id is None:
        return None
    if not is_any_place(place_id):
        return facts.ctx.places.get(place_id)
    pid = (bound or {}).get(place_id)
    if pid is None:
        near = [c for c in facts.candidates(place_id) if facts.get("distance_nm", c) is not None]
        pid = near[0] if near else None
    return facts.ctx.places.get(pid) if pid is not None else None


def fact_key(field_key: str, place_id: int | None) -> str:
    return f"{field_key}@{place_id}" if place_id is not None else field_key


def candidates_key(sentinel: int) -> str:
    return f"_places@{sentinel}"


class Facts(Protocol):
    hex: str

    def get(self, field_key: str, place_id: int | None = None) -> Any: ...

    def candidates(self, sentinel: int) -> list[int]:
        """Ids of the active places a pseudo place id stands for, nearest first."""
        ...


class LiveFacts:
    def __init__(self, track: Track, ctx: EvalContext) -> None:
        self.track = track
        self.ctx = ctx
        self.hex = track.hex
        self._memo: dict[str, Any] = {}

    def get(self, field_key: str, place_id: int | None = None) -> Any:
        from .fields import FIELDS

        k = fact_key(field_key, place_id)
        if k in self._memo:
            return self._memo[k]
        fd: FieldDef | None = FIELDS.get(field_key)
        value: Any = None
        if fd is not None:
            if fd.place and place_id in BOUND_PLACES:
                value = None  # no single value: the engine tests each candidate place
            elif fd.place and place_id == ANY_VIEWPOINT:
                value = self._any_viewpoint(fd)
            elif fd.place:
                place = self.ctx.places.get(place_id) if place_id is not None else None
                if place is not None and (not fd.place_roles or place.role in fd.place_roles):
                    value = fd.compute(self, place)
            else:
                value = fd.compute(self, None)
        self._memo[k] = value
        return value

    def _any_viewpoint(self, fd: FieldDef) -> Any:
        if fd.aggregate is None or (fd.place_roles and "viewpoint" not in fd.place_roles):
            return None
        values = [
            v for p in active_viewpoints(self.ctx) if (v := self.get(fd.key, p.id)) is not None
        ]
        if not values:
            return None
        if fd.aggregate == "any":
            return any(values)
        if fd.aggregate == "min":
            return min(values)
        return max(values)

    def candidates(self, sentinel: int) -> list[int]:
        k = candidates_key(sentinel)
        if k not in self._memo:
            role = ANY_PLACE_ROLE.get(sentinel)
            now = self.ctx.now
            ps = [p for p in self.ctx.places.values() if p.role == role and p.is_active(now)]

            def nearest(p: Place) -> tuple[float, int]:
                d = self.get("distance_nm", p.id)
                return (d if d is not None else float("inf"), p.id)

            self._memo[k] = [p.id for p in sorted(ps, key=nearest)]
        ids: list[int] = self._memo[k]
        return ids

    def snapshot(self, keys: set[tuple[str, int | None]]) -> dict[str, Any]:
        """Values stored with an alert. "Any active airport/area" keys expand to every candidate
        place, with the candidate list, so the engine can re-run on the snapshot."""
        out: dict[str, Any] = {}
        for f, p in keys:
            if p in BOUND_PLACES:
                assert p is not None
                ids = self.candidates(p)
                out[candidates_key(p)] = ids
                out.update({fact_key(f, c): _jsonable(self.get(f, c)) for c in ids})
            else:
                out[fact_key(f, p)] = _jsonable(self.get(f, p))
        return out


class SnapshotFacts:
    def __init__(self, hex_: str, values: dict[str, Any]) -> None:
        self.hex = hex_
        self.values = values

    def get(self, field_key: str, place_id: int | None = None) -> Any:
        return self.values.get(fact_key(field_key, place_id))

    def candidates(self, sentinel: int) -> list[int]:
        ids = self.values.get(candidates_key(sentinel))
        return [int(i) for i in ids] if isinstance(ids, list) else []


def _jsonable(v: Any) -> Any:
    if isinstance(v, float):
        return round(v, 4)
    if isinstance(v, frozenset | set | tuple):
        return sorted(v) if isinstance(v, frozenset | set) else list(v)
    return v
