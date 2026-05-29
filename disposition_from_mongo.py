from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta

from freight_disposition import DispatchAssumptions, FreightScheduler, fetch_offers_for_period


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _current_monday() -> date:
    today = date.today()
    return today - timedelta(days=today.weekday())


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a 2-week freight disposition from MongoDB offers.")
    parser.add_argument("--week-start", type=_parse_date, default=_current_monday(), help="Monday of the first week (YYYY-MM-DD)")
    parser.add_argument("--driver-name", default="Jan Kowalski", help="Driver name shown in the report")
    parser.add_argument("--avg-speed-kmh", type=float, default=60.0, help="Average truck speed used to estimate driving time")
    parser.add_argument("--working-days-per-week", type=int, default=5, help="Number of working days before weekly rest")
    args = parser.parse_args()

    assumptions = DispatchAssumptions(avg_speed_kmh=args.avg_speed_kmh)
    offers = fetch_offers_for_period(args.week_start)
    disposition = FreightScheduler(
        assumptions,
        working_days_per_week=args.working_days_per_week,
    ).build(args.driver_name, args.week_start, offers)
    print(disposition)


if __name__ == "__main__":
    main()