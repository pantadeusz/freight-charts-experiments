from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import List, Optional, Sequence, Tuple

from . import constants
from .disposition import BiweeklyDisposition
from .domain import ActivityType, DispatchAssumptions, FreightOffer, FreightRun


class FreightScheduler:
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

    def build(self, driver_name: str, week1_start: date, offers: Sequence[FreightOffer]) -> BiweeklyDisposition:
        disposition = self._make_disposition(driver_name, week1_start)
        remaining = list(offers)
        cursor = datetime.combine(week1_start, self.assumptions.departure_time)

        for _week in range(2):
            cursor, remaining = self._schedule_week(disposition, cursor, remaining)

        if remaining:
            print(f"  [{len(remaining)} offer(s) could not fit in the 2-week window]")

        return disposition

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
        disposition: BiweeklyDisposition,
        cursor: datetime,
        offers: List[FreightOffer],
    ) -> Tuple[datetime, List[FreightOffer]]:
        for _day in range(self.working_days_per_week):
            cursor, offers = self._schedule_working_day(disposition, cursor, offers)
        cursor = self._append_weekly_rest(disposition, cursor)
        return cursor, offers

    def _schedule_working_day(
        self,
        disposition: BiweeklyDisposition,
        cursor: datetime,
        offers: List[FreightOffer],
    ) -> Tuple[datetime, List[FreightOffer]]:
        driving_budget = self.assumptions.max_daily_driving_h
        working_budget = (
            constants.MAX_DAILY_WORKING_TIME_EXTENDED_H
            if self.extended_daily_working_time
            else constants.MAX_DAILY_WORKING_TIME_STANDARD_H
        )
        continuous_driving_h = 0.0
        scheduled: List[FreightOffer] = []

        for offer in offers:
            driving_needed = offer.driving_hours(self.assumptions)
            first_leg_h = min(driving_needed, constants.BREAK_TRIGGER_H)
            pre_break_needed = (
                continuous_driving_h > 0
                and continuous_driving_h + first_leg_h > constants.BREAK_TRIGGER_H
            )
            pre_break_hours = constants.MIN_BREAK_FULL_H if pre_break_needed else 0.0
            working_needed = self.assumptions.trip_duration_hours(offer) + pre_break_hours

            if driving_needed > driving_budget:
                continue
            if working_needed > working_budget:
                continue

            if pre_break_needed:
                break_end = cursor + timedelta(hours=constants.MIN_BREAK_FULL_H)
                disposition.add(cursor, break_end, ActivityType.BREAK)
                cursor = break_end
                continuous_driving_h = 0.0

            run = FreightRun(
                offer,
                cursor,
                self.assumptions,
                note=f"{offer.offer_id} | {offer.route_label}",
            )
            disposition.schedule_freight_run(run)
            cursor = run.estimated_end
            driving_budget -= driving_needed
            working_budget -= working_needed
            continuous_driving_h = self._trailing_driving_hours(run)
            scheduled.append(offer)

        remaining = [offer for offer in offers if offer not in scheduled]
        if not scheduled:
            next_day = datetime.combine((cursor + timedelta(days=1)).date(), self.assumptions.departure_time)
            return next_day, remaining
        cursor = self._append_daily_rest(disposition, cursor)
        return cursor, remaining

    def _trailing_driving_hours(self, run: FreightRun) -> float:
        driving_hours = run.driving_hours
        if driving_hours <= constants.BREAK_TRIGGER_H:
            return driving_hours
        remainder = driving_hours % constants.BREAK_TRIGGER_H
        return remainder if remainder > 0 else constants.BREAK_TRIGGER_H

    def _append_daily_rest(self, disposition: BiweeklyDisposition, after: datetime) -> datetime:
        rest_end = after + timedelta(hours=self.assumptions.daily_rest_hours)
        disposition.add(after, rest_end, ActivityType.DAILY_REST)
        next_departure = datetime.combine(rest_end.date(), self.assumptions.departure_time)
        if next_departure <= rest_end:
            next_departure = datetime.combine(rest_end.date() + timedelta(days=1), self.assumptions.departure_time)
        return next_departure

    def _append_weekly_rest(self, disposition: BiweeklyDisposition, after: datetime) -> datetime:
        rest_end = after + timedelta(hours=constants.MIN_WEEKLY_REST_REGULAR_H)
        disposition.add(after, rest_end, ActivityType.WEEKLY_REST, in_vehicle=False)
        next_departure = datetime.combine(rest_end.date(), self.assumptions.departure_time)
        if next_departure <= rest_end:
            next_departure = datetime.combine(rest_end.date() + timedelta(days=1), self.assumptions.departure_time)
        return next_departure