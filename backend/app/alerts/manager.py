"""Turns filter matches into alert episodes and notifications.

Always on: one episode per (filter, aircraft); while it keeps matching there is no new
notification. Several filters matching one aircraft in the same cycle send one combined
notification. Everything else (repeat suppression, daily caps, quiet hours) is opt-in and off
by default. The one exception is the daily safety ceiling, a guard against runaway filters.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.clock import Clock
from app.db import Database
from app.filters.engine import CompiledFilter
from app.filters.facts import Binding, LiveFacts, display_place
from app.filters.filed import FiledFacts, flight_of
from app.filters.models import FilterOut, NotifySettings, QuietHours
from app.notify.base import Notifier, NotifyError, OutgoingNotification
from app.places.models import Place
from app.tracks.events import EventKind, FlightEvent

from . import format as fmt

log = logging.getLogger(__name__)

PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2, "critical": 3}
DB_TOUCH_INTERVAL_S = 60.0
# In-place ETA updates: only for a meaningful shift, and never chatty.
ETA_UPDATE_MIN_SHIFT_S = 60.0
ETA_UPDATE_MIN_GAP_S = 60.0
ETA_UPDATE_MAX = 3

# Display fields stored with every alert, besides what the filter itself references.
DISPLAY_FACTS = [
    ("callsign", None), ("registration", None), ("type_code", None), ("type_description", None),
    ("operator", None), ("military", None), ("military_score", None), ("altitude_ft", None),
    ("ground_speed_kt", None), ("vertical_rate_fpm", None), ("squawk", None),
    ("plane_alert_category", None), ("sources", None), ("seen_by_my_receiver", None),
    ("filed_only", None),
]  # fmt: skip


class AlertingSettings(BaseModel):
    episode_end_after_s: float = Field(120.0, ge=10, le=3600)
    daily_ceiling: int = Field(400, ge=1, le=5000)
    repeat_suppress_min: float | None = Field(None, ge=0, le=10080)
    quiet_hours: QuietHours | None = None
    timezone: str = "UTC"


@dataclass
class Match:
    filter: FilterOut
    compiled: CompiledFilter
    facts: LiveFacts

    def display_place(self) -> Place | None:
        """Where notification text measures from; "any active airport/area" is the one matched."""
        bound = self.compiled.bound_places(self.facts)
        return display_place(self.filter.definition.display_place_id, self.facts, bound)

    def place(self) -> Place | None:
        """The place an alert records: the display place, else the airport or area matched."""
        if (p := self.display_place()) is not None:
            return p
        bound = self.compiled.bound_places(self.facts)
        return next(
            (self.facts.ctx.places[i] for i in bound.values() if i in self.facts.ctx.places), None
        )


@dataclass
class Episode:
    alert_id: int
    filter_id: int
    hex: str
    started_at: float
    last_matched_at: float
    closest_nm: float | None
    closest_at: float | None
    touched_at: float
    filter: FilterOut | None = None  # latest definition; None for episodes loaded at startup
    filed_key: str | None = None  # the SWIM flight it's about (PLAN.md §10.1c)
    adsb_seen_at: float | None = None  # None while it's only a filed flight
    notified: bool = False


@dataclass
class Sent:
    """The notification currently showing for one aircraft, for in-place ETA updates."""

    lead: tuple[int, str]  # (filter id, hex) of the episode that wrote it
    out: OutgoingNotification
    filter_names: tuple[str, ...]
    last_sent_at: float
    updates: int = 0


def in_quiet_hours(q: QuietHours, now: float, tz: ZoneInfo) -> bool:
    t = datetime.fromtimestamp(now, tz)
    minutes = t.hour * 60 + t.minute
    sh, sm = (int(x) for x in q.start.split(":"))
    eh, em = (int(x) for x in q.end.split(":"))
    start, end = sh * 60 + sm, eh * 60 + em
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def local_day_start(now: float, tz: ZoneInfo) -> float:
    t = datetime.fromtimestamp(now, tz)
    return t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def suppression_reason(
    mode: str,
    n: NotifySettings,
    g: AlertingSettings,
    now: float,
    tz: ZoneInfo,
    last_notified_by_filter: float | None,
    last_notified_by_any: float | None,
    notified_today_by_filter: int,
    event: EventKind | None = None,
    filed: bool = False,
) -> str | None:
    """Why a new episode (or, with `event`, a take-off/landing) should not notify, or None.
    Every rule here is opt-in.

    A filed flight not on ADS-B yet (`filed`) is a new match even when "starts matching" is
    off: the filter's "also alert on filed flights" asked for it.

    Pure, so live alerting and the backtest apply exactly the same rules."""
    if mode != "live":
        return "shadow mode"
    if not n.enabled:
        return "notifications off for this filter"
    if event is None and not n.on_match and not filed:
        return "this filter only notifies on take-off/landing"
    if event is not None and not (n.on_takeoff if event == "takeoff" else n.on_landing):
        return f"{event} notifications off for this filter"
    if n.quiet_hours and in_quiet_hours(n.quiet_hours, now, tz):
        return "filter quiet hours"
    if g.quiet_hours and n.priority != "critical" and in_quiet_hours(g.quiet_hours, now, tz):
        return "quiet hours"
    if event is not None:
        return None  # repeat suppression and daily caps are about new matches
    if (
        n.repeat_suppress_min
        and last_notified_by_filter is not None
        and last_notified_by_filter >= now - n.repeat_suppress_min * 60
    ):
        return f"notified about this aircraft in the last {n.repeat_suppress_min:g} min"
    if (
        g.repeat_suppress_min
        and last_notified_by_any is not None
        and last_notified_by_any >= now - g.repeat_suppress_min * 60
    ):
        return f"any filter notified about it in the last {g.repeat_suppress_min:g} min"
    if n.max_per_day and notified_today_by_filter >= n.max_per_day:
        return f"daily limit of {n.max_per_day} reached"
    return None


class AlertManager:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        get_notifier: Callable[[], Awaitable[Notifier | None]],
        public_url: str | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.get_notifier = get_notifier
        self.public_url = public_url.rstrip("/") if public_url else None
        self.on_event = on_event
        self.settings = AlertingSettings()
        self.episodes: dict[tuple[int, str], Episode] = {}
        self.sent: dict[str, Sent] = {}
        self.ceiling_hit_at: float | None = None

    async def load(self) -> None:
        self.settings = AlertingSettings.model_validate(await self.db.get_json("alerting", {}))
        rows = await self.db.fetchall(
            "SELECT id, filter_id, hex, started_at, last_matched_at, closest_nm, closest_at, "
            "filed_key, adsb_seen_at, notified "
            "FROM alerts WHERE state = 'active' AND filter_id IS NOT NULL"
        )
        self.episodes = {
            (r["filter_id"], r["hex"]): Episode(
                r["id"], r["filter_id"], r["hex"], r["started_at"], r["last_matched_at"],
                r["closest_nm"], r["closest_at"], r["last_matched_at"],
                filed_key=r["filed_key"], adsb_seen_at=r["adsb_seen_at"],
                notified=bool(r["notified"]),
            )
            for r in rows
        }  # fmt: skip

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.settings.timezone)
        except (KeyError, ValueError):
            return ZoneInfo("UTC")

    async def process(
        self,
        now: float,
        matches: list[Match],
        places: dict[int, Place],
        events: list[tuple[LiveFacts, FlightEvent]] | None = None,
        cancelled: set[str] | None = None,
    ) -> list[int]:
        """Update episodes for this evaluation cycle and send notifications for new episodes and
        take-offs/landings. Returns ids of newly created alerts.

        Filed flights not on ADS-B yet (`FiledFacts`) open episodes like any aircraft. When a
        live aircraft flying that plan matches the same filter, the episode continues under its
        hex and the notification is replaced in place. `cancelled`: SWIM flight keys whose plan
        was cancelled; their filed-only episodes end now."""
        seen: dict[tuple[int, str], Match] = {}
        new_by_hex: dict[str, list[tuple[Match, int]]] = defaultdict(list)
        appeared: dict[str, list[tuple[Episode, str, Match]]] = defaultdict(list)
        for m in matches:
            key = (m.filter.id, m.facts.hex)
            flight = flight_of(m.facts)
            filed_only = isinstance(m.facts, FiledFacts)
            ep = self.episodes.get(key)
            if ep is None and flight is not None:
                ep = self._filed_episode(m.filter.id, flight.key, filed_only)
                if ep is not None and filed_only:
                    key = (ep.filter_id, ep.hex)
                elif ep is not None:  # the filed flight is on ADS-B now: same episode
                    old_hex = ep.hex
                    del self.episodes[(ep.filter_id, ep.hex)]
                    ep.hex, ep.adsb_seen_at = m.facts.hex, now
                    self.episodes[key] = ep
                    appeared[m.facts.hex].append((ep, old_hex, m))
            seen[key] = m
            place = m.place()
            dist = fmt.distance_for(m.facts, place)
            if ep is None:
                alert_id = await self._create_alert(m, place, now, dist)
                self.episodes[key] = Episode(
                    alert_id, m.filter.id, m.facts.hex, now, now, dist, now if dist else None,
                    now, m.filter, flight.key if flight else None, None if filed_only else now,
                )  # fmt: skip
                new_by_hex[m.facts.hex].append((m, alert_id))
                continue
            ep.filter = m.filter
            ep.last_matched_at = now
            if dist is not None and (ep.closest_nm is None or dist < ep.closest_nm):
                ep.closest_nm, ep.closest_at = dist, now
            if now - ep.touched_at >= DB_TOUCH_INTERVAL_S:
                await self._touch(ep)

        gone = cancelled or set()
        for key, ep in list(self.episodes.items()):
            called_off = ep.adsb_seen_at is None and ep.filed_key in gone
            if called_off or (
                key not in seen and now - ep.last_matched_at >= self.settings.episode_end_after_s
            ):
                await self.db.execute(
                    "UPDATE alerts SET state = 'ended', ended_at = ?, last_matched_at = ?, "
                    "closest_nm = ?, closest_at = ? WHERE id = ?",
                    (now, ep.last_matched_at, ep.closest_nm, ep.closest_at, ep.alert_id),
                )
                del self.episodes[key]
                if called_off and (sent := self.sent.get(ep.hex)) and sent.lead == key:
                    await self._cancelled(sent, now)
        moved = {old: self.sent.pop(old, None) for group in appeared.values()
                 for _, old, _ in group}  # fmt: skip
        for hex_, sent in list(self.sent.items()):
            if sent.lead not in self.episodes:
                del self.sent[hex_]
        for hex_, group in appeared.items():
            await self._appeared(hex_, group, moved, now)

        event_by_hex = {f.hex: (f, ev) for f, ev in events or []}
        created: list[int] = []
        for hex_, items in new_by_hex.items():
            created.extend(a for _, a in items)
            pending = event_by_hex.get(hex_)
            if await self._notify(hex_, items, places, now, pending[1] if pending else None):
                event_by_hex.pop(hex_, None)
        for facts, ev in event_by_hex.values():
            await self._notify_event(facts, ev, now)
        for hex_, sent in list(self.sent.items()):
            lead = seen.get(sent.lead)
            if lead is not None and hex_ not in new_by_hex:
                await self._maybe_update_eta(sent, lead, now)
        return created

    async def _maybe_update_eta(self, sent: Sent, m: Match, now: float) -> None:
        n = m.filter.definition.notify
        old = sent.out.eta_at
        if not n.update_eta or old is None or sent.updates >= ETA_UPDATE_MAX:
            return
        if now - sent.last_sent_at < ETA_UPDATE_MIN_GAP_S or old <= now:
            return
        place = m.display_place()
        eta = fmt.eta_seconds(m.facts, place)
        if eta is None or eta <= 0:
            return
        eta_at = now + eta
        if abs(eta_at - old) < ETA_UPDATE_MIN_SHIFT_S:
            return
        if await self.sent_today(now) >= self.settings.daily_ceiling:
            self.ceiling_hit_at = now
            return
        values = fmt.template_values(m.facts, place, list(sent.filter_names))
        title, message = self._render(m.filter, values)
        out = replace(sent.out, title=title, message=message, eta_at=eta_at, update=True)
        error = await self._send(out)
        await self._record(out, "update", now, error)
        if error is None:
            sent.out, sent.last_sent_at = out, now
            sent.updates += 1
        else:
            log.warning("notification update failed: %s", error)

    async def _touch(self, ep: Episode) -> None:
        ep.touched_at = ep.last_matched_at
        await self.db.execute(
            "UPDATE alerts SET last_matched_at = ?, closest_nm = ?, closest_at = ? WHERE id = ?",
            (ep.last_matched_at, ep.closest_nm, ep.closest_at, ep.alert_id),
        )

    async def _create_alert(
        self, m: Match, place: Place | None, now: float, dist: float | None
    ) -> int:
        t = m.facts.track
        keys = m.compiled.referenced() | set(DISPLAY_FACTS)
        if place is not None:
            keys |= {("distance_nm", place.id), ("direction_from_place", place.id),
                     ("elevation_angle_deg", place.id)}  # fmt: skip
        facts = m.facts.snapshot(keys)
        cls = t.classification
        pa = t.info.plane_alert if t.info else None
        if cls is not None:
            facts["_military_reasons"] = list(cls.reasons)
        facts["_position"] = [t.lat, t.lon] if t.has_position else None
        flight = flight_of(m.facts)
        filed_only = isinstance(m.facts, FiledFacts)
        if flight is not None:
            facts["_filed"] = {
                "acid": flight.acid, "origin": flight.origin, "destination": flight.destination,
                "aircraft_type": flight.aircraft_type, "departure_time": flight.departure_time,
                "arrival_time": flight.arrival_time, "status": flight.status,
            }  # fmt: skip
        photo = pa.images[0] if pa and pa.images else None
        return await self.db.insert(
            "INSERT INTO alerts(filter_id, filter_version_id, filter_name, mode, hex, callsign, "
            "registration, type_code, type_desc, military, place_id, state, started_at, "
            "last_matched_at, closest_nm, closest_at, facts, photo_url, filed_key, adsb_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                m.filter.id, m.filter.version_id, m.filter.name, m.filter.mode, m.facts.hex,
                t.callsign, t.registration, t.type_code, t.type_desc,
                int(bool(cls and cls.military)), place.id if place else None, now, now, dist,
                now if dist is not None else None, json.dumps(facts), photo,
                flight.key if flight else None, None if filed_only else now,
            ),
        )  # fmt: skip

    async def _suppression(self, m: Match, now: float) -> str | None:
        n = m.filter.definition.notify
        g = self.settings
        hex_ = m.facts.hex
        last_filter = last_any = None
        today = 0
        if n.repeat_suppress_min:
            row = await self.db.fetchone(
                "SELECT max(started_at) FROM alerts WHERE filter_id = ? AND hex = ? "
                "AND notified = 1",
                (m.filter.id, hex_),
            )
            last_filter = row[0] if row else None
        if g.repeat_suppress_min:
            row = await self.db.fetchone(
                "SELECT max(started_at) FROM alerts WHERE hex = ? AND notified = 1", (hex_,)
            )
            last_any = row[0] if row else None
        if n.max_per_day:
            row = await self.db.fetchone(
                "SELECT count(*) FROM alerts WHERE filter_id = ? AND notified = 1 "
                "AND started_at >= ?",
                (m.filter.id, local_day_start(now, self.tz)),
            )
            today = int(row[0]) if row else 0
        return suppression_reason(
            m.filter.mode, n, g, now, self.tz, last_filter, last_any, today,
            filed=isinstance(m.facts, FiledFacts),
        )  # fmt: skip

    async def sent_today(self, now: float) -> int:
        start = now - (now % 86400)  # UTC day
        row = await self.db.fetchone(
            "SELECT count(*) FROM notifications WHERE ok = 1 AND sent_at >= ?", (start,)
        )
        return int(row[0]) if row else 0

    async def _notify(
        self,
        hex_: str,
        items: list[tuple[Match, int]],
        places: dict[int, Place],
        now: float,
        event: FlightEvent | None = None,
    ) -> bool:
        """Notify new episodes for one aircraft. Returns True if a take-off/landing that happened
        in the same cycle was announced too (so it isn't sent twice)."""
        sendable: list[tuple[Match, int]] = []
        announce_event = False
        for m, alert_id in items:
            reason = await self._suppression(m, now)
            wants_event = event is not None and self._event_reason(m.filter, event, now) is None
            if reason and not wants_event:
                await self.db.execute(
                    "UPDATE alerts SET suppressed_reason = ? WHERE id = ?", (reason, alert_id)
                )
            else:
                sendable.append((m, alert_id))
                announce_event = announce_event or wants_event
        for m, alert_id in items:
            self._emit(m, alert_id, now, notified=any(a == alert_id for _, a in sendable))
        if not sendable:
            return False
        if await self.sent_today(now) >= self.settings.daily_ceiling:
            self.ceiling_hit_at = now
            for _, alert_id in sendable:
                await self.db.execute(
                    "UPDATE alerts SET suppressed_reason = 'daily safety limit reached' "
                    "WHERE id = ?",
                    (alert_id,),
                )
            log.warning("daily notification ceiling reached; not sending")
            return announce_event

        sendable.sort(key=lambda x: -PRIORITY_RANK[x[0].filter.definition.notify.priority])
        lead, _ = sendable[0]
        shown = event if announce_event else None
        out = self._build(lead.filter, lead.facts, [m.filter for m, _ in sendable],
                          tuple(a for _, a in sendable), now, shown,
                          lead.compiled.bound_places(lead.facts))  # fmt: skip
        error = await self._send(out)
        await self._record(out, shown.kind if shown else "new", now, error)
        for alert_id in out.alert_ids:
            await self.db.execute(
                "UPDATE alerts SET notified = ?, title = ?, message = ?, suppressed_reason = ? "
                "WHERE id = ?",
                (int(error is None), out.title, out.message,
                 f"send failed: {error}" if error else None, alert_id),
            )  # fmt: skip
        if error:
            log.warning("notification failed: %s", error)
        else:
            for ep in self.episodes.values():
                if ep.alert_id in out.alert_ids:
                    ep.notified = True
            names = tuple(m.filter.name for m, _ in sendable)
            self.sent[hex_] = Sent((lead.filter.id, hex_), out, names, now)
        return announce_event

    def _event_reason(self, flt: FilterOut, event: FlightEvent, now: float) -> str | None:
        return suppression_reason(
            flt.mode, flt.definition.notify, self.settings, now, self.tz, None, None, 0, event.kind
        )

    def _build(
        self,
        lead: FilterOut,
        facts: LiveFacts,
        filters: list[FilterOut],
        alert_ids: tuple[int, ...],
        now: float,
        event: FlightEvent | None = None,
        bound: Binding | None = None,
    ) -> OutgoingNotification:
        n = lead.definition.notify
        place = display_place(lead.definition.display_place_id, facts, bound)
        values = fmt.template_values(facts, place, [f.name for f in filters])
        if event is not None:
            values["event"] = event.describe()
        title, message = self._render(lead, values, event)
        track = facts.track
        pa = track.info.plane_alert if track.info else None
        image = pa.images[0] if n.include_photo and pa and pa.images else None
        eta = fmt.eta_seconds(facts, place) if event is None else None
        # A filed flight has no aircraft page yet: open its alert instead.
        filed = isinstance(facts, FiledFacts) and alert_ids
        page = f"alerts/{alert_ids[0]}" if filed else f"aircraft/{facts.hex}"
        return OutgoingNotification(
            hex=facts.hex,
            title=title,
            message=message,
            channel=n.channel,
            priority=n.priority,
            alarm_stream=any(f.definition.notify.alarm_stream for f in filters),
            image=image,
            click_url=f"{self.public_url}/#/{page}" if self.public_url else None,
            military=bool(track.classification and track.classification.military),
            alert_ids=alert_ids,
            eta_at=now + eta if eta is not None and eta > 0 else None,
            # Keep replacing a filed flight's notification once its aircraft is on ADS-B.
            sequence=showing.out.sequence if (showing := self.sent.get(facts.hex)) else None,
        )

    def _filed_episode(self, filter_id: int, flight_key: str, filed_only: bool) -> Episode | None:
        """The open episode of this filter about this filed flight. A live aircraft only takes
        over one that hasn't had an aircraft yet."""
        for ep in self.episodes.values():
            if ep.filter_id != filter_id or ep.filed_key != flight_key:
                continue
            if filed_only or ep.adsb_seen_at is None:
                return ep
        return None

    async def _appeared(
        self,
        hex_: str,
        items: list[tuple[Episode, str, Match]],
        moved: dict[str, Sent | None],
        now: float,
    ) -> None:
        """Filed episodes whose aircraft is on ADS-B now: record it and, if the filed
        notification went out, replace it in place with the live one (silently)."""
        for ep, _, m in items:
            t = m.facts.track
            cls = t.classification
            await self.db.execute(
                "UPDATE alerts SET hex = ?, callsign = coalesce(?, callsign), "
                "registration = coalesce(?, registration), type_code = coalesce(?, type_code), "
                "type_desc = coalesce(?, type_desc), military = max(military, ?), "
                "adsb_seen_at = ? WHERE id = ?",
                (hex_, t.callsign, t.registration, t.type_code, t.type_desc,
                 int(bool(cls and cls.military)), now, ep.alert_id),
            )  # fmt: skip
        shown = [(ep, old, m) for ep, old, m in items if ep.notified]
        if not shown:
            return
        if await self.sent_today(now) >= self.settings.daily_ceiling:
            self.ceiling_hit_at = now
            log.warning("daily notification ceiling reached; not updating a filed alert")
            return
        shown.sort(key=lambda x: -PRIORITY_RANK[x[2].filter.definition.notify.priority])
        lead_ep, old_hex, lead = shown[0]
        previous = moved.get(old_hex)
        sequence = previous.out.tag if previous else f"aircraft-{old_hex}"
        filters = [m.filter for _, _, m in shown]
        ids = tuple(ep.alert_id for ep, _, _ in shown)
        out = replace(
            self._build(lead.filter, lead.facts, filters, ids, now),
            sequence=sequence, update=True,
        )  # fmt: skip
        error = await self._send(out)
        await self._record(out, "appeared", now, error)
        if error:
            log.warning("filed alert update failed: %s", error)
            return
        for alert_id in ids:
            await self.db.execute(
                "UPDATE alerts SET title = ?, message = ? WHERE id = ?",
                (out.title, out.message, alert_id),
            )
        names = tuple(f.name for f in filters)
        self.sent[hex_] = Sent((lead_ep.filter_id, hex_), out, names, now)

    async def _cancelled(self, sent: Sent, now: float) -> None:
        """The plan behind a filed alert was cancelled: say so on the notification, in place."""
        if await self.sent_today(now) >= self.settings.daily_ceiling:
            self.ceiling_hit_at = now
            return
        out = replace(
            sent.out, title=f"✖ Cancelled · {sent.out.title}"[:200],
            message=f"The FAA flight plan was cancelled.\n{sent.out.message}"[:1000],
            eta_at=None, update=True,
        )  # fmt: skip
        error = await self._send(out)
        await self._record(out, "cancelled", now, error)
        if error:
            log.warning("cancellation update failed: %s", error)

    async def _notify_event(self, facts: LiveFacts, event: FlightEvent, now: float) -> None:
        """A take-off or landing by an aircraft that's in an episode of filters asking for it."""
        wanted = [
            ep for ep in self.episodes.values()
            if ep.hex == facts.hex and ep.filter is not None
            and self._event_reason(ep.filter, event, now) is None
        ]  # fmt: skip
        if not wanted:
            return
        if await self.sent_today(now) >= self.settings.daily_ceiling:
            self.ceiling_hit_at = now
            log.warning("daily notification ceiling reached; not sending %s", event.kind)
            return
        filters = [ep.filter for ep in wanted if ep.filter is not None]
        filters.sort(key=lambda f: -PRIORITY_RANK[f.definition.notify.priority])
        out = self._build(filters[0], facts, filters,
                          tuple(ep.alert_id for ep in wanted), now, event)  # fmt: skip
        error = await self._send(out)
        await self._record(out, event.kind, now, error)
        # The event notification replaced whatever was showing; don't ETA-update over it.
        self.sent.pop(facts.hex, None)
        if error:
            log.warning("%s notification failed: %s", event.kind, error)

    @staticmethod
    def _render(
        flt: FilterOut, values: dict[str, str], event: FlightEvent | None = None
    ) -> tuple[str, str]:
        n = flt.definition.notify
        custom = n.title_template and (event is None or "{event}" in n.title_template)
        if custom:
            assert n.title_template is not None
            title = fmt.render(n.title_template, values)
        elif event is not None:
            title = fmt.event_title(values, event.kind)
        else:
            title = fmt.default_title(values)
        message = (
            fmt.render(n.message_template, values)
            if n.message_template
            else fmt.default_message(values)
        )
        return title[:200], message[:1000]

    async def _send(self, out: OutgoingNotification) -> str | None:
        notifier = await self.get_notifier()
        if notifier is None:
            return "ntfy is not configured (Settings → Notifications)"
        try:
            await notifier.send(out)
        except NotifyError as e:
            return str(e)
        return None

    async def _record(
        self, out: OutgoingNotification, kind: str, now: float, error: str | None
    ) -> None:
        await self.db.insert(
            "INSERT INTO notifications(hex, alert_ids, channel, kind, sent_at, title, message, ok, "
            "error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (out.hex, json.dumps(list(out.alert_ids)), out.channel, kind, now, out.title,
             out.message, int(error is None), error),
        )  # fmt: skip

    def _emit(self, m: Match, alert_id: int, now: float, notified: bool) -> None:
        if self.on_event is None:
            return
        t = m.facts.track
        self.on_event(
            "alert",
            {
                "id": alert_id,
                "filter_id": m.filter.id,
                "filter_name": m.filter.name,
                "mode": m.filter.mode,
                "hex": t.hex,
                "callsign": t.callsign,
                "type_code": t.type_code,
                "type_desc": t.type_desc,
                "started_at": now,
                "notified": notified,
            },
        )
