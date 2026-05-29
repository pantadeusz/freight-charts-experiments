from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Any, Optional

from . import constants


def _nested_get(document: dict, path: str) -> Any:
    current: Any = document
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_location_label(document: dict, *paths: str) -> str:
    for path in paths:
        value = _nested_get(document, path)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for key in ("label", "name", "city", "address", "full"):
                inner = value.get(key)
                if isinstance(inner, str) and inner.strip():
                    return inner.strip()
    return ""


class ActivityType(Enum):
    DRIVING = "driving"
    OTHER_WORK = "other_work"
    AVAILABILITY = "availability"
    BREAK = "break"
    DAILY_REST = "daily_rest"
    WEEKLY_REST = "weekly_rest"
    SICK_LEAVE = "sick_leave"
    VACATION = "vacation"
    FREE_DAY = "free_day"

    @property
    def is_rest(self) -> bool:
        return self in (
            ActivityType.DAILY_REST,
            ActivityType.WEEKLY_REST,
            ActivityType.SICK_LEAVE,
            ActivityType.VACATION,
            ActivityType.FREE_DAY,
        )

    @property
    def counts_as_break(self) -> bool:
        return self in (
            ActivityType.BREAK,
            ActivityType.DAILY_REST,
            ActivityType.WEEKLY_REST,
            ActivityType.SICK_LEAVE,
            ActivityType.VACATION,
        )

    @property
    def counts_as_working_time(self) -> bool:
        return self in (
            ActivityType.DRIVING,
            ActivityType.OTHER_WORK,
            ActivityType.AVAILABILITY,
        )


class ViolationType(Enum):
    DAILY_DRIVING_EXCEEDED = "daily_driving_exceeded"
    WEEKLY_DRIVING_EXCEEDED = "weekly_driving_exceeded"
    BIWEEKLY_DRIVING_EXCEEDED = "biweekly_driving_exceeded"
    BREAK_MISSING_OR_TOO_SHORT = "break_missing_or_too_short"
    WEEKLY_REST_TOO_SHORT = "weekly_rest_too_short"
    MISSING_REGULAR_WEEKLY_REST = "missing_regular_weekly_rest"
    WEEKLY_REST_TOO_LATE = "weekly_rest_too_late"
    REGULAR_WEEKLY_REST_IN_VEHICLE = "regular_weekly_rest_in_vehicle"
    DAILY_WORKING_TIME_EXCEEDED = "daily_working_time_exceeded"
    WEEKLY_WORKING_TIME_EXCEEDED = "weekly_working_time_exceeded"


@dataclass(frozen=True)
class Violation:
    violation_type: ViolationType
    description: str
    week: Optional[int] = None
    day: Optional[date] = None

    def __str__(self) -> str:
        prefix = f"W{self.week} " if self.week else ""
        suffix = f" [{self.day}]" if self.day else ""
        return f"[{prefix}{self.violation_type.value}]{suffix} {self.description}"


@dataclass
class TimeSlot:
    start: datetime
    end: datetime
    activity: ActivityType
    in_vehicle: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"end must be after start: {self.start!r} → {self.end!r}")

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    @property
    def duration_hours(self) -> float:
        return self.duration.total_seconds() / 3600

    def __repr__(self) -> str:
        return (
            f"TimeSlot({self.start:%Y-%m-%d %H:%M} → {self.end:%H:%M}, "
            f"{self.activity.value}, {self.duration_hours:.2f}h)"
        )


