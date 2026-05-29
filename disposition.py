"""Root entry point and compatibility facade for freight disposition tools."""

from __future__ import annotations

from freight_disposition import (
    ActivityType,
    BiweeklyDisposition,
    DispatchAssumptions,
    FreightOffer,
    FreightRun,
    FreightScheduler,
    TimeSlot,
    Violation,
    ViolationType,
    build_compliant_example_disposition,
    build_non_compliant_example_disposition,
    fetch_offers_for_period,
    run_examples,
)

_build_compliant_example_disposition = build_compliant_example_disposition
_build_non_compliant_example_disposition = build_non_compliant_example_disposition


def main() -> None:
    run_examples()


if __name__ == "__main__":
    main()
