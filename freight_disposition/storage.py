from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import List

from .constants import COLLECTION, DB_NAME, MONGO_URI
from .domain import FreightOffer

try:
    from pymongo import ASCENDING, MongoClient

    _MONGO_AVAILABLE = True
except ImportError:
    _MONGO_AVAILABLE = False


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
        offers: List[FreightOffer] = []
        for doc in cursor:
            try:
                offers.append(FreightOffer.from_mongo_doc(doc))
            except ValueError:
                continue
    finally:
        client.close()

    print(f"Fetched {len(offers)} offers ({period_start.date()} → {period_end.date()})")
    return offers