@dataclass
class DispatchAssumptions:
    avg_speed_kmh: float = 60.0
    loading_time_h: float = 1.0
    unloading_time_h: float = 1.0
    pre_trip_check_h: float = 0.5
    post_trip_check_h: float = 0.25
    border_crossing_h: float = 0.0
    max_daily_driving_h: float = constants.MAX_DAILY_DRIVING_NORMAL_H
    departure_time: time = time(5, 0)
    use_reduced_daily_rest: bool = False

    def driving_hours_for(self, offer: FreightOffer) -> float:
        return offer.distance_km / self.avg_speed_kmh

    def mandatory_break_hours_for(self, offer: FreightOffer) -> float:
        driving_hours = self.driving_hours_for(offer)
        break_count = int(max(driving_hours - 1e-9, 0.0) // constants.BREAK_TRIGGER_H)
        return break_count * constants.MIN_BREAK_FULL_H

    def trip_duration_hours(self, offer: FreightOffer) -> float:
        return (
            self.pre_trip_check_h
            + self.loading_time_h
            + self.driving_hours_for(offer)
            + self.mandatory_break_hours_for(offer)
            + self.unloading_time_h
            + self.post_trip_check_h
            + self.border_crossing_h
        )

    @property
    def daily_rest_hours(self) -> float:
        if self.use_reduced_daily_rest:
            return constants.MIN_DAILY_REST_REDUCED_H
        return constants.MIN_DAILY_REST_REGULAR_H


@dataclass
class FreightOffer:
    offer_id: Any
    distance_km: float
    price_eur: float
    added: datetime
    origin_label: str = ""
    destination_label: str = ""

    @property
    def price_per_km(self) -> float:
        if self.distance_km > 0:
            return self.price_eur / self.distance_km
        return 0.0

    @property
    def route_label(self) -> str:
        origin = self.origin_label or "unknown-origin"
        destination = self.destination_label or "unknown-destination"
        return f"{origin} → {destination}"

    def driving_hours(self, assumptions: DispatchAssumptions) -> float:
        return assumptions.driving_hours_for(self)

    @classmethod
    def from_mongo_doc(cls, doc: dict) -> FreightOffer:
        distance_km = _as_float(_nested_get(doc, "simple_form.map_distance"))
        if distance_km is None or distance_km <= 0:
            raise ValueError(f"Offer {doc.get('_id')!r} has no valid map distance")
        return cls(
            offer_id=doc["_id"],
            distance_km=distance_km,
            price_eur=float(doc["price"]),
            added=doc["added"],
            origin_label=_extract_location_label(
                doc,
                "simple_form.loading.city",
                "simple_form.loading.label",
                "simple_form.loading.name",
                "simple_form.loading_address.city",
                "simple_form.pickup.city",
                "simple_form.from.city",
            ),
            destination_label=_extract_location_label(
                doc,
                "simple_form.unloading.city",
                "simple_form.unloading.label",
                "simple_form.unloading.name",
                "simple_form.unloading_address.city",
                "simple_form.delivery.city",
                "simple_form.to.city",
            ),
        )

    def __repr__(self) -> str:
        return (
            f"FreightOffer(id={self.offer_id}, route={self.route_label}, dist={self.distance_km:.0f} km, "
            f"price={self.price_eur:.0f} EUR)"
        )


@dataclass
class FreightRun:
    offer: FreightOffer
    departure: datetime
    assumptions: DispatchAssumptions
    note: str = ""

    @property
    def driving_hours(self) -> float:
        return self.offer.driving_hours(self.assumptions)

    @property
    def estimated_route_distance_km(self) -> float:
        return self.offer.distance_km

    @property
    def estimated_end(self) -> datetime:
        slots = self.to_slots()
        return slots[-1].end if slots else self.departure

    def to_slots(self) -> list[TimeSlot]:
        slots: list[TimeSlot] = []
        cursor = self.departure
        cursor = self._add_work(slots, cursor, self.assumptions.pre_trip_check_h, "Pre-trip")
        cursor = self._add_work(slots, cursor, self.assumptions.loading_time_h, "Loading")
        if self.assumptions.border_crossing_h > 0:
            cursor = self._add_work(slots, cursor, self.assumptions.border_crossing_h, "Border")
        cursor = self._add_driving_with_breaks(slots, cursor)
        cursor = self._add_work(slots, cursor, self.assumptions.unloading_time_h, "Unloading")
        cursor = self._add_work(slots, cursor, self.assumptions.post_trip_check_h, "Post-trip")
        return slots

    def _add_work(self, slots: list[TimeSlot], start: datetime, hours: float, label: str) -> datetime:
        if hours <= 0:
            return start
        end = start + timedelta(hours=hours)
        note = f"{label} – {self.note}" if self.note else label
        slots.append(TimeSlot(start, end, ActivityType.OTHER_WORK, note=note))
        return end

    def _add_driving_with_breaks(self, slots: list[TimeSlot], start: datetime) -> datetime:
        trigger = timedelta(hours=constants.BREAK_TRIGGER_H)
        break_dur = timedelta(hours=constants.MIN_BREAK_FULL_H)
        remaining = timedelta(hours=self.driving_hours)
        cursor = start

        while remaining > trigger:
            leg_end = cursor + trigger
            slots.append(TimeSlot(cursor, leg_end, ActivityType.DRIVING, note=self.note))
            cursor = leg_end
            remaining -= trigger
            break_end = cursor + break_dur
            slots.append(TimeSlot(cursor, break_end, ActivityType.BREAK))
            cursor = break_end

        if remaining > timedelta(0):
            leg_end = cursor + remaining
            slots.append(TimeSlot(cursor, leg_end, ActivityType.DRIVING, note=self.note))
            cursor = leg_end

        return cursor