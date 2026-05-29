from __future__ import annotations

from datetime import date, datetime, time, timedelta
from itertools import groupby
from typing import Iterator, List, Optional, Tuple

from . import constants
from .domain import ActivityType, FreightRun, TimeSlot, Violation, ViolationType


class BiweeklyDisposition:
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

    @property
    def week2_start(self) -> date:
        return self.week1_start + timedelta(weeks=1)

    @property
    def period_end(self) -> date:
        return self.week1_start + timedelta(weeks=2)

    def add_slot(self, slot: TimeSlot) -> BiweeklyDisposition:
        self._slots.append(slot)
        self._slots.sort(key=lambda current_slot: current_slot.start)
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

    def slots_in_week(self, week: int) -> List[TimeSlot]:
        week_start, week_end = self._week_window(week)
        return [slot for slot in self._slots if slot.start < week_end and slot.end > week_start]

    def slots_of_type(self, activity: ActivityType, week: Optional[int] = None) -> List[TimeSlot]:
        pool = self._slots if week is None else self.slots_in_week(week)
        return [slot for slot in pool if slot.activity == activity]

    def driving_hours(self, week: Optional[int] = None) -> float:
        return sum(slot.duration_hours for slot in self.slots_of_type(ActivityType.DRIVING, week))

    def working_hours(self, week: int) -> float:
        return sum(
            slot.duration_hours
            for slot in self.slots_in_week(week)
            if slot.activity.counts_as_working_time
        )

    def total_distance_km(self) -> float:
        return sum(run.estimated_route_distance_km for run in self._freight_runs)

    def total_revenue_eur(self) -> float:
        return sum(run.offer.price_eur for run in self._freight_runs)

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
            "violations": [str(violation) for violation in violations],
        }

    def validate(self) -> List[Violation]:
        return (
            self._check_driving_limits()
            + self._check_breaks()
            + self._check_weekly_rests()
            + self._check_polish_working_time()
        )

    @property
    def is_compliant(self) -> bool:
        return not self.validate()

    def _check_driving_limits(self) -> List[Violation]:
        violations: List[Violation] = []
        total = self.driving_hours()
        if total > constants.MAX_BIWEEKLY_DRIVING_H:
            violations.append(Violation(
                ViolationType.BIWEEKLY_DRIVING_EXCEEDED,
                f"Biweekly driving {total:.1f} h > {constants.MAX_BIWEEKLY_DRIVING_H} h "
                f"(EC 561/2006 Art. 6(3))",
            ))

        for week in (1, 2):
            violations.extend(self._check_weekly_driving_limit(week))
            violations.extend(self._check_daily_driving_limits(week))

        return violations

    def _check_weekly_driving_limit(self, week: int) -> List[Violation]:
        weekly_hours = self.driving_hours(week)
        if weekly_hours > constants.MAX_WEEKLY_DRIVING_H:
            return [Violation(
                ViolationType.WEEKLY_DRIVING_EXCEEDED,
                f"Weekly driving {weekly_hours:.1f} h > {constants.MAX_WEEKLY_DRIVING_H} h "
                f"(EC 561/2006 Art. 6(2))",
                week=week,
            )]
        return []

    def _check_daily_driving_limits(self, week: int) -> List[Violation]:
        violations: List[Violation] = []
        extensions_used = 0
        for day, slots in self._group_by_day(week):
            daily_hours = sum(slot.duration_hours for slot in slots if slot.activity == ActivityType.DRIVING)
            if daily_hours > constants.MAX_DAILY_DRIVING_EXTENDED_H:
                violations.append(Violation(
                    ViolationType.DAILY_DRIVING_EXCEEDED,
                    f"Daily driving {daily_hours:.1f} h > absolute limit "
                    f"{constants.MAX_DAILY_DRIVING_EXTENDED_H} h (EC 561/2006 Art. 6(1))",
                    week=week,
                    day=day,
                ))
            elif daily_hours > constants.MAX_DAILY_DRIVING_NORMAL_H:
                extensions_used += 1
                if extensions_used > constants.MAX_DAILY_EXTENSIONS_PER_WEEK:
                    violations.append(Violation(
                        ViolationType.DAILY_DRIVING_EXCEEDED,
                        f"Daily driving {daily_hours:.1f} h is extension day #{extensions_used} "
                        f"(max {constants.MAX_DAILY_EXTENSIONS_PER_WEEK}/week) "
                        f"(EC 561/2006 Art. 6(1))",
                        week=week,
                        day=day,
                    ))
        return violations

    def _check_breaks(self) -> List[Violation]:
        violations: List[Violation] = []
        cumulative_driving = timedelta(0)
        split_first_part: Optional[timedelta] = None
        trigger = timedelta(hours=constants.BREAK_TRIGGER_H)

        for slot in self._slots:
            if slot.activity == ActivityType.DRIVING:
                split_first_part = None
                cumulative_driving += slot.duration
                if cumulative_driving > trigger:
                    violations.append(self._break_violation(slot, cumulative_driving))
                    cumulative_driving = timedelta(0)
            elif slot.activity.counts_as_break:
                cumulative_driving, split_first_part = self._apply_break(
                    slot.duration,
                    cumulative_driving,
                    split_first_part,
                )

        return violations

    def _apply_break(
        self,
        break_duration: timedelta,
        cumulative_driving: timedelta,
        split_first_part: Optional[timedelta],
    ) -> Tuple[timedelta, Optional[timedelta]]:
        full_break = timedelta(hours=constants.MIN_BREAK_FULL_H)
        part1_min = timedelta(hours=constants.MIN_BREAK_SPLIT_PART1_H)
        part2_min = timedelta(hours=constants.MIN_BREAK_SPLIT_PART2_H)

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
            f"exceeds {constants.BREAK_TRIGGER_H} h without a qualifying break "
            f"(EC 561/2006 Art. 7)",
            day=slot.start.date(),
        )

    def _check_weekly_rests(self) -> List[Violation]:
        blocks = self._collect_weekly_rest_blocks()
        return (
            self._check_each_weekly_rest_block(blocks)
            + self._check_weekly_rest_composition(blocks)
            + self._check_weekly_rest_spacing(blocks)
        )

    def _check_each_weekly_rest_block(self, blocks: List[Tuple[datetime, datetime, float, bool]]) -> List[Violation]:
        violations: List[Violation] = []
        for start_dt, _end_dt, duration_h, in_vehicle in blocks:
            if duration_h < constants.MIN_WEEKLY_REST_REDUCED_H:
                violations.append(Violation(
                    ViolationType.WEEKLY_REST_TOO_SHORT,
                    f"Weekly rest {duration_h:.1f} h < minimum {constants.MIN_WEEKLY_REST_REDUCED_H} h "
                    f"(EC 561/2006 Art. 8(6))",
                    day=start_dt.date(),
                ))
            if duration_h >= constants.MIN_WEEKLY_REST_REGULAR_H and in_vehicle:
                violations.append(Violation(
                    ViolationType.REGULAR_WEEKLY_REST_IN_VEHICLE,
                    f"Regular weekly rest ({duration_h:.1f} h) must not be taken in the vehicle "
                    f"(EC 561/2006 Art. 8(8))",
                    day=start_dt.date(),
                ))
        return violations

    def _check_weekly_rest_composition(self, blocks: List[Tuple[datetime, datetime, float, bool]]) -> List[Violation]:
        regular = sum(1 for _, _, hours, _ in blocks if hours >= constants.MIN_WEEKLY_REST_REGULAR_H)
        reduced = sum(
            1
            for _, _, hours, _ in blocks
            if constants.MIN_WEEKLY_REST_REDUCED_H <= hours < constants.MIN_WEEKLY_REST_REGULAR_H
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

    def _check_weekly_rest_spacing(self, blocks: List[Tuple[datetime, datetime, float, bool]]) -> List[Violation]:
        violations: List[Violation] = []
        for index in range(1, len(blocks)):
            prev_end = blocks[index - 1][1]
            current_start = blocks[index][0]
            gap_h = (current_start - prev_end).total_seconds() / 3600
            if gap_h > constants.MAX_HOURS_TO_NEXT_WEEKLY_REST:
                violations.append(Violation(
                    ViolationType.WEEKLY_REST_TOO_LATE,
                    f"Gap from end of previous weekly rest to start of next is {gap_h:.0f} h "
                    f"(max {constants.MAX_HOURS_TO_NEXT_WEEKLY_REST:.0f} h) "
                    f"(EC 561/2006 Art. 8(6))",
                    day=blocks[index][0].date(),
                ))
        return violations

    def _collect_weekly_rest_blocks(self) -> List[Tuple[datetime, datetime, float, bool]]:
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
            elif block_start is not None:
                results.append(self._as_weekly_rest_tuple(block_start, block_dur, all_in_vehicle))
                block_start = None
                block_dur = timedelta(0)
                all_in_vehicle = True

        if block_start is not None:
            results.append(self._as_weekly_rest_tuple(block_start, block_dur, all_in_vehicle))

        return results

    @staticmethod
    def _as_weekly_rest_tuple(start: datetime, dur: timedelta, in_vehicle: bool) -> Tuple[datetime, datetime, float, bool]:
        return start, start + dur, dur.total_seconds() / 3600, in_vehicle

    def _check_polish_working_time(self) -> List[Violation]:
        daily_limit = (
            constants.MAX_DAILY_WORKING_TIME_EXTENDED_H
            if self.extended_daily_working_time
            else constants.MAX_DAILY_WORKING_TIME_STANDARD_H
        )
        violations: List[Violation] = []
        for week in (1, 2):
            violations.extend(self._check_weekly_working_time(week))
            violations.extend(self._check_daily_working_time(week, daily_limit))
        return violations

    def _check_weekly_working_time(self, week: int) -> List[Violation]:
        weekly_hours = self.working_hours(week)
        if weekly_hours > constants.MAX_WEEKLY_WORKING_TIME_H + constants.FLOAT_TOLERANCE_H:
            return [Violation(
                ViolationType.WEEKLY_WORKING_TIME_EXCEEDED,
                f"Working time {weekly_hours:.1f} h > {constants.MAX_WEEKLY_WORKING_TIME_H} h weekly limit "
                f"(Ustawa o czasie pracy kierowców Art. 11)",
                week=week,
            )]
        return []

    def _check_daily_working_time(self, week: int, daily_limit: float) -> List[Violation]:
        violations: List[Violation] = []
        for day, slots in self._group_by_day(week):
            daily_hours = sum(slot.duration_hours for slot in slots if slot.activity.counts_as_working_time)
            if daily_hours > daily_limit + constants.FLOAT_TOLERANCE_H:
                violations.append(Violation(
                    ViolationType.DAILY_WORKING_TIME_EXCEEDED,
                    f"Daily working time {daily_hours:.1f} h > {daily_limit} h limit "
                    f"(Ustawa o czasie pracy kierowców Art. 10)",
                    week=week,
                    day=day,
                ))
        return violations

    def _week_window(self, week: int) -> Tuple[datetime, datetime]:
        if week == 1:
            return datetime.combine(self.week1_start, time.min), datetime.combine(self.week2_start, time.min)
        if week == 2:
            return datetime.combine(self.week2_start, time.min), datetime.combine(self.period_end, time.min)
        raise ValueError("week must be 1 or 2")

    def _group_by_day(self, week: int) -> Iterator[Tuple[date, List[TimeSlot]]]:
        slots = sorted(self.slots_in_week(week), key=lambda slot: slot.start.date())
        for day, group in groupby(slots, key=lambda slot: slot.start.date()):
            yield day, list(group)

    def __repr__(self) -> str:
        return (
            f"BiweeklyDisposition(driver={self.driver_name!r}, "
            f"week1_start={self.week1_start}, "
            f"runs={len(self._freight_runs)}, "
            f"compliant={self.is_compliant})"
        )

    def __str__(self) -> str:
        summary = self.summary()
        lines = [
            "=" * 72,
            f"  DISPOSITION : {summary['driver']}",
            f"  Period      : {summary['period_start']} → {summary['period_end']}",
            f"  Mode        : {'International' if self.international else 'Domestic'}",
            f"  Freight runs: {summary['freight_runs']}  |  "
            f"Distance: {summary['total_distance_km']} km  |  "
            f"Revenue: {summary['total_revenue_eur']:.2f} EUR",
            "=" * 72,
            f"  Driving  W1 : {summary['driving_h_week1']:>6.2f} h  (limit {constants.MAX_WEEKLY_DRIVING_H:.0f} h)",
            f"  Driving  W2 : {summary['driving_h_week2']:>6.2f} h  (limit {constants.MAX_WEEKLY_DRIVING_H:.0f} h)",
            f"  Driving TOT : {summary['driving_h_biweekly']:>6.2f} h  (limit {constants.MAX_BIWEEKLY_DRIVING_H:.0f} h)",
            f"  Working  W1 : {summary['working_h_week1']:>6.2f} h  (limit {constants.MAX_WEEKLY_WORKING_TIME_H:.0f} h)",
            f"  Working  W2 : {summary['working_h_week2']:>6.2f} h  (limit {constants.MAX_WEEKLY_WORKING_TIME_H:.0f} h)",
            "-" * 72,
        ]

        if summary["violations"]:
            lines.append(f"  VIOLATIONS ({summary['violations_count']}):")
            for violation in summary["violations"]:
                lines.append(f"    ! {violation}")
        else:
            lines.append("  COMPLIANT — no violations detected")
        if summary["freight_offer_ids"]:
            lines.append("  Offers      : " + ", ".join(summary["freight_offer_ids"]))
        lines.append("=" * 72)

        for week in (1, 2):
            lines.append(f"\n  Week {week}:")
            lines.append(f"  {'Day':<14} {'Activity':<18} {'Start':<7} {'End':<7} {'h':>5}  Note")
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