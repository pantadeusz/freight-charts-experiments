from __future__ import annotations

from datetime import date, datetime, time

from .disposition import BiweeklyDisposition
from .domain import ActivityType, DispatchAssumptions, FreightOffer, FreightRun
from .scheduler import FreightScheduler


def build_compliant_example_disposition() -> BiweeklyDisposition:
    synthetic_offers = [
        FreightOffer(
            offer_id=f"SYN-{index:03d}",
            distance_km=distance_km,
            price_eur=distance_km * 1.8,
            added=datetime(2026, 5, 18),
            origin_label=origin_label,
            destination_label=destination_label,
        )
        for index, (origin_label, destination_label, distance_km) in enumerate(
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


def build_non_compliant_example_disposition() -> BiweeklyDisposition:
    disposition = BiweeklyDisposition("Jan Kowalski", date(2026, 5, 18))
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

    disposition.schedule_freight_run(first_run)
    disposition.schedule_freight_run(second_run)
    disposition.add(
        datetime(2026, 5, 27, 5, 0),
        datetime(2026, 5, 28, 5, 0),
        ActivityType.WEEKLY_REST,
        in_vehicle=True,
        note="Reduced weekly rest in vehicle",
    )
    return disposition


def run_examples() -> None:
    compliant = build_compliant_example_disposition()
    violating = build_non_compliant_example_disposition()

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