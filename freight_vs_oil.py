import sys
from datetime import datetime, timedelta

import matplotlib.pyplot as plt
import pandas as pd
import yfinance as yf
from pymongo import ASCENDING, DESCENDING, MongoClient

MONGO_URI = "mongodb://127.0.0.1:27017"
DB_NAME = "adar_v2"
COLLECTION = "offer_training"
MATERIALIZED = "offer_daily_avg"
OIL_TICKER = "BZ=F"


def _month_ranges(start: datetime, end: datetime):
    current = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while current <= end:
        next_month = (current.replace(day=28) + timedelta(days=4)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        yield current, next_month
        current = next_month


def _materialize_chunk(db, start: datetime, end: datetime) -> None:
    db[COLLECTION].aggregate([
        {"$match": {"added": {"$gte": start, "$lt": end},
                   "simple_form.map_distance": {"$gt": 0}}},
        {"$group": {
            "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$added"}},
            "prices_per_km": {"$push": {"$divide": ["$price", "$simple_form.map_distance"]}},
            "count": {"$sum": 1},
        }},
        {"$addFields": {
            "avg_price": {"$avg": "$prices_per_km"},
            "std_dev":   {"$stdDevSamp": "$prices_per_km"},
        }},
        {"$addFields": {
            "_filtered": {"$filter": {
                "input": "$prices_per_km",
                "cond": {"$and": [
                    {"$gte": ["$$this", {"$subtract": ["$avg_price", {"$multiply": [2, "$std_dev"]}]}]},
                    {"$lte": ["$$this", {"$add":      ["$avg_price", {"$multiply": [2, "$std_dev"]}]}]},
                ]},
            }},
        }},
        {"$addFields": {
            "avg_no_outliers": {"$avg": "$_filtered"},
        }},
        {"$project": {"prices_per_km": 0, "_filtered": 0}},
        {"$merge": {
            "into": MATERIALIZED,
            "on": "_id",
            "whenMatched": "replace",
            "whenNotMatched": "insert",
        }},
    ])


def fetch_daily_freight_prices() -> pd.DataFrame:
    client = MongoClient(MONGO_URI)
    db = client[DB_NAME]

    first = db[COLLECTION].find_one(sort=[("added", ASCENDING)])
    last = db[COLLECTION].find_one(sort=[("added", DESCENDING)])
    if not first:
        raise RuntimeError("Collection is empty")

    source_start: datetime = first["added"]
    source_end: datetime = last["added"]

    last_doc = db[MATERIALIZED].find_one(sort=[("_id", DESCENDING)])
    resume_from = (
        datetime.fromisoformat(last_doc["_id"]) + timedelta(days=1)
        if last_doc
        else source_start
    )

    chunks = [r for r in _month_ranges(resume_from, source_end)]
    if chunks:
        print(f"Materializing {len(chunks)} month(s) from {resume_from.date()} → {source_end.date()}")
        print("Interrupt with Ctrl+C at any time — completed months are preserved.")
        for i, (chunk_start, chunk_end) in enumerate(chunks, 1):
            print(f"  [{i}/{len(chunks)}] {chunk_start.strftime('%Y-%m')}…", end=" ", flush=True)
            _materialize_chunk(db, chunk_start, chunk_end)
            print("done")
    else:
        print("Materialized data is up to date.")

    rows = list(db[MATERIALIZED].find().sort("_id", ASCENDING))
    client.close()

    df = pd.DataFrame(rows).rename(columns={"_id": "date"})
    df["date"] = pd.to_datetime(df["date"])
    return df.set_index("date")


def fetch_brent_crude(start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    raw = yf.download(OIL_TICKER, start=start, end=end + timedelta(days=1), interval="1d", progress=False)
    if raw.empty:
        raise RuntimeError(f"No data returned for ticker {OIL_TICKER}")
    series = raw["Close"].squeeze()
    series = series.reindex(
        pd.date_range(start, end, freq="D"), method="ffill"
    )
    series.index = series.index.tz_localize(None)
    series.name = "brent_close"
    return series


def build_chart(freight: pd.DataFrame, brent: pd.Series) -> plt.Figure:
    fig, ax1 = plt.subplots(figsize=(14, 6))

    ax1.plot(freight.index, freight["avg_price"], color="steelblue", linewidth=1.5, label="Avg freight price (EUR)")
    ax1.set_ylabel("Avg freight price (EUR)", color="steelblue")
    ax1.tick_params(axis="y", labelcolor="steelblue")

    ax2 = ax1.twinx()
    ax2.plot(brent.index, brent.values, color="darkorange", linewidth=1.2, alpha=0.8, label="Brent Crude close (USD/bbl)")
    ax2.set_ylabel("Brent Crude (USD/bbl)", color="darkorange")
    ax2.tick_params(axis="y", labelcolor="darkorange")

    lines = ax1.get_lines() + ax2.get_lines()
    ax1.legend(lines, [l.get_label() for l in lines], loc="upper left")

    ax1.set_title("Daily average freight price vs. Brent Crude oil")
    ax1.set_xlabel("Date")
    ax1.grid(axis="x", linestyle="--", alpha=0.4)
    plt.xticks(rotation=45)
    fig.tight_layout()
    return fig


def print_summary(freight: pd.DataFrame) -> None:
    print(f"Date range : {freight.index.min().date()} → {freight.index.max().date()}")
    print(f"Days with data : {len(freight)}")
    print(f"Total offers   : {freight['count'].sum():,.0f}")
    print(f"Overall avg EUR: {freight['avg_price'].mean():.2f}")


def main() -> None:
    print("Fetching freight data from MongoDB…")
    try:
        freight = fetch_daily_freight_prices()
    except KeyboardInterrupt:
        print("\nInterrupted. Completed months have been saved to 'offer_daily_avg'. Re-run to resume.")
        sys.exit(0)
    print_summary(freight)

    print("Fetching Brent Crude prices from Yahoo Finance…")
    try:
        brent = fetch_brent_crude(freight.index.min(), freight.index.max())
    except Exception as exc:
        print(f"Warning: could not fetch oil data — {exc}", file=sys.stderr)
        brent = pd.Series(dtype=float)

    if brent.empty:
        fig, ax = plt.subplots(figsize=(14, 6))
        ax.plot(freight.index, freight["avg_price"], color="steelblue", linewidth=1.5)
        ax.set_ylabel("Avg freight price (EUR)")
        ax.set_title("Daily average freight price")
        ax.set_xlabel("Date")
        ax.grid(axis="x", linestyle="--", alpha=0.4)
        plt.xticks(rotation=45)
        fig.tight_layout()
    else:
        fig = build_chart(freight, brent)

    freight.to_csv("freight_daily.csv")
    print("Data saved  → freight_daily.csv")

    if not brent.empty:
        brent.to_csv("brent_daily.csv", header=True)
        print("Data saved  → brent_daily.csv")

    output_path = "freight_vs_oil.png"
    fig.savefig(output_path, dpi=150)
    print(f"Chart saved → {output_path}")
    plt.show()


if __name__ == "__main__":
    main()
