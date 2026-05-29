"""
Freight driver two-week disposition schedule.

Regulatory basis
----------------
Regulation (EC) No 561/2006 of the European Parliament and of the Council
of 15 March 2006 on the harmonisation of certain social legislation relating
to road transport (as amended by Regulation (EU) 2020/1054):
  Art. 6  – Driving times
  Art. 7  – Breaks
  Art. 8  – Rest periods

Ustawa z dnia 16 kwietnia 2004 r. o czasie pracy kierowców
(Dz.U. 2004 nr 92 poz. 879, tekst jedn. Dz.U. 2019 poz. 1412 z późn. zm.)
  Art. 10 – Wymiar czasu pracy
  Art. 11 – Maksymalny czas pracy (60 h/tydzień, 48 h średnia)

Usage example
-------------
    from disposition import (
        BiweeklyDisposition, DispatchAssumptions, FreightOffer, FreightScheduler,
        fetch_offers_for_period,
    )

    assumptions = DispatchAssumptions(avg_speed_kmh=75.0, loading_time_h=1.5)
    offers = fetch_offers_for_period(date(2026, 5, 18))          # from MongoDB
    disp = FreightScheduler(assumptions).build("Jan Kowalski", date(2026, 5, 18), offers)
    print(disp)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from itertools import groupby
from typing import Any, Iterator, List, Optional, Sequence, Tuple

try:
    from pymongo import ASCENDING, MongoClient

    _MONGO_AVAILABLE = True
except ImportError:
    _MONGO_AVAILABLE = False


# ---------------------------------------------------------------------------
# MongoDB connection defaults (mirror freight_vs_oil.py)
# ---------------------------------------------------------------------------

MONGO_URI = "mongodb://127.0.0.1:27017"
DB_NAME = "adar_v2"
COLLECTION = "offer_training"
FLOAT_TOLERANCE_H = 1e-6


# ===========================================================================
# Domain enumerations
# ===========================================================================


class ActivityType(Enum):
    """Tachograph / disposition activity codes.

    Maps to the four tachograph activity modes plus administrative states.
    EC 561/2006 Art. 4 defines the driving / other-work / availability / rest taxonomy.
    """

    DRIVING = "driving"            # Art. 4(j) – prowadzenie pojazdu
    OTHER_WORK = "other_work"      # Art. 4(e) – inna praca (załadunek, czynności spedycyjne …)
    AVAILABILITY = "availability"  # Dyrektywa 2002/15/WE Art. 3(b) – dyspozycyjność / POA
    BREAK = "break"                # Art. 7 – przerwa w prowadzeniu
    DAILY_REST = "daily_rest"      # Art. 8 – odpoczynek dobowy (regular ≥11 h / reduced ≥9 h)
    WEEKLY_REST = "weekly_rest"    # Art. 8 – odpoczynek tygodniowy (regular ≥45 h / reduced ≥24 h)
    SICK_LEAVE = "sick_leave"      # Zwolnienie lekarskie
    VACATION = "vacation"          # Urlop wypoczynkowy
    FREE_DAY = "free_day"          # Czas wolny od pracy (nie odpoczynek tygodniowy)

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
        """True when this activity resets the tachograph driving accumulator."""
        return self in (
            ActivityType.BREAK,
            ActivityType.DAILY_REST,
            ActivityType.WEEKLY_REST,
            ActivityType.SICK_LEAVE,
            ActivityType.VACATION,
        )

    @property
    def counts_as_working_time(self) -> bool:
        """True when this activity counts toward the Polish working-time limits."""
        return self in (
            ActivityType.DRIVING,
            ActivityType.OTHER_WORK,
            ActivityType.AVAILABILITY,
        )


class ViolationType(Enum):
    # Art. 6
    DAILY_DRIVING_EXCEEDED = "daily_driving_exceeded"
    WEEKLY_DRIVING_EXCEEDED = "weekly_driving_exceeded"
    BIWEEKLY_DRIVING_EXCEEDED = "biweekly_driving_exceeded"
    # Art. 7
    BREAK_MISSING_OR_TOO_SHORT = "break_missing_or_too_short"
    # Art. 8 – weekly rest
    WEEKLY_REST_TOO_SHORT = "weekly_rest_too_short"
    MISSING_REGULAR_WEEKLY_REST = "missing_regular_weekly_rest"
    WEEKLY_REST_TOO_LATE = "weekly_rest_too_late"
    REGULAR_WEEKLY_REST_IN_VEHICLE = "regular_weekly_rest_in_vehicle"
    # Polish Act
    DAILY_WORKING_TIME_EXCEEDED = "daily_working_time_exceeded"
    WEEKLY_WORKING_TIME_EXCEEDED = "weekly_working_time_exceeded"


# ===========================================================================
# Value objects
# ===========================================================================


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
    """A contiguous block of driver activity.

    Parameters
    ----------
    start, end:
        UTC-naive datetimes.  The disposition operates in local (driver) time.
    activity:
        Type of activity per EC 561/2006 / Polish Act taxonomy.
    in_vehicle:
        True if the driver rests inside the cab.  Regular weekly rests (≥ 45 h)
        must NOT be taken in the vehicle (Art. 8(8)).
    note:
        Free-text label visible in reports (route, cargo, offer reference …).
    """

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


# ===========================================================================
# Freight domain
# ===========================================================================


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


@dataclass
class DispatchAssumptions:
    """Configurable operational parameters for freight scheduling.

    All values represent fleet- and route-specific assumptions that a dispatcher
    tunes to match real-world conditions.  The defaults reflect a typical
    domestic/international truck operation in Poland.

    Attributes
    ----------
    avg_speed_kmh:
        Average truck speed used to estimate driving time. Default: 60 km/h.
    loading_time_h:
        Time allocated for loading at origin, including ramp waiting.
    unloading_time_h:
        Time allocated for unloading at destination.
    pre_trip_check_h:
        Pre-departure vehicle inspection and documentation (Art. 4(e) other work).
    post_trip_check_h:
        Post-arrival paperwork and handover at destination.
    border_crossing_h:
        Extra time for border crossings (set to 0 for domestic runs).
    max_daily_driving_h:
        Per-day driving cap used by the scheduler.  Art. 6(1) allows 9 h normally,
        10 h on extension days.  Set to 9.0 for a conservative plan.
    departure_time:
        Default time-of-day at which a working day starts.
    use_reduced_daily_rest:
        Whether the scheduler may use reduced daily rests (9 h instead of 11 h).
        Max 3 reduced rests between two weekly rests (Art. 8(4)).
    """

    avg_speed_kmh: float = 60.0
    loading_time_h: float = 1.0
    unloading_time_h: float = 1.0
    pre_trip_check_h: float = 0.5
    post_trip_check_h: float = 0.25
    border_crossing_h: float = 0.0
    max_daily_driving_h: float = 9.0
    departure_time: time = time(5, 0)
    use_reduced_daily_rest: bool = False

    def driving_hours_for(self, offer: FreightOffer) -> float:
        """Estimated driving hours for a freight offer."""
        return offer.distance_km / self.avg_speed_kmh

    def mandatory_break_hours_for(self, offer: FreightOffer) -> float:
        """Break hours that must occur inside a single freight run.

        A 45-minute break is required after each complete 4 h 30 min driving block,
        except when the run ends exactly at the limit.
        """
        driving_hours = self.driving_hours_for(offer)
        break_count = int(max(driving_hours - 1e-9, 0.0) // BiweeklyDisposition.BREAK_TRIGGER_H)
        return break_count * BiweeklyDisposition.MIN_BREAK_FULL_H

    def trip_duration_hours(self, offer: FreightOffer) -> float:
        """Total hours from pre-trip check to post-trip check for one freight."""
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
        """Minimum daily rest hours based on current assumption."""
        if self.use_reduced_daily_rest:
            return BiweeklyDisposition.MIN_DAILY_REST_REDUCED_H
        return BiweeklyDisposition.MIN_DAILY_REST_REGULAR_H


@dataclass
class FreightOffer:
    """A freight offer from the offer database.

    Mirrors one document from the ``offer_training`` MongoDB collection.
    The disposition is represented as an ordered list of these offers; the
    scheduler only turns them into detailed :class:`TimeSlot` entries.

    The offer distance is treated as the source of truth for scheduling.
    """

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
    """A freight offer assigned to a concrete departure time.

    Converts a :class:`FreightOffer` into an ordered sequence of
    :class:`TimeSlot` objects using the given :class:`DispatchAssumptions`.

    The slot sequence for one run:
        1. Pre-trip check      (OTHER_WORK)
        2. Loading             (OTHER_WORK)
        3. [Border crossing]   (OTHER_WORK, if border_crossing_h > 0)
        4. Driving legs        (DRIVING, with BREAK slots inserted every 4 h 30 min)
        5. Unloading           (OTHER_WORK)
        6. Post-trip check     (OTHER_WORK)
    """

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

    def to_slots(self) -> List[TimeSlot]:
        slots: List[TimeSlot] = []
        cursor = self.departure
        cursor = self._add_work(slots, cursor, self.assumptions.pre_trip_check_h, "Pre-trip")
        cursor = self._add_work(slots, cursor, self.assumptions.loading_time_h, "Loading")
        if self.assumptions.border_crossing_h > 0:
            cursor = self._add_work(slots, cursor, self.assumptions.border_crossing_h, "Border")
        cursor = self._add_driving_with_breaks(slots, cursor)
        cursor = self._add_work(slots, cursor, self.assumptions.unloading_time_h, "Unloading")
        cursor = self._add_work(slots, cursor, self.assumptions.post_trip_check_h, "Post-trip")
        return slots

    @property
    def estimated_end(self) -> datetime:
        slots = self.to_slots()
        return slots[-1].end if slots else self.departure

    # --- private slot builders ---

    def _add_work(
        self, slots: List[TimeSlot], start: datetime, hours: float, label: str
    ) -> datetime:
        if hours <= 0:
            return start
        end = start + timedelta(hours=hours)
        note = f"{label} – {self.note}" if self.note else label
        slots.append(TimeSlot(start, end, ActivityType.OTHER_WORK, note=note))
        return end

    def _add_driving_with_breaks(self, slots: List[TimeSlot], start: datetime) -> datetime:
        """Split driving time into legs ≤ 4 h 30 min, inserting 45-min breaks (Art. 7)."""
        trigger = timedelta(hours=BiweeklyDisposition.BREAK_TRIGGER_H)
        break_dur = timedelta(hours=BiweeklyDisposition.MIN_BREAK_FULL_H)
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


# ===========================================================================
# Disposition
# ===========================================================================


class BiweeklyDisposition:
    """Two-week driver disposition schedule with regulatory compliance checking.

    Regulatory limits (EC 561/2006, as amended by EU 2020/1054):
        Art. 6 – daily ≤ 9 h driving (10 h max 2×/week), weekly ≤ 56 h, biweekly ≤ 90 h
        Art. 7 – break ≥ 45 min after every 4 h 30 min of driving
        Art. 8 – daily rest ≥ 11 h (reduced: 9 h, max 3×); weekly rest regular ≥ 45 h /
                 reduced ≥ 24 h; ≥ 2 regular per 2 weeks (or 1 regular + 1 reduced);
                 regular weekly rest must not be taken in the vehicle

    Polish Act on working time of drivers (Dz.U. 2004 nr 92 poz. 879):
        Art. 10–11 – daily ≤ 8 h (≤ 12 h extended), weekly ≤ 60 h
    """

    # --- EC 561/2006 Art. 6 ---
    MAX_DAILY_DRIVING_NORMAL_H: float = 9.0
    MAX_DAILY_DRIVING_EXTENDED_H: float = 10.0
    MAX_DAILY_EXTENSIONS_PER_WEEK: int = 2
    MAX_WEEKLY_DRIVING_H: float = 56.0
    MAX_BIWEEKLY_DRIVING_H: float = 90.0

    # --- EC 561/2006 Art. 7 ---
    BREAK_TRIGGER_H: float = 4.5
    MIN_BREAK_FULL_H: float = 0.75        # 45 min
    MIN_BREAK_SPLIT_PART1_H: float = 0.25  # 15 min (must come first)
    MIN_BREAK_SPLIT_PART2_H: float = 0.50  # 30 min (must follow)

    # --- EC 561/2006 Art. 8 ---
    MIN_DAILY_REST_REGULAR_H: float = 11.0
    MIN_DAILY_REST_REDUCED_H: float = 9.0
    MIN_WEEKLY_REST_REGULAR_H: float = 45.0
    MIN_WEEKLY_REST_REDUCED_H: float = 24.0
    MAX_HOURS_TO_NEXT_WEEKLY_REST: float = 144.0  # 6 × 24 h

    # --- Polish Act ---
    MAX_DAILY_WORKING_TIME_STANDARD_H: float = 8.0
    MAX_DAILY_WORKING_TIME_EXTENDED_H: float = 12.0
    MAX_WEEKLY_WORKING_TIME_H: float = 60.0

    def __init__(
        self,
        driver_name: str,
        week1_start: date,
        *,
        international: bool = False,
        vehicle_has_bunk: bool = False,
        extended_daily_working_time: bool = True,
    ) -> None:
        if week1_start.isoweekday() != 1:
            raise ValueError(
                f"week1_start must be a Monday; got {week1_start} "
                f"(weekday {week1_start.isoweekday()})"
            )
        self.driver_name = driver_name
        self.week1_start = week1_start
        self.international = international
        self.vehicle_has_bunk = vehicle_has_bunk
        self.extended_daily_working_time = extended_daily_working_time
        self._slots: List[TimeSlot] = []
        self._freight_runs: List[FreightRun] = []

    # -----------------------------------------------------------------------
    # Derived properties
    # -----------------------------------------------------------------------

    @property
    def week2_start(self) -> date:
        return self.week1_start + timedelta(weeks=1)

    @property
    def period_end(self) -> date:
        """First day after the 14-day window."""
        return self.week1_start + timedelta(weeks=2)

    # -----------------------------------------------------------------------
    # Slot management
    # -----------------------------------------------------------------------

    def add_slot(self, slot: TimeSlot) -> BiweeklyDisposition:
        self._slots.append(slot)
        self._slots.sort(key=lambda s: s.start)
        return self

    def add(
        self,
        start: datetime,
        end: datetime,
        activity: ActivityType,
        *,
        in_vehicle: bool = False,
        note: str = "",
    ) -> BiweeklyDisposition:
        return self.add_slot(TimeSlot(start, end, activity, in_vehicle=in_vehicle, note=note))

    def schedule_freight_run(self, run: FreightRun) -> BiweeklyDisposition:
        """Add all slots generated by a FreightRun to the disposition."""
        self._freight_runs.append(run)
        for slot in run.to_slots():
            self.add_slot(slot)
        return self

    @property
    def slots(self) -> List[TimeSlot]:
        return list(self._slots)

    @property
    def freight_runs(self) -> List[FreightRun]:
        return list(self._freight_runs)

    # -----------------------------------------------------------------------
    # Slot queries
    # -----------------------------------------------------------------------

    def slots_in_week(self, week: int) -> List[TimeSlot]:
        ws, we = self._week_window(week)
        return [s for s in self._slots if s.start < we and s.end > ws]

    def slots_of_type(
        self, activity: ActivityType, week: Optional[int] = None
    ) -> List[TimeSlot]:
        pool = self._slots if week is None else self.slots_in_week(week)
        return [s for s in pool if s.activity == activity]

    # -----------------------------------------------------------------------
    # Metrics
    # -----------------------------------------------------------------------

    def driving_hours(self, week: Optional[int] = None) -> float:
        return sum(s.duration_hours for s in self.slots_of_type(ActivityType.DRIVING, week))

    def working_hours(self, week: int) -> float:
        return sum(
            s.duration_hours
            for s in self.slots_in_week(week)
            if s.activity.counts_as_working_time
        )

    def total_distance_km(self) -> float:
        return sum(r.estimated_route_distance_km for r in self._freight_runs)

    def total_revenue_eur(self) -> float:
        return sum(r.offer.price_eur for r in self._freight_runs)

    def summary(self) -> dict:
        violations = self.validate()
        return {
            "driver": self.driver_name,
            "period_start": self.week1_start.isoformat(),
            "period_end": (self.period_end - timedelta(days=1)).isoformat(),
            "international": self.international,
            "freight_runs": len(self._freight_runs),
            "freight_offer_ids": [str(run.offer.offer_id) for run in self._freight_runs],
            "total_distance_km": round(self.total_distance_km(), 1),
            "total_revenue_eur": round(self.total_revenue_eur(), 2),
            "driving_h_week1": round(self.driving_hours(1), 2),
            "driving_h_week2": round(self.driving_hours(2), 2),
            "driving_h_biweekly": round(self.driving_hours(), 2),
            "working_h_week1": round(self.working_hours(1), 2),
            "working_h_week2": round(self.working_hours(2), 2),
            "violations_count": len(violations),
            "violations": [str(v) for v in violations],
        }

    # -----------------------------------------------------------------------
    # Validation – public entry point
    # -----------------------------------------------------------------------

    def validate(self) -> List[Violation]:
        """Return all detected regulatory violations for this disposition."""
        return (
            self._check_driving_limits()
            + self._check_breaks()
            + self._check_weekly_rests()
            + self._check_polish_working_time()
        )

    @property
    def is_compliant(self) -> bool:
        return not self.validate()

    # -----------------------------------------------------------------------
    # Art. 6 – Driving time limits
    # -----------------------------------------------------------------------

    def _check_driving_limits(self) -> List[Violation]:
        violations: List[Violation] = []

        total = self.driving_hours()
        if total > self.MAX_BIWEEKLY_DRIVING_H:
            violations.append(Violation(
                ViolationType.BIWEEKLY_DRIVING_EXCEEDED,
                f"Biweekly driving {total:.1f} h > {self.MAX_BIWEEKLY_DRIVING_H} h "
                f"(EC 561/2006 Art. 6(3))",
            ))

        for week in (1, 2):
            violations.extend(self._check_weekly_driving_limit(week))
            violations.extend(self._check_daily_driving_limits(week))

        return violations

    def _check_weekly_driving_limit(self, week: int) -> List[Violation]:
        wh = self.driving_hours(week)
        if wh > self.MAX_WEEKLY_DRIVING_H:
            return [Violation(
                ViolationType.WEEKLY_DRIVING_EXCEEDED,
                f"Weekly driving {wh:.1f} h > {self.MAX_WEEKLY_DRIVING_H} h "
                f"(EC 561/2006 Art. 6(2))",
                week=week,
            )]
        return []

    def _check_daily_driving_limits(self, week: int) -> List[Violation]:
        violations: List[Violation] = []
        extensions_used = 0
        for day, slots in self._group_by_day(week):
            daily = sum(s.duration_hours for s in slots if s.activity == ActivityType.DRIVING)
            if daily > self.MAX_DAILY_DRIVING_EXTENDED_H:
                violations.append(Violation(
                    ViolationType.DAILY_DRIVING_EXCEEDED,
                    f"Daily driving {daily:.1f} h > absolute limit "
                    f"{self.MAX_DAILY_DRIVING_EXTENDED_H} h (EC 561/2006 Art. 6(1))",
                    week=week, day=day,
                ))
            elif daily > self.MAX_DAILY_DRIVING_NORMAL_H:
                extensions_used += 1
                if extensions_used > self.MAX_DAILY_EXTENSIONS_PER_WEEK:
                    violations.append(Violation(
                        ViolationType.DAILY_DRIVING_EXCEEDED,
                        f"Daily driving {daily:.1f} h is extension day #{extensions_used} "
                        f"(max {self.MAX_DAILY_EXTENSIONS_PER_WEEK}/week) "
                        f"(EC 561/2006 Art. 6(1))",
                        week=week, day=day,
                    ))
        return violations

    # -----------------------------------------------------------------------
    # Art. 7 – Breaks
    # -----------------------------------------------------------------------

    def _check_breaks(self) -> List[Violation]:
        """Detect cumulative driving that exceeds 4 h 30 min without a qualifying break.

        Supports both the full-break (≥ 45 min) and split-break (≥ 15 min + ≥ 30 min)
        patterns allowed by Art. 7.
        """
        violations: List[Violation] = []
        cumulative_driving = timedelta(0)
        split_first_part: Optional[timedelta] = None
        trigger = timedelta(hours=self.BREAK_TRIGGER_H)

        for slot in self._slots:
            if slot.activity == ActivityType.DRIVING:
                split_first_part = None  # driving between split parts invalidates the pattern
                cumulative_driving += slot.duration
                if cumulative_driving > trigger:
                    violations.append(self._break_violation(slot, cumulative_driving))
                    cumulative_driving = timedelta(0)
            elif slot.activity.counts_as_break:
                cumulative_driving, split_first_part = self._apply_break(
                    slot.duration, cumulative_driving, split_first_part
                )

        return violations

    def _apply_break(
        self,
        break_duration: timedelta,
        cumulative_driving: timedelta,
        split_first_part: Optional[timedelta],
    ) -> Tuple[timedelta, Optional[timedelta]]:
        full_break = timedelta(hours=self.MIN_BREAK_FULL_H)
        part1_min = timedelta(hours=self.MIN_BREAK_SPLIT_PART1_H)
        part2_min = timedelta(hours=self.MIN_BREAK_SPLIT_PART2_H)

        if break_duration >= full_break:
            return timedelta(0), None
        if split_first_part is not None and break_duration >= part2_min:
            return timedelta(0), None
        if break_duration >= part1_min and split_first_part is None:
            return cumulative_driving, break_duration
        return cumulative_driving, split_first_part

    def _break_violation(self, slot: TimeSlot, cumulative: timedelta) -> Violation:
        return Violation(
            ViolationType.BREAK_MISSING_OR_TOO_SHORT,
            f"Cumulative driving {cumulative.total_seconds()/3600:.2f} h "
            f"exceeds {self.BREAK_TRIGGER_H} h without a qualifying break "
            f"(EC 561/2006 Art. 7)",
            day=slot.start.date(),
        )

    # -----------------------------------------------------------------------
    # Art. 8 – Weekly rest
    # -----------------------------------------------------------------------

    def _check_weekly_rests(self) -> List[Violation]:
        blocks = self._collect_weekly_rest_blocks()
        return (
            self._check_each_weekly_rest_block(blocks)
            + self._check_weekly_rest_composition(blocks)
            + self._check_weekly_rest_spacing(blocks)
        )

    def _check_each_weekly_rest_block(
        self, blocks: List[Tuple[datetime, datetime, float, bool]]
    ) -> List[Violation]:
        violations: List[Violation] = []
        for start_dt, _end_dt, duration_h, in_vehicle in blocks:
            if duration_h < self.MIN_WEEKLY_REST_REDUCED_H:
                violations.append(Violation(
                    ViolationType.WEEKLY_REST_TOO_SHORT,
                    f"Weekly rest {duration_h:.1f} h < minimum {self.MIN_WEEKLY_REST_REDUCED_H} h "
                    f"(EC 561/2006 Art. 8(6))",
                    day=start_dt.date(),
                ))
            if duration_h >= self.MIN_WEEKLY_REST_REGULAR_H and in_vehicle:
                violations.append(Violation(
                    ViolationType.REGULAR_WEEKLY_REST_IN_VEHICLE,
                    f"Regular weekly rest ({duration_h:.1f} h) must not be taken in the vehicle "
                    f"(EC 561/2006 Art. 8(8))",
                    day=start_dt.date(),
                ))
        return violations

    def _check_weekly_rest_composition(
        self, blocks: List[Tuple[datetime, datetime, float, bool]]
    ) -> List[Violation]:
        regular = sum(1 for _, _, h, _ in blocks if h >= self.MIN_WEEKLY_REST_REGULAR_H)
        reduced = sum(
            1 for _, _, h, _ in blocks
            if self.MIN_WEEKLY_REST_REDUCED_H <= h < self.MIN_WEEKLY_REST_REGULAR_H
        )
        has_domestic_minimum = regular >= 2 or (regular >= 1 and reduced >= 1)
        has_international_minimum = regular + reduced >= 2

        meets_minimum = has_domestic_minimum or (self.international and has_international_minimum)

        if not meets_minimum:
            return [Violation(
                ViolationType.MISSING_REGULAR_WEEKLY_REST,
                f"Must have ≥ 2 regular (≥ 45 h) or 1 regular + 1 reduced (≥ 24 h) weekly rests. "
                f"Found: {regular} regular, {reduced} reduced (EC 561/2006 Art. 8(6))",
            )]
        return []

    def _check_weekly_rest_spacing(
        self, blocks: List[Tuple[datetime, datetime, float, bool]]
    ) -> List[Violation]:
        violations: List[Violation] = []
        for i in range(1, len(blocks)):
            prev_end = blocks[i - 1][1]
            curr_start = blocks[i][0]
            gap_h = (curr_start - prev_end).total_seconds() / 3600
            if gap_h > self.MAX_HOURS_TO_NEXT_WEEKLY_REST:
                violations.append(Violation(
                    ViolationType.WEEKLY_REST_TOO_LATE,
                    f"Gap from end of previous weekly rest to start of next is {gap_h:.0f} h "
                    f"(max {self.MAX_HOURS_TO_NEXT_WEEKLY_REST:.0f} h) "
                    f"(EC 561/2006 Art. 8(6))",
                    day=blocks[i][0].date(),
                ))
        return violations

    def _collect_weekly_rest_blocks(self) -> List[Tuple[datetime, datetime, float, bool]]:
        """Merge adjacent WEEKLY_REST slots and return (start, end, hours, all_in_vehicle)."""
        results: List[Tuple[datetime, datetime, float, bool]] = []
        block_start: Optional[datetime] = None
        block_dur = timedelta(0)
        all_in_vehicle = True

        for slot in self._slots:
            if slot.activity == ActivityType.WEEKLY_REST:
                if block_start is None:
                    block_start = slot.start
                block_dur += slot.duration
                if not slot.in_vehicle:
                    all_in_vehicle = False
            else:
                if block_start is not None:
                    results.append(self._as_weekly_rest_tuple(block_start, block_dur, all_in_vehicle))
                    block_start = None
                    block_dur = timedelta(0)
                    all_in_vehicle = True

        if block_start is not None:
            results.append(self._as_weekly_rest_tuple(block_start, block_dur, all_in_vehicle))

        return results

    @staticmethod
    def _as_weekly_rest_tuple(
        start: datetime, dur: timedelta, in_vehicle: bool
    ) -> Tuple[datetime, datetime, float, bool]:
        return start, start + dur, dur.total_seconds() / 3600, in_vehicle

    # -----------------------------------------------------------------------
    # Polish Act – working time
    # -----------------------------------------------------------------------

    def _check_polish_working_time(self) -> List[Violation]:
        daily_limit = (
            self.MAX_DAILY_WORKING_TIME_EXTENDED_H
            if self.extended_daily_working_time
            else self.MAX_DAILY_WORKING_TIME_STANDARD_H
        )
        violations: List[Violation] = []
        for week in (1, 2):
            violations.extend(self._check_weekly_working_time(week))
            violations.extend(self._check_daily_working_time(week, daily_limit))
        return violations

    def _check_weekly_working_time(self, week: int) -> List[Violation]:
        wh = self.working_hours(week)
        if wh > self.MAX_WEEKLY_WORKING_TIME_H + FLOAT_TOLERANCE_H:
            return [Violation(
                ViolationType.WEEKLY_WORKING_TIME_EXCEEDED,
                f"Working time {wh:.1f} h > {self.MAX_WEEKLY_WORKING_TIME_H} h weekly limit "
                f"(Ustawa o czasie pracy kierowców Art. 11)",
                week=week,
            )]
        return []

    def _check_daily_working_time(self, week: int, daily_limit: float) -> List[Violation]:
        violations: List[Violation] = []
        for day, slots in self._group_by_day(week):
            daily_wt = sum(s.duration_hours for s in slots if s.activity.counts_as_working_time)
            if daily_wt > daily_limit + FLOAT_TOLERANCE_H:
                violations.append(Violation(
                    ViolationType.DAILY_WORKING_TIME_EXCEEDED,
                    f"Daily working time {daily_wt:.1f} h > {daily_limit} h limit "
                    f"(Ustawa o czasie pracy kierowców Art. 10)",
                    week=week, day=day,
                ))
        return violations

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    def _week_window(self, week: int) -> Tuple[datetime, datetime]:
        if week == 1:
            return (
                datetime.combine(self.week1_start, time.min),
                datetime.combine(self.week2_start, time.min),
            )
        if week == 2:
            return (
                datetime.combine(self.week2_start, time.min),
                datetime.combine(self.period_end, time.min),
            )
        raise ValueError("week must be 1 or 2")

    def _group_by_day(self, week: int) -> Iterator[Tuple[date, List[TimeSlot]]]:
        slots = sorted(self.slots_in_week(week), key=lambda s: s.start.date())
        for day, group in groupby(slots, key=lambda s: s.start.date()):
            yield day, list(group)

    # -----------------------------------------------------------------------
    # Display
    # -----------------------------------------------------------------------

    def __repr__(self) -> str:
        return (
            f"BiweeklyDisposition(driver={self.driver_name!r}, "
            f"week1_start={self.week1_start}, "
            f"runs={len(self._freight_runs)}, "
            f"compliant={self.is_compliant})"
        )

    def __str__(self) -> str:
        s = self.summary()
        lines = [
            "=" * 72,
            f"  DISPOSITION : {s['driver']}",
            f"  Period      : {s['period_start']} → {s['period_end']}",
            f"  Mode        : {'International' if self.international else 'Domestic'}",
            f"  Freight runs: {s['freight_runs']}  |  "
            f"Distance: {s['total_distance_km']} km  |  "
            f"Revenue: {s['total_revenue_eur']:.2f} EUR",
            "=" * 72,
            f"  Driving  W1 : {s['driving_h_week1']:>6.2f} h  (limit {self.MAX_WEEKLY_DRIVING_H:.0f} h)",
            f"  Driving  W2 : {s['driving_h_week2']:>6.2f} h  (limit {self.MAX_WEEKLY_DRIVING_H:.0f} h)",
            f"  Driving TOT : {s['driving_h_biweekly']:>6.2f} h  (limit {self.MAX_BIWEEKLY_DRIVING_H:.0f} h)",
            f"  Working  W1 : {s['working_h_week1']:>6.2f} h  (limit {self.MAX_WEEKLY_WORKING_TIME_H:.0f} h)",
            f"  Working  W2 : {s['working_h_week2']:>6.2f} h  (limit {self.MAX_WEEKLY_WORKING_TIME_H:.0f} h)",
            "-" * 72,
        ]

        if s["violations"]:
            lines.append(f"  VIOLATIONS ({s['violations_count']}):")
            for v in s["violations"]:
                lines.append(f"    ! {v}")
        else:
            lines.append("  COMPLIANT — no violations detected")
        if s["freight_offer_ids"]:
            lines.append("  Offers      : " + ", ".join(s["freight_offer_ids"]))
        lines.append("=" * 72)

        for week in (1, 2):
            lines.append(f"\n  Week {week}:")
            lines.append(
                f"  {'Day':<14} {'Activity':<18} {'Start':<7} {'End':<7} {'h':>5}  Note"
            )
            lines.append("  " + "-" * 68)
            for slot in self.slots_in_week(week):
                lines.append(
                    f"  {slot.start.strftime('%a %Y-%m-%d'):<14}"
                    f"{slot.activity.value:<18}"
                    f"{slot.start.strftime('%H:%M'):<7}"
                    f"{slot.end.strftime('%H:%M'):<7}"
                    f"{slot.duration_hours:>5.2f}"
                    + (f"  {slot.note}" if slot.note else "")
                )

        return "\n".join(lines)


# ===========================================================================
# Freight scheduler
# ===========================================================================


class FreightScheduler:
    """Builds a compliant :class:`BiweeklyDisposition` from a pool of freight offers.

    The scheduler works day by day, greedily assigning offers from the pool in
    the order they are provided.  After each working day it appends the required
    daily rest.  A regular weekly rest is added at the end of each week.

    The algorithm enforces:
        • Daily driving budget (``DispatchAssumptions.max_daily_driving_h``)
        • 4 h 30 min break rule — handled inside :class:`FreightRun`
        • Daily rest after every working day
        • Regular weekly rest (≥ 45 h, off-vehicle) after each week

    Offers that cannot fit in a day due to their driving time are skipped and
    tried again on the next day.  Offers that cannot fit in the entire two-week
    window are reported as unscheduled.

    Parameters
    ----------
    assumptions:
        Operational assumptions (speed, loading times, rest config …).
    working_days_per_week:
        Number of working days before the weekly rest.  Default 5 (Mon–Fri).
    international:
        Passed through to :class:`BiweeklyDisposition`.
    vehicle_has_bunk:
        Passed through to :class:`BiweeklyDisposition`.
    extended_daily_working_time:
        Passed through to :class:`BiweeklyDisposition`.
    """

    def __init__(
        self,
        assumptions: Optional[DispatchAssumptions] = None,
        *,
        working_days_per_week: int = 5,
        international: bool = False,
        vehicle_has_bunk: bool = False,
        extended_daily_working_time: bool = True,
    ) -> None:
        self.assumptions = assumptions or DispatchAssumptions()
        self.working_days_per_week = working_days_per_week
        self.international = international
        self.vehicle_has_bunk = vehicle_has_bunk
        self.extended_daily_working_time = extended_daily_working_time

    def build(
        self,
        driver_name: str,
        week1_start: date,
        offers: Sequence[FreightOffer],
    ) -> BiweeklyDisposition:
        """Return a fully scheduled and validated :class:`BiweeklyDisposition`."""
        disp = self._make_disposition(driver_name, week1_start)
        remaining = list(offers)
        cursor = datetime.combine(week1_start, self.assumptions.departure_time)

        for _week in range(2):
            cursor, remaining = self._schedule_week(disp, cursor, remaining)

        if remaining:
            print(f"  [{len(remaining)} offer(s) could not fit in the 2-week window]")

        return disp

    # --- private ---

    def _make_disposition(self, driver_name: str, week1_start: date) -> BiweeklyDisposition:
        return BiweeklyDisposition(
            driver_name,
            week1_start,
            international=self.international,
            vehicle_has_bunk=self.vehicle_has_bunk,
            extended_daily_working_time=self.extended_daily_working_time,
        )

    def _schedule_week(
        self,
        disp: BiweeklyDisposition,
        cursor: datetime,
        offers: List[FreightOffer],
    ) -> Tuple[datetime, List[FreightOffer]]:
        for _day in range(self.working_days_per_week):
            cursor, offers = self._schedule_working_day(disp, cursor, offers)
        cursor = self._append_weekly_rest(disp, cursor)
        return cursor, offers

    def _schedule_working_day(
        self,
        disp: BiweeklyDisposition,
        cursor: datetime,
        offers: List[FreightOffer],
    ) -> Tuple[datetime, List[FreightOffer]]:
        driving_budget = self.assumptions.max_daily_driving_h
        working_budget = (
            BiweeklyDisposition.MAX_DAILY_WORKING_TIME_EXTENDED_H
            if self.extended_daily_working_time
            else BiweeklyDisposition.MAX_DAILY_WORKING_TIME_STANDARD_H
        )
        continuous_driving_h = 0.0
        scheduled: List[FreightOffer] = []

        for offer in offers:
            driving_needed = offer.driving_hours(self.assumptions)
            first_leg_h = min(driving_needed, BiweeklyDisposition.BREAK_TRIGGER_H)
            pre_break_needed = (
                continuous_driving_h > 0
                and continuous_driving_h + first_leg_h > BiweeklyDisposition.BREAK_TRIGGER_H
            )
            pre_break_hours = (
                BiweeklyDisposition.MIN_BREAK_FULL_H if pre_break_needed else 0.0
            )
            working_needed = self.assumptions.trip_duration_hours(offer) + pre_break_hours

            if driving_needed > driving_budget:
                continue  # too long for remaining budget; try a smaller offer
            if working_needed > working_budget:
                continue

            if pre_break_needed:
                break_end = cursor + timedelta(hours=BiweeklyDisposition.MIN_BREAK_FULL_H)
                disp.add(cursor, break_end, ActivityType.BREAK)
                cursor = break_end
                continuous_driving_h = 0.0

            run = FreightRun(
                offer,
                cursor,
                self.assumptions,
                note=f"{offer.offer_id} | {offer.route_label}",
            )
            disp.schedule_freight_run(run)
            cursor = run.estimated_end
            driving_budget -= driving_needed
            working_budget -= working_needed
            continuous_driving_h = self._trailing_driving_hours(run)
            scheduled.append(offer)

        remaining = [o for o in offers if o not in scheduled]
        if not scheduled:
            next_day = datetime.combine((cursor + timedelta(days=1)).date(), self.assumptions.departure_time)
            return next_day, remaining
        cursor = self._append_daily_rest(disp, cursor)
        return cursor, remaining

    def _trailing_driving_hours(self, run: FreightRun) -> float:
        driving_hours = run.driving_hours
        if driving_hours <= BiweeklyDisposition.BREAK_TRIGGER_H:
            return driving_hours
        remainder = driving_hours % BiweeklyDisposition.BREAK_TRIGGER_H
        return remainder if remainder > 0 else BiweeklyDisposition.BREAK_TRIGGER_H

    def _append_daily_rest(self, disp: BiweeklyDisposition, after: datetime) -> datetime:
        rest_end = after + timedelta(hours=self.assumptions.daily_rest_hours)
        disp.add(after, rest_end, ActivityType.DAILY_REST)
        next_departure = datetime.combine(rest_end.date(), self.assumptions.departure_time)
        if next_departure <= rest_end:
            next_departure = datetime.combine(
                rest_end.date() + timedelta(days=1),
                self.assumptions.departure_time,
            )
        return next_departure

    def _append_weekly_rest(self, disp: BiweeklyDisposition, after: datetime) -> datetime:
        rest_end = after + timedelta(hours=BiweeklyDisposition.MIN_WEEKLY_REST_REGULAR_H)
        disp.add(after, rest_end, ActivityType.WEEKLY_REST, in_vehicle=False)
        next_departure = datetime.combine(rest_end.date(), self.assumptions.departure_time)
        if next_departure <= rest_end:
            next_departure = datetime.combine(
                rest_end.date() + timedelta(days=1),
                self.assumptions.departure_time,
            )
        return next_departure


# ===========================================================================
# MongoDB integration
# ===========================================================================


def fetch_offers_for_period(
    week1_start: date,
    period_weeks: int = 2,
    *,
    mongo_uri: str = MONGO_URI,
    db_name: str = DB_NAME,
    collection: str = COLLECTION,
    min_distance_km: float = 50.0,
    max_distance_km: float = 3000.0,
    limit: int = 500,
) -> List[FreightOffer]:
    """Fetch freight offers from MongoDB for the disposition period.

    Mirrors the query style from ``freight_vs_oil.py``. The query stays narrow
    on period and price; route distance is estimated later from coordinates with
    an Earth-distance multiplier, or falls back to a declared route distance if
    the document does not expose coordinates yet.

    Parameters
    ----------
    week1_start:
        Monday of the first disposition week.
    period_weeks:
        Number of weeks to scan in the database (default 2).
    min_distance_km / max_distance_km:
        Route-distance filter to exclude micro-local or implausibly long runs.
    limit:
        Maximum number of documents fetched (server-side cap).

    Raises
    ------
    RuntimeError
        If pymongo is not installed.
    """
    if not _MONGO_AVAILABLE:
        raise RuntimeError("pymongo is not installed. Run: pip install pymongo")

    period_start = datetime.combine(week1_start, time.min)
    period_end = period_start + timedelta(weeks=period_weeks)

    client = MongoClient(mongo_uri)
    try:
        db = client[db_name]
        cursor = db[collection].find(
            {
                "added": {"$gte": period_start, "$lt": period_end},
                "simple_form.map_distance": {
                    "$gt": min_distance_km,
                    "$lte": max_distance_km,
                },
                "price": {"$gt": 0},
            },
            sort=[("added", ASCENDING)],
            limit=limit,
        )
        offers = []
        for doc in cursor:
            try:
                offers.append(FreightOffer.from_mongo_doc(doc))
            except ValueError:
                continue
    finally:
        client.close()

    print(f"Fetched {len(offers)} offers ({period_start.date()} → {period_end.date()})")
    return offers


# ===========================================================================
# Standalone example / self-test
# ===========================================================================


def _build_compliant_example_disposition() -> BiweeklyDisposition:
    """Build a synthetic two-week compliant disposition without MongoDB."""

    synthetic_offers = [
        FreightOffer(
            offer_id=f"SYN-{i:03d}",
            distance_km=km,
            price_eur=km * 1.8,
            added=datetime(2026, 5, 18),
            origin_label=origin_label,
            destination_label=destination_label,
        )
        for i, (origin_label, destination_label, km) in enumerate(
            [
                ("Poznan", "Wroclaw", 240),
                ("Wroclaw", "Katowice", 200),
                ("Katowice", "Krakow", 80),
                ("Krakow", "Lodz", 270),
                ("Lodz", "Gdansk", 340),
                ("Gdansk", "Szczecin", 290),
                ("Szczecin", "Poznan", 200),
                ("Poznan", "Warsaw", 280),
                ("Warsaw", "Lublin", 170),
                ("Lublin", "Rzeszow", 170),
            ]
        )
    ]

    assumptions = DispatchAssumptions(
        avg_speed_kmh=60.0,
        loading_time_h=1.0,
        unloading_time_h=1.0,
        pre_trip_check_h=0.5,
        post_trip_check_h=0.25,
        border_crossing_h=0.0,
        max_daily_driving_h=9.0,
        departure_time=time(5, 0),
        use_reduced_daily_rest=False,
    )

    scheduler = FreightScheduler(
        assumptions,
        working_days_per_week=5,
        international=False,
    )

    return scheduler.build("Jan Kowalski", date(2026, 5, 18), synthetic_offers)


def _build_non_compliant_example_disposition() -> BiweeklyDisposition:
    """Build a two-week disposition that intentionally violates the law."""

    disp = BiweeklyDisposition("Jan Kowalski", date(2026, 5, 18))

    assumptions = DispatchAssumptions(
        avg_speed_kmh=60.0,
        loading_time_h=1.0,
        unloading_time_h=1.0,
        pre_trip_check_h=0.5,
        post_trip_check_h=0.25,
        border_crossing_h=0.0,
        max_daily_driving_h=9.0,
        departure_time=time(5, 0),
        use_reduced_daily_rest=False,
    )

    illegal_offers = [
        FreightOffer(
            offer_id="ILLEGAL-001",
            distance_km=660.0,
            price_eur=1450.0,
            added=datetime(2026, 5, 18, 5, 0),
            origin_label="Poznan",
            destination_label="Hamburg",
        ),
        FreightOffer(
            offer_id="ILLEGAL-002",
            distance_km=660.0,
            price_eur=1380.0,
            added=datetime(2026, 5, 19, 5, 0),
            origin_label="Hamburg",
            destination_label="Rotterdam",
        ),
    ]

    first_run = FreightRun(
        illegal_offers[0],
        datetime(2026, 5, 18, 5, 0),
        assumptions,
        note=f"{illegal_offers[0].offer_id} | {illegal_offers[0].route_label}",
    )
    second_run = FreightRun(
        illegal_offers[1],
        datetime(2026, 5, 19, 5, 0),
        assumptions,
        note=f"{illegal_offers[1].offer_id} | {illegal_offers[1].route_label}",
    )

    disp.schedule_freight_run(first_run)
    disp.schedule_freight_run(second_run)

    disp.add(
        datetime(2026, 5, 27, 5, 0),
        datetime(2026, 5, 28, 5, 0),
        ActivityType.WEEKLY_REST,
        in_vehicle=True,
        note="Reduced weekly rest in vehicle",
    )

    return disp


if __name__ == "__main__":
    compliant = _build_compliant_example_disposition()
    violating = _build_non_compliant_example_disposition()

    print("COMPLIANT EXAMPLE")
    print(compliant)
    print()
    if compliant.is_compliant:
        print("  Disposition is fully compliant with EC 561/2006 and Polish working-time law.")
    else:
        print(f"  {len(compliant.validate())} violation(s) detected.")

    print()
    print("NON-COMPLIANT EXAMPLE")
    print(violating)
    print()
    if violating.is_compliant:
        print("  Disposition is unexpectedly compliant.")
    else:
        print(f"  {len(violating.validate())} violation(s) detected.")